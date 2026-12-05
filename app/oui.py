"""MAC vendor lookup from the official IEEE registries (MA-L, MA-M, MA-S).

The lists are downloaded into <NINA_DATA>/oui/ (button in the UI, automatically when older than
`max_age_days`). Without the download the nmap list (netz.mac_hersteller) is used as before.
"""
from __future__ import annotations

import csv
import io
import os
import threading
import time
from datetime import datetime, timezone

import kern

DIR = os.path.join(kern.DATA, "oui")
SOURCES = {   # file name -> (URL, prefix length in hex digits)
    "oui.csv": ("https://standards-oui.ieee.org/oui/oui.csv", 6),
    "mam.csv": ("https://standards-oui.ieee.org/oui28/mam.csv", 7),
    "oui36.csv": ("https://standards-oui.ieee.org/oui36/oui36.csv", 9),
}
_lock = threading.Lock()
_table: dict[int, dict[str, str]] | None = None     # prefix length -> {prefix: vendor}
_loaded_at = 0.0
STATUS = {"state": "", "updated": None, "entries": 0, "error": ""}


def _load() -> None:
    global _table, _loaded_at
    table: dict[int, dict[str, str]] = {6: {}, 7: {}, 9: {}}
    newest = 0.0
    for name, (_, n) in SOURCES.items():
        path = os.path.join(DIR, name)
        if not os.path.exists(path):
            continue
        newest = max(newest, os.path.getmtime(path))
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            for row in csv.reader(f):
                # Registry,Assignment,Organization Name,Organization Address
                if len(row) >= 3 and len(row[1]) == n and row[1] != "Assignment":
                    table[n][row[1].upper()] = row[2].strip()
    _table = table
    _loaded_at = time.time()
    STATUS["entries"] = sum(len(x) for x in table.values())
    STATUS["updated"] = kern.iso(datetime.fromtimestamp(newest, tz=timezone.utc)) if newest else None
    STATUS["state"] = "geladen" if STATUS["entries"] else "nicht heruntergeladen"


def lookup(mac: str) -> str:
    """Vendor for a normalized MAC (aa:bb:…); the longest registered prefix wins. '' if unknown."""
    if _table is None:
        with _lock:
            if _table is None:
                _load()
    h = mac.replace(":", "").upper()
    if len(h) != 12:
        return ""
    for n in (9, 7, 6):
        v = _table.get(n, {}).get(h[:n])
        if v:
            return v
    return ""


def available() -> bool:
    if _table is None:
        lookup("000000000000")
    return bool(STATUS["entries"])


def update() -> dict:
    """Download all three registries (about 6 MB). Keeps the old files if a download fails."""
    import httpx
    os.makedirs(DIR, exist_ok=True)
    loaded = 0
    with _lock:
        try:
            with httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": f"NINA/{kern.VERSION}"}) as c:
                for name, (url, n) in SOURCES.items():
                    r = c.get(url)
                    r.raise_for_status()
                    text = r.text
                    rows = sum(1 for row in csv.reader(io.StringIO(text)) if len(row) >= 3 and len(row[1]) == n)
                    if rows < 10:
                        raise RuntimeError(f"{name}: unerwarteter Inhalt")
                    tmp = os.path.join(DIR, name + ".neu")
                    with open(tmp, "w", encoding="utf-8", newline="") as f:
                        f.write(text)
                    os.replace(tmp, os.path.join(DIR, name))
                    loaded += rows
            STATUS["error"] = ""
        except Exception as e:  # noqa: BLE001
            STATUS["error"] = str(e)[:300]
            kern.log("OUI-Liste:", e)
            raise RuntimeError(f"Herstellerliste nicht geladen: {e}") from e
        finally:
            _load()
    return dict(STATUS)


def update_if_old(max_age_days: int = 30) -> None:
    if max_age_days <= 0:
        return
    path = os.path.join(DIR, "oui.csv")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_days * 86400:
        return
    try:
        update()
    except RuntimeError:
        pass


def status() -> dict:
    available()
    return dict(STATUS)
