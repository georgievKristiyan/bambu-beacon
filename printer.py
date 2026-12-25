"""Talk to one printer: identify it by its TLS certificate, read it over MQTT."""
import ipaddress
import json
import re
import socket
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor

import paho.mqtt.client as mqtt

MQTT_PORT = 8883

MODELS = {  # code used in SSDP -> name
    "C11": "P1P", "C12": "P1S", "N7": "P2S",
    "BL-P001": "X1 Carbon", "BL-P002": "X1", "C13": "X1E",
    "N1": "A1 mini", "N2S": "A1",
    "O1D": "H2D", "O1S": "H2S",
}
SERIAL_PREFIXES = {
    "01S": "C11", "01P": "C12", "22E": "N7",
    "00M": "BL-P001", "00W": "BL-P002", "03W": "C13",
    "030": "N1", "039": "N2S",
    "094": "O1D", "093": "O1S",
}
LIVE_FIELDS = ("gcode_state", "mc_percent", "mc_remaining_time", "nozzle_temper",
               "bed_temper", "subtask_name")


class PrinterError(Exception):
    """Carries a message meant for the person using the UI."""


def _tls_context():
    # Printers use certificates from Bambu's private CA, issued to a serial, not a host.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def is_reachable(ip):
    try:
        socket.create_connection((ip, MQTT_PORT), 3).close()
        return True
    except OSError:
        return False


def serial_from_cert(der):
    """The subject common name of a Bambu certificate is the printer's serial."""
    for m in re.finditer(rb"\x06\x03\x55\x04\x03[\x0c\x13](.)", der, re.S):
        value = der[m.end():m.end() + m.group(1)[0]]
        if re.fullmatch(rb"[0-9A-Z]{15}", value):
            return value.decode()
    return None


def read_serial(ip, connect_timeout=5):
    try:
        with socket.create_connection((ip, MQTT_PORT), connect_timeout) as raw:
            raw.settimeout(10)  # a P1P needs about 2 s for the TLS handshake
            with _tls_context().wrap_socket(raw) as s:
                serial = serial_from_cert(s.getpeercert(True))
    except OSError as e:
        raise PrinterError(f"Nothing answered at {ip}:{MQTT_PORT}. Check the IP address and "
                           f"that this machine can reach the printer's network. ({e})") from e
    if not serial:
        raise PrinterError(f"{ip} answered, but it does not look like a Bambu Lab printer.")
    return serial


def parse_subnet(text):
    """Accept 192.168.1.0/24, or a bare address meaning the /24 around it."""
    try:
        net = ipaddress.IPv4Network(text if "/" in text else f"{text}/24", strict=False)
    except ValueError:
        raise PrinterError("Enter a subnet such as 192.168.1.0/24.") from None
    if not net.is_private:
        raise PrinterError("Only private networks can be scanned.")
    if net.prefixlen < 22:
        raise PrinterError("That subnet is too large. Use /22 or smaller.")
    return net


def scan(networks):
    """Find printers by trying every address in the given networks."""
    hosts = {str(h) for net in networks for h in net.hosts()}

    def check(ip):
        try:
            return {"ip": ip, "serial": read_serial(ip, connect_timeout=1)}
        except PrinterError:
            return None

    with ThreadPoolExecutor(128) as pool:
        return [r for r in pool.map(check, sorted(hosts)) if r]


def guess_model(serial, product_name=""):
    by_name = {name.lower(): code for code, name in MODELS.items()}
    short = product_name.lower().replace("bambu lab", "").strip()
    return by_name.get(short) or SERIAL_PREFIXES.get(serial[:3], "")


class Session:
    """A read-only MQTT connection that keeps a printer's details current."""

    def __init__(self, ip, serial, access_code, on_firmware=None):
        self.serial = serial
        self.firmware = ""
        self.product_name = ""
        self.connected = False
        self.error = ""
        self.live = {}
        self._on_firmware = on_firmware
        self._settled = threading.Event()  # details arrived, or the code was refused
        c = self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        c.username_pw_set("bblp", access_code)
        c.tls_set_context(_tls_context())
        c.reconnect_delay_set(5, 60)
        c.on_connect = self._connected
        c.on_connect_fail = self._unreachable
        c.on_disconnect = self._disconnected
        c.on_message = self._message
        c.connect_async(ip, MQTT_PORT, keepalive=30)
        c.loop_start()

    def wait_for_details(self, timeout=15):
        self._settled.wait(timeout)
        if self.error:
            raise PrinterError(self.error)
        if not self.firmware:
            raise PrinterError("The printer did not send its details in time. Try again.")

    def close(self):
        self._client.disconnect()
        self._client.loop_stop()

    def _connected(self, client, _userdata, _flags, reason, _props):
        if reason.is_failure:
            self.error = ("The printer refused the access code. Check it on the printer's "
                          "screen under the network or LAN settings.")
            self._settled.set()
            client.disconnect()  # the same code will not start working; stop retrying
            return
        self.connected, self.error = True, ""
        client.subscribe(f"device/{self.serial}/report")
        for payload in ({"info": {"sequence_id": "0", "command": "get_version"}},
                        {"pushing": {"sequence_id": "0", "command": "pushall"}}):
            client.publish(f"device/{self.serial}/request", json.dumps(payload))

    def _unreachable(self, *_):
        self.connected = False
        self.error = "The printer is not reachable. Retrying."

    def _disconnected(self, *_):
        self.connected = False

    def _message(self, _client, _userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        info, status = data.get("info"), data.get("print")
        if isinstance(status, dict):
            # P1 and A1 printers send only what changed, so merge.
            self.live = self.live | {k: status[k] for k in LIVE_FIELDS if k in status}
        if isinstance(info, dict) and info.get("command") == "get_version":
            for module in info.get("module", []):
                if module.get("name") == "ota" and module.get("sw_ver"):
                    self.product_name = module.get("product_name", "")
                    self.firmware = module["sw_ver"]
                    if self._on_firmware:
                        self._on_firmware(self.serial, self.firmware)
                    self._settled.set()
