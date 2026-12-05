# NINA in mehreren VLANs (eigene Schnittstelle je Netz)

Ohne eigene Adresse in einem Netz kann NINA dort nur über die OPNsense hinweg pingen:
keine MAC-Adressen, und Geräte, die weder auf Ping noch auf TCP antworten, bleiben unsichtbar.
Hängt der Container dagegen **direkt in jedem VLAN**, fragt der Scan dort per **ARP** – darauf
antwortet jedes Gerät, auch mit Firewall. Dazu kommen MAC-Adresse und Hersteller, Wake-on-LAN als
echter Broadcast im richtigen VLAN und DHCP-/mDNS-Erkennung für alle Netze.

NINA erkennt die Schnittstellen selbst: unter **Netzwerke** steht bei jedem Netz
„direkt (L2) · eth1 · <IP>“ oder „geroutet“. Scan (`nmap -e <Schnittstelle>`) und
Wake-on-LAN (Broadcast an diese Schnittstelle gebunden) nutzen automatisch die passende.

Platzhalter unten: `<VLAN_ID>` (z. B. 20), `<NETZ_VLAN>` (z. B. 192.168.20.0/24),
`<GATEWAY_VLAN>` (OPNsense im VLAN), `<IP_NINA_VLAN>` (freie, feste Adresse für NINA im VLAN),
`<IP_NINA_HAUPT>` (Adresse von NINA im Hauptnetz).

## 1. Switch

Der Port, an dem der Unraid-Server hängt, muss die VLANs **tagged** führen (Trunk).
Das Hauptnetz bleibt wie bisher (meist untagged).

## 2. Unraid: VLAN-Schnittstelle anlegen

*Einstellungen › Netzwerkeinstellungen* (Array/Docker dafür ggf. kurz stoppen):

1. Bei `eth0` (bzw. `bond0`) **VLANs aktivieren: Ja**.
2. **VLAN hinzufügen** → Nummer `<VLAN_ID>`.
3. **IPv4-Adresszuweisung: Keine** – der Server selbst braucht im VLAN keine Adresse,
   nur die Container.
4. Übernehmen. Es entsteht `br0.<VLAN_ID>` (ohne Bridging: `eth0.<VLAN_ID>`).

Für jedes weitere VLAN wiederholen.

## 3. Unraid: Docker-Netz für das VLAN

*Einstellungen › Docker* (Docker stoppen, **Erweiterte Ansicht**):

- Unter „IPv4 custom network on interface br0.<VLAN_ID>“ das Häkchen setzen,
  **Subnetz** `<NETZ_VLAN>`, **Gateway** `<GATEWAY_VLAN>`.
- DHCP-Pool: leer lassen oder einen Bereich, den die OPNsense **nicht** vergibt.
- Docker wieder starten. Prüfen im Terminal:

```sh
docker network ls          # br0.<VLAN_ID> muss auftauchen
```

## 4. NINA zusätzlich in die VLANs hängen

Der Container bleibt mit seiner Hauptadresse in `br0`. Weitere Netze kommen über das Feld
**Post Arguments** in der Container-Vorlage (Erweiterte Ansicht) – Unraid führt das bei jedem
Neuanlegen des Containers (Update, Bearbeiten) mit aus:

```sh
&& docker network connect --ip <IP_NINA_VLAN> br0.<VLAN_ID> nina
```

Mehrere VLANs einfach aneinanderhängen:

```sh
&& docker network connect --ip <IP_NINA_VLAN_A> br0.<VLAN_A> nina && docker network connect --ip <IP_NINA_VLAN_B> br0.<VLAN_B> nina
```

`nina` ist der Container-Name aus der Vorlage. Die Verbindungen bleiben bei Neustarts erhalten;
nach einem Update legt Unraid den Container neu an und führt die Post Arguments wieder aus.

**Alternative**, falls Post Arguments bei dir nicht greifen: Plugin *User Scripts*, Skript
„beim Start des Arrays“ (kurz warten, bis der Container läuft):

```sh
#!/bin/bash
sleep 60
docker network connect --ip <IP_NINA_VLAN> br0.<VLAN_ID> nina 2>/dev/null
```

Prüfen:

```sh
docker exec nina ip -o -4 addr show
```

Erwartet: `eth0` mit `<IP_NINA_HAUPT>` und je VLAN eine weitere Schnittstelle (`eth1`, `eth2` …).

## 5. Oberfläche nur im Hauptnetz

Mit einer Adresse in jedem VLAN wäre die NINA-Oberfläche sonst auch aus IoT- oder Gästenetzen
erreichbar – an der OPNsense vorbei. Deshalb in der Vorlage setzen:

| Variable | Wert |
| --- | --- |
| `NINA_WEB_ADRESSEN` | `<IP_NINA_HAUPT>` |

Dann antwortet die Oberfläche/API nur auf der Hauptadresse (und intern auf 127.0.0.1);
auf den VLAN-Adressen kommt `403`. Scans, Wake-on-LAN und DHCP-Mithören laufen trotzdem in allen Netzen.

## 6. In NINA

- **Netzwerke**: je VLAN einen Eintrag mit `<NETZ_VLAN>` (der Vorschlag kommt aus den
  Container-Schnittstellen). Spalte „Erreichbar“ zeigt jetzt „direkt (L2) · eth1 · …“.
- **Scan-Methode**: „auto“ – nmap fragt per ARP über die passende Schnittstelle.
- **Wake-on-LAN-Weg**: „Automatisch“ nimmt bei direkten Netzen den Container; die OPNsense
  wird für diese Netze nicht mehr gebraucht.

## Hinweise

- Unraid nutzt dafür macvlan bzw. ipvlan: der **Unraid-Server selbst** kann den Container über
  diese VLAN-Adressen nicht erreichen (normal, betrifft nur Server ↔ Container).
- Bei **ipvlan** haben alle Container dieselbe MAC wie der Server. Für ARP-Scan und WoL spielt das
  keine Rolle; manche Switches mit Port-Security mögen es nicht.
- Die OPNsense-Regeln zwischen den VLANs bleiben unverändert – NINA umgeht sie nicht für andere,
  sondern ist schlicht selbst in jedem Netz Teilnehmer. Darum Punkt 5 nicht vergessen.
