/* NINA – Geräte-Erkennung: Quellen, Regeln, Switch-Tabellen, Vorschlag am Gerät */
"use strict";

const STUFE_ART = { sicher: "ok", wahrscheinlich: "akz", unsicher: "warn", keine: "" };
const stufeMarke = e => e && e.level && e.level !== "keine" ? marke(e.level, STUFE_ART[e.level]) : null;
const typOptionen = (leer = "") => [["", leer], ...META.typen.map(t => [t[0], t[1]])];

/** Spalte „Vermutung“ in der Fund-Liste: Typ + Sicherheit, Gründe als Tooltip. */
function vermutungZelle(f) {
  const e = f.erkennung;
  const titel = e && e.reasons && e.reasons.length ? `Erkennung (${e.score} Punkte):\n• ` + e.reasons.join("\n• ") : null;
  return h("div", { class: "zwei-zeilen", title: titel },
    h("span", {}, typSymbol(f.typ), " ", f.typ_name, " ", e && e.type === f.typ ? stufeMarke(e) : null,
      e && e.type !== f.typ && e.type !== "unbekannt" ? h("small", { class: "leise" }, ` evtl. ${e.type_name} `, stufeMarke(e)) : null),
    e && (e.os || e.model) ? h("small", {}, [e.model, e.os].filter(Boolean).join(" · ")) : null);
}

// ------------------------------------------------------------------ Karte am Gerät
let ERK_GRUENDE = false;     // „Gründe“ bleibt beim automatischen Neuladen offen
function erkennungKarte(g, neu) {
  const e = g.erkennung;
  if (!e) return null;
  const knoepfe = h("span", { class: "rechts" },
    h("button", { class: "klein", onclick: () => hinweiseDialog(g) }, `Hinweise (${e.hint_count || 0})`),
    darf("operator") ? h("button", { class: "klein", onclick: async ev => {
      ev.target.disabled = true; ev.target.textContent = "Läuft …";
      try { const r = await api("POST", `/api/detection/device/${g.id}/run`); hinweis(r.summary); await neu(); }
      catch (er) { hinweis(er.message, true); ev.target.disabled = false; ev.target.textContent = "Jetzt erkennen"; }
    } }, "Jetzt erkennen") : null);
  if (!e.hint_count && e.type === "unbekannt")
    return h("div", { class: "karte" }, h("h2", {}, "Erkennung", knoepfe),
      h("p", { class: "leise klein-t" }, "Noch keine Hinweise zu diesem Gerät. Die Erkennung läuft nach Zeitplan (Einstellungen › Zeitplan) oder hier über „Jetzt erkennen“."));
  const werte = [["Vorschlag", h("span", {}, typSymbol(e.type), " ", e.type_name, " ", stufeMarke(e), h("small", { class: "leise" }, ` ${e.score} P.`))],
    ["Betriebssystem", e.os], ["Hersteller", e.vendor], ["Modell", e.model], ["Seriennummer", e.serial], ["Firmware", e.firmware],
    ["Switch-Port", e.switch_port ? `${e.switch_port.switch} · ${e.switch_port.port}${e.switch_port.alias ? " (" + e.switch_port.alias + ")" : ""}` + (e.switch_port.via === "lldp" ? " – per LLDP" : "") : ""],
    ["Zweite Wahl", e.alternative ? `${e.alternative.type_name} (${e.alternative.score} P.)` : ""],
    ["Hinweise", e.last_seen ? "zuletzt " + vorZeit(e.last_seen) : ""]].filter(([, v]) => v);
  const diff = [["typ", "Typ", e.type !== "unbekannt" && e.type !== g.typ ? e.type_name : ""], ["hersteller", "Hersteller", e.vendor && e.vendor !== g.hersteller ? e.vendor : ""],
    ["modell", "Modell", e.model && e.model !== g.modell ? e.model : ""], ["betriebssystem", "Betriebssystem", e.os && e.os !== g.betriebssystem ? e.os : ""],
    ["seriennummer", "Seriennummer", e.serial && e.serial !== g.seriennummer ? e.serial : ""]].filter(x => x[2]);
  return h("div", { class: "karte" }, h("h2", {}, "Erkennung", knoepfe),
    h("dl", { class: "daten" }, werte.map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
    e.reasons && e.reasons.length ? h("details", { style: { marginTop: "10px" }, open: ERK_GRUENDE, ontoggle: ev => { ERK_GRUENDE = ev.target.open; } }, h("summary", { class: "klein-t" }, `Gründe (${e.reasons.length})`),
      h("ul", { class: "klein-t", style: { margin: "6px 0 0", paddingLeft: "18px" } }, e.reasons.map(r => h("li", {},
        r.type ? h("b", {}, `${r.type_name} +${r.weight}: `) : r.os ? h("b", {}, `${r.os}: `) : null,
        r.note || r.field_name, h("span", { class: "leise" }, ` – ${r.value}`))))) : null,
    diff.length && darf("operator") ? h("div", { style: { marginTop: "12px" } },
      e.differs ? h("p", { class: "klein-t", style: { color: "var(--warn)", margin: "0 0 6px" } }, `Inventar sagt „${typName(g.typ)}“, die Erkennung „${e.type_name}“.`) : null,
      h("button", { class: "p klein", onclick: () => uebernehmenDialog(g, diff, neu) }, "Vorschlag übernehmen …")) : null);
}

async function uebernehmenDialog(g, diff, neu) {
  const f = h("div", {}, h("p", { class: "leise klein-t" }, "Was soll ins Inventar übernommen werden?"),
    diff.map(([k, t, v]) => haken(`${t}: ${v}`, k !== "betriebssystem" || !g.betriebssystem, k === "typ" ? `bisher ${typName(g.typ)}` : (g[k] ? `bisher ${g[k]}` : null), k).el));
  const ok = await dialog("Vorschlag übernehmen", f, [["Abbrechen", null], ["Übernehmen", async () => {
    const r = await versuch(() => api("POST", `/api/detection/device/${g.id}/apply`, lesenForm(f)));
    hinweis(r.uebernommen.length ? "Übernommen: " + r.uebernommen.join(", ") : "Nichts geändert");
  }, "p"]]);
  if (ok) neu();
}

async function hinweiseDialog(g, fund = false) {
  const d = await versuch(() => api("GET", fund ? `/api/detection/finding/${g.id}` : `/api/detection/device/${g.id}`));
  const daten = x => {
    const t = JSON.stringify(x.data || {}, null, 1);
    return t.length > 2 ? h("details", {}, h("summary", { class: "leise klein-t" }, "Daten"), h("pre", { style: { maxHeight: "260px", overflow: "auto", fontSize: "11px" } }, t)) : null;
  };
  await dialog(`Hinweise – ${g.name || g.ip}`, h("div", {},
    h("p", { class: "leise klein-t" }, "Alles, was die Erkennung über dieses Gerät gesammelt hat (je MAC bzw. IP). Daraus berechnen die Regeln den Vorschlag."),
    tabelle([
      { t: "Quelle", w: x => marke(x.source_name) },
      { t: "Schlüssel", w: x => h("span", { class: "mono klein-t" }, x.key) },
      { t: "Wert", w: x => h("div", {}, x.value, daten(x)) },
      { t: "MAC / IP", w: x => h("div", { class: "zwei-zeilen mono" }, x.mac || "", h("small", {}, x.ip || "")) },
      { t: "Zuletzt", w: x => vorZeit(x.last_seen), sort: x => x.last_seen || "" },
    ], d.hints || [], { leer: "Keine Hinweise", sortierbar: true })), [["Schließen", null]], true);
}

// ------------------------------------------------------------------ Seite Geräte-Erkennung
let ERK_TAB = "quellen";
ANSICHT.erkennung = { titel: "Geräte-Erkennung", async zeigen(main, q) {
  ERK_TAB = q.get("tab") || ERK_TAB;
  const inhalt = h("div", {}, h("div", { class: "leer" }, "Lädt …"));
  leeren(main, h("div", { class: "leiste" }, tabs([["quellen", "Quellen"], ["regeln", "Regeln"], ["switches", "Switch-Ports"]], ERK_TAB,
    k => { location.hash = `#erkennung?tab=${k}`; }),
    h("span", { class: "rechts" }, h("a", { href: "#einstellungen?tab=zeitplan" }, h("button", { class: "klein" }, "Zeitplan")))), inhalt);
  await ({ quellen: quellenTab, regeln: regelnTab, switches: switchTab }[ERK_TAB] || quellenTab)(inhalt);
} };

async function quellenTab(box) {
  const d = await api("GET", "/api/detection/settings");
  const s = d.settings, st = d.status, admin = darf("admin");
  const anz = q => st.hints[q] ? h("small", { class: "leise" }, ` · ${st.hints[q]} Hinweise`) : null;
  const quelle = (k, titel, hilfe, extra) => {
    const hk = haken(titel, s[k].active, hilfe, "active");
    const el = h("div", { class: "quelle", style: { padding: "10px 0", borderTop: "1px solid var(--rand)" } }, h("div", { class: "leiste", style: { margin: 0 } }, hk.el, anz(k)), extra || null);
    el.werte = () => ({ ...(extra ? lesenForm(extra) : {}), active: hk.i.checked });
    return el;
  };
  const q = {
    ports: quelle("ports", "Offene Ports", "TCP-Ports prüfen (nmap, sonst eigener Scan) – z. B. 9100 = Drucker, 3389 = Windows, 554 = Kamera",
      h("div", {}, feld("Ports", eingabe("list", s.ports.list), "kommagetrennt, Bereiche mit Bindestrich"))),
    http: quelle("http", "Webseiten lesen", "Titel und Server-Kopf der Weboberfläche auf den offenen Web-Ports (Zertifikate werden nicht geprüft)"),
    snmp: quelle("snmp", "SNMP", "sysDescr, Modell, Seriennummer, Druckername – braucht Zugangsdaten (unten)",
      h("div", { class: "raster" }, feld("Wartezeit je Gerät (s)", eingabe("timeout", s.snmp.timeout, { type: "number", step: "0.1", min: 0.3, max: 5 })))),
    netbios: quelle("netbios", "NetBIOS", "Rechnername, Domäne/Arbeitsgruppe und Rolle (Windows, Samba)"),
    mdns: quelle("mdns", "mDNS / Bonjour", "Dienste wie _ipp (Drucker), _airplay, _googlecast, _hap (HomeKit) – nur im eigenen Netzsegment",
      h("div", { class: "raster" }, feld("Lauschen (s)", eingabe("seconds", s.mdns.seconds, { type: "number", min: 3, max: 30 })))),
    ssdp: quelle("ssdp", "UPnP / SSDP", "Hersteller, Modell und Gerätetyp aus der UPnP-Beschreibung (TV, NAS, Router, Drucker)",
      h("div", { class: "raster" }, feld("Lauschen (s)", eingabe("seconds", s.ssdp.seconds, { type: "number", min: 2, max: 20 })))),
    dhcp: quelle("dhcp", "DHCP-Fingerprint (mithören)", "Lauscht auf UDP 67 und erkennt das Betriebssystem an den DHCP-Anfragen – antwortet nie. Der Container braucht dafür eine eigene IP im Netz (Unraid: br0).",
      h("p", { class: "klein-t", style: { margin: "4px 0 0" } }, "Zustand: ", marke(st.dhcp.state || "aus", st.dhcp.state === "hört mit" ? "ok" : st.dhcp.state === "nicht möglich" ? "bad" : ""),
        st.dhcp.packets ? ` · ${st.dhcp.packets} Pakete, ${st.dhcp.clients} Geräte` : "", st.dhcp.error ? h("span", { class: "leise" }, " · " + st.dhcp.error) : null)),
    switch: quelle("switch", "Switch-Tabellen (MAC → Port)", "Liest per SNMP die MAC-Tabellen (Bridge-/Q-Bridge-MIB) und LLDP-Nachbarn der erkannten Switches und ordnet jedes Gerät seinem Port zu",
      h("div", { class: "raster" }, feld("Uplink ab … MACs je Port", eingabe("uplink_macs", s.switch.uplink_macs, { type: "number", min: 2, max: 500 }), "Ports mit mehr MACs gelten als Verbindung zum nächsten Switch"))),
  };
  // SNMP-Zugangsdaten
  const creds = d.snmp.map(c => ({ ...c }));
  const credBox = h("div");
  const credZeichnen = () => leeren(credBox, creds.length ? creds.map((c, i) => {
    const v3 = c.version === "3";
    return h("div", { class: "karte", style: { padding: "10px 12px", margin: "0 0 8px" } }, h("div", { class: "raster" },
      feld("Name", eingabe("", c.name, { placeholder: "z. B. Switches", oninput: e => { c.name = e.target.value; } })),
      feld("Version", auswahl("", [["2c", "v2c"], ["1", "v1"], ["3", "v3"]], c.version, { onchange: e => { c.version = e.target.value; credZeichnen(); } })),
      feld("Port", eingabe("", c.port, { type: "number", oninput: e => { c.port = +e.target.value; } })),
      v3 ? [feld("Benutzer", eingabe("", c.user, { autocomplete: "off", oninput: e => { c.user = e.target.value; } })),
        feld("Authentifizierung", auswahl("", [["", "keine"], ["MD5", "MD5"], ["SHA", "SHA-1"], ["SHA224", "SHA-224"], ["SHA256", "SHA-256"], ["SHA384", "SHA-384"], ["SHA512", "SHA-512"]], c.auth_proto, { onchange: e => { c.auth_proto = e.target.value; } })),
        feld("Auth-Schlüssel", eingabe("", "", { type: "password", autocomplete: "new-password", placeholder: c.has_auth_key ? "•••••• (unverändert)" : "", oninput: e => { c.auth_key = e.target.value; } })),
        feld("Verschlüsselung", auswahl("", [["", "keine"], ["DES", "DES"], ["3DES", "3DES"], ["AES", "AES-128"], ["AES192", "AES-192"], ["AES256", "AES-256"]], c.priv_proto, { onchange: e => { c.priv_proto = e.target.value; } })),
        feld("Priv-Schlüssel", eingabe("", "", { type: "password", autocomplete: "new-password", placeholder: c.has_priv_key ? "•••••• (unverändert)" : "", oninput: e => { c.priv_key = e.target.value; } }))]
        : feld("Community", eingabe("", "", { type: "password", autocomplete: "new-password", placeholder: c.has_community ? "•••••• (unverändert)" : "z. B. public", oninput: e => { c.community = e.target.value; } }))),
      admin ? h("button", { class: "klein gefahr", onclick: () => { creds.splice(i, 1); credZeichnen(); } }, "Entfernen") : null);
  }) : h("p", { class: "leise" }, "Keine Zugangsdaten – SNMP fragt dann nichts ab."),
  admin ? h("button", { class: "klein", onclick: () => { creds.push({ id: "", name: "", version: "2c", port: 161 }); credZeichnen(); } }, "Zugangsdaten hinzufügen") : null);
  credZeichnen();
  const netzWahl = new Set(s.networks || []);
  const allg = h("div", {}, h("div", { class: "raster" },
    feld("Geprüft werden Adressen, die erreichbar waren in den letzten … Stunden", eingabe("seen_hours", s.seen_hours, { type: "number", min: 1 }))),
    h("div", { class: "feld" }, h("span", {}, "Netzwerke"), h("div", { class: "chips" }, d.networks.map(n => h("label", { class: "chip" + (netzWahl.has(n.id) ? " an" : "") },
      h("input", { type: "checkbox", checked: netzWahl.has(n.id), onchange: e => { e.target.checked ? netzWahl.add(n.id) : netzWahl.delete(n.id); e.target.parentNode.classList.toggle("an", e.target.checked); } }), `${n.name} (${n.cidr})`))),
      h("small", {}, "keines gewählt = alle Netzwerke")),
    haken("Vermutung bei „Nicht zugewiesen“ automatisch anpassen", s.apply_findings, "Geräte im Inventar ändert die Erkennung nie selbst – dort gibt es nur einen Vorschlag", "apply_findings").el);
  const ouiBox = h("div", { class: "raster" }, h("div", {}, haken("Herstellerliste automatisch aktualisieren", s.oui.auto, null, "auto").el),
    feld("wenn älter als … Tage", eingabe("max_age_days", s.oui.max_age_days, { type: "number", min: 0 })));
  const letzter = st.last && st.last.time ? h("p", { class: "klein-t" }, punkt(st.last.ok ? "ok" : "bad"), ` Letzter Lauf ${vorZeit(st.last.time)} (${st.last.duration} s): ${st.last.summary}`)
    : h("p", { class: "leise klein-t" }, "Seit dem Start noch kein Lauf.");
  leeren(box,
    h("div", { class: "karte" }, h("h2", {}, "Geräte-Erkennung", h("span", { class: "rechts" }, darf("operator") ? h("button", { class: "klein", onclick: async ev => {
      ev.target.disabled = true; ev.target.textContent = "Läuft …";
      try { const r = await api("POST", "/api/zeitplan/erkennung/jetzt"); hinweis(r.ergebnis, !r.ok); } catch (er) { hinweis(er.message, true); }
      quellenTab(box);
    } }, "Jetzt ausführen") : null)),
      h("p", { class: "leise klein-t", style: { marginTop: 0 } }, "Sammelt Hinweise aus vielen Quellen und schätzt daraus Gerätetyp, Betriebssystem, Hersteller und Modell (Regeln im Reiter „Regeln“). Ergebnis: Vorschlag am Gerät, Vermutung bei „Nicht zugewiesen“, Switch-Port je Gerät – und alles über die API /api/v1 für andere Programme."),
      letzter, allg),
    h("div", { class: "karte" }, h("h2", {}, "Quellen"), Object.values(q)),
    h("div", { class: "karte" }, h("h2", {}, "SNMP-Zugangsdaten"),
      h("p", { class: "leise klein-t", style: { marginTop: 0 } }, "Werden der Reihe nach probiert; die erste, die antwortet, gilt für das Gerät. Gespeichert verschlüsselt. Empfohlen: SNMPv3 mit Nur-Lese-Benutzer."), credBox),
    h("div", { class: "karte" }, h("h2", {}, "MAC-Hersteller (IEEE)", h("span", { class: "rechts" }, darf("operator") ? h("button", { class: "klein", onclick: async ev => {
      ev.target.disabled = true; ev.target.textContent = "Lädt …";
      try { const r = await api("POST", "/api/detection/oui/update"); hinweis(r.error ? r.error : `${r.entries} Hersteller geladen`, !!r.error); } catch (er) { hinweis(er.message, true); }
      quellenTab(box);
    } }, "Jetzt aktualisieren") : null)),
      h("p", { class: "klein-t", style: { marginTop: 0 } }, marke(st.oui.state || "unbekannt", st.oui.entries ? "ok" : "warn"),
        st.oui.entries ? ` ${st.oui.entries} Einträge, Stand ${datum(st.oui.updated)}` : " – bis dahin gilt die kleinere Liste von nmap.", st.oui.error ? h("span", { style: { color: "var(--bad)" } }, " " + st.oui.error) : null),
      ouiBox),
    admin ? h("div", { class: "leiste" },
      h("button", { class: "klein gefahr", onclick: async () => {
        if (!(await bestaetigen("Alle gesammelten Hinweise löschen? Sie werden beim nächsten Lauf neu gesammelt; Switch-Ports und DHCP-Fingerprints fehlen bis dahin.", "Löschen"))) return;
        const r = await versuch(() => api("DELETE", "/api/detection/hints")); hinweis(`${r.geloescht} Hinweise gelöscht`); quellenTab(box);
      } }, "Hinweise löschen"),
      h("span", { class: "rechts" }, h("button", { class: "p", onclick: async () => {
        const settings = { ...lesenForm(allg), networks: [...netzWahl], oui: lesenForm(ouiBox) };
        for (const [k, el] of Object.entries(q)) settings[k] = el.werte();
        await versuch(() => api("POST", "/api/detection/settings", { settings, snmp: creds }), "Gespeichert");
        quellenTab(box);
      } }, "Speichern"))) : null);
}

async function regelnTab(box) {
  const d = await api("GET", "/api/detection/rules");
  let filter = "";
  const liste = h("div");
  const zeichnen = () => {
    const f = filter.toLowerCase();
    const rs = d.rules.filter(r => !f || `${r.field_name} ${r.pattern} ${r.type} ${typName(r.type)} ${r.os} ${r.note}`.toLowerCase().includes(f));
    leeren(liste, tabelle([
      { t: "An", w: r => h("input", { type: "checkbox", checked: r.active, disabled: !darf("admin"), onchange: async e => {
        await versuch(() => api("PUT", `/api/detection/rules/${r.id}`, { active: e.target.checked })); r.active = e.target.checked; } }) },
      { t: "Merkmal", w: r => r.field_name, sort: r => r.field_name },
      { t: "Muster", w: r => h("span", { class: "mono klein-t", title: r.pattern, style: { display: "inline-block", maxWidth: "300px", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", verticalAlign: "middle", ...(r.valid ? {} : { color: "var(--bad)" }) } }, r.pattern) },
      { t: "Typ", w: r => r.type ? h("span", {}, typSymbol(r.type), " ", typName(r.type)) : h("span", { class: "leise" }, "–"), sort: r => typName(r.type) },
      { t: "Punkte", w: r => r.type ? (r.weight > 0 ? "+" : "") + r.weight : "", z: true, sort: r => r.weight },
      { t: "Betriebssystem", w: r => r.os },
      { t: "Hinweis", w: r => h("span", { class: "leise klein-t" }, r.note) },
      { t: "", w: r => r.builtin ? marke("Standard") : marke("eigene", "akz") },
    ], rs, { klick: darf("admin") ? r => regelDialog(d, r).then(ok => ok && regelnTab(box)) : null, sortierbar: true, klebend: false, leer: "Keine Regel passt." }));
  };
  const lv = d.levels;
  leeren(box,
    h("div", { class: "karte" }, h("h2", {}, `${d.rules.length} Regeln`, h("span", { class: "rechts" }, darf("admin") ? [
      h("button", { class: "klein", onclick: async () => {
        if (!(await bestaetigen("Standardregeln auf den Auslieferungszustand zurücksetzen? Eigene Regeln bleiben, Änderungen an Standardregeln gehen verloren.", "Zurücksetzen"))) return;
        const r = await versuch(() => api("POST", "/api/detection/rules/reset")); hinweis(`${r.rules} Standardregeln`); regelnTab(box);
      } }, "Standard zurücksetzen"),
      h("button", { class: "klein p", onclick: () => regelDialog(d, null).then(ok => ok && regelnTab(box)) }, "Neue Regel")] : null)),
      h("p", { class: "leise klein-t", style: { marginTop: 0 } }, "Jede Regel prüft ein Merkmal mit einem regulären Ausdruck (Groß-/Kleinschreibung egal). Passt sie, bekommt der Typ die Punkte; das Betriebssystem wird vorgeschlagen. Der Typ mit den meisten Punkten gewinnt: ",
        marke("sicher", "ok"), ` ab ${lv.sicher}, `, marke("wahrscheinlich", "akz"), ` ab ${lv.wahrscheinlich}, `, marke("unsicher", "warn"), " darunter. Negative Punkte sprechen gegen einen Typ."),
      h("div", { class: "leiste" }, eingabe("", "", { placeholder: "Regeln filtern …", oninput: e => { filter = e.target.value; zeichnen(); } })),
      liste));
  zeichnen();
}

async function regelDialog(d, r) {
  const f = h("div", {}, h("div", { class: "raster" },
    feld("Merkmal", auswahl("field", Object.entries(d.fields), r?.field || "hostname")),
    feld("Muster (regulärer Ausdruck)", eingabe("pattern", r?.pattern, { class: "mono", placeholder: "z. B. ^NPI[0-9A-F]{6}$" })),
    feld("Typ", auswahl("type", typOptionen("– nur Betriebssystem –"), r?.type || "")),
    feld("Punkte", eingabe("weight", r?.weight ?? 30, { type: "number", min: -100, max: 200 }), "z. B. 60 = eindeutig, 20 = Indiz, negativ = spricht dagegen"),
    feld("Betriebssystem", eingabe("os", r?.os, { placeholder: "optional, z. B. Windows" })),
    feld("Hinweis", eingabe("note", r?.note, { placeholder: "erscheint als Grund" })),
    feld("Reihenfolge", eingabe("position", r?.position ?? 5, { type: "number" }), "nur für die Anzeige")),
    haken("Aktiv", r ? r.active : true, null, "active").el);
  const ergebnis = h("div", { class: "klein-t" });
  const testen = h("button", { class: "klein", type: "button", onclick: async () => {
    const x = lesenForm(f);
    try {
      const t = await api("POST", "/api/detection/rules/test", { field: x.field, pattern: x.pattern });
      leeren(ergebnis, h("p", {}, `${t.anzahl} Treffer`), t.treffer.length ? h("ul", { style: { maxHeight: "200px", overflow: "auto", paddingLeft: "18px" } }, t.treffer.map(z =>
        h("li", {}, z.art === "geraet" ? h("a", { href: `#geraet?id=${z.id}` }, z.name) : h("span", {}, z.name || "Fund"), " ", typSymbol(z.typ), h("span", { class: "leise" }, ` – ${z.value}`)))) : null);
    } catch (e) { leeren(ergebnis, h("p", { style: { color: "var(--bad)" } }, e.message)); }
  } }, "Testen");
  const kn = [["Abbrechen", null]];
  if (r) kn.push(["Löschen", async () => {
    if (!(await bestaetigen(r.builtin ? "Standardregel löschen? Mit „Standard zurücksetzen“ kommt sie wieder." : "Regel löschen?", "Löschen"))) return false;
    return versuch(() => api("DELETE", `/api/detection/rules/${r.id}`), "Gelöscht");
  }, "gefahr"]);
  kn.push(["Speichern", () => {
    const x = lesenForm(f);
    return versuch(() => api(r ? "PUT" : "POST", r ? `/api/detection/rules/${r.id}` : "/api/detection/rules", { ...x, weight: +x.weight, position: +x.position }), "Gespeichert");
  }, "p"]);
  return dialog(r ? "Regel bearbeiten" : "Neue Regel", h("div", {}, f, h("div", { class: "leiste" }, testen, h("span", { class: "leise klein-t" }, "zeigt, bei welchen Geräten und Funden das Muster passt")), ergebnis), kn, true);
}

async function switchTab(box) {
  const d = await api("GET", "/api/detection/switches");
  if (!d.switches.length) return leeren(box, h("div", { class: "karte" }, h("h2", {}, "Keine Switch-Tabellen"),
    h("p", { class: "leise" }, "Switch-Tabellen kommen aus dem Erkennungslauf: Der Switch muss per SNMP antworten (Zugangsdaten unter „Quellen“) und als Netzwerkgerät erkannt oder im Inventar als solches eingetragen sein. Dann liest NINA seine MAC-Tabelle und LLDP-Nachbarn und ordnet jedes Gerät seinem Port zu.")));
  const geraetLink = x => x.art === "geraet" ? h("a", { href: `#geraet?id=${x.id}` }, typSymbol(x.typ), " ", x.name) : x.art === "fund" ? h("span", {}, typSymbol(x.typ), " ", x.name || x.mac, " ", marke("nicht zugewiesen", "warn")) : h("span", { class: "mono" }, x.mac);
  leeren(box, d.switches.map(sw => h("div", { class: "karte" },
    h("h2", {}, sw.device ? geraetLink(sw.device) : sw.name, h("span", { class: "rechts leise klein-t" }, `${sw.ip} · ${sw.mac_count} MACs · ${vorZeit(sw.seen)}`)),
    tabelle([
      { t: "Port", w: p => h("div", { class: "zwei-zeilen" }, h("b", {}, p.name), p.alias ? h("small", {}, p.alias) : null), sort: p => p.ifindex },
      { t: "MACs", w: p => p.macs || "", z: true, sort: p => p.macs },
      { t: "", w: p => p.uplink ? marke("Uplink", "akz") : null },
      { t: "LLDP-Nachbar", w: p => (p.lldp || []).map(n => h("div", { class: "zwei-zeilen" }, n.sys_name || n.mac || n.ip, h("small", {}, [n.ip, (n.caps || []).join(", ")].filter(Boolean).join(" · ")))) },
      { t: "Geräte", w: p => h("div", {}, p.devices.map(x => h("div", {}, geraetLink(x)))) },
    ], sw.ports.filter(p => p.macs || p.devices.length || (p.lldp || []).length), { leer: "Keine belegten Ports", sortierbar: true }))));
}
