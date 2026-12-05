"""Passive DHCP fingerprinting: listens on UDP 67 for client requests (DISCOVER/REQUEST/INFORM).

Clients broadcast these, so NINA sees them in its own layer-2 segment (Unraid: container on br0) without
being the DHCP server. Nothing is ever answered. Every request becomes hints of source "dhcp" for the client MAC:
  fingerprint  value = OS guess, data = {opt55, vendor, hostname, msg}
Option 55 (parameter request list) and 60 (vendor class) identify the OS family quite reliably.
"""
from __future__ import annotations

import re
import socket
import threading
import time

import kern
import netz

STATUS = {"state": "aus", "since": None, "packets": 0, "clients": 0, "error": ""}
_thread: threading.Thread | None = None
_stop = threading.Event()
_seen: dict[str, float] = {}           # mac -> last store time (store at most every 10 min per client)

VENDOR_RULES = [   # (regex on option 60, OS / device family)
    (r"^MSFT 5\.0|^MSFT 98", "Windows"), (r"^android-dhcp", "Android"), (r"^dhcpcd-[\d.]+:Linux", "Linux"),
    (r"^dhcpcd", "Linux"), (r"^udhcp", "Linux (eingebettet)"), (r"JetDirect|Hewlett-Packard", "Drucker (HP)"),
    (r"Brother|Canon|EPSON|Lexmark|Xerox|KONICA|Kyocera|RICOH", "Drucker"), (r"^PS[345]|PlayStation", "PlayStation"),
    (r"Nintendo", "Nintendo"), (r"^Cisco|Aruba|ubnt|Ubiquiti|MikroTik|Meraki", "Netzwerkgerät"),
    (r"^AVM|FRITZ", "AVM FRITZ!"), (r"^Polycom|^Yealink|^snom|^Grandstream|^Cisco-SIP|^SIP", "VoIP-Telefon"),
    (r"^AAPLBSDPC|^Apple", "macOS"),
]


def classify(opt55: list[int], vendor: str, hostname: str = "") -> str:
    """OS family from the DHCP request. '' if unknown."""
    for rx, os_ in VENDOR_RULES:
        if vendor and re.search(rx, vendor, re.I):
            return os_
    p = set(opt55)
    seq = ",".join(map(str, opt55))
    if seq.startswith("1,3,6,15,31,33,43,44,46,47") or {249, 252, 43, 44, 46, 47} <= p:
        return "Windows"
    if {252, 114, 108} <= p or seq.startswith("1,121,3,6,15,119,252"):
        if 95 in p or 44 in p:
            return "macOS"
        if re.search(r"ipad", hostname, re.I):
            return "iPadOS"
        return "iOS"
    if {26, 28, 51, 58, 59, 43} <= p:
        return "Android"
    if {1, 28, 2, 3, 15, 6, 12} <= p or {1, 3, 6, 12, 15, 28, 42} <= p:
        return "Linux"
    return ""


def parse(data: bytes) -> dict | None:
    """BOOTREQUEST → {mac, msg, opt55, vendor, hostname, requested_ip, client_ip}."""
    if len(data) < 240 or data[0] != 1 or data[236:240] != b"\x63\x82\x53\x63":
        return None
    hlen = data[2]
    if hlen != 6:
        return None
    mac = netz.mac_norm(data[28:34].hex(":"))
    ciaddr = socket.inet_ntoa(data[12:16])
    opts: dict[int, bytes] = {}
    i = 240
    while i < len(data):
        code = data[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= len(data):
            break
        n = data[i + 1]
        opts[code] = data[i + 2:i + 2 + n]
        i += 2 + n
    msg = {1: "DISCOVER", 3: "REQUEST", 8: "INFORM", 4: "DECLINE", 7: "RELEASE"}.get(opts.get(53, b"\0")[0] if opts.get(53) else 0, "")
    out = {"mac": mac, "msg": msg, "opt55": list(opts.get(55, b"")),
           "vendor": opts.get(60, b"").decode("latin-1", "replace")[:120],
           "hostname": opts.get(12, b"").decode("utf-8", "replace").strip("\x00")[:120],
           "requested_ip": socket.inet_ntoa(opts[50]) if len(opts.get(50, b"")) == 4 else "",
           "client_ip": ciaddr if ciaddr != "0.0.0.0" else ""}
    if 81 in opts and len(opts[81]) > 3 and not out["hostname"]:        # client FQDN
        out["hostname"] = opts[81][3:].decode("utf-8", "replace").strip("\x00").split(".")[0][:120]
    return out if mac else None


def _store(p: dict) -> None:
    import detection
    now = time.time()
    if now - _seen.get(p["mac"], 0) < 600:
        return
    _seen[p["mac"]] = now
    if len(_seen) > 20000:
        _seen.clear()
    os_ = classify(p["opt55"], p["vendor"], p["hostname"])
    data = {"opt55": ",".join(map(str, p["opt55"])), "vendor": p["vendor"], "hostname": p["hostname"], "msg": p["msg"]}
    ip = p["client_ip"] or p["requested_ip"]
    detection.store_hints([{"mac": p["mac"], "ip": ip, "source": "dhcp", "key": "fingerprint", "value": os_ or "unbekannt", "data": data}])
    STATUS["clients"] = len(_seen)


def _run(port: int) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("", port))
        s.settimeout(1.0)
    except OSError as e:
        STATUS.update(state="nicht möglich", error=f"UDP {port}: {e} (läuft schon ein DHCP-Server im selben Container/Host-Netz?)")
        kern.log("DHCP-Mithören:", STATUS["error"])
        s.close()
        return
    STATUS.update(state="hört mit", since=kern.iso(kern.jetzt()), error="")
    try:
        while not _stop.is_set():
            try:
                data, _ = s.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            STATUS["packets"] += 1
            p = parse(data)
            if p and p["msg"] in ("DISCOVER", "REQUEST", "INFORM") and kern.db_bereit():
                try:
                    _store(p)
                except Exception as e:  # noqa: BLE001
                    kern.log("DHCP-Hinweis:", e)
    finally:
        s.close()
        if STATUS["state"] == "hört mit":
            STATUS["state"] = "aus"


def start(port: int = 67) -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_run, args=(port,), name="dhcp-listen", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    if _thread:
        _thread.join(timeout=3)
    STATUS["state"] = "aus"
