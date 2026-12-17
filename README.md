<div align="center">

<img src="app/static/favicon.svg" width="72" alt="EVE-World Logo">

# EVE-World

**Selbst gehostetes Dashboard für EVE Online** – Piloten, Wallet, Assets, Industrie, Markt und Sternenkarte an einem Ort.

FastAPI · Jinja2 · SQLite · Docker

</div>

---

EVE-World meldet deine Charaktere über **EVE SSO** an und lädt Spieldaten live aus **ESI**, **zKillboard** und dem **Fuzzwork-SDE**. Die Oberfläche ist im „Capsuleer HUD“-Stil gestaltet: eine Seitenleiste mit Modulgruppen, jede Gruppe mit eigener Akzentfarbe.

| Gruppe | Module |
|---|---|
| 🔵 **Pilot** | Übersicht · Char-Dashboard · Charaktere · Skills |
| 🟡 **Handel & Besitz** | Wallet · Assets · Marketwatcher |
| 🟢 **Industrie** | Industry · Refinery · Reaction Browser · Planetary Industry · BPO-Bib |
| 🟣 **Universum & Flotte** | Sternenkarte · Incursions · Fitting-Tool |

## Inhalt

- [Schnellstart](#schnellstart)
- [EVE-SSO einrichten](#eve-sso-einrichten)
- [Konfiguration](#konfiguration)
- [Betrieb, Updates und Backups](#betrieb-updates-und-backups)
- [GitLab CI/CD](#gitlab-cicd)
- [Entwicklung](#entwicklung)
- [Funktionen im Detail](#funktionen-im-detail)

## Schnellstart

```bash
git clone <repo-url> eve-world && cd eve-world
cp .env.example .env       # Werte eintragen, siehe unten
docker compose up --build -d
```

Danach ist das Dashboard unter `http://localhost:8000` erreichbar. Die Module (außer der Übersicht) sind zunächst ausgeschaltet und werden unter `/admin` aktiviert.

> **Lokal ohne HTTPS testen:** in der `.env` `PUBLIC_URL=http://localhost:8000` und `COOKIE_SECURE=false` setzen.

## EVE-SSO einrichten

1. Eine EVE-Anwendung unter <https://developers.eveonline.com/applications> erstellen.
2. Als Callback exakt `PUBLIC_URL/auth/callback` eintragen.
3. Diese Scopes für die Anwendung aktivieren:
   - `esi-skills.read_skills.v1`
   - `esi-skills.read_skillqueue.v1`
   - `esi-wallet.read_character_wallet.v1`
   - `esi-assets.read_assets.v1`
   - `esi-characters.read_blueprints.v1`
   - `esi-planets.manage_planets.v1`
   - `esi-markets.structure_markets.v1`
   - `esi-universe.read_structures.v1`
4. `EVE_CLIENT_ID`, `EVE_CLIENT_SECRET` und `PUBLIC_URL` in der `.env` (oder in Dockhand) eintragen.

Scopes, die beim ersten Login nicht freigegeben wurden, können durch erneute Anmeldung mit EVE SSO nicht ergänzt werden, solange eine aktive Sitzung besteht. Abmelden und erneut anmelden; für zusätzliche Alts den vorhandenen Charakter anmelden und „Alt hinzufügen“ verwenden.

## Konfiguration

Alle Einstellungen kommen aus Umgebungsvariablen. Vorlage: [`.env.example`](.env.example).

| Variable | Pflicht | Beschreibung |
|---|---|---|
| `PUBLIC_URL` | ✅ | Öffentliche Adresse, z. B. `https://eve.example.com` |
| `EVE_CLIENT_ID` / `EVE_CLIENT_SECRET` | ✅ | Zugangsdaten der EVE-Anwendung |
| `SESSION_SECRET` | ✅ | Fester geheimer Schlüssel (`openssl rand -hex 32`). **Nie ändern**, solange Tokens gespeichert sind: er verschlüsselt sie. |
| `ADMIN_PASSWORD` | ✅ | Passwort für `/admin` – unbedingt ändern |
| `CONTACT` | ✅ | Kontaktangabe im User-Agent für ESI/zKillboard |
| `COOKIE_SECURE` | | `true` bei HTTPS (Standard), `false` für lokale HTTP-Tests |
| `APP_NAME` | | Angezeigter Name (Standard: `EVE-World`) |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | | Optionaler Admin-Login über Authentik (Redirect-URI: `PUBLIC_URL/admin/oidc/callback`) |
| `OIDC_ADMIN_GROUP` | | Nur diese Authentik-Gruppe darf in den Admin-Bereich |
| `BUILD_CONTEXT` | | Build-Quelle: `.` (Standard) oder eine Git-Adresse wie `https://gitlab.daslayertv.net/dklingsporn/Eve-Dashboard.git#main` |
| `IMAGE` | | Image-Name in `docker-compose.yml`, z. B. aus der GitLab-Registry |

## Betrieb, Updates und Backups

```bash
docker compose up --build -d      # bauen und starten
docker compose logs -f            # Logs ansehen
```

- **Direkt aus GitLab bauen (ohne lokalen Klon, z. B. in Dockhand):** `BUILD_CONTEXT=https://gitlab.daslayertv.net/dklingsporn/Eve-Dashboard.git#main` setzen. Docker lädt das Repository beim Bauen selbst; nach Änderungen in GitLab den Stack mit Image-Build neu deployen (`docker compose build --no-cache && docker compose up -d`). Ist das Projekt privat, gehört ein Deploy-Token in die Adresse: `https://<name>:<token>@gitlab.daslayertv.net/...`.
- In Dockhand nach Änderungen am Repository den Stack neu bauen bzw. mit Image-Build neu deployen.
- Bei Nutzung des fertigen Images aus der GitLab Container Registry in `docker-compose.yml` den `build:`-Block entfernen und `IMAGE=registry.gitlab.com/<gruppe>/<projekt>:latest` setzen.
- Beim Start wird automatisch eine Sicherung der Datenbank in `/data/backups` angelegt (die letzten 7 bleiben).
- Das Volume `eve-dashboard-data` enthält Datenbank, verschlüsselte Tokens, Wallet-Pläne, Preisverläufe und Daten-Caches. Es bleibt bei Neustarts erhalten und sollte regelmäßig gesichert werden. **Nicht löschen** (kein `docker compose down -v`).
- Der Container benötigt ausgehenden Internetzugriff auf EVE SSO, ESI, zKillboard und Fuzzwork (`www.fuzzwork.co.uk` für das SDE, `market.fuzzwork.co.uk` für Marktpreise).

## GitLab CI/CD

Die Pipeline in [`.gitlab-ci.yml`](.gitlab-ci.yml) hat zwei Stufen:

| Job | Wann | Was |
|---|---|---|
| `test` | jeder Push, Merge Request und Tag | installiert die Abhängigkeiten und führt `pytest` aus |
| `build-image` | Default-Branch und Tags `v*` | baut das Docker-Image und pusht es in die GitLab Container Registry |

Image-Tags: `latest` (Default-Branch), der kurze Commit-Hash und bei einem Tag `v1.2.3` zusätzlich `1.2.3`. Der Build nutzt Docker-in-Docker; auf gitlab.com funktioniert das mit den Shared Runners, eigene Runner brauchen den privileged-Modus.

Repository nach GitLab übertragen:

```bash
git remote add gitlab git@gitlab.com:<gruppe>/<projekt>.git
git push gitlab main
```

## Entwicklung

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt pytest
DATA_DIR=./data SESSION_SECRET=dev ADMIN_PASSWORD=dev COOKIE_SECURE=false PUBLIC_URL=http://localhost:8000 \
  uvicorn app.main:app --reload
python -m pytest -q
```

Projektstruktur:

```
app/
├── main.py            # Routen und Seitenlogik (FastAPI)
├── services/          # ESI-, SDE-, Markt- und Berechnungslogik, SQLite-Speicher
├── static/            # style.css (Design-System) und favicon.svg
└── templates/         # Jinja2-Seiten; base.html enthält Layout und Seitenleiste
tests/                 # unittest/pytest-Tests
```

**Design:** Farben, Abstände und Bausteine (`.panel`, `.pi-terminal`, Buttons, Tabellen, Charakterkacheln) stehen zentral in `app/static/style.css`. Jede Modulgruppe setzt über `body[data-accent]` ihre Akzentfarbe; seitenspezifisches CSS in den Templates verwendet `var(--accent)` bzw. `rgb(var(--accent-rgb) / …)` und passt sich dadurch automatisch an. Icons liegen als Jinja-Makros in `templates/_icons.html`.

## Funktionen im Detail

- **Übersicht:** Vollbreite Space-Oberfläche mit EVE-/Lokalzeit, Pilotenkarten (Wallet, aktueller Skill, Corporation) und Killfeed.
- **Sternenkarte:** Eigene interaktive 2D-Karte mit Regionen-, Sicherheits-, Killmail- und Incursion-Filtern; Systemdaten und Sprungverbindungen kommen aus dem EVE-SDE/Fuzzwork-Cache. DOTLAN wird als externe Referenz verlinkt, dessen Kartengrafiken werden nicht kopiert.
- **Charaktere:** EVE-SSO, Main-/Alt-Verwaltung, Charakter-, Corporation- und Allianzprofil.
- **Skills:** trainierte Skills, Skillpunkte und Skill-Warteschlange.
- **Char-Dashboard:** Charakterkarten mit persönlichem ESI-Kontostand und Skill-Warteschlange im PI-Terminal-Stil. Jeder Charakter benötigt für seinen Kontostand den Wallet-Scope.
- **Wallet:** Kontostand, Journal, Transaktionen und manuelle Verteilungsplanung im PI-Terminal-Stil; Charakterwechsel über Kacheln.
- **Assets:** Gegenstände und Schiffe des ausgewählten Charakters mit Standortfilter, Namenssuche und Vergleich der niedrigsten Verkaufsorders in Jita und einem konfigurierten Heimatmarkt. Die Seite verwendet PI-Terminal-Styling und Charakterkacheln. Blueprint-Originale (BPO) werden von Kopien (BPC) unterschieden; für BPC wird kein Marktpreis angezeigt. Inhalte in Schiffen/Containern erscheinen am äußeren Standort; unbekannte Standorte zeigen ihre ESI-ID.
- **BPO-Bib:** Eigene BPOs/BPCs nach SDE-Gruppen mit Materialeffizienz (ME), Zeiteffizienz (TE), BPC-Runs und Ort inklusive benannter Container (mit `esi-assets.read_assets.v1`). Die Seite verwendet PI-Terminal-Styling und Charakterkacheln. Einzelne Blueprints können für andere Dashboard-Spieler freigegeben werden; die freigegebene Liste zeigt den EVE-Charakter als Ingame-Ansprechpartner, aber keine privaten Standorte.
- **Marketwatcher:** mehrere Itemlisten, EFT-Fitting-Import, Preise an NPC-Stationen oder Structures und Preisverlauf.
- **Fitting-Tool:** Schiffe, Module und Ladungen in der verschachtelten EVE-Marktgruppen-Struktur (z. B. Ship Equipment › Propulsion Modules › Afterburners) auswählen und Module per Klick oder Drag-and-Drop auf einzelne High-, Mid-, Low-, Rig- und Subsystem-Slots setzen. Die Ansicht zeigt die Rumpf-Slotanzahl, CPU/Powergrid und weitere ESI-Basiswerte einschließlich Basisresistenzen; Fleet Comps mit Mengen sowie EFT-Fitting- und Fleet-JSON-Import/-Export bleiben verfügbar. Optional zeigt der Katalog nur Module, die zum gewählten Rumpf passen (Slotart, Turret-/Launcher-Hardpoints, Rig-Größe, Rumpfbeschränkungen sowie CPU/Powergrid). Marktgruppennamen stammen aus dem englischen SDE. Skills, Modulboni, DPS und Stabilität werden nicht simuliert.
- **Industry:** Materialbedarf, optionale Komponentenfertigung, Charakter-Assetbestand, Produktionszeiten und Kostenschätzung im PI-Terminal-Stil mit Charakterauswahl über Kacheln.
- **Refinery:** Per Copy & Paste Erze, Eis und andere aufbereitbare Gegenstände mit frei einstellbarer Gesamtausbeute anhand der SDE-Losgrößen und Recyclingmengen in Mineralien bzw. andere Produkte umrechnen. Zeigt Restmengen und Jita-4-4-Kauf-/Verkaufspreise für Eingang und Ergebnis; Gebühren, Steuern, Ordervolumen und Transport sind nicht enthalten. Die englischen Gegenstandsnamen und die effektive Ausbeute aus dem Spiel verwenden; die Ergebnisse sind Schätzungen.
- **Reaction Browser:** Berechnet mit einem Klick die Profitabilität aller veröffentlichten Reaktionsformeln aus dem SDE an einem wählbaren Handelsknoten (Jita, Amarr, Dodixie, Rens, Hek). Einstellbar sind Läufe, Einkauf und Verkauf über Sell- oder Buy-Orders, Material-Bonus der Rigs, Systemkostenindex, Anlagensteuer und Reactions-Skill. Die Tabelle zeigt Materialkosten, Verkaufswert, Jobkosten, 4 % SCC-Zuschlag, Gewinn, Gewinn pro Stück, Marge und Gewinn pro Stunde; sie lässt sich nach Name, Kategorie (Composite/Biochemical/Hybrid) und Stufe (einfach oder aus anderen Reaktionen) filtern und per Klick auf die Spalten sortieren. Preise kommen gebündelt aus den Fuzzwork-Marktaggregaten (10 Minuten zwischengespeichert, Rückfall auf ESI). Maklergebühren, Verkaufssteuer, Ordervolumen, Transport und Zeitboni der Structure sind nicht enthalten.
- **Planetary Industry:** PI-Ketten mit wählbarer Einkaufsstufe, Zykluszeiten und Preisvergleich je Standort. Reiter „Kolonien“ zeigt als PI-Terminal die echten Kolonien des Charakters (Extraktor-Restzeiten, Fabriken, Status grün/gelb/rot) und benötigt `esi-planets.manage_planets.v1` (erneute EVE-SSO-Anmeldung nötig).
- **Incursions:** aktuelle Incursion-Daten aus ESI.
- **Administration:** Passwort- oder optionaler Authentik-OIDC-Login, Module, Standorte und Startseiten-Einstellungen.

Die Module (außer Dashboard) sind zunächst deaktiviert und können unter `/admin` eingeschaltet werden. Zusätzlich lassen sich unter `/admin` → „Spieler-Freigaben“ einzelne Module für einzelne Spieler freigeben. Industrie-Berechnungen berücksichtigen die eingegebenen Boni, die Zeit-Skills des Charakters (Industry, Advanced Industry, Reactions; wahlweise alle Level 5 oder keine) und optional die T2-Erfindung (Wahrscheinlichkeit aus Skills, Datacores, Decryptor, Auftragskosten, erwartete Versuche). Nicht eingerechnet: Blueprint-Kopierzeit/-kosten. Decryptor-Werte und Erfindungs-Auftragskosten sind Näherungen und sollten gegen das Spiel geprüft werden. Preise und externe Daten hängen von der Erreichbarkeit und den Berechtigungen der jeweiligen ESI-Endpunkte ab. ESI-/SDE-Daten konnten nicht in jeder Umgebung live geprüft werden.

Für Assets benötigt jeder gewählte Charakter `esi-assets.read_assets.v1`. Heimatmärkte werden unter `/admin` → Standorte eingerichtet. Für Structure-Namen benötigt der Asset-Charakter `esi-universe.read_structures.v1` und Zugriff auf die Structure; für deren Markt benötigt der am Standort konfigurierte Charakter `esi-markets.structure_markets.v1`. Fehlende Namen oder Zugriffe werden mit der von ESI gelieferten Standort-ID angezeigt. Der Vergleich nutzt die niedrigste Verkaufsorder am jeweiligen Standort; fehlende Orders oder Fehler sind keine Nullpreise. Marktpreise werden nur für die 20 sichtbaren Positionen geladen.

Die BPO-Bib benötigt `esi-characters.read_blueprints.v1` für den ausgewählten Charakter. Sie liest Blueprint-Typ, ME, TE und Runs aus EVE's eigenem Blueprint-Endpunkt. Für bestehende Charaktere muss der Scope über eine erneute EVE-SSO-Anmeldung ergänzt werden. Freigaben sind für alle angemeldeten Spieler sichtbar und enthalten nur Blueprint-Typ, ME/TE/Runs sowie den Namen des freigebenden Charakters; sie teilen keine Tokens oder weiteren Asset-Daten. Der Bestand und Freigabestatus werden beim Öffnen bzw. Freigeben mit ESI synchronisiert; nicht mehr vorhandene Blueprints werden aus der Bibliothek entfernt. Die Datenbank muss dauerhaft erhalten bleiben.
