# demarvelcdb

Ein Discord-Bot, der Karten, Decks und Regeln rund um *Marvel Champions LCG* in **deutscher Sprache** im Chat anzeigt. Datenbasis ist der deutsche [MarvelCDB](https://de.marvelcdb.com/), ergänzt um Errata und eigene Übersetzungs-Overlays für Begegnungskarten.

## Features

- **Kartensuche** über `[[Kartenname]]` direkt im Chat
  - Eindeutiger Treffer → sofortige Anzeige als formatiertes Embed
  - Mehrere Treffer → interaktives Auswahlmenü (seitenweise, bis zu 20 pro Seite)
  - Keine direkten Treffer → unscharfe Suche („ähnlichste Karten")
  - Mehrere `[[…]]` in einer Nachricht werden gemeinsam aufgelöst
- **Karten-Buttons** je nach Karte:
  - **Sprache umschalten** (Deutsch ↔ englisches Original)
  - **Errata anzeigen** (offizielle Korrekturen)
  - **Karte umdrehen** bei mehrseitigen Karten
  - **Buttons ausblenden**
- **Deck-Anzeige**
  - `[[deck:12345]]` → Deck wird direkt im Kanal gepostet
  - Ein geposteter MarvelCDB-Deck-Link (`…/deck/view/12345`) → Bot fragt per Button nach, ob das Deck angezeigt werden soll
  - Ausgabe: Übersichts-Embed (Held, Aspekt, Format, Kartenzahl) + **Deck-Grafik** – der Held oben, darunter die Karten als Bilder, nach Typ gruppiert und mehrfach vorhandene Karten gefächert gestapelt (Fallback auf eine Textliste, falls die Grafik nicht erzeugt werden kann)
- **Regel-Nachschlag** über `[(Begriff)]` aus dem deutschen Referenzhandbuch (v1.7)
- **Karten-Cache** pro Bot-Session (kein wiederholtes API-Laden)

## Bedienung

Im Discord-Channel:

```
[[Tigra]]                     → einzelne Karte
[[Nick Fury]] [[Rat]]         → mehrere Karten auf einmal
[[deck:38123]]                → Deck direkt anzeigen
https://de.marvelcdb.com/deck/view/38123   → Deck nach Rückfrage anzeigen
[(Bedrohung)]                 → Regel nachschlagen
```

Auswahlmenüs und Karten-Buttons sind jeweils nur für die suchende Person bedienbar (Timeout: 60–120 Sekunden).

## Voraussetzungen

- Python 3.11+
- Ein Discord-Bot-Token ([Discord Developer Portal](https://discord.com/developers/applications)) mit aktiviertem **Message Content Intent**

## Installation

```bash
git clone https://github.com/TomBuZi/demarvelcdb.git
cd demarvelcdb
pip install -r requirements.txt
cp .env.example .env
# .env bearbeiten und DISCORD_TOKEN eintragen
```

## Starten

```bash
python bot.py
```

## Projektstruktur

```
bot.py                  # Bot-Einstiegspunkt, Karten-Cache, Daten-Laden inkl. Overlays
cogs/marvel.py          # Discord-Cog: Trigger-Erkennung, Such-/Deck-/Regel-Logik, UI-Views
card_formatter.py       # Embed-Formatierung und Suche für einzelne Karten
deck_formatter.py       # Deck laden und als Übersichts-/Listen-Embed aufbereiten
deck_image.py           # Deck als PNG-Grafik rendern (Pillow)
rulebook_search.py      # Suche im Referenzhandbuch
errata.json             # Errata-Patches (deutsche Felder)
translations_local/     # Eigene DE-Übersetzungs-Overlays für Begegnungskarten
```

## Datenquellen

- **Spielerkarten:** öffentliche API von [de.marvelcdb.com](https://de.marvelcdb.com/api/public/cards/)
- **Begegnungskarten:** englische Originale aus [zzorba/marvelsdb-json-data](https://github.com/zzorba/marvelsdb-json-data), überlagert mit deutschen Übersetzungen (GitHub + lokale Overlays in `translations_local/`)
- **Regeln:** deutsches Referenzhandbuch v1.7 (Asmodee)
