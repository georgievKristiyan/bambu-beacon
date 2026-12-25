# /// script
# requires-python = ">=3.9"
# dependencies = ["paho-mqtt==2.1.0", "ifaddr==0.2.0"]
# ///
"""Make Bambu Lab printers on other networks appear in Bambu Studio on this machine.

Announces each saved printer with a copy of its own SSDP NOTIFY. Studio then connects
straight to the printer, so no print traffic passes through here.
"""
import ipaddress
import json
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import printer
    import ssdp
except ModuleNotFoundError as e:
    sys.exit(f"Missing package '{e.name}'. Run: python -m pip install -r requirements.txt")

env = os.environ
DATA_FILE = Path(env.get("DATA_DIR") or Path.home() / ".bambu-beacon") / "printers.json"
PORT = int(env.get("UI_PORT", "8099"))
CHECK_INTERVAL = 15
MISSES_UNTIL_OFFLINE = 2  # one lost check on Wi-Fi should not hide a printer
PAGE = Path(__file__).with_name("index.html")


class Printers:
    """Saved printers, kept on disk, each with a live session if its code is known."""

    def __init__(self):
        self._lock = threading.RLock()
        self._sessions = {}
        self._misses = {}  # serial -> failed checks in a row; absent until first checked
        self._check_now = threading.Event()
        self._rejected = {}  # serial -> (ip, time) of moves that failed verification
        try:
            self._saved = json.loads(DATA_FILE.read_text())
        except FileNotFoundError:
            self._saved = self._from_env()
            self._write()
        for p in self._saved.values():
            if p["access_code"]:
                self._sessions[p["serial"]] = self._open(p)

    @staticmethod
    def _from_env():
        """First run only: import the printer from the older .env configuration."""
        if not env.get("PRINTER_SERIAL"):
            return {}
        fields = ("ip", "serial", "model", "name", "firmware")
        p = {f: env[f"PRINTER_{f.upper()}"] for f in fields} | {"access_code": ""}
        return {p["serial"]: p}

    def _write(self):
        DATA_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = DATA_FILE.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps(self._saved, indent=2))
        tmp.replace(DATA_FILE)

    def _open(self, p):
        return printer.Session(p["ip"], p["serial"], p["access_code"], self._firmware_changed)

    def _replace_session(self, serial, session):
        old = self._sessions.pop(serial, None)
        if session:
            self._sessions[serial] = session
        if old:
            # Closing joins the MQTT thread, which may itself be waiting for our lock.
            threading.Thread(target=old.close, daemon=True).start()

    def _firmware_changed(self, serial, firmware):
        with self._lock:
            p = self._saved.get(serial)
            if p and p["firmware"] != firmware:
                p["firmware"] = firmware
                self._write()

    def all(self):
        with self._lock:
            return [dict(p) for p in self._saved.values()]

    def _is_online(self, serial):
        return self._misses.get(serial, MISSES_UNTIL_OFFLINE) < MISSES_UNTIL_OFFLINE

    def online(self):
        with self._lock:
            return [dict(p) for p in self._saved.values() if self._is_online(p["serial"])]

    def check_forever(self):
        """Keep track of which saved printers can be reached."""
        def check(p):
            session = self._sessions.get(p["serial"])
            return bool(session and session.connected) or printer.is_reachable(p["ip"])

        with ThreadPoolExecutor(16) as pool:
            while True:
                self._check_now.clear()
                saved = self.all()
                results = list(pool.map(check, saved))
                with self._lock:
                    before = self._misses
                    self._misses = {
                        p["serial"]: 0 if ok else before.get(p["serial"], MISSES_UNTIL_OFFLINE) + 1
                        for p, ok in zip(saved, results)}
                    for p in saved:
                        was = before.get(p["serial"], MISSES_UNTIL_OFFLINE) < MISSES_UNTIL_OFFLINE
                        if was != self._is_online(p["serial"]):
                            print(f"{p['name']} ({p['ip']}) is {'offline, not announcing' if was else 'online, announcing'}", flush=True)
                self._check_now.wait(CHECK_INTERVAL)

    def add_manual(self, ip, access_code, name, model):
        serial = printer.read_serial(ip)
        session = printer.Session(ip, serial, access_code, self._firmware_changed)
        try:
            session.wait_for_details()
            model = model or printer.guess_model(serial, session.product_name)
            if not model:
                raise printer.PrinterError(
                    f"Connected to {serial}, but its model is not recognised. Choose the model and try again.")
        except printer.PrinterError:
            session.close()
            raise
        with self._lock:
            old = self._saved.get(serial, {})
            self._saved[serial] = {
                "ip": ip, "serial": serial, "model": model,
                "name": name or old.get("name") or f"3DP-{serial[:3]}-{serial[-3:]}",
                "firmware": session.firmware, "access_code": access_code,
            }
            self._write()
            self._replace_session(serial, session)
        self._check_now.set()

    def add_discovered(self, found):
        with self._lock:
            if found["serial"] not in self._saved:
                self._saved[found["serial"]] = found | {"access_code": ""}
                self._write()
        self._check_now.set()

    def remove(self, serial):
        with self._lock:
            if self._saved.pop(serial, None):
                self._write()
                self._replace_session(serial, None)

    def heard(self, found):
        """A saved printer announced itself: follow changes to its address or name."""
        with self._lock:
            p = self._saved.get(found["serial"])
            changes = {k: v for k, v in found.items() if v and p and p[k] != v}
            if not changes:
                return
            if "ip" in changes:
                bad_ip, when = self._rejected.get(found["serial"], ("", 0))
                if bad_ip == found["ip"] and time.monotonic() - when < 60:
                    return
        if "ip" in changes:
            # Anyone can send an announcement. Check before sending the access code there.
            try:
                verified = printer.read_serial(found["ip"]) == found["serial"]
            except printer.PrinterError:
                verified = False
            if not verified:
                self._rejected[found["serial"]] = (found["ip"], time.monotonic())
                return
        with self._lock:
            p = self._saved.get(found["serial"])
            if not p:
                return
            p.update(changes)
            self._write()
            if "ip" in changes and p["access_code"]:
                self._replace_session(p["serial"], self._open(p))
        self._check_now.set()

    def view(self):
        """What the UI may see. Access codes never leave the server."""
        with self._lock:
            out = []
            for p in self._saved.values():
                s = self._sessions.get(p["serial"])
                item = {k: v for k, v in p.items() if k != "access_code"}
                item["model_name"] = printer.MODELS.get(p["model"], p["model"])
                item["online"] = self._is_online(p["serial"])
                item["session"] = s and {"connected": s.connected, "error": s.error, "live": s.live}
                out.append(item)
            return out


class Server(ThreadingHTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    printers = None
    discovery = None

    def _local_request(self):
        # Blocks DNS rebinding: a website cannot reach this API under its own name.
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _reply(self, status, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._local_request():
            self._reply(403, {"error": "Open this page on localhost."})
        elif self.path == "/":
            self._reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            saved = self.printers.view()
            known = {p["serial"] for p in saved}
            found = self.discovery.list()
            self._reply(200, {
                "printers": saved,
                "nearby": [p["serial"] for p in found],
                "discovered": [p | {"model_name": printer.MODELS.get(p["model"], p["model"])}
                               for p in found if p["serial"] not in known],
                "networks": sorted(ssdp.local_addresses().values()),
                "models": printer.MODELS,
            })
        else:
            self._reply(404, {"error": "Not found."})

    def do_POST(self):
        # Requiring JSON makes browsers preflight cross-site requests, which then fail.
        if not self._local_request() or self.headers.get("Content-Type") != "application/json":
            return self._reply(403, {"error": "Request refused."})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 10_000)))
            field = {k: str(v).strip() for k, v in body.items()}
        except (ValueError, AttributeError):
            return self._reply(400, {"error": "Invalid request."})
        try:
            if self.path == "/api/printers":
                self._add_manual(field)
            elif self.path == "/api/discovered":
                found = next((p for p in self.discovery.list() if p["serial"] == field.get("serial")), None)
                if not found:
                    raise printer.PrinterError("That printer is no longer announcing itself.")
                self.printers.add_discovered(found)
            elif self.path == "/api/scan":
                subnets = [field["subnet"]] if field.get("subnet") else ssdp.local_addresses().values()
                found = printer.scan([printer.parse_subnet(s) for s in subnets])
                for p in found:
                    p["model_name"] = printer.MODELS.get(printer.guess_model(p["serial"]), "Bambu Lab printer")
                return self._reply(200, {"found": found})
            else:
                return self._reply(404, {"error": "Not found."})
        except printer.PrinterError as e:
            return self._reply(400, {"error": str(e)})
        self._reply(200, {})

    def _add_manual(self, field):
        try:
            ip = str(ipaddress.IPv4Address(field.get("ip", "")))
        except ValueError:
            raise printer.PrinterError("Enter an IPv4 address, such as 192.168.1.50.") from None
        if not field.get("access_code"):
            raise printer.PrinterError("Enter the access code shown on the printer's screen.")
        model = field.get("model", "")
        if model and model not in printer.MODELS:
            raise printer.PrinterError("Unknown model.")
        self.printers.add_manual(ip, field["access_code"], field.get("name", "")[:64], model)

    def do_DELETE(self):
        prefix = "/api/printers/"
        if not self._local_request():
            return self._reply(403, {"error": "Request refused."})
        if not self.path.startswith(prefix):
            return self._reply(404, {"error": "Not found."})
        self.printers.remove(self.path.removeprefix(prefix))
        self._reply(200, {})

    def log_message(self, *_):
        pass


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    target = env.get("TARGET_IP", "127.0.0.1")
    interval = float(env.get("INTERVAL", "5"))
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError as e:
        sys.exit(f"Cannot open port {PORT}: {e}. The beacon may already be running, "
                 "perhaps in Docker. Set UI_PORT to use another port.")
    try:
        Handler.printers = Printers()
    except PermissionError as e:
        sys.exit(f"Cannot use {DATA_FILE}: {e.strerror}. Its folder must belong to user {os.getuid()}.")
    Handler.discovery = ssdp.Discovery(Handler.printers.heard)
    threading.Thread(target=Handler.discovery.listen_forever, daemon=True).start()
    threading.Thread(target=Handler.printers.check_forever, daemon=True).start()
    threading.Thread(target=ssdp.announce_forever, daemon=True,
                     args=(Handler.printers.online, target, interval)).start()
    print(f"UI on http://localhost:{PORT}, announcing to {target} every {interval:g}s. Printers are saved in {DATA_FILE}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
