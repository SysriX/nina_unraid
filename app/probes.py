"""Active probes for device detection: TCP ports, HTTP title, NetBIOS, SNMP (system + switch tables), mDNS, SSDP.

Every function only *collects*; interpreting the results is the job of detection.py.
All probes are read-only and use short timeouts. nmap is used for the port scan when installed,
otherwise a threaded TCP connect scan.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import shutil
import socket
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import netz

DEFAULT_PORTS = ("21,22,23,25,53,80,81,88,110,135,139,143,389,443,445,515,548,554,631,636,873,1883,3000,3306,3389,"
                 "5000,5001,5060,5357,5900,5985,7000,8000,8008,8009,8080,8081,8123,8443,8883,9000,9100,9443,10000,"
                 "32400,49152,62078")


def parse_ports(text: str) -> list[int]:
    out: set[int] = set()
    for part in re.split(r"[,\s;]+", text or ""):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.isdigit() and b.isdigit() and 0 < int(a) <= int(b) <= 65535 and int(b) - int(a) <= 2000:
                out.update(range(int(a), int(b) + 1))
        elif part.isdigit() and 0 < int(part) <= 65535:
            out.add(int(part))
    return sorted(out)


# ------------------------------------------------------------------ TCP ports
def port_scan(ips: list[str], ports: list[int], timeout: float = 0.6) -> dict[str, list[int]]:
    """{ip: [open ports]} – hosts without any open port are left out."""
    ips = [i for i in dict.fromkeys(ips) if netz.ip_gueltig(i)]
    if not ips or not ports:
        return {}
    if shutil.which("nmap"):
        try:
            return _nmap_ports(ips, ports)
        except Exception:  # noqa: BLE001  – fall back to connect scan
            pass
    return _connect_scan(ips, ports, timeout)


def _nmap_ports(ips: list[str], ports: list[int]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for i in range(0, len(ips), 256):
        part = ips[i:i + 256]
        r = subprocess.run(["nmap", "-Pn", "-n", "-T4", "--max-retries", "1", "--host-timeout", "90s", "--open",
                            "-p", ",".join(map(str, ports)), "-oX", "-", *part],
                           capture_output=True, text=True, errors="replace", timeout=900)
        if not r.stdout:
            raise RuntimeError((r.stderr or "nmap ohne Ausgabe")[:300])
        for host in ET.fromstring(r.stdout).findall("host"):
            a = host.find("address[@addrtype='ipv4']")
            if a is None:
                continue
            open_ = [int(p.get("portid")) for p in host.findall("ports/port")
                     if p.find("state") is not None and p.find("state").get("state") == "open"]
            if open_:
                out[a.get("addr")] = sorted(open_)
    return out


def _connect_scan(ips: list[str], ports: list[int], timeout: float) -> dict[str, list[int]]:
    def probe(job):
        ip, port = job
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return ip, port
        except OSError:
            return None
    jobs = [(ip, p) for ip in ips for p in ports]
    out: dict[str, list[int]] = {}
    with ThreadPoolExecutor(min(256, max(8, len(jobs)))) as ex:
        for hit in ex.map(probe, jobs):
            if hit:
                out.setdefault(hit[0], []).append(hit[1])
    return {k: sorted(v) for k, v in out.items()}


# ------------------------------------------------------------------ HTTP title / server header
HTTP_PORTS = {80: "http", 81: "http", 443: "https", 5000: "http", 5001: "https", 8000: "http", 8080: "http",
              8081: "http", 8123: "http", 8443: "https", 9443: "https", 10000: "https"}
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def http_info(ip: str, open_ports: list[int], timeout: float = 3.0) -> dict[int, dict]:
    """{port: {title, server, status}} for open web ports (first 64 KB, at most 3 redirects on the same host)."""
    import html
    import httpx
    out: dict[int, dict] = {}
    for port in [p for p in open_ports if p in HTTP_PORTS][:4]:
        scheme = HTTP_PORTS[port]
        url = f"{scheme}://{ip}:{port}/"
        try:
            # verify=False: LAN devices use self-signed certificates; only the public start page is read, nothing is sent
            with httpx.Client(verify=False, timeout=timeout, follow_redirects=False,
                              headers={"User-Agent": "Mozilla/5.0 (NINA device detection)"}) as c:
                for _ in range(4):
                    with c.stream("GET", url) as r:
                        body = b""
                        for chunk in r.iter_bytes():
                            body += chunk
                            if len(body) > 65536:
                                break
                        loc = r.headers.get("location")
                        if r.status_code in (301, 302, 303, 307, 308) and loc:
                            nxt = httpx.URL(url).join(loc)
                            if nxt.host == ip:
                                url = str(nxt)
                                continue
                        text = body.decode(r.encoding or "utf-8", errors="replace")
                        m = _TITLE.search(text)
                        title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()[:200] if m else ""
                        out[port] = {"title": title, "server": r.headers.get("server", "")[:120], "status": r.status_code,
                                     "realm": r.headers.get("www-authenticate", "")[:120]}
                        break
        except Exception:  # noqa: BLE001
            continue
    return out


# ------------------------------------------------------------------ NetBIOS name query (NBSTAT, UDP 137)
_NB_ROLES = {(0x00, False): "workstation", (0x20, False): "server", (0x1C, True): "dc", (0x1B, False): "pdc",
             (0x00, True): "domain", (0x1D, False): "master-browser"}


def netbios(ip: str, timeout: float = 1.0) -> dict | None:
    """{names: [{name, suffix, group}], name, domain, roles: [...], mac} or None if nothing answered."""
    tid = int(time.time() * 1000) & 0xFFFF
    q = struct.pack(">HHHHHH", tid, 0, 1, 0, 0, 0) + b"\x20" + b"CKAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" + b"\x00" + struct.pack(">HH", 0x21, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(timeout)
        s.sendto(q, (ip, 137))
        data, _ = s.recvfrom(2048)
    except OSError:
        return None
    finally:
        s.close()
    try:
        pos = 12
        while data[pos] != 0:                         # skip the (echoed) name
            pos += data[pos] + 1
        pos += 1 + 4 + 4 + 2                          # end, type/class, ttl, rdlength
        n = data[pos]
        pos += 1
        names = []
        for _ in range(n):
            raw = data[pos:pos + 15].decode("latin-1").rstrip(" \x00")
            suffix, flags = data[pos + 15], struct.unpack(">H", data[pos + 16:pos + 18])[0]
            names.append({"name": raw, "suffix": suffix, "group": bool(flags & 0x8000)})
            pos += 18
        mac = netz.mac_norm(data[pos:pos + 6].hex(":")) if len(data) >= pos + 6 else ""
    except (IndexError, struct.error):
        return None
    roles = sorted({_NB_ROLES[(x["suffix"], x["group"])] for x in names if (x["suffix"], x["group"]) in _NB_ROLES})
    name = next((x["name"] for x in names if x["suffix"] == 0 and not x["group"]), "")
    domain = next((x["name"] for x in names if x["suffix"] == 0 and x["group"]), "")
    return {"names": names, "name": name, "domain": domain, "roles": roles, "mac": mac}


# ------------------------------------------------------------------ SNMP (pysnmp, v1/v2c/v3)
OID = {
    "sysDescr": "1.3.6.1.2.1.1.1.0", "sysObjectID": "1.3.6.1.2.1.1.2.0", "sysName": "1.3.6.1.2.1.1.5.0",
    "sysLocation": "1.3.6.1.2.1.1.6.0", "sysContact": "1.3.6.1.2.1.1.4.0",
    "model": "1.3.6.1.2.1.47.1.1.1.1.13.1", "serial": "1.3.6.1.2.1.47.1.1.1.1.11.1", "mfg": "1.3.6.1.2.1.47.1.1.1.1.12.1",
    "firmware": "1.3.6.1.2.1.47.1.1.1.1.10.1", "hrDevice": "1.3.6.1.2.1.25.3.2.1.3.1",
    "printerName": "1.3.6.1.2.1.43.5.1.1.16.1", "printerSerial": "1.3.6.1.2.1.43.5.1.1.17.1",
}
WALK = {
    "fdb_q": "1.3.6.1.2.1.17.7.1.2.2.1.2",       # dot1qTpFdbPort.<fdb>.<mac>
    "fdb": "1.3.6.1.2.1.17.4.3.1.2",             # dot1dTpFdbPort.<mac>
    "bridge_if": "1.3.6.1.2.1.17.1.4.1.2",       # dot1dBasePortIfIndex.<port>
    "if_name": "1.3.6.1.2.1.31.1.1.1.1",
    "if_alias": "1.3.6.1.2.1.31.1.1.1.18",
    "if_descr": "1.3.6.1.2.1.2.2.1.2",
    "lldp_loc_id": "1.0.8802.1.1.2.1.3.7.1.3",
    "lldp_loc_desc": "1.0.8802.1.1.2.1.3.7.1.4",
    "lldp_chassis_sub": "1.0.8802.1.1.2.1.4.1.1.4",
    "lldp_chassis": "1.0.8802.1.1.2.1.4.1.1.5",
    "lldp_port_id": "1.0.8802.1.1.2.1.4.1.1.7",
    "lldp_port_desc": "1.0.8802.1.1.2.1.4.1.1.8",
    "lldp_sys_name": "1.0.8802.1.1.2.1.4.1.1.9",
    "lldp_sys_desc": "1.0.8802.1.1.2.1.4.1.1.10",
    "lldp_caps": "1.0.8802.1.1.2.1.4.1.1.12",
    "lldp_man": "1.0.8802.1.1.2.1.4.2.1.3",       # lldpRemManAddrIfSubtype (address is in the index)
}
LLDP_CAPS = ["other", "repeater", "bridge", "wlanAccessPoint", "router", "telephone", "docsisCableDevice", "stationOnly"]


def _auth(cred: dict):
    from pysnmp.hlapi.v3arch import asyncio as h
    v = str(cred.get("version") or "2c")
    if v in ("1", "2c"):
        return h.CommunityData(cred.get("community") or "public", mpModel=0 if v == "1" else 1)
    auth = {"MD5": h.usmHMACMD5AuthProtocol, "SHA": h.usmHMACSHAAuthProtocol, "SHA224": h.usmHMAC128SHA224AuthProtocol,
            "SHA256": h.usmHMAC192SHA256AuthProtocol, "SHA384": h.usmHMAC256SHA384AuthProtocol,
            "SHA512": h.usmHMAC384SHA512AuthProtocol}.get(str(cred.get("auth_proto") or "").upper())
    priv = {"DES": h.usmDESPrivProtocol, "3DES": h.usm3DESEDEPrivProtocol,
            "AES": h.usmAesCfb128Protocol, "AES128": h.usmAesCfb128Protocol, "AES192": h.usmAesCfb192Protocol,
            "AES256": h.usmAesCfb256Protocol}.get(str(cred.get("priv_proto") or "").upper())
    ak, pk = cred.get("auth_key") or None, cred.get("priv_key") or None
    return h.UsmUserData(cred.get("user") or "", authKey=ak if auth else None, privKey=pk if (auth and priv) else None,
                         authProtocol=auth or h.usmNoAuthProtocol, privProtocol=priv if (auth and priv) else h.usmNoPrivProtocol)


def _ctx(cred: dict):
    from pysnmp.hlapi.v3arch import asyncio as h
    return h.ContextData(contextName=str(cred.get("context") or "").encode()) if cred.get("context") else h.ContextData()


def _val(v) -> str:
    """pysnmp value → text (octet strings with non-printable bytes become hex)."""
    try:
        cls = v.__class__.__name__
        if cls == "OctetString":
            b = bytes(v)
            try:
                t = b.decode("utf-8")
                if t.isprintable() or all(ch.isprintable() or ch in "\r\n\t" for ch in t):
                    return t.strip("\x00").strip()
            except UnicodeDecodeError:
                pass
            return b.hex(":")
        if cls in ("NoSuchObject", "NoSuchInstance", "EndOfMibView", "Null"):
            return ""
        if cls in ("ObjectIdentifier", "ObjectIdentity"):
            return ".".join(str(x) for x in tuple(v))
        return v.prettyPrint()
    except Exception:  # noqa: BLE001
        return ""


async def _snmp_get(engine, ip: str, cred: dict, names: list[str], timeout: float) -> dict | None:
    from pysnmp.hlapi.v3arch import asyncio as h
    target = await h.UdpTransportTarget.create((ip, int(cred.get("port") or 161)), timeout=timeout, retries=0)
    out = {}
    # first sysDescr+sysObjectID+sysName alone: devices answer the whole request with an error if one OID is unknown (v1)
    groups = [names[:3], names[3:]]
    for grp in groups:
        if not grp:
            continue
        err, status, _, binds = await h.get_cmd(engine, _auth(cred), target, _ctx(cred),
                                                *[h.ObjectType(h.ObjectIdentity(OID[n])) for n in grp])
        if err:
            return out or None
        if status:
            if grp is groups[0]:
                return None
            for n in grp:                     # fall back to single requests
                e2, s2, _, b2 = await h.get_cmd(engine, _auth(cred), target, _ctx(cred), h.ObjectType(h.ObjectIdentity(OID[n])))
                if not e2 and not s2 and b2:
                    t = _val(b2[0][1])
                    if t:
                        out[n] = t
            continue
        for n, (_, v) in zip(grp, binds):
            t = _val(v)
            if t:
                out[n] = t
    return out or None


def snmp_system(ips: list[str], creds: list[dict], timeout: float = 1.0, parallel: int = 48) -> dict[str, dict]:
    """{ip: {sysDescr, sysObjectID, sysName, model, serial, …, _cred: index}} for every host that answered."""
    if not ips or not creds:
        return {}
    names = list(OID)

    async def main():
        from pysnmp.hlapi.v3arch import asyncio as h
        engine = h.SnmpEngine()
        sem = asyncio.Semaphore(parallel)
        res: dict[str, dict] = {}

        async def one(ip):
            async with sem:
                for i, c in enumerate(creds):
                    try:
                        r = await asyncio.wait_for(_snmp_get(engine, ip, c, names, timeout), timeout * 4 + 2)
                    except Exception:  # noqa: BLE001
                        r = None
                    if r:
                        r["_cred"] = i
                        res[ip] = r
                        return
        await asyncio.gather(*(one(ip) for ip in dict.fromkeys(ips)))
        try:
            engine.close_dispatcher()
        except Exception:  # noqa: BLE001
            pass
        return res
    return asyncio.run(main())


async def _walk(engine, ip: str, cred: dict, oid: str, timeout: float, limit: int = 20000) -> list[tuple[tuple, str, object]]:
    from pysnmp.hlapi.v3arch import asyncio as h
    target = await h.UdpTransportTarget.create((ip, int(cred.get("port") or 161)), timeout=timeout, retries=1)
    base = tuple(int(x) for x in oid.split("."))
    out = []
    fn = h.walk_cmd if str(cred.get("version")) == "1" else h.bulk_walk_cmd
    args = (engine, _auth(cred), target, _ctx(cred)) + (() if fn is h.walk_cmd else (0, 25))
    async for err, status, _, binds in fn(*args, h.ObjectType(h.ObjectIdentity(oid)), lexicographicMode=False):
        if err or status:
            break
        for name, v in binds:
            t = tuple(name)
            if t[:len(base)] != base:
                return out
            out.append((t[len(base):], _val(v), v))
            if len(out) >= limit:
                return out
    return out


def snmp_switch(ip: str, cred: dict, timeout: float = 2.0) -> dict:
    """MAC address table + LLDP neighbours of a switch.

    Returns {ports: {ifIndex: {name, alias}}, macs: {mac: ifIndex}, lldp: [{port, chassis, mac, ip, sys_name, sys_desc,
    port_id, port_desc, caps}]}.
    """
    async def main():
        from pysnmp.hlapi.v3arch import asyncio as h
        engine = h.SnmpEngine()
        r = {}
        for k, oid in WALK.items():
            try:
                r[k] = await _walk(engine, ip, cred, oid, timeout)
            except Exception:  # noqa: BLE001
                r[k] = []
        try:
            engine.close_dispatcher()
        except Exception:  # noqa: BLE001
            pass
        return r
    w = asyncio.run(main())
    names = {i[0]: t for i, t, _ in w["if_name"]} or {i[0]: t for i, t, _ in w["if_descr"]}
    alias = {i[0]: t for i, t, _ in w["if_alias"]}
    bridge = {i[0]: int(t) for i, t, _ in w["bridge_if"] if str(t).isdigit()}
    ports = {ix: {"name": names.get(ix, str(ix)), "alias": alias.get(ix, "")} for ix in names}
    macs: dict[str, int] = {}
    for idx, t, _ in w["fdb_q"] + w["fdb"]:
        if len(idx) < 6 or not str(t).isdigit() or int(t) == 0:
            continue
        mac = ":".join(f"{b:02x}" for b in idx[-6:])
        bp = int(t)
        macs[mac] = bridge.get(bp, bp)
    # LLDP: index = timeMark.localPortNum.remIndex
    loc = {i[0]: t for i, t, _ in w["lldp_loc_desc"]} or {i[0]: t for i, t, _ in w["lldp_loc_id"]}
    rem: dict[tuple, dict] = {}
    field = {"lldp_chassis": "chassis", "lldp_port_id": "port_id", "lldp_port_desc": "port_desc", "lldp_sys_name": "sys_name",
             "lldp_sys_desc": "sys_desc", "lldp_chassis_sub": "chassis_sub"}
    for k, f in field.items():
        for idx, t, raw in w[k]:
            if len(idx) >= 3:
                e = rem.setdefault(idx[1:3], {"local": idx[1]})
                e[f] = t
                if k == "lldp_chassis":
                    try:
                        b = bytes(raw)
                        if len(b) == 6:
                            e["mac"] = b.hex(":")
                    except Exception:  # noqa: BLE001
                        pass
    for idx, t, raw in w["lldp_caps"]:
        if len(idx) >= 3:
            try:
                b = bytes(raw)
                bits = int.from_bytes(b[:2].ljust(2, b"\0"), "big")
                rem.setdefault(idx[1:3], {"local": idx[1]})["caps"] = [c for n, c in enumerate(LLDP_CAPS) if bits & (0x8000 >> n)]
            except Exception:  # noqa: BLE001
                pass
    for idx, _, _ in w["lldp_man"]:
        # timeMark.localPort.remIndex.addrSubtype(1=ipv4).len.a.b.c.d
        if len(idx) >= 9 and idx[3] == 1 and idx[4] == 4:
            e = rem.get(idx[1:3])
            if e is not None:
                e["ip"] = ".".join(str(x) for x in idx[5:9])
    lldp = []
    for e in rem.values():
        local = e.get("local")
        e["port"] = loc.get(local) or (ports.get(local) or {}).get("name") or str(local)
        if e.get("chassis_sub") == "4" and not e.get("mac"):
            e["mac"] = netz.mac_norm(e.get("chassis", ""))
        lldp.append(e)
    return {"ports": ports, "macs": macs, "lldp": lldp}


# ------------------------------------------------------------------ mDNS / DNS-SD
MDNS_TXT_KEYS = ("model", "md", "ty", "product", "usb_MDL", "usb_MFG", "rpMd", "manufacturer", "fn", "am", "deviceid", "osxvers",
                 "srcvers", "integrator", "vendor", "mfg", "mdl")


def mdns_browse(seconds: float = 5.0) -> dict[str, dict]:
    """{ip: {services: {type: instance}, txt: {key: value}, server: hostname}} – browses all advertised service types."""
    try:
        from zeroconf import IPVersion, ServiceBrowser, ServiceStateChange, Zeroconf, ZeroconfServiceTypes
    except ImportError:
        return {}
    zc = Zeroconf(ip_version=IPVersion.V4Only)
    found: dict[str, dict] = {}
    try:
        types = set(ZeroconfServiceTypes.find(zc=zc, timeout=min(3.0, seconds)))
        types |= {"_ipp._tcp.local.", "_printer._tcp.local.", "_pdl-datastream._tcp.local.", "_googlecast._tcp.local.",
                  "_airplay._tcp.local.", "_device-info._tcp.local.", "_smb._tcp.local.", "_hap._tcp.local.",
                  "_workstation._tcp.local.", "_http._tcp.local."}
        names: list[tuple[str, str]] = []

        def handler(zeroconf, service_type, name, state_change):
            if state_change is ServiceStateChange.Added:
                names.append((service_type, name))
        browsers = [ServiceBrowser(zc, t, handlers=[handler]) for t in sorted(types)]
        time.sleep(max(1.0, seconds - 3.0))
        for b in browsers:
            b.cancel()
        for t, name in names[:600]:
            info = zc.get_service_info(t, name, timeout=1500)
            if not info:
                continue
            props = {}
            for k, v in (info.properties or {}).items():
                try:
                    ks = k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k)
                    vs = v.decode("utf-8", "replace") if isinstance(v, bytes) else ("" if v is None else str(v))
                except Exception:  # noqa: BLE001
                    continue
                if ks in MDNS_TXT_KEYS and vs:
                    props[ks] = vs[:160]
            for ip in info.parsed_addresses(IPVersion.V4Only):
                e = found.setdefault(ip, {"services": {}, "txt": {}, "server": ""})
                e["services"][t.replace(".local.", "")] = name.replace("." + t, "")[:120]
                e["txt"].update(props)
                if info.server and not e["server"]:
                    e["server"] = info.server.rstrip(".").replace(".local", "")
    finally:
        zc.close()
    return found


# ------------------------------------------------------------------ SSDP / UPnP
def ssdp_search(seconds: float = 4.0, allowed=None) -> dict[str, dict]:
    """{ip: {server, st: [...], location, manufacturer, modelName, modelNumber, friendlyName, deviceType, serialNumber}}.
    allowed(ip) -> bool limits which description URLs are fetched (only own networks)."""
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    found: dict[str, dict] = {}
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(0.5)
        for _ in range(2):
            s.sendto(msg, ("239.255.255.250", 1900))
        end = time.time() + seconds
        while time.time() < end:
            try:
                data, (ip, _) = s.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            head = {}
            for line in data.decode("utf-8", "replace").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    head[k.strip().lower()] = v.strip()
            e = found.setdefault(ip, {"st": [], "server": "", "location": ""})
            if head.get("st") and head["st"] not in e["st"] and len(e["st"]) < 20:
                e["st"].append(head["st"][:120])
            e["server"] = e["server"] or head.get("server", "")[:160]
            loc = head.get("location", "")
            if loc and not e["location"]:
                e["location"] = loc[:300]
    finally:
        s.close()
    jobs = [(ip, e["location"]) for ip, e in found.items()
            if e["location"] and urlparse(e["location"]).hostname == ip and (allowed is None or allowed(ip))]
    with ThreadPoolExecutor(16) as ex:
        for ip, desc in zip([j[0] for j in jobs], ex.map(lambda j: _upnp_description(j[1]), jobs)):
            if desc:
                found[ip].update(desc)
    return found


def _upnp_description(url: str) -> dict:
    import httpx
    from defusedxml import ElementTree as SafeET      # device descriptions come from arbitrary LAN devices
    try:
        r = httpx.get(url, timeout=3, verify=False)    # devices use self-signed certs; nothing secret is sent
        if r.status_code != 200 or len(r.content) > 512 * 1024:
            return {}
        root = SafeET.fromstring(r.content)
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag in ("manufacturer", "modelName", "modelNumber", "friendlyName", "deviceType", "serialNumber", "modelDescription") \
                and el.text and tag not in out:
            out[tag] = el.text.strip()[:160]
    return out


# ------------------------------------------------------------------ helpers
def in_networks(ip: str, cidrs: list[str]) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        return any(a in ipaddress.ip_network(c, strict=False) for c in cidrs)
    except ValueError:
        return False
