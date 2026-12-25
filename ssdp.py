"""Bambu's SSDP dialect: announce saved printers to Studio, hear real ones on the LAN."""
import errno
import re
import select
import socket
import threading
import time

import ifaddr

GROUP = "239.255.255.250"
ANNOUNCE_PORTS = (1990, 2021)
# Never bind the wildcard address here. Studio listens on 0.0.0.0:2021, and a second
# wildcard socket would swallow the unicast packets we send it on 127.0.0.1.
LISTEN_ON = (("255.255.255.255", 2021), (GROUP, 2021), (GROUP, 1990))
DISCOVERED_TTL = 60
VIRTUAL_PREFIXES = ("docker", "br-", "veth", "virbr", "vmnet")


def build_notify(p):
    clean = {k: re.sub(r"[\x00-\x1f\x7f]", "", str(v)) for k, v in p.items()}
    return "\r\n".join([
        "NOTIFY * HTTP/1.1",
        f"HOST: {GROUP}:1900",
        "Server: UPnP/1.0",
        f"Location: {clean['ip']}",
        "NT: urn:bambulab-com:device:3dprinter:1",
        f"USN: {clean['serial']}",
        "Cache-Control: max-age=1800",
        f"DevModel.bambu.com: {clean['model']}",
        f"DevName.bambu.com: {clean['name']}",
        "DevSignal.bambu.com: -45",
        "DevConnect.bambu.com: lan",
        "DevBind.bambu.com: free",
        "Devseclink.bambu.com: secure",
        f"DevVersion.bambu.com: {clean['firmware']}",
        "DevCap.bambu.com: 1",
        "", "",
    ]).encode()


def parse_notify(data, sender_ip):
    """Return a printer dict, or None if this is not a Bambu printer's NOTIFY."""
    lines = data.decode("utf-8", "replace").splitlines()
    if not lines or not lines[0].startswith("NOTIFY"):
        return None
    h = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            h[key.strip().lower()] = value.strip()
    serial = h.get("usn", "")
    if "bambulab-com:device:3dprinter" not in h.get("nt", "") or not re.fullmatch(r"[0-9A-Z]{10,20}", serial):
        return None
    ip = re.search(r"\d+\.\d+\.\d+\.\d+", h.get("location", ""))
    return {
        "serial": serial,
        "ip": ip.group() if ip else sender_ip,
        "model": h.get("devmodel.bambu.com", ""),
        "name": h.get("devname.bambu.com", "") or serial,
        "firmware": h.get("devversion.bambu.com", ""),
    }


def local_addresses():
    """IPv4 address of each physical interface, as {name: address}."""
    found = {}
    for adapter in ifaddr.get_adapters():
        name = adapter.nice_name
        if name.startswith(VIRTUAL_PREFIXES):
            continue
        for ip in adapter.ips:
            if ip.is_IPv4 and not ip.ip.startswith(("127.", "169.254.")):
                found[name] = ip.ip
    return found


def announce_forever(get_printers, target, interval):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    while True:
        for p in get_printers():
            for port in ANNOUNCE_PORTS:
                try:
                    sock.sendto(build_notify(p), (target, port))
                except OSError as e:
                    print(f"send to {target}:{port} failed: {e}", flush=True)
        time.sleep(interval)


class Discovery:
    """Printers currently announcing themselves on a network this machine is on."""

    def __init__(self, on_heard):
        self._on_heard = on_heard
        self._seen = {}
        self._warned = set()
        self._lock = threading.Lock()

    def list(self):
        cutoff = time.monotonic() - DISCOVERED_TTL
        with self._lock:
            self._seen = {s: v for s, v in self._seen.items() if v[0] > cutoff}
            return [dict(p) for _, p in self._seen.values()]

    def listen_forever(self):
        socks = {}
        next_update = 0
        while True:
            if time.monotonic() >= next_update:  # the laptop may have changed network
                self._update_sockets(socks)
                next_update = time.monotonic() + 10
            if not socks:
                time.sleep(5)
                continue
            for s in select.select(list(socks.values()), [], [], 5)[0]:
                try:
                    data, sender = s.recvfrom(4096)
                except OSError:
                    continue
                printer = parse_notify(data, sender[0])
                if printer:
                    with self._lock:
                        self._seen[printer["serial"]] = (time.monotonic(), printer)
                    self._on_heard(printer)

    def _update_sockets(self, socks):
        """Open any missing sockets and join the group on every current interface."""
        for address in set(LISTEN_ON) - set(socks):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(address)
            except OSError as e:
                s.close()
                self._warn(f"discovery cannot listen on {address[0]}:{address[1]}: {e}")
                continue
            socks[address] = s
        for ip in local_addresses().values():
            for address, s in socks.items():
                if address[0] == GROUP:
                    self._join(s, ip)

    def _join(self, sock, ip):
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(GROUP) + socket.inet_aton(ip))
        except OSError as e:
            if e.errno != errno.EADDRINUSE:  # already joined
                self._warn(f"multicast join on {ip} failed: {e}")

    def _warn(self, message):
        if message not in self._warned:  # these are retried every few seconds
            self._warned.add(message)
            print(message, flush=True)
