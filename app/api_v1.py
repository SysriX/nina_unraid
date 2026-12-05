"""Read API for other programs (e.g. the building plan LISA): /api/v1/…

Authentication: API key (Authorization: Bearer …) with at least the role "leser", or a logged-in session.
Field names are English and stable; incompatible changes go to /api/v2, v1 stays.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

import detection
import inventar
import kern
import migrationen
from kern import iso, jetzt, sitzung
from modelle import Agent, Fund, Geraet, Netzwerk, Schnittstelle, Typ
from zugang import LESER

router = APIRouter(prefix="/api/v1")
API_VERSION = 1


def _base(req: Request) -> str:
    return str(req.base_url).rstrip("/")


def _detection(e: dict | None) -> dict | None:
    if not e:
        return None
    return {"type": e["type"], "type_name": e["type_name"], "level": e["level"], "score": e["score"], "os": e["os"],
            "vendor": e["vendor"], "model": e["model"], "serial": e["serial"], "firmware": e["firmware"],
            "alternative": e["alternative"],
            "reasons": [{"field": r["field"], "value": r["value"], "note": r["note"], "type": r["type"], "weight": r["weight"], "os": r["os"]}
                        for r in e["reasons"]]}


def _switch_port(e: dict | None) -> dict | None:
    sp = (e or {}).get("switch_port")
    if not sp:
        return None
    return {"switch": sp.get("switch"), "switch_ip": sp.get("switch_ip"), "switch_mac": sp.get("switch_mac"), "port": sp.get("port"),
            "port_alias": sp.get("alias"), "macs_on_port": sp.get("macs_on_port"), "via": sp.get("via") or "mac-table", "seen": sp.get("seen")}


def device_json(s, g: Geraet, nets: dict, tnames: dict, ctx, base: str) -> dict:
    import katalog
    schs = sorted(s.scalars(select(Schnittstelle).where(Schnittstelle.geraet_id == g.id)), key=lambda x: (not x.primaer, x.id))
    a = s.scalars(select(Agent).where(Agent.geraet_id == g.id)).first()
    types = katalog.geraet_typen(s, g.id) or [g.typ]
    types = [g.typ] + [t for t in types if t != g.typ]
    e = detection.for_device(s, g, ctx)
    return {
        "id": g.id, "name": g.name, "type": g.typ, "type_name": tnames.get(g.typ, g.typ), "types": types,
        "vendor": g.hersteller, "model": g.modell, "serial": g.seriennummer, "inventory_number": g.inventarnummer,
        "os": g.betriebssystem, "location": g.standort, "room": g.raum, "user": g.benutzer, "tags": g.tags or [],
        "notes": g.notizen, "extra": g.extra or {}, "status": g.status, "online": g.online, "last_online": iso(g.zuletzt_online),
        "created": iso(g.erstellt), "updated": iso(g.geaendert),
        "interfaces": [{"mac": x.mac, "ip": x.ip, "hostname": x.hostname, "name": x.name, "vendor": x.mac_hersteller, "kind": x.art,
                        "description": x.beschreibung, "network": (nets.get(x.netzwerk_id) or {}).get("name", ""),
                        "network_cidr": (nets.get(x.netzwerk_id) or {}).get("cidr", ""), "primary": x.primaer, "static_ip": x.feste_ip,
                        "online": x.online, "last_seen": iso(x.zuletzt), "source": x.quelle} for x in schs],
        "agent": {"type": "hass", "name": a.name, "online": a.online, "version": a.version, "os": a.modell, "last_seen": iso(a.zuletzt)} if a else None,
        "detection": _detection(e), "switch_port": _switch_port(e),
        "links": {"web": f"{base}/#geraet?id={g.id}"},
    }


def finding_json(s, f: Fund, nets: dict, ctx) -> dict:
    e = detection.for_finding(s, f, ctx)
    return {"id": f.id, "name": f.name, "hostname": f.hostname, "ip": f.ip, "mac": f.mac, "vendor": f.hersteller or f.mac_hersteller,
            "model": f.modell, "guess_type": f.typ, "network": (nets.get(f.netzwerk_id) or {}).get("name", ""), "sources": f.quellen or [],
            "online": f.online, "first_seen": iso(f.erstmals), "last_seen": iso(f.zuletzt), "ignored": f.ignoriert,
            "detection": _detection(e), "switch_port": _switch_port(e)}


def _nets(s) -> dict:
    return {n.id: {"id": n.id, "name": n.name, "cidr": n.cidr, "vlan": n.vlan, "description": n.beschreibung}
            for n in s.scalars(select(Netzwerk).order_by(Netzwerk.name))}


def _info(s) -> dict:
    return {"id": kern.instanz_id(), "name": inventar.allgemein()["name"], "product": "NINA", "version": kern.VERSION, "api": API_VERSION,
            "schema": migrationen.AKTUELL, "generated": iso(jetzt()),
            "types": [{"key": t.schluessel, "name": t.name, "icon": t.icon, "symbol": t.symbol}
                      for t in s.scalars(select(Typ).order_by(Typ.reihenfolge, Typ.name))]}


@router.get("/info")
def info(ich: dict = Depends(LESER)):
    with sitzung() as s:
        d = _info(s)
        d["role"] = ich["rolle"]
        return d


@router.get("/devices")
def devices(req: Request, status: str = "aktiv", ich: dict = Depends(LESER)):
    with sitzung() as s:
        nets, ctx = _nets(s), detection._ctx(s)
        q = select(Geraet).order_by(Geraet.name)
        if status != "alle":
            q = q.where(Geraet.status == status)
        return {"devices": [device_json(s, g, nets, ctx[1], ctx, _base(req)) for g in s.scalars(q)]}


@router.get("/devices/{gid}")
def device(gid: int, req: Request, hints: int = 0, ich: dict = Depends(LESER)):
    with sitzung() as s:
        g = s.get(Geraet, gid)
        if not g:
            raise LookupError("Gerät gibt es nicht")
        ctx = detection._ctx(s)
        d = device_json(s, g, _nets(s), ctx[1], ctx, _base(req))
        if hints:
            d["hints"] = detection.for_device(s, g, ctx, with_hints=True)["hints"]
        return d


@router.get("/findings")
def findings(ignored: int = 0, ich: dict = Depends(LESER)):
    with sitzung() as s:
        nets, ctx = _nets(s), detection._ctx(s)
        q = select(Fund).order_by(Fund.name)
        if not ignored:
            q = q.where(Fund.ignoriert.is_(False))
        return {"findings": [finding_json(s, f, nets, ctx) for f in s.scalars(q)]}


@router.get("/networks")
def networks(ich: dict = Depends(LESER)):
    with sitzung() as s:
        return {"networks": list(_nets(s).values())}


@router.get("/switches")
def switches(ich: dict = Depends(LESER)):
    return detection.switches(ich)


@router.get("/export")
def export(req: Request, ich: dict = Depends(LESER)):
    """Everything in one JSON file – for programs without a permanent connection (e.g. import into LISA)."""
    with sitzung() as s:
        nets, ctx = _nets(s), detection._ctx(s)
        data = {"format": "nina-export", "format_version": 1, "instance": _info(s),
                "networks": list(nets.values()),
                "devices": [device_json(s, g, nets, ctx[1], ctx, _base(req)) for g in s.scalars(select(Geraet).order_by(Geraet.name))],
                "findings": [finding_json(s, f, nets, ctx) for f in s.scalars(select(Fund).where(Fund.ignoriert.is_(False)))]}
    data["switches"] = detection.switches(ich)["switches"]
    name = f"nina-export-{jetzt().strftime('%Y%m%d-%H%M')}.json"
    kern.protokoll(ich["name"], "api", "Export v1", details=f"{len(data['devices'])} Geräte, {len(data['findings'])} Funde")
    return Response(json.dumps(data, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
