"""
Lokaler Test der Deck-Grafik – ohne Discord.

Aufruf:
    python test_deck.py 5
    python test_deck.py 5 --kind deck
    python test_deck.py https://de.marvelcdb.com/decklist/view/5/spider-man
    python test_deck.py 5 --no-open           # nur speichern, nicht öffnen
    python test_deck.py 5 -o mein_deck.jpg    # eigener Dateiname
    python test_deck.py 5 --heldenset         # Signaturkarten mit anzeigen
    python test_deck.py 5 --en                # englische Bilder/Beschriftung

Lädt die Karten von mc.yl.gs, holt das Deck von MarvelCDB, rendert dieselbe
Grafik wie der Bot (deck_image.render_deck_image), speichert sie als
deck_<id>.jpg und öffnet sie mit dem Standard-Bildbetrachter.
"""
import argparse
import asyncio
import io
import os
import re
import sys

from deck_formatter import fetch_deck, index_cards
from http_client import new_session
from deck_image import load_en_images, render_deck_image

# Windows-Terminals nutzen oft CP1252 – UTF-8 für Umlaute erzwingen
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

CARDS_API_URL = "https://mc.yl.gs/api/public/cards/?encounter=1"


def _parse_id(raw: str) -> tuple[str, str | None]:
    """Akzeptiert eine reine Deck-ID oder eine marvelcdb-URL und liefert
    (id, kind). `kind` ('deck'/'decklist') stammt aus der URL, sonst None."""
    m = re.search(r"/(deck|decklist)/view/(\d+)", raw)
    if m:
        return m.group(2), m.group(1)
    return raw.strip(), None


async def main() -> None:
    ap = argparse.ArgumentParser(description="Deck-Grafik lokal rendern.")
    ap.add_argument("deck", help="Deck-ID oder marvelcdb-URL")
    ap.add_argument("--kind", choices=["deck", "decklist"],
                    help="Bevorzugte Art (Standard: automatisch probieren)")
    ap.add_argument("-o", "--out", help="Ziel-Dateiname (Standard: deck_<id>.png)")
    ap.add_argument("--no-open", action="store_true",
                    help="Bild nur speichern, nicht automatisch öffnen")
    ap.add_argument("--heldenset", action="store_true",
                    help="Karten des Heldensets (Signaturkarten) mit anzeigen")
    ap.add_argument("--en", action="store_true",
                    help="Englische Kartenbilder und Beschriftung")
    args = ap.parse_args()

    deck_id, url_kind = _parse_id(args.deck)
    kind = args.kind or url_kind

    async with new_session() as session:
        print("Lade Karten von mc.yl.gs …")
        async with session.get(CARDS_API_URL) as resp:
            resp.raise_for_status()
            cards = await resp.json(content_type=None)
        cards_by_code = index_cards(cards)
        print(f"{len(cards_by_code)} Karten geladen.")

        print(f"Lade Deck {deck_id} …")
        deck = await fetch_deck(session, deck_id, kind)
        if deck is None:
            print(f"Deck {deck_id} nicht gefunden oder nicht öffentlich.")
            return
        print(f"Deck: {deck.get('name')} – Held {deck.get('hero_name')}")

        en_images = None
        if args.en:
            print("Lade englische Bild-URLs von marvelcdb.com …")
            en_images = await load_en_images(session)
            print(f"{len(en_images)} englische Bilder bekannt.")

        print("Rendere Grafik …")
        image = await render_deck_image(
            deck, cards_by_code, session,
            include_hero_set=args.heldenset,
            lang="en" if args.en else "de",
            en_images=en_images,
        )

    if not image:
        print("Konnte keine Grafik erzeugen (Pillow fehlt oder keine Karten im Deck).")
        return

    out = args.out or f"deck_{deck_id}.jpg"
    with open(out, "wb") as f:
        f.write(image)
    print(f"Gespeichert: {out} ({len(image):,} Bytes)")

    if not args.no_open:
        try:
            os.startfile(out)  # type: ignore[attr-defined]  # nur Windows
        except (AttributeError, OSError):
            print("(Automatisches Öffnen nicht möglich – Datei bitte manuell öffnen.)")


if __name__ == "__main__":
    asyncio.run(main())
