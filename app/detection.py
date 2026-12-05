"""Device detection: collect observations (hints), evaluate them with editable rules, suggest a device type.

Flow
  run()            probes all target addresses (ports, HTTP, NetBIOS, SNMP, mDNS, SSDP, switch tables) → ni_hint
  dhcp_listen      passively adds DHCP fingerprints → ni_hint
  evaluate()       hints + inventory data → facts → rules (ni_rule) → type with score, reasons, OS, vendor, model
  apply_findings() updates the *guess* of unassigned findings (ni_fund.typ); inventory devices are never changed
                   automatically – the device page offers "apply suggestion".

Identifiers are English, user-facing texts German.
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, select

import kern
import netz
import probes
from kern import iso, jetzt, protokoll, sitzung
from modelle import Agent, Einstellung, Fund, Geraet, Hint, Netzwerk, Rule, Schnittstelle, Typ
from zugang import ADMIN, LESER, OPERATOR, client_ip

router = APIRouter(prefix="/api/detection")

# ------------------------------------------------------------------ settings
DEFAULTS = {
    "ports": {"active": True, "list": probes.DEFAULT_PORTS},
    "http": {"active": True},
    "snmp": {"active": True, "timeout": 1.0},
    "netbios": {"active": True},
    "mdns": {"active": True, "seconds": 6},
    "ssdp": {"active": True, "seconds": 4},
    "dhcp": {"active": True},
    "switch": {"active": True, "uplink_macs": 8},
    "oui": {"auto": True, "max_age_days": 30},
    "networks": [],            # network ids to probe; empty = all configured networks
    "seen_hours": 48,          # probe addresses that were reachable within the last … hours
    "apply_findings": True,    # update the guess of unassigned findings
}
SOURCES = {"ports": "Offene Ports", "http": "Webseite", "snmp": "SNMP", "netbios": "NetBIOS", "mdns": "mDNS / Bonjour",
           "ssdp": "UPnP / SSDP", "dhcp": "DHCP-Fingerprint", "switch": "Switch-Port", "lldp": "LLDP", "switchmap": "Switch-Tabelle",
           "oui": "MAC-Hersteller"}
FIELDS = {
    "port": "Offener Port", "vendor": "MAC-Hersteller", "mac": "MAC-Adresse", "hostname": "Hostname / Gerätename",
    "snmp_descr": "SNMP sysDescr", "snmp_oid": "SNMP sysObjectID", "snmp_name": "SNMP sysName", "snmp_model": "SNMP Modell/Hersteller",
    "mdns_service": "mDNS-Dienst", "mdns_model": "mDNS-Gerätedaten (TXT)", "ssdp": "UPnP / SSDP", "http": "Webseite (Titel/Server)",
    "netbios": "NetBIOS-Rolle", "dhcp_os": "DHCP-Fingerprint (Betriebssystem)", "dhcp_vendor": "DHCP-Herstellerkennung (Option 60)",
    "lldp": "LLDP-Angaben (vom Switch)", "agent": "Agent", "os": "Betriebssystem (gemeldet)", "nic": "Art der Netzwerkkarte",
}
LEVELS = (("sicher", 70), ("wahrscheinlich", 35), ("unsicher", 1))


def settings() -> dict:
    stored = (kern.einstellung("detection", {}) or {}) if kern.db_bereit() else {}
    out = {}
    for k, v in DEFAULTS.items():
        out[k] = {**v, **(stored.get(k) or {})} if isinstance(v, dict) else stored.get(k, v)
    return out


def snmp_credentials() -> list[dict]:
    c = (kern.geheim("detection") or {}).get("snmp")
    return c if isinstance(c, list) and c else [{"id": "std", "version": "2c", "community": "public"}]


# ------------------------------------------------------------------ hints
def subject_for(mac: str, ip: str) -> str:
    mac = netz.mac_norm(mac)
    return f"mac:{mac}" if mac else f"ip:{ip}"


def store_hints(items: list[dict]) -> int:
    """Upsert observations. item = {mac, ip, source, key, value, data}. Returns number stored."""
    n = 0
    now = jetzt()
    with sitzung() as s:
        for it in items:
            mac, ip = netz.mac_norm(it.get("mac")), (it.get("ip") or "").strip()
            if not mac and not ip:
                continue
            subj = subject_for(mac, ip)
            key = str(it.get("key") or "")[:96]
            h = s.scalars(select(Hint).where(Hint.subject == subj, Hint.source == it["source"], Hint.hkey == key)).first()
            if not h:
                h = Hint(subject=subj, source=it["source"], hkey=key, first_seen=now)
                s.add(h)
            h.mac, h.ip = mac or h.mac or "", ip or h.ip or ""
            h.value = str(it.get("value") or "")[:512]
            h.data = it.get("data") or {}
            h.last_seen = now
            n += 1
            if mac and ip:      # an IP-only hint for the same address is now superseded by the MAC subject
                s.execute(delete(Hint).where(Hint.subject == f"ip:{ip}", Hint.source == it["source"], Hint.hkey == key))
    return n


def hints_for(s, macs: set[str], ips: set[str]) -> list[Hint]:
    subj = {f"mac:{m}" for m in macs if m} | {f"ip:{i}" for i in ips if i}
    if not subj:
        return []
    return list(s.scalars(select(Hint).where(Hint.subject.in_(subj)).order_by(Hint.source, Hint.hkey)))


def hint_json(h: Hint) -> dict:
    return {"id": h.id, "source": h.source, "source_name": SOURCES.get(h.source, h.source), "key": h.hkey, "value": h.value,
            "data": h.data or {}, "mac": h.mac, "ip": h.ip, "first_seen": iso(h.first_seen), "last_seen": iso(h.last_seen)}


# ------------------------------------------------------------------ built-in rules
# (field, regex, type, weight, os, note)
STANDARD_RULES: list[tuple] = [
    # ports
    ("port", r"^(9100|515|631)$", "drucker", 45, "", "Druckdienste (JetDirect, LPD, IPP)"),
    ("port", r"^554$", "kamera", 35, "", "RTSP-Videostream"),
    ("port", r"^62078$", "telefon", 60, "iOS", "Apple-Gerätesynchronisierung (iPhone/iPad)"),
    ("port", r"^3389$", "pc", 25, "Windows", "Remotedesktop"),
    ("port", r"^(135|445)$", "pc", 12, "Windows", "Windows-Freigaben/RPC"),
    ("port", r"^5357$", "pc", 15, "Windows", "Windows-Netzwerkerkennung (WSD)"),
    ("port", r"^5985$", "pc", 10, "Windows", "WinRM"),
    ("port", r"^88$", "server", 40, "Windows Server", "Kerberos (Domänencontroller)"),
    ("port", r"^(389|636)$", "server", 25, "", "LDAP-Verzeichnis"),
    ("port", r"^(5000|5001)$", "nas", 20, "", "Synology-Oberfläche"),
    ("port", r"^548$", "nas", 10, "", "AFP-Freigabe"),
    ("port", r"^873$", "nas", 15, "", "rsync"),
    ("port", r"^(8008|8009)$", "tv", 35, "", "Google Cast"),
    ("port", r"^7000$", "tv", 15, "", "AirPlay"),
    ("port", r"^32400$", "server", 25, "", "Plex"),
    ("port", r"^8123$", "server", 35, "", "Home Assistant"),
    ("port", r"^(3306|9000)$", "server", 15, "", "Datenbank/Dienst"),
    ("port", r"^(1883|8883)$", "server", 15, "", "MQTT-Broker"),
    ("port", r"^22$", "server", 5, "", "SSH"),
    ("port", r"^5060$", "telefon", 30, "", "SIP (VoIP)"),
    ("port", r"^53$", "router", 15, "", "DNS-Server"),
    ("port", r"^23$", "netzwerk", 10, "", "Telnet (oft Netzwerkgeräte)"),
    # MAC vendor (IEEE)
    ("vendor", r"brother|canon|epson|kyocera|lexmark|xerox|ricoh|konica|sharp|oki data|hp inc|hewlett", "drucker", 25, "", "Druckerhersteller"),
    ("vendor", r"hikvision|dahua|reolink|axis comm|foscam|amcrest|mobotix|uniview|hanwha", "kamera", 45, "", "Kamerahersteller"),
    ("vendor", r"synology|qnap|western digital|asustor|buffalo|netgear.*readynas", "nas", 45, "", "NAS-Hersteller"),
    ("vendor", r"ubiquiti|tp-link|netgear|mikrotik|cisco|aruba|zyxel|d-link|juniper|lancom|ruckus|extreme|edgecore|hpe|meraki", "netzwerk", 25, "", "Netzwerkhersteller"),
    ("vendor", r"\bavm\b|deciso|protectli|fortinet|sophos|sonicwall|watchguard|lancom", "router", 35, "", "Router/Firewall"),
    ("vendor", r"espressif|tuya|shelly|allterco|sonoff|itead|signify|philips lighting|eq-3|ikea|xiaomi|nuki|ring|tado|bosch|ecobee|sonos", "iot", 40, "", "Smart-Home-Hersteller"),
    ("vendor", r"sony interactive|nintendo|microsoft.*xbox", "konsole", 50, "", "Spielkonsole"),
    ("vendor", r"raspberry", "server", 15, "Linux", "Raspberry Pi"),
    ("vendor", r"vmware|qemu|xensource|proxmox|parallels|hyper-v|microsoft corp", "vm", 30, "", "Virtuelle Netzwerkkarte"),
    ("vendor", r"yealink|polycom|snom|grandstream|gigaset|avaya|mitel", "telefon", 50, "", "VoIP-Telefon"),
    ("vendor", r"apc|american power|eaton|cyberpower|riello", "sonstiges", 30, "", "USV"),
    ("vendor", r"samsung|lg electronics|roku|tcl|hisense|panasonic|sony", "tv", 10, "", "Unterhaltungselektronik"),
    ("vendor", r"zufällige mac", "telefon", 6, "", "zufällige MAC (Handys/Tablets, aber auch VMs und Bridges)"),
    ("vendor", r"intel|realtek|micro-star|asustek|gigabyte|dell|lenovo|fujitsu|asrock", "pc", 8, "", "PC-Hersteller/Netzwerkchip"),
    ("mac", r"^52:54:00|^00:16:3e|^00:15:5d|^00:50:56|^00:0c:29|^08:00:27", "vm", 50, "", "MAC einer virtuellen Maschine"),
    # host names
    ("hostname", r"iphone", "telefon", 50, "iOS", "Name enthält iPhone"),
    ("hostname", r"ipad", "tablet", 50, "iPadOS", "Name enthält iPad"),
    ("hostname", r"android|pixel|galaxy|handy|phone|redmi|oneplus", "telefon", 35, "Android", "Handy-Name"),
    ("hostname", r"macbook", "laptop", 50, "macOS", "Name enthält MacBook"),
    ("hostname", r"imac|mac-?mini|macpro", "pc", 45, "macOS", "Mac"),
    ("hostname", r"print|drucker|^brn|^brw|^npi|^hp[0-9a-f]{6}|^epson|^kyocera|^canon", "drucker", 35, "", "Druckername"),
    ("hostname", r"esp|shelly|tasmota|tuya|sonoff|wled", "iot", 35, "", "Smart-Home-Name"),
    ("hostname", r"\bnas\b|diskstation|^ds\d|truenas|^qnap", "nas", 30, "", "NAS-Name"),
    ("hostname", r"cam|kamera|nvr|dvr", "kamera", 25, "", "Kameraname"),
    ("hostname", r"opnsense|pfsense|fritz|router|gateway|^fw", "router", 30, "", "Routername"),
    ("hostname", r"switch|(^|[-_])sw([-_\d]|$)|(^|[-_])ap([-_\d]|$)|unifi|^usw|^uap", "netzwerk", 30, "", "Switch-/AP-Name"),
    ("hostname", r"playstation|^ps[45]|xbox|nintendo", "konsole", 40, "", "Konsolenname"),
    ("hostname", r"\btv\b|chromecast|firetv|fire-tv|roku|apple-?tv|appletv|kodi|shield|sonos", "tv", 30, "", "TV/Medien-Name"),
    ("hostname", r"server|srv|unraid|proxmox|pve|esx|^dc\d|^ha$|homeassistant", "server", 30, "", "Servername"),
    ("hostname", r"laptop|notebook|^nb[-_\d]|book|thinkpad|surface|latitude|elitebook", "laptop", 30, "", "Laptop-Name"),
    ("hostname", r"^pc[-_\d]|desktop|workstation|^ws[-_\d]|^wse-", "pc", 25, "", "PC-Name"),
    # SNMP
    ("snmp_descr", r"printer|laserjet|officejet|brother|kyocera|ricoh|xerox|lexmark|canon|epson|konica|bizhub|ecosys", "drucker", 60, "", "SNMP: Drucker"),
    ("snmp_descr", r"switch|catalyst|procurve|aruba|\bsg\d{3}|\bgs\d{3,4}|\bcbs\d{3}|\bxgs|\bex\d{4}|usw|edgeswitch|jetstream|\bnetgear\b.*\bm\d", "netzwerk", 60, "", "SNMP: Switch"),
    ("snmp_descr", r"access ?point|\buap\b|unifi ap|aironet|instant on ap", "netzwerk", 60, "", "SNMP: Access-Point"),
    ("snmp_descr", r"routeros|opnsense|pfsense|fortigate|fritz|edgeos|vyos|sophos|draytek|lancom", "router", 60, "", "SNMP: Router/Firewall"),
    ("snmp_descr", r"synology|diskstation|qnap|truenas|readynas|asustor", "nas", 70, "Linux", "SNMP: NAS"),
    ("snmp_descr", r"hardware:.*software: windows|windows", "pc", 20, "Windows", "SNMP: Windows"),
    ("snmp_descr", r"windows server|windows version 6\.[23]|server 20\d\d", "server", 40, "Windows Server", "SNMP: Windows Server"),
    ("snmp_descr", r"^linux", "server", 10, "Linux", "SNMP: Linux"),
    ("snmp_descr", r"camera|\bipc\b|hikvision|axis|network video", "kamera", 60, "", "SNMP: Kamera"),
    ("snmp_descr", r"ups|smart-ups|apc web|eaton|network management card", "sonstiges", 60, "", "SNMP: USV"),
    ("snmp_descr", r"vmware esxi|proxmox|hyper-v", "server", 60, "", "SNMP: Virtualisierungshost"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.(11\.2\.3\.9|2435|1602|1347|367|641|253|2385|18334)\b", "drucker", 50, "", "SNMP-Herstellerkennung: Drucker"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.6574\b", "nas", 60, "", "SNMP-Herstellerkennung: Synology"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.24681\b", "nas", 60, "", "SNMP-Herstellerkennung: QNAP"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.(9|11\.2\.3\.7|14988|41112|4526|890|25506|14823|171)\b", "netzwerk", 30, "", "SNMP-Herstellerkennung: Netzwerk"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.311\b", "pc", 20, "Windows", "SNMP-Herstellerkennung: Microsoft"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.(318|534)\b", "sonstiges", 60, "", "SNMP-Herstellerkennung: USV"),
    ("snmp_oid", r"^1\.3\.6\.1\.4\.1\.8072\b", "server", 10, "Linux", "Net-SNMP (Linux)"),
    ("snmp_model", r"laserjet|officejet|mfc-|hl-|dcp-|ecosys|taskalfa|bizhub|imagerunner|workcentre|versalink", "drucker", 40, "", "Druckermodell"),
    # mDNS
    ("mdns_service", r"^_(ipp|ipps|printer|pdl-datastream|scanner|uscan|uscans)\._tcp", "drucker", 60, "", "mDNS: Drucker/Scanner"),
    ("mdns_service", r"^_(googlecast|airplay|raop|spotify-connect|androidtvremote2?|sonos|amzn-wplay)\._tcp", "tv", 45, "", "mDNS: Medienwiedergabe"),
    ("mdns_service", r"^_(hap|hue|esphomelib|shelly|matter|matterc|homekit|ewelink|miio)\._(tcp|udp)", "iot", 55, "", "mDNS: Smart Home"),
    ("mdns_service", r"^_(smb|afpovertcp|adisk|nfs)\._tcp", "nas", 12, "", "mDNS: Dateifreigabe"),
    ("mdns_service", r"^_apple-mobdev2\._tcp", "telefon", 35, "iOS", "mDNS: Apple-Mobilgerät"),
    ("mdns_service", r"^_companion-link\._tcp", "", 0, "", "mDNS: Apple-Gerät"),
    ("mdns_service", r"^_workstation\._tcp", "pc", 20, "Linux", "mDNS: Linux-Arbeitsplatz"),
    ("mdns_service", r"^_home-assistant\._tcp", "server", 50, "", "mDNS: Home Assistant"),
    ("mdns_service", r"^_unraid", "server", 60, "Linux", "mDNS: Unraid"),
    ("mdns_service", r"^_(ssh|sftp-ssh)\._tcp", "server", 5, "", "mDNS: SSH"),
    ("mdns_service", r"^_(axis-video|rtsp|onvif)\._tcp", "kamera", 45, "", "mDNS: Kamera"),
    ("mdns_service", r"^_rfb\._tcp", "", 0, "", "mDNS: Bildschirmfreigabe (VNC)"),
    ("mdns_model", r"macbook", "laptop", 65, "macOS", "mDNS-Modell: MacBook"),
    ("mdns_model", r"imac|macmini|mac\d+,\d+|macpro|macstudio", "pc", 60, "macOS", "mDNS-Modell: Mac"),
    ("mdns_model", r"ipad", "tablet", 70, "iPadOS", "mDNS-Modell: iPad"),
    ("mdns_model", r"iphone", "telefon", 70, "iOS", "mDNS-Modell: iPhone"),
    ("mdns_model", r"appletv|audioaccessory|homepod", "tv", 65, "tvOS", "mDNS-Modell: Apple TV/HomePod"),
    ("mdns_model", r"chromecast|google tv|nest (hub|audio|mini)|shield", "tv", 55, "", "mDNS-Modell: Google/Cast"),
    ("mdns_model", r"laserjet|officejet|envy|deskjet|mfc-|hl-|dcp-|ecosys|epson|canon|brother|kyocera|pixma|workforce", "drucker", 50, "", "mDNS-Modell: Drucker"),
    ("mdns_model", r"diskstation|\bds\d{3,4}|qnap|ts-\d{3}", "nas", 55, "", "mDNS-Modell: NAS"),
    ("mdns_model", r"^xserve$|^rackmac", "server", 20, "Linux", "Samba-Freigabe meldet sich als Xserve"),
    # UPnP / SSDP
    ("ssdp", r"internetgatewaydevice|fritz!box|speedport|easybox|vodafone station", "router", 55, "", "UPnP: Router"),
    ("ssdp", r"mediarenderer|smart ?tv|\bbravia\b|webos|tizen|roku|philips tv|fire ?tv|android tv", "tv", 40, "", "UPnP: Fernseher/Player"),
    ("ssdp", r"sonos", "tv", 50, "", "UPnP: Sonos"),
    ("ssdp", r"printer|laserjet|brother|epson|canon", "drucker", 50, "", "UPnP: Drucker"),
    ("ssdp", r"synology|diskstation|qnap|readynas|wd my ?cloud", "nas", 50, "", "UPnP: NAS"),
    ("ssdp", r"philips hue|hue bridge|ikea|shelly|homematic|wemo|tuya", "iot", 50, "", "UPnP: Smart Home"),
    ("ssdp", r"xbox|playstation|nintendo", "konsole", 60, "", "UPnP: Spielkonsole"),
    ("ssdp", r"wlanaccesspoint|wfa(device)?|unifi|omada|repeater", "netzwerk", 35, "", "UPnP: WLAN"),
    ("ssdp", r"microsoft-windows|windows/|windows media", "pc", 20, "Windows", "UPnP: Windows"),
    ("ssdp", r"plex media server|jellyfin|emby", "server", 25, "", "UPnP: Medienserver"),
    # web page
    ("http", r"opnsense|pfsense|fritz!box|routeros|mikrotik|speedport|edgeos|draytek|sophos|fortigate|openwrt|luci", "router", 60, "", "Weboberfläche: Router/Firewall"),
    ("http", r"synology|diskstation|qnap|truenas|readynas|asustor|openmediavault", "nas", 60, "", "Weboberfläche: NAS"),
    ("http", r"\bunraid\b", "server", 60, "Linux", "Weboberfläche: Unraid"),
    ("http", r"proxmox|vmware esxi|esxi host|xcp-ng|hyper-v", "server", 60, "", "Weboberfläche: Virtualisierung"),
    ("http", r"unifi|omada|netgear|zyxel|tp-link.*switch|switch|cisco|aruba|procurve|smart managed", "netzwerk", 35, "", "Weboberfläche: Netzwerk"),
    ("http", r"brother|laserjet|officejet|embedded web server|\bews\b|kyocera|command center|epson|canon|lexmark|xerox|ricoh|konica|syncthru", "drucker", 55, "", "Weboberfläche: Drucker"),
    ("http", r"hikvision|dahua|reolink|axis|network camera|ipcam|\bnvr\b|\bdvr\b|web service", "kamera", 45, "", "Weboberfläche: Kamera"),
    ("http", r"home assistant", "server", 50, "", "Weboberfläche: Home Assistant"),
    ("http", r"^[\w.-]+/(login|dashboard|main)\b", "server", 30, "Linux", "Unraid-Anmeldeseite"),
    ("http", r"nanokvm|pikvm|tinypilot|jetkvm|ip-?kvm", "sonstiges", 50, "", "KVM over IP"),
    ("http", r"goahead|boa/|mini_httpd", "netzwerk", 10, "", "Eingebetteter Webserver (oft Switch/Gerät)"),
    ("http", r"shelly|tasmota|esphome|wled|openbeken|tuya|sonoff|hue", "iot", 60, "", "Weboberfläche: Smart Home"),
    ("http", r"\bilo\b|idrac|\bipmi\b|supermicro|\bbmc\b|integrated lights-out", "server", 50, "", "Fernwartung (iLO/iDRAC/IPMI)"),
    ("http", r"microsoft-iis", "server", 25, "Windows Server", "Webserver: IIS"),
    ("http", r"network management card|smart-ups|powerchute|eaton|ups", "sonstiges", 55, "", "Weboberfläche: USV"),
    ("http", r"yealink|polycom|snom|grandstream|gigaset", "telefon", 55, "", "Weboberfläche: Telefon"),
    # NetBIOS
    ("netbios", r"^dc$|^pdc$", "server", 60, "Windows Server", "NetBIOS: Domänencontroller"),
    ("netbios", r"^workstation$", "pc", 25, "Windows", "NetBIOS: Arbeitsstation"),
    ("netbios", r"^server$", "", 0, "", "NetBIOS: Dateifreigaben"),
    ("netbios", r"^samba$", "nas", 15, "Linux", "NetBIOS über Samba"),
    # DHCP
    ("dhcp_os", r"^windows$", "pc", 30, "Windows", "DHCP: Windows"),
    ("dhcp_os", r"^android$", "telefon", 40, "Android", "DHCP: Android"),
    ("dhcp_os", r"^ios$", "telefon", 45, "iOS", "DHCP: iOS"),
    ("dhcp_os", r"^ipados$", "tablet", 45, "iPadOS", "DHCP: iPadOS"),
    ("dhcp_os", r"^macos$", "pc", 30, "macOS", "DHCP: macOS"),
    ("dhcp_os", r"^linux$", "", 0, "Linux", "DHCP: Linux"),
    ("dhcp_os", r"eingebettet", "iot", 20, "Linux", "DHCP: eingebettetes Linux"),
    ("dhcp_os", r"^drucker", "drucker", 50, "", "DHCP: Drucker"),
    ("dhcp_os", r"playstation|nintendo", "konsole", 60, "", "DHCP: Spielkonsole"),
    ("dhcp_os", r"netzwerkgerät", "netzwerk", 40, "", "DHCP: Netzwerkgerät"),
    ("dhcp_os", r"voip", "telefon", 55, "", "DHCP: VoIP-Telefon"),
    ("dhcp_os", r"fritz", "router", 50, "", "DHCP: FRITZ!"),
    # LLDP (what the switch says about its neighbour)
    ("lldp", r"cap:telephone", "telefon", 60, "", "LLDP: Telefon"),
    ("lldp", r"cap:wlanAccessPoint", "netzwerk", 60, "", "LLDP: Access-Point"),
    ("lldp", r"cap:bridge", "netzwerk", 40, "", "LLDP: Switch"),
    ("lldp", r"cap:router", "router", 30, "", "LLDP: Router"),
    ("lldp", r"windows", "pc", 20, "Windows", "LLDP: Windows"),
    # reported OS / agent / NIC
    ("agent", r"^hass$", "pc", 50, "", "HASS.Agent installiert"),
    ("os", r"windows server", "server", 45, "Windows Server", "Betriebssystem: Windows Server"),
    ("os", r"windows (10|11|7|8)", "pc", 20, "Windows", "Betriebssystem: Windows-Client"),
    ("nic", r"^wifi$", "laptop", 12, "", "WLAN-Karte (eher mobil)"),
    ("nic", r"^10g$", "server", 15, "", "10-Gbit-Karte"),
]
RULES_VERSION = 1


def seed_rules(s) -> int:
    """Insert built-in rules: all of them on an empty table, otherwise only ones added in a newer RULES_VERSION."""
    st = s.get(Einstellung, "detection_rules_version")
    have = int(st.wert) if st and str(st.wert).isdigit() else 0
    empty = s.scalar(select(Rule.id).limit(1)) is None
    if not empty and have >= RULES_VERSION:
        return 0
    existing = {(r.field, r.pattern, r.type_key) for r in s.scalars(select(Rule))}
    n = 0
    for i, (field, pattern, type_key, weight, os_, note) in enumerate(STANDARD_RULES):
        if (field, pattern, type_key) in existing:
            continue
        s.add(Rule(position=(i + 1) * 10, active=True, field=field, pattern=pattern, type_key=type_key, weight=weight, os=os_,
                   note=note, builtin=True))
        n += 1
    if st:
        st.wert = RULES_VERSION
    else:
        s.add(Einstellung(schluessel="detection_rules_version", wert=RULES_VERSION))
    s.flush()
    return n


_rx_cache: dict[str, re.Pattern | None] = {}


def _rx(p: str) -> re.Pattern | None:
    if p not in _rx_cache:
        try:
            _rx_cache[p] = re.compile(p, re.I)
        except re.error:
            _rx_cache[p] = None
    return _rx_cache[p]


# ------------------------------------------------------------------ facts + evaluation
def facts_from(hints: list[Hint], macs: set[str], hostnames: set[str], agent: Agent | None = None, nics: set[str] = frozenset()) -> dict:
    """Everything known about one device as {field: [values]} plus extracted names/vendor/model candidates."""
    f: dict[str, list[str]] = {k: [] for k in FIELDS}
    extra = {"names": [], "vendor": [], "model": [], "serial": [], "firmware": [], "os_reported": [], "switch_port": None, "lldp": None}

    def add(field, v):
        v = str(v or "").strip()
        if v and v not in f[field]:
            f[field].append(v)
    for m in macs:
        if m:
            add("mac", m)
            add("vendor", netz.mac_hersteller(m))
    for hn in hostnames:
        add("hostname", hn)
    for n in nics:
        add("nic", n)
    if agent:
        add("agent", "hass")
        if agent.modell:
            add("os", agent.modell)
            extra["os_reported"].append(agent.modell)
    for h in hints:
        d = h.data or {}
        if h.source == "ports":
            for p in d.get("ports") or []:
                add("port", p)
        elif h.source == "http":
            add("http", " | ".join(x for x in (d.get("title"), d.get("server"), d.get("realm")) if x))
        elif h.source == "snmp":
            add("snmp_descr", d.get("sysDescr"))
            add("snmp_oid", d.get("sysObjectID"))
            add("snmp_name", d.get("sysName"))
            add("snmp_model", " ".join(x for x in (d.get("mfg"), d.get("model"), d.get("hrDevice"), d.get("printerName")) if x))
            if d.get("sysName"):
                extra["names"].append(d["sysName"])
            extra["vendor"] += [d.get("mfg") or ""]
            extra["model"] += [d.get("model") or "", d.get("printerName") or "", d.get("hrDevice") or ""]
            extra["serial"] += [d.get("serial") or "", d.get("printerSerial") or ""]
            extra["firmware"] += [d.get("firmware") or ""]
        elif h.source == "netbios":
            for r in d.get("roles") or []:
                add("netbios", r)
            if d.get("samba"):
                add("netbios", "samba")
            if d.get("domain"):
                add("netbios", "domain:" + d["domain"])
            if d.get("name"):
                extra["names"].append(d["name"])
        elif h.source == "mdns":
            for t in (d.get("services") or {}):
                add("mdns_service", t)
            txt = d.get("txt") or {}
            for k in ("model", "md", "ty", "product", "usb_MDL", "rpMd", "am", "mdl"):
                if txt.get(k):
                    add("mdns_model", txt[k])
            if d.get("server"):
                extra["names"].append(d["server"])
            extra["vendor"] += [txt.get("usb_MFG") or txt.get("mfg") or txt.get("manufacturer") or ""]
            extra["model"] += [txt.get("ty") or txt.get("usb_MDL") or txt.get("md") or ""]
        elif h.source == "ssdp":
            add("ssdp", " | ".join(x for x in (d.get("manufacturer"), d.get("modelName"), d.get("modelNumber"), d.get("friendlyName"),
                                               d.get("deviceType"), d.get("server"), " ".join(d.get("st") or [])) if x))
            extra["vendor"] += [d.get("manufacturer") or ""]
            mn, mnr = d.get("modelName") or "", d.get("modelNumber") or ""
            extra["model"] += [f"{mn} {mnr}".strip() if mnr and mnr not in mn else mn]
            extra["serial"] += [d.get("serialNumber") or ""]
            if d.get("friendlyName"):
                extra["names"].append(d["friendlyName"])
        elif h.source == "dhcp":
            if h.value and h.value != "unbekannt":
                add("dhcp_os", h.value)
            add("dhcp_vendor", d.get("vendor"))
            if d.get("hostname"):
                add("hostname", d["hostname"])
                extra["names"].append(d["hostname"])
        elif h.source == "lldp":
            add("lldp", " | ".join(x for x in (d.get("sys_name"), d.get("sys_desc"), d.get("port_desc")) if x))
            for c in d.get("caps") or []:
                add("lldp", "cap:" + c)
            extra["lldp"] = d
        elif h.source == "switch":
            extra["switch_port"] = {**d, "seen": iso(h.last_seen)}
    for k in ("vendor", "model", "serial", "firmware", "names"):
        extra[k] = list(dict.fromkeys(x.strip() for x in extra[k] if x and x.strip()))
    return {"fields": f, **extra}


def evaluate(facts: dict, rules: list[Rule], tnames: dict) -> dict:
    scores: dict[str, int] = {}
    os_scores: dict[str, int] = {}
    reasons = []
    for r in rules:
        if not r.active:
            continue
        rx = _rx(r.pattern)
        if not rx:
            continue
        hit = next((v for v in facts["fields"].get(r.field, []) if rx.search(v)), None)
        if hit is None:
            continue
        if r.type_key:
            scores[r.type_key] = scores.get(r.type_key, 0) + r.weight
        if r.os:
            os_scores[r.os] = os_scores.get(r.os, 0) + max(1, r.weight)
        reasons.append({"rule": r.id, "type": r.type_key, "type_name": tnames.get(r.type_key, r.type_key) if r.type_key else "",
                        "weight": r.weight if r.type_key else 0, "field": r.field, "field_name": FIELDS.get(r.field, r.field),
                        "value": hit[:200], "note": r.note, "os": r.os})
    ranked = sorted(scores.items(), key=lambda x: -x[1])
    best, score = (ranked[0] if ranked else ("unbekannt", 0))
    second = ranked[1] if len(ranked) > 1 else None
    level = next((name for name, lim in LEVELS if score >= lim), "keine")
    if second and second[1] >= score * 0.8 and level == "sicher":
        level = "wahrscheinlich"
    if facts.get("os_reported"):
        os_ = facts["os_reported"][0]
    else:
        os_ = max(os_scores.items(), key=lambda x: x[1])[0] if os_scores else ""
    vendor = (facts.get("vendor") or [""])[0]
    if not vendor:
        v = next((x for x in facts["fields"].get("vendor", []) if x and "zufällig" not in x), "")
        vendor = v
    reasons.sort(key=lambda x: (x["type"] != best, -x["weight"]))
    return {"type": best if score else "unbekannt", "type_name": tnames.get(best, best) if score else tnames.get("unbekannt", "Unbekannt"),
            "score": score, "level": level,
            "alternative": {"type": second[0], "type_name": tnames.get(second[0], second[0]), "score": second[1]} if second else None,
            "scores": dict(ranked), "reasons": reasons, "os": os_, "vendor": vendor[:128],
            "model": (facts.get("model") or [""])[0][:128], "serial": (facts.get("serial") or [""])[0][:128],
            "firmware": (facts.get("firmware") or [""])[0][:128], "names": facts.get("names", [])[:6],
            "switch_port": facts.get("switch_port"), "lldp": facts.get("lldp")}


def _ctx(s):
    return list(s.scalars(select(Rule).where(Rule.active.is_(True)).order_by(Rule.position, Rule.id))), \
        {t.schluessel: t.name for t in s.scalars(select(Typ))}


def for_device(s, g: Geraet, ctx=None, with_hints: bool = False) -> dict:
    rules, tn = ctx or _ctx(s)
    schs = list(s.scalars(select(Schnittstelle).where(Schnittstelle.geraet_id == g.id)))
    a = s.scalars(select(Agent).where(Agent.geraet_id == g.id)).first()
    macs = {x.mac for x in schs if x.mac} | ({g.wol_mac} if g.wol_mac else set())
    ips = {x.ip for x in schs if x.ip}
    hints = hints_for(s, macs, ips)
    names = {x.hostname for x in schs if x.hostname} | {g.name}
    e = evaluate(facts_from(hints, macs, names, a, {x.art for x in schs if x.art}), rules, tn)
    e["differs"] = e["type"] != "unbekannt" and e["level"] in ("sicher", "wahrscheinlich") and e["type"] != g.typ
    e["hint_count"] = len(hints)
    e["last_seen"] = iso(max((h.last_seen for h in hints), default=None))
    if with_hints:
        e["hints"] = [hint_json(h) for h in hints]
    return e


def for_finding(s, f: Fund, ctx=None, with_hints: bool = False) -> dict:
    rules, tn = ctx or _ctx(s)
    macs = {f.mac} if f.mac else set()
    ips = {f.ip} if f.ip else set()
    a = s.get(Agent, f.agent_id) if f.agent_id else None
    if a:
        import agent as agent_mod
        ips |= agent_mod.agent_ips(a.id)
    hints = hints_for(s, macs, ips)
    e = evaluate(facts_from(hints, macs, {x for x in (f.hostname, f.name) if x}, a), rules, tn)
    e["hint_count"] = len(hints)
    if with_hints:
        e["hints"] = [hint_json(h) for h in hints]
    return e


def short(e: dict) -> dict:
    """Compact form for lists."""
    return {"type": e["type"], "type_name": e["type_name"], "level": e["level"], "score": e["score"], "os": e["os"],
            "vendor": e["vendor"], "model": e["model"],
            "reasons": [f"{r['note'] or r['field_name']}: {r['value']}" for r in e["reasons"] if r["type"] == e["type"]][:5]}


def apply_findings() -> int:
    """Update guess/vendor/model/name of unassigned findings from the evaluation. Returns number changed."""
    changed = 0
    with sitzung() as s:
        ctx = _ctx(s)
        for f in s.scalars(select(Fund).where(Fund.ignoriert.is_(False))):
            if (f.daten or {}).get("vorher"):          # former device: its type was chosen by a person
                continue
            e = for_finding(s, f, ctx)
            ch = False
            if e["level"] in ("sicher", "wahrscheinlich") and f.typ != e["type"]:
                f.typ, ch = e["type"], True
            if not f.hersteller and e["vendor"] and "zufällig" not in e["vendor"]:
                f.hersteller, ch = e["vendor"].split(",")[0][:128], True
            if not f.modell and e["model"]:
                f.modell, ch = e["model"], True
            if e["names"] and (not f.name or f.name in (f.ip, f.mac)):
                f.name, ch = re.sub(r"\.local$", "", e["names"][0])[:128], True
            sh = short(e)
            if ch or (f.daten or {}).get("erkennung") != sh:
                f.daten = {**(f.daten or {}), "erkennung": sh}
            if ch:
                changed += 1
    return changed


# ------------------------------------------------------------------ run
_run_lock = threading.Lock()
LAST = {"time": None, "duration": 0, "summary": "", "ok": None}


def _targets(cfg: dict, only: list[str] | None = None) -> tuple[list[str], dict[str, str], list[str]]:
    """(IPs to probe, ip→mac, network CIDRs considered own)."""
    with sitzung() as s:
        nets = list(s.scalars(select(Netzwerk)))
        if cfg.get("networks"):
            nets = [n for n in nets if n.id in set(cfg["networks"])]
        cidrs = [n.cidr for n in nets]
        cutoff = jetzt() - timedelta(hours=max(1, int(cfg.get("seen_hours") or 48)))
        ip2mac: dict[str, str] = {}
        ips: set[str] = set()
        for x in s.scalars(select(Schnittstelle).join(Geraet, Geraet.id == Schnittstelle.geraet_id)
                           .where(Geraet.status == "aktiv", Schnittstelle.ip != "")):
            if x.mac:
                ip2mac.setdefault(x.ip, x.mac)
            if x.online or (x.zuletzt and kern.utc(x.zuletzt) >= cutoff):
                ips.add(x.ip)
        for f in s.scalars(select(Fund).where(Fund.ignoriert.is_(False), Fund.ip != "")):
            if f.mac:
                ip2mac.setdefault(f.ip, f.mac)
            if f.online or (f.zuletzt and kern.utc(f.zuletzt) >= cutoff):
                ips.add(f.ip)
    for ip, mac in netz.arp_tabelle().items():
        ip2mac.setdefault(ip, mac)
    if only is not None:
        ips = {i for i in only if netz.ip_gueltig(i)}
    elif cidrs:
        ips = {i for i in ips if probes.in_networks(i, cidrs)}
    return sorted(ips, key=lambda i: tuple(int(x) for x in i.split(".")) if i.count(".") == 3 else (999,)), ip2mac, cidrs


def run(who: str = "zeitplan", only_ips: list[str] | None = None, broadcast: bool = True) -> str:
    """One detection pass. only_ips = probe just these (device page); broadcast = also mDNS/SSDP."""
    if not _run_lock.acquire(blocking=False):
        raise HTTPException(409, "Die Geräte-Erkennung läuft gerade")
    t0 = time.time()
    try:
        cfg = settings()
        targets, ip2mac, cidrs = _targets(cfg, only_ips)
        items: list[dict] = []
        parts = []

        def hint(ip, source, key, value, data, mac=""):
            items.append({"ip": ip, "mac": mac or ip2mac.get(ip, ""), "source": source, "key": key, "value": value, "data": data})

        open_ports: dict[str, list[int]] = {}
        if cfg["ports"]["active"] and targets:
            open_ports = probes.port_scan(targets, probes.parse_ports(cfg["ports"]["list"]))
            for ip, ports in open_ports.items():
                hint(ip, "ports", "open", ",".join(map(str, ports)), {"ports": ports})
            parts.append(f"{len(open_ports)} mit offenen Ports")
        if cfg["http"]["active"] and open_ports:
            web = [ip for ip, p in open_ports.items() if set(p) & set(probes.HTTP_PORTS)]
            with ThreadPoolExecutor(24) as ex:
                for ip, res in zip(web, ex.map(lambda i: probes.http_info(i, open_ports[i]), web)):
                    for port, d in res.items():
                        hint(ip, "http", str(port), d.get("title") or d.get("server") or "", d)
        if cfg["netbios"]["active"] and targets:
            with ThreadPoolExecutor(64) as ex:
                nb = [(ip, r) for ip, r in zip(targets, ex.map(probes.netbios, targets)) if r]
            for ip, r in nb:
                if r.get("mac") and ip not in ip2mac:
                    ip2mac[ip] = r["mac"]
                roles = r.get("roles") or []
                data = {"name": r["name"], "domain": r["domain"], "roles": roles, "samba": not r.get("mac"),
                        "names": [f"{x['name']}<{x['suffix']:02X}>{' (Gruppe)' if x['group'] else ''}" for x in r["names"]]}
                hint(ip, "netbios", "names", ", ".join(filter(None, [r["name"], r["domain"]])), data)
            parts.append(f"{len(nb)} NetBIOS")
        snmp_ok: dict[str, dict] = {}
        creds = snmp_credentials()
        if cfg["snmp"]["active"] and targets:
            try:
                snmp_ok = probes.snmp_system(targets, creds, timeout=float(cfg["snmp"].get("timeout") or 1.0))
            except Exception as e:  # noqa: BLE001
                kern.log("SNMP:", e)
                parts.append(f"SNMP-Fehler: {e}")
            for ip, d in snmp_ok.items():
                ci = d.pop("_cred", 0)
                d["credential"] = (creds[ci].get("name") or creds[ci].get("id") or "") if ci < len(creds) else ""
                hint(ip, "snmp", "system", d.get("sysDescr", "")[:500], d)
            parts.append(f"{len(snmp_ok)} SNMP")
        own = (lambda ip: probes.in_networks(ip, cidrs)) if cidrs else (lambda ip: True)
        if broadcast and cfg["mdns"]["active"]:
            try:
                md = probes.mdns_browse(float(cfg["mdns"].get("seconds") or 6))
            except Exception as e:  # noqa: BLE001
                md = {}
                kern.log("mDNS-Suche:", e)
            md = {ip: d for ip, d in md.items() if own(ip) and (only_ips is None or ip in targets)}
            for ip, d in md.items():
                hint(ip, "mdns", "services", ", ".join(sorted(d["services"]))[:500], d)
            parts.append(f"{len(md)} mDNS")
        if broadcast and cfg["ssdp"]["active"]:
            try:
                sd = probes.ssdp_search(float(cfg["ssdp"].get("seconds") or 4), allowed=own)
            except Exception as e:  # noqa: BLE001
                sd = {}
                kern.log("SSDP-Suche:", e)
            sd = {ip: d for ip, d in sd.items() if own(ip) and (only_ips is None or ip in targets)}
            for ip, d in sd.items():
                hint(ip, "ssdp", "device", " ".join(x for x in (d.get("manufacturer"), d.get("modelName"), d.get("friendlyName")) if x)
                     or d.get("server", ""), d)
            parts.append(f"{len(sd)} UPnP")
        # MACs learned during this run (ARP after probing)
        arp = netz.arp_tabelle()
        for it in items:
            if not it["mac"]:
                it["mac"] = arp.get(it["ip"], "")
        stored = store_hints(items)
        if cfg["switch"]["active"] and snmp_ok and only_ips is None:
            parts.append(_switch_pass(snmp_ok, creds, ip2mac | arp, int(cfg["switch"].get("uplink_macs") or 8)))
        n = apply_findings() if cfg.get("apply_findings") else 0
        summary = f"{len(targets)} Adressen geprüft: " + ", ".join(p for p in parts if p) + f"; {stored} Hinweise" \
            + (f", {n} Funde neu eingeschätzt" if n else "")
        LAST.update(time=iso(jetzt()), duration=round(time.time() - t0, 1), summary=summary, ok=True)
        if who != "zeitplan":
            protokoll(who, "erkennung", "Geräte-Erkennung", details=summary)
        return summary
    except HTTPException:
        raise
    except Exception as e:
        LAST.update(time=iso(jetzt()), duration=round(time.time() - t0, 1), summary=f"Fehler: {e}", ok=False)
        raise
    finally:
        _run_lock.release()


def _switch_pass(snmp_ok: dict[str, dict], creds: list[dict], ip2mac: dict[str, str], uplink_macs: int) -> str:
    """Read MAC tables + LLDP of every SNMP device that looks like a switch; assign each MAC to its edge port."""
    with sitzung() as s:
        rules, tn = _ctx(s)
        candidates = []
        for ip, d in snmp_ok.items():
            mac = ip2mac.get(ip, "")
            hints = hints_for(s, {mac} if mac else set(), {ip})
            e = evaluate(facts_from(hints, {mac} if mac else set(), set()), rules, tn)
            g_typ = None
            if mac:
                x = s.scalars(select(Schnittstelle).where(Schnittstelle.mac == mac)).first()
                g = s.get(Geraet, x.geraet_id) if x else None
                g_typ = g.typ if g else None
            if e["type"] in ("netzwerk", "router") or g_typ in ("netzwerk", "router"):
                ci = next((i for i, c in enumerate(creds) if (c.get("name") or c.get("id") or "") == d.get("credential")), 0)
                candidates.append((ip, mac, d.get("sysName") or ip, creds[ci]))
    tables = []
    for ip, mac, name, cred in candidates:
        try:
            t = probes.snmp_switch(ip, cred)
        except Exception as e:  # noqa: BLE001
            kern.log(f"Switch {ip}:", e)
            continue
        if t["macs"] or t["lldp"]:
            tables.append((ip, mac, name, t))
    if not tables:
        return "keine Switch-Tabellen" if candidates else ""
    items: list[dict] = []
    best: dict[str, tuple[int, dict]] = {}       # mac -> (macs on that port, data)
    switch_macs = {m for _, m, _, _ in tables if m}
    for ip, mac, name, t in tables:
        per_port: dict[int, int] = {}
        for m, ix in t["macs"].items():
            per_port[ix] = per_port.get(ix, 0) + 1
        lldp_by_port = {}
        for n in t["lldp"]:
            lldp_by_port.setdefault(n.get("port"), []).append(n)
        uplinks = set()
        for ix, p in t["ports"].items():
            neigh = lldp_by_port.get(p["name"], [])
            if per_port.get(ix, 0) > uplink_macs or any({"bridge", "router"} & set(n.get("caps") or []) for n in neigh) \
                    or any(n.get("mac") in switch_macs for n in neigh):
                uplinks.add(ix)
        for m, ix in t["macs"].items():
            if ix in uplinks or m in switch_macs:
                continue
            p = t["ports"].get(ix, {"name": str(ix), "alias": ""})
            cand = (per_port.get(ix, 1), {"switch": name, "switch_ip": ip, "switch_mac": mac, "port": p["name"], "alias": p["alias"],
                                          "ifindex": ix, "macs_on_port": per_port.get(ix, 1)})
            if m not in best or cand[0] < best[m][0]:
                best[m] = cand
        for n in t["lldp"]:            # the neighbour itself (AP, phone, other switch) – even on busy ports
            nm, nip = netz.mac_norm(n.get("mac") or ""), n.get("ip") or ""
            if nm or nip:
                items.append({"mac": nm, "ip": nip, "source": "lldp", "key": "neighbor", "value": n.get("sys_name") or n.get("sys_desc", "")[:120],
                              "data": {**{k: n.get(k) for k in ("sys_name", "sys_desc", "port_id", "port_desc", "caps")},
                                       "switch": name, "switch_ip": ip, "port": n.get("port")}})
                if nm and not (n.get("caps") and {"bridge", "router"} & set(n["caps"])):
                    ix = next((i for i, p in t["ports"].items() if p["name"] == n.get("port")), None)
                    best[nm] = (0, {"switch": name, "switch_ip": ip, "switch_mac": mac, "port": n.get("port"), "alias": "",
                                    "ifindex": ix, "macs_on_port": per_port.get(ix, 0), "via": "lldp"})
        ports = [{"ifindex": ix, "name": p["name"], "alias": p["alias"], "macs": per_port.get(ix, 0), "uplink": ix in uplinks,
                  "lldp": [{k: n.get(k) for k in ("sys_name", "sys_desc", "caps", "mac", "ip", "port_id")} for n in lldp_by_port.get(p["name"], [])]}
                 for ix, p in sorted(t["ports"].items())]
        items.append({"mac": mac, "ip": ip, "source": "switchmap", "key": "table", "value": f"{len(t['macs'])} MACs",
                      "data": {"name": name, "ip": ip, "ports": ports, "mac_count": len(t["macs"])}})
    for m, (_, d) in best.items():
        items.append({"mac": m, "ip": "", "source": "switch", "key": "port", "value": f"{d['switch']} · {d['port']}", "data": d})
    store_hints(items)
    return f"{len(tables)} Switch-Tabellen, {len(best)} Geräte einem Port zugeordnet"


# ------------------------------------------------------------------ listeners / periodic upkeep
def start_listeners() -> None:
    import dhcp_listen
    if not kern.db_bereit():
        return
    cfg = settings()
    if cfg["dhcp"]["active"]:
        dhcp_listen.start()
    else:
        dhcp_listen.stop()


def ensure_listeners() -> None:
    """Called every 30 s: start the DHCP listener once the database is ready (e.g. right after the first setup)."""
    import dhcp_listen
    if not kern.db_bereit() or dhcp_listen.STATUS["state"] in ("hört mit", "nicht möglich"):
        return
    if settings()["dhcp"]["active"] and not (dhcp_listen._thread and dhcp_listen._thread.is_alive()):
        dhcp_listen.start()


def upkeep() -> None:
    """Every few hours: refresh the OUI list if old, drop hints not seen for 180 days."""
    import oui
    cfg = settings()
    if cfg["oui"].get("auto"):
        oui.update_if_old(int(cfg["oui"].get("max_age_days") or 30))
    with sitzung() as s:
        s.execute(delete(Hint).where(Hint.last_seen < jetzt() - timedelta(days=180)))


# ------------------------------------------------------------------ routes
def _cred_public(c: dict) -> dict:
    return {"id": c.get("id"), "name": c.get("name", ""), "version": str(c.get("version") or "2c"), "port": c.get("port") or 161,
            "user": c.get("user", ""), "auth_proto": c.get("auth_proto", ""), "priv_proto": c.get("priv_proto", ""),
            "has_community": bool(c.get("community")), "has_auth_key": bool(c.get("auth_key")), "has_priv_key": bool(c.get("priv_key"))}


@router.get("/settings")
def get_settings(ich: dict = Depends(LESER)):
    import oui
    import dhcp_listen
    with sitzung() as s:
        nets = [{"id": n.id, "name": n.name, "cidr": n.cidr} for n in s.scalars(select(Netzwerk).order_by(Netzwerk.name))]
        counts = dict(s.execute(select(Hint.source, func.count(Hint.id)).group_by(Hint.source)).all())
    return {"settings": settings(), "snmp": [_cred_public(c) for c in snmp_credentials()], "networks": nets,
            "status": {"oui": oui.status(), "dhcp": dict(dhcp_listen.STATUS), "nmap": netz.nmap_da(), "last": dict(LAST),
                       "hints": counts, "sources": SOURCES}}


@router.post("/settings")
async def save_settings(req: Request, ich: dict = Depends(ADMIN)):
    d = await req.json()
    cur = settings()
    new = {}
    for k, v in DEFAULTS.items():
        inc = d.get("settings", {}).get(k)
        if isinstance(v, dict):
            x = {**cur[k], **(inc if isinstance(inc, dict) else {})}
            x["active"] = bool(x.get("active", True)) if "active" in v else x.get("active")
            if "active" not in v:
                x.pop("active", None)
            new[k] = x
        else:
            new[k] = inc if inc is not None else cur[k]
    if probes.parse_ports(new["ports"]["list"]) == [] and new["ports"]["active"]:
        raise HTTPException(400, "Portliste ist leer oder ungültig (z. B. 22,80,443,9100 oder 8000-8100)")
    new["ports"]["list"] = ",".join(str(p) for p in probes.parse_ports(new["ports"]["list"]))
    new["snmp"]["timeout"] = max(0.3, min(5.0, float(new["snmp"].get("timeout") or 1)))
    new["mdns"]["seconds"] = max(3, min(30, int(new["mdns"].get("seconds") or 6)))
    new["ssdp"]["seconds"] = max(2, min(20, int(new["ssdp"].get("seconds") or 4)))
    new["switch"]["uplink_macs"] = max(2, min(500, int(new["switch"].get("uplink_macs") or 8)))
    new["oui"]["max_age_days"] = max(0, min(365, int(new["oui"].get("max_age_days") or 30)))
    new["seen_hours"] = max(1, min(24 * 90, int(new.get("seen_hours") or 48)))
    new["networks"] = [int(x) for x in new.get("networks") or [] if str(x).isdigit()]
    new["apply_findings"] = bool(new.get("apply_findings"))
    kern.einstellung_setzen("detection", new)
    if isinstance(d.get("snmp"), list):
        old = {c.get("id"): c for c in snmp_credentials()}
        creds = []
        for c in d["snmp"][:20]:
            prev = old.get(c.get("id")) or {}
            v = str(c.get("version") or "2c")
            if v not in ("1", "2c", "3"):
                raise HTTPException(400, "SNMP-Version muss 1, 2c oder 3 sein")
            e = {"id": c.get("id") or kern.zufall(6), "name": str(c.get("name") or "")[:64], "version": v,
                 "port": max(1, min(65535, int(c.get("port") or 161)))}
            if v == "3":
                e.update(user=str(c.get("user") or "")[:64], auth_proto=str(c.get("auth_proto") or "").upper()[:8],
                         priv_proto=str(c.get("priv_proto") or "").upper()[:8],
                         auth_key=c.get("auth_key") or prev.get("auth_key", ""), priv_key=c.get("priv_key") or prev.get("priv_key", ""))
                if not e["user"]:
                    raise HTTPException(400, "SNMPv3 braucht einen Benutzernamen")
                for k in ("auth_key", "priv_key"):
                    if e[k] and len(e[k]) < 8:
                        raise HTTPException(400, "SNMPv3-Schlüssel müssen mindestens 8 Zeichen haben")
            else:
                e["community"] = c.get("community") or prev.get("community", "")
                if not e["community"]:
                    raise HTTPException(400, "SNMP v1/v2c braucht eine Community")
            creds.append(e)
        kern.geheim_setzen("detection", {"snmp": creds})
    start_listeners()
    protokoll(ich["name"], "einstellungen", "Geräte-Erkennung gespeichert", ip=client_ip(req))
    return {"ok": True}


@router.post("/oui/update")
def oui_update(req: Request, ich: dict = Depends(OPERATOR)):
    import oui
    st = oui.update()
    protokoll(ich["name"], "erkennung", "Herstellerliste aktualisiert", details=f"{st['entries']} Einträge", ip=client_ip(req))
    return st


def _rule_json(r: Rule) -> dict:
    return {"id": r.id, "position": r.position, "active": r.active, "field": r.field, "field_name": FIELDS.get(r.field, r.field),
            "pattern": r.pattern, "type": r.type_key, "weight": r.weight, "os": r.os, "note": r.note, "builtin": r.builtin,
            "valid": _rx(r.pattern) is not None}


@router.get("/rules")
def rules(ich: dict = Depends(LESER)):
    with sitzung() as s:
        return {"rules": [_rule_json(r) for r in s.scalars(select(Rule).order_by(Rule.position, Rule.id))],
                "fields": FIELDS, "levels": dict(LEVELS)}


def _rule_from(d: dict, r: Rule) -> None:
    field = str(d.get("field") or r.field or "")
    if field not in FIELDS:
        raise HTTPException(400, "Unbekanntes Merkmal")
    pattern = str(d.get("pattern") if d.get("pattern") is not None else r.pattern or "").strip()
    if not pattern:
        raise HTTPException(400, "Muster fehlt")
    try:
        re.compile(pattern, re.I)
    except re.error as e:
        raise HTTPException(400, f"Muster ist kein gültiger regulärer Ausdruck: {e}") from e
    r.field, r.pattern = field, pattern[:255]
    if "type" in d:
        r.type_key = str(d.get("type") or "")[:32]
    if "weight" in d:
        r.weight = max(-100, min(200, int(d.get("weight") or 0)))
    for k in ("os", "note"):
        if k in d:
            setattr(r, k, str(d.get(k) or "")[:64 if k == "os" else 255])
    if "active" in d:
        r.active = bool(d["active"])
    if "position" in d:
        r.position = int(d.get("position") or 100)
    if not r.type_key and not r.os:
        raise HTTPException(400, "Die Regel braucht einen Typ oder ein Betriebssystem")


@router.post("/rules")
async def rule_new(req: Request, ich: dict = Depends(ADMIN)):
    d = await req.json()
    with sitzung() as s:
        r = Rule(builtin=False, active=True, position=int(d.get("position") or 5), weight=30, field="", pattern="")
        _rule_from(d, r)
        s.add(r)
        s.flush()
        return _rule_json(r)


@router.put("/rules/{rid}")
async def rule_save(rid: int, req: Request, ich: dict = Depends(ADMIN)):
    d = await req.json()
    with sitzung() as s:
        r = s.get(Rule, rid)
        if not r:
            raise LookupError("Regel gibt es nicht")
        _rule_from(d, r)
        return _rule_json(r)


@router.delete("/rules/{rid}")
def rule_delete(rid: int, ich: dict = Depends(ADMIN)):
    with sitzung() as s:
        r = s.get(Rule, rid)
        if not r:
            raise LookupError("Regel gibt es nicht")
        s.delete(r)
    return {"ok": True}


@router.post("/rules/reset")
def rules_reset(req: Request, ich: dict = Depends(ADMIN)):
    """Built-in rules back to the delivered state; own rules stay."""
    with sitzung() as s:
        s.execute(delete(Rule).where(Rule.builtin.is_(True)))
        st = s.get(Einstellung, "detection_rules_version")
        if st:
            s.delete(st)
        s.flush()
        n = seed_rules(s)
    protokoll(ich["name"], "erkennung", "Standardregeln zurückgesetzt", details=f"{n} Regeln", ip=client_ip(req))
    return {"ok": True, "rules": n}


@router.post("/rules/test")
async def rules_test(req: Request, ich: dict = Depends(LESER)):
    """Which inventory devices and findings would one rule match? {field, pattern}"""
    d = await req.json()
    try:
        rx = re.compile(str(d.get("pattern") or ""), re.I)
    except re.error as e:
        raise HTTPException(400, f"Ungültiger Ausdruck: {e}") from e
    field = str(d.get("field") or "")
    out = []
    with sitzung() as s:
        for g in s.scalars(select(Geraet).where(Geraet.status == "aktiv")):
            schs = list(s.scalars(select(Schnittstelle).where(Schnittstelle.geraet_id == g.id)))
            macs, ips = {x.mac for x in schs if x.mac}, {x.ip for x in schs if x.ip}
            a = s.scalars(select(Agent).where(Agent.geraet_id == g.id)).first()
            fx = facts_from(hints_for(s, macs, ips), macs, {x.hostname for x in schs if x.hostname} | {g.name}, a, {x.art for x in schs if x.art})
            hit = next((v for v in fx["fields"].get(field, []) if rx.search(v)), None)
            if hit:
                out.append({"art": "geraet", "id": g.id, "name": g.name, "typ": g.typ, "value": hit})
        for f in s.scalars(select(Fund).where(Fund.ignoriert.is_(False))):
            macs, ips = ({f.mac} if f.mac else set()), ({f.ip} if f.ip else set())
            fx = facts_from(hints_for(s, macs, ips), macs, {x for x in (f.hostname, f.name) if x})
            hit = next((v for v in fx["fields"].get(field, []) if rx.search(v)), None)
            if hit:
                out.append({"art": "fund", "id": f.id, "name": f.name, "typ": f.typ, "value": hit})
    return {"treffer": out[:300], "anzahl": len(out)}


@router.get("/device/{gid}")
def device(gid: int, ich: dict = Depends(LESER)):
    with sitzung() as s:
        g = s.get(Geraet, gid)
        if not g:
            raise LookupError("Gerät gibt es nicht")
        return for_device(s, g, with_hints=True)


@router.get("/finding/{fid}")
def finding(fid: int, ich: dict = Depends(LESER)):
    with sitzung() as s:
        f = s.get(Fund, fid)
        if not f:
            raise LookupError("Fund gibt es nicht")
        return for_finding(s, f, with_hints=True)


def _ips_of_device(gid: int) -> list[str]:
    with sitzung() as s:
        ips = {x.ip for x in s.scalars(select(Schnittstelle).where(Schnittstelle.geraet_id == gid)) if x.ip}
        a = s.scalars(select(Agent).where(Agent.geraet_id == gid)).first()
    if a:
        import agent as agent_mod
        ips |= {i for i in agent_mod.agent_ips(a.id) if not i.startswith(("127.", "169.254."))}
    return sorted(i for i in ips if netz.ip_gueltig(i) and ":" not in i)


@router.post("/device/{gid}/run")
def device_run(gid: int, req: Request, ich: dict = Depends(OPERATOR)):
    ips = _ips_of_device(gid)
    if not ips:
        raise HTTPException(400, "Das Gerät hat keine IP-Adresse")
    summary = run(ich["name"], only_ips=ips, broadcast=True)
    return {"ok": True, "summary": summary, **device(gid, ich)}


@router.post("/finding/{fid}/run")
def finding_run(fid: int, req: Request, ich: dict = Depends(OPERATOR)):
    with sitzung() as s:
        f = s.get(Fund, fid)
        if not f:
            raise LookupError("Fund gibt es nicht")
        ip = f.ip
    if not ip:
        raise HTTPException(400, "Der Fund hat keine IP-Adresse")
    summary = run(ich["name"], only_ips=[ip], broadcast=True)
    return {"ok": True, "summary": summary, **finding(fid, ich)}


@router.post("/device/{gid}/apply")
async def device_apply(gid: int, req: Request, ich: dict = Depends(OPERATOR)):
    """Take over the suggestion: {typ: bool, hersteller: bool, modell: bool, betriebssystem: bool, seriennummer: bool}."""
    import inventar
    import katalog
    d = await req.json()
    with sitzung() as s:
        g = s.get(Geraet, gid)
        if not g:
            raise LookupError("Gerät gibt es nicht")
        e = for_device(s, g)
        done = []
        if d.get("typ") and e["type"] != "unbekannt" and e["type"] != g.typ:
            alt = katalog.geraet_typen(s, g.id)
            g.typ = katalog.gueltiger_typ(s, e["type"])
            katalog.geraet_typen_setzen(s, g, [g.typ] + [k for k in alt if k != g.typ])
            done.append(f"Typ {e['type_name']}")
        for k, src in (("hersteller", "vendor"), ("modell", "model"), ("betriebssystem", "os"), ("seriennummer", "serial")):
            if d.get(k) and e[src] and getattr(g, k) != e[src]:
                setattr(g, k, e[src][:128])
                done.append(k)
        if g.hersteller:
            katalog.eintragen(s, g.hersteller, g.modell, g.typ)
        if done:
            g.geaendert = jetzt()
            inventar.ereignis(s, g.id, "erkennung", "Erkennung übernommen: " + ", ".join(done) + f" ({ich['name']})")
    return {"ok": True, "uebernommen": done}


@router.get("/switches")
def switches(ich: dict = Depends(LESER)):
    """Switch tables from the last pass with the devices found on each port."""
    with sitzung() as s:
        tables = list(s.scalars(select(Hint).where(Hint.source == "switchmap")))
        port_hints = list(s.scalars(select(Hint).where(Hint.source == "switch")))
        by_mac: dict[str, dict] = {}
        for x in s.scalars(select(Schnittstelle).where(Schnittstelle.mac != "")):
            g = s.get(Geraet, x.geraet_id)
            if g:
                by_mac[x.mac] = {"art": "geraet", "id": g.id, "name": g.name, "typ": g.typ}
        for f in s.scalars(select(Fund).where(Fund.mac != "")):
            by_mac.setdefault(f.mac, {"art": "fund", "id": f.id, "name": f.name, "typ": f.typ})
        out = []
        for t in tables:
            d = t.data or {}
            on_port: dict[str, list] = {}
            for h in port_hints:
                pd = h.data or {}
                if pd.get("switch_ip") == d.get("ip"):
                    on_port.setdefault(str(pd.get("port")), []).append({"mac": h.mac, "seen": iso(h.last_seen), **(by_mac.get(h.mac) or {})})
            ports = [{**p, "devices": on_port.get(str(p["name"]), [])} for p in d.get("ports") or []]
            out.append({"name": d.get("name"), "ip": d.get("ip"), "mac": t.mac, "mac_count": d.get("mac_count", 0),
                        "seen": iso(t.last_seen), "ports": ports, "device": by_mac.get(t.mac)})
    return {"switches": sorted(out, key=lambda x: x["name"] or "")}


@router.delete("/hints")
def hints_clear(req: Request, quelle: str = "", ich: dict = Depends(ADMIN)):
    with sitzung() as s:
        q = delete(Hint)
        if quelle:
            q = q.where(Hint.source == quelle)
        n = s.execute(q).rowcount
    protokoll(ich["name"], "erkennung", "Hinweise gelöscht", details=f"{quelle or 'alle'}: {n}", ip=client_ip(req))
    return {"ok": True, "geloescht": n}
