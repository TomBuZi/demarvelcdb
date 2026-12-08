"""Erzeugt eine Deck-Übersichtsgrafik (PNG) für ein Marvel-Champions-Deck.

Portiert aus dem Stand-alone-Tool `marvelcdb_deckpic`, hier aber an den Bot
angepasst:

- Deutsche Bilder kommen von mc.yl.gs, englische von marvelcdb.com.
- Optionen: Heldenset-Karten ein-/ausblenden, Deutsch/Englisch.
- Die Kartendaten werden NICHT erneut geladen, sondern aus dem vorhandenen
  Karten-Cache des Bots (`cards_by_code`) gezogen.
- Bild-Downloads laufen asynchron über die bestehende aiohttp-Session; das
  eigentliche Rendern (Pillow, CPU-gebunden) läuft in einem Thread.

Einstiegspunkt: `await render_deck_image(deck, cards_by_code, session)`.
Liefert PNG-Bytes oder `None`, wenn keine Grafik erzeugt werden konnte
(der Aufrufer fällt dann auf die Text-Liste zurück).
"""

import asyncio
import io
import json
import logging
from html.parser import HTMLParser
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL_OK = True
except ImportError:  # Pillow nicht installiert (z. B. fehlt im Deploy)
    Image = ImageDraw = ImageFont = None  # type: ignore
    _PIL_OK = False

from card_formatter import TYPE_LABELS, TYPE_LABELS_EN, card_image_url, english_card
from deck_formatter import deck_card_count

log = logging.getLogger(__name__)

# Deutsche Kartenbilder (WebP) kommen von mc.yl.gs. Eigener Cache-Ordner, damit
# keine alten marvelcdb-PNGs aus `cache/img` weiterverwendet werden.
CACHE_DIR = Path(__file__).parent / "cache" / "img-yl"
# Englische Kartenbilder kommen von marvelcdb.com (mc.yl.gs hat nur deutsche).
CACHE_DIR_EN = Path(__file__).parent / "cache" / "img-en"
EN_CARDS_API_URL = "https://marvelcdb.com/api/public/cards/"
EN_IMAGE_BASE = "https://marvelcdb.com"

# Gebündelte Schriften (DejaVu, frei weiterverteilbar) als garantierter
# Fallback. Auf dem Deploy-Server (Linux) sind weder Segoe noch Arial
# vorhanden; ohne diese Dateien fiele PIL auf load_default() zurück, das
# Umlaute nicht korrekt darstellt.
FONTS_DIR = Path(__file__).parent / "fonts"
_BUNDLED = {
    "regular":    "DejaVuSans.ttf",
    "bold":       "DejaVuSans-Bold.ttf",
    "italic":     "DejaVuSans-Oblique.ttf",
    "bolditalic": "DejaVuSans-BoldOblique.ttf",
}

# Layout-Konstanten. SCALE skaliert das gesamte Rendering proportional: Die
# Kartenbilder liegen nativ bei ~300px Breite, wurden bisher aber auf 196px
# heruntergerechnet – dabei wird der eingebrannte Kartentext unscharf und beim
# Reinzoomen unleserlich. Mit SCALE 1.5 rendern die Karten in nativer Auflösung
# (≈294px), das Bild wird größer und der Text bleibt beim Zoomen scharf.
SCALE = 1.5
CARD_W = round(196 * SCALE)
CARD_H = round(CARD_W / 0.717)          # Seitenverhältnis MC-Karte
IDENT_W = CARD_W          # Identitätskarten (Held/Alter Ego) im Kopfblock
IDENT_H = CARD_H
IDENT_GAP = round(12 * SCALE)   # Abstand Kopftext → Identitätskartenreihe
GAP_X = round(13 * SCALE)
GAP_Y = round(16 * SCALE)
MARGIN = round(26 * SCALE)
INNER_COLS = 3       # max. Karten pro Zeile innerhalb einer Sektion
MACRO_GAP = round(30 * SCALE)   # Abstand zwischen den Sektionsspalten
BLOCK_GAP = round(32 * SCALE)   # vertikaler Abstand zwischen Sektionsblöcken (Platz für Rahmen)
FRAME_PAD = round(11 * SCALE)   # Innenabstand des Kategorie-Rahmens
FRAME_RADIUS = round(16 * SCALE)
SECTION_HEADER_H = round(30 * SCALE)
AUTO_MAX_COLS = 3       # bei Auto-Layout maximal getestete Sektionsspalten
TARGET_ASPECT = 1.45    # Ziel-Seitenverhältnis (Breite/Höhe) für Auto-Layout
FG = (236, 236, 238)

# Reihenfolge der Kartentypen im Raster (Nebenpläne ans Ende)
TYPE_ORDER = ["ally", "event", "support", "upgrade", "resource", "player_side_scheme"]

# Sektions-Überschriften (deutsche Plurale; sonst Fallback auf TYPE_LABELS)
TYPE_HEADERS = {
    "ally":               "Verbündete",
    "event":              "Ereignisse",
    "support":            "Unterstützung",
    "upgrade":            "Upgrades",
    "resource":           "Ressourcen",
    "player_side_scheme": "Nebenpläne",
}
TYPE_HEADERS_EN = {
    "ally":               "Allies",
    "event":              "Events",
    "support":            "Supports",
    "upgrade":            "Upgrades",
    "resource":           "Resources",
    "player_side_scheme": "Side Schemes",
}

# Karten, die im Querformat gedruckt sind (Bild ist breiter als hoch).
LANDSCAPE_TYPES = {"player_side_scheme", "side_scheme", "main_scheme"}

# Breite eines Sektionsblocks = drei Hochformat-Karten nebeneinander. Dient als
# Bezugsgröße für die Innenspalten (auch bei Querformat-Karten).
BLOCK_W = INNER_COLS * CARD_W + (INNER_COLS - 1) * GAP_X


def _card_size(type_code: str) -> tuple[int, int]:
    """Render-Maße (Breite, Höhe) je Kartentyp. Querformat-Karten werden um
    90° gedreht (Bildquelle ist bereits quer), also Breite/Höhe getauscht."""
    if type_code in LANDSCAPE_TYPES:
        return CARD_H, CARD_W
    return CARD_W, CARD_H

_ASPECT_LABELS_DE = {
    "aggression": "Aggression",
    "justice":    "Gerechtigkeit",
    "leadership": "Führung",
    "protection": "Schutz",
    "basic":      "Basis",
}
_ASPECT_LABELS_EN = {
    "aggression": "Aggression",
    "justice":    "Justice",
    "leadership": "Leadership",
    "protection": "Protection",
    "basic":      "Basic",
}

# Ressourcen: Feldname -> (Buchstabe, Farbe)
RESOURCE_STYLE = {
    "resource_physical": ("P", (188, 92, 40)),
    "resource_mental":   ("M", (60, 110, 190)),
    "resource_energy":   ("E", (210, 165, 35)),
    "resource_wild":     ("W", (60, 150, 70)),
}

# Aspekt-/Fraktionsfarben (Rahmen, dunkler Akzent) für Platzhalterkarten
FACTION_COLORS = {
    "justice":    ((212, 175, 55),  (120, 95, 12)),
    "aggression": ((178, 46, 38),   (104, 22, 16)),
    "leadership": ((42, 86, 158),   (20, 45, 96)),
    "protection": ((46, 138, 86),   (20, 80, 48)),
    "basic":      ((150, 150, 156), (88, 88, 94)),
    "hero":       ((96, 116, 170),  (48, 62, 110)),
}


# --------------------------------------------------------------------------- #
# Bild-Beschaffung (async)
# --------------------------------------------------------------------------- #

def _cache_path(code: str, lang: str = "de") -> Path:
    if lang == "en":
        return CACHE_DIR_EN / f"{code}.img"   # PNG oder JPG – Pillow erkennt's
    return CACHE_DIR / f"{code}.webp"


async def load_en_images(session) -> dict[str, str]:
    """Code → absolute URL des englischen Kartenbilds (marvelcdb.com).
    Ein Request auf die englische MarvelCDB-API; Spielerkarten genügen, weil
    Decks nur aus Spielerkarten bestehen. Fehler → leeres Dict (die Grafik
    zeichnet dann Platzhalter)."""
    try:
        async with session.get(EN_CARDS_API_URL) as resp:
            resp.raise_for_status()
            cards = await resp.json(content_type=None)
    except Exception as e:  # noqa: BLE001
        log.warning("Englische Kartenbilder nicht ladbar: %s", e)
        return {}
    return {c["code"]: EN_IMAGE_BASE + c["imagesrc"] for c in cards if c.get("imagesrc")}


def en_image_url(card: dict, en_images: dict[str, str]) -> str | None:
    """Englisches Bild einer Karte. Fällt auf den MarvelCDB-Code (bei
    abweichender Codierung) und auf die Originalkarte (bei Nachdrucken) zurück."""
    for key in (card.get("code"), card.get("marvelcdb_code"), card.get("duplicate_of_code")):
        if key and key in en_images:
            return en_images[key]
    return None


async def _ensure_images(session, items: list[tuple[str, str | None]], lang: str = "de") -> None:
    """Lädt fehlende Kartenbilder in den Disk-Cache. Jedes Bild wird nur
    einmal geladen; max. 4 Downloads parallel, um die Server zu schonen."""
    (CACHE_DIR_EN if lang == "en" else CACHE_DIR).mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(4)

    async def one(code: str, url: str | None):
        if not url:
            return
        path = _cache_path(code, lang)
        if path.exists():
            return
        async with sem:
            try:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return
                    data = await resp.read()
                path.write_bytes(data)
            except Exception as e:  # noqa: BLE001
                log.debug("Bild für %s nicht ladbar: %s", code, e)

    await asyncio.gather(*(one(code, url) for code, url in items))


# --------------------------------------------------------------------------- #
# Kartenauswahl / Gruppierung
# --------------------------------------------------------------------------- #

def filter_cards(slots: dict, db: dict, hide_set: str | None = None) -> list[tuple[dict, int]]:
    """Liefert (card, qty) der Deckkarten fürs Raster. Mit `hide_set` (dem
    `card_set_code` des Helden) werden die Karten des Heldensets
    (Signaturkarten) weggelassen, sonst sind sie dabei. Die Identitätskarten
    (Held/Alter Ego) selbst stehen nicht in den Slots und werden separat im
    Kopfblock gezeigt; zur Sicherheit werden ihre Typen hier trotzdem
    ausgeschlossen."""
    result = []
    for code, qty in slots.items():
        card = db.get(code)
        if card is None:
            continue
        if card.get("type_code") in ("hero", "alter_ego"):
            continue  # gehört in den Identitäts-Kopfblock, nicht ins Raster
        if hide_set and card.get("card_set_code") == hide_set:
            continue  # Signaturkarte des Helden, ausgeblendet
        result.append((card, qty))
    return result


def _localize(card: dict, lang: str) -> dict:
    """Englische Variante einer Karte für die Grafik (Name, Text, Merkmale aus
    `real_*`, Typbezeichnung englisch). Der Code bleibt gleich."""
    if lang != "en":
        return card
    en = english_card(card)
    tc = en.get("type_code", "")
    en["type_name"] = TYPE_LABELS_EN.get(tc) or en.get("type_name", "")
    return en


def identity_cards(hero_card: dict, db: dict) -> list[dict]:
    """Alle Helden- und Alter-Ego-Seiten aus dem Set des Helden, sortiert:
    Heldenseite(n) zuerst (nach Code), dann Alter Ego.

    Normalfall: Held (…a) + Alter Ego (…b) = 2 Karten. Ant-Man, Wasp und Angel
    besitzen zwei Heldenformen (…a und …c) → 3 Karten. Die Auswahl erfolgt über
    `card_set_code`, damit keine Namen hartkodiert werden müssen."""
    hero_set = hero_card.get("card_set_code")
    ids = []
    seen = set()  # `db` kann Alias-Einträge (marvelcdb_code) enthalten
    if hero_set:
        for card in db.values():
            if (card.get("card_set_code") == hero_set
                    and card.get("type_code") in ("hero", "alter_ego")
                    and card.get("code") not in seen):
                seen.add(card.get("code"))
                ids.append(card)
    if not ids:
        ids = [hero_card]
    type_rank = {"hero": 0, "alter_ego": 1}
    ids.sort(key=lambda c: (type_rank.get(c.get("type_code"), 9), c.get("code", "")))
    return ids


def _kartenart_rank(card: dict) -> int:
    """Sortierrang der Kartenart innerhalb einer Kategorie: Held (Signatur) →
    Aspekt → Basis."""
    faction = card.get("faction_code")
    if faction == "hero":
        return 0
    if faction == "basic":
        return 2
    return 1  # Aspekt (Aggression/Gerechtigkeit/Führung/Schutz)


def group_sort(cards: list[tuple[dict, int]]) -> list[tuple[dict, int]]:
    """Sortiert nach Kartentyp (Kategorie), darin nach Kartenart
    (Held → Aspekt → Basis) und schließlich alphabetisch."""
    def type_key(tc):
        return TYPE_ORDER.index(tc) if tc in TYPE_ORDER else len(TYPE_ORDER)

    return sorted(
        cards,
        key=lambda cq: (type_key(cq[0].get("type_code", "")),
                        _kartenart_rank(cq[0]),
                        cq[0].get("name", "").lower()),
    )


# --------------------------------------------------------------------------- #
# Schriften
# --------------------------------------------------------------------------- #

def _load_font(names, bundled_key, size):
    """Versucht zuerst die schöneren System-Schriften (Segoe/Arial), fällt
    dann auf die gebündelte DejaVu-Variante zurück (garantiert vorhanden,
    volle Umlaut-Abdeckung), zuletzt auf PILs Default."""
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            continue
    try:
        return ImageFont.truetype(str(FONTS_DIR / _BUNDLED[bundled_key]), size)
    except OSError:
        return ImageFont.load_default()


def _font(size):
    return _load_font(("seguisb.ttf", "segoeui.ttf", "arial.ttf"), "regular", size)


def _font_italic(size):
    return _load_font(("segoeuii.ttf", "ariali.ttf"), "italic", size)


def _rt_font(size, bold=False, italic=False):
    """Schriftvariante für Rich-Text (HTML <b>/<i>)."""
    if bold and italic:
        names, key = ("segoeuiz.ttf", "arialbi.ttf"), "bolditalic"
    elif bold:
        names, key = ("segoeuib.ttf", "seguisb.ttf", "arialbd.ttf"), "bold"
    elif italic:
        names, key = ("segoeuii.ttf", "ariali.ttf"), "italic"
    else:
        names, key = ("segoeui.ttf", "arial.ttf"), "regular"
    return _load_font(names, key, size)


# --------------------------------------------------------------------------- #
# Rich-Text (Platzhalterkarten)
# --------------------------------------------------------------------------- #

class _RichParser(HTMLParser):
    """Wandelt einfachen HTML-Kartentext in Tokens um (<b>, <i>/<em>, <br>, <hr>)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tokens = []
        self._b = 0
        self._i = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("b", "strong"):
            self._b += 1
        elif tag in ("i", "em"):
            self._i += 1
        elif tag == "br":
            self.tokens.append(("br",))
        elif tag == "hr":
            self.tokens.append(("hr",))

    def handle_endtag(self, tag):
        if tag in ("b", "strong"):
            self._b = max(0, self._b - 1)
        elif tag in ("i", "em"):
            self._i = max(0, self._i - 1)

    def handle_data(self, data):
        self.tokens.append(("t", data, self._b > 0, self._i > 0))


def _rich_words(text):
    p = _RichParser()
    p.feed(text)
    out, cur = [], []

    def flush():
        if cur:
            out.append(("w", [list(f) for f in cur]))
            cur.clear()

    for tok in p.tokens:
        if tok[0] in ("br", "hr"):
            flush()
            out.append(tok)
            continue
        _, s, b, i = tok
        for ch in s:
            if ch == "\n":
                flush()
                out.append(("br",))
            elif ch in " \t":
                flush()
            else:
                if cur and cur[-1][1] == b and cur[-1][2] == i:
                    cur[-1][0] += ch
                else:
                    cur.append([ch, b, i])
    flush()
    return out


def _draw_rich(d, text, x, y, max_w, size, color, max_y):
    """Zeichnet HTML-Kartentext mit Fett/Kursiv, Umbruch und <hr>-Trenner."""
    words = _rich_words(text)
    line_h = size + 4
    space_w = d.textlength(" ", font=_rt_font(size))
    cur_x = x

    def frag_w(frag):
        return d.textlength(frag[0], font=_rt_font(size, frag[1], frag[2]))

    for item in words:
        if y > max_y:
            break
        if item[0] == "br":
            cur_x = x
            y += line_h
            continue
        if item[0] == "hr":
            if cur_x > x:
                cur_x = x
                y += line_h
            y += 3
            d.line([x, y, x + max_w, y], fill=(185, 180, 168), width=1)
            y += line_h // 2 + 2
            continue
        frags = item[1]
        word_w = sum(frag_w(f) for f in frags)
        if cur_x > x and cur_x + space_w + word_w > x + max_w:
            cur_x = x
            y += line_h
            if y > max_y:
                break
        if cur_x > x:
            cur_x += space_w
        for f in frags:
            fnt = _rt_font(size, f[1], f[2])
            d.text((cur_x, y), f[0], font=fnt, fill=color)
            cur_x += d.textlength(f[0], font=fnt)
    return y + line_h


def _wrap(draw, text, font, max_w):
    lines = []
    for para in text.split("\n"):
        words, cur = para.split(" "), ""
        for word in words:
            trial = (cur + " " + word).strip()
            if draw.textlength(trial, font=font) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return lines


def _fit_font(draw, text, max_w, start, minimum, italic=False):
    maker = _font_italic if italic else _font
    size = start
    while size > minimum:
        f = maker(size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 1
    return maker(minimum)


# --------------------------------------------------------------------------- #
# Platzhalterkarte (wenn kein Bild verfügbar)
# --------------------------------------------------------------------------- #

def _generate_placeholder(card, w, h, lang="de"):
    fc = card.get("faction_code", "basic")
    main, dark = FACTION_COLORS.get(fc, FACTION_COLORS["basic"])
    img = Image.new("RGB", (w, h), main)
    d = ImageDraw.Draw(img)
    pad = max(6, w // 26)
    header_h = int(h * 0.155)

    d.rectangle([0, 0, w, header_h], fill=dark)
    d.rectangle([pad, header_h + pad, w - pad, h - pad], fill=(238, 235, 226))

    name_x = pad + max(4, w // 30)
    cost = card.get("cost")
    if cost is not None:
        cost_str = "X" if cost == -1 else str(cost)
        r = int(header_h * 0.32)
        cx, cy = pad + r + 2, header_h // 2
        d.ellipse([cx - r, cy - r, cx + r, cy + r],
                  fill=(245, 236, 212), outline=(15, 15, 15), width=2)
        cf = _font(int(r * 1.25))
        cb = d.textbbox((0, 0), cost_str, font=cf)
        d.text((cx - (cb[2] - cb[0]) / 2, cy - (cb[3] - cb[1]) / 2 - cb[1]),
               cost_str, font=cf, fill=(15, 15, 15))
        name_x = cx + r + max(4, w // 30)

    name = card.get("name", "")
    nf = _fit_font(d, name, w - name_x - pad, int(w * 0.085), 11)
    nb = d.textbbox((0, 0), name, font=nf)
    d.text((name_x, header_h / 2 - (nb[3] - nb[1]) / 2 - nb[1]),
           name, font=nf, fill=(247, 243, 228))

    inner_x = pad + max(6, w // 22)
    inner_w = w - 2 * inner_x
    y = header_h + pad + max(8, h // 34)

    type_name = card.get("type_name", "")
    if type_name:
        tf = _font(int(w * 0.058))
        d.text((inner_x, y), type_name.upper(), font=tf, fill=dark)
        y += int(w * 0.058) + max(6, h // 40)

    traits = (card.get("traits") or "").strip()
    if traits:
        trf = _rt_font(int(w * 0.052), bold=True, italic=True)
        for line in _wrap(d, traits, trf, inner_w):
            d.text((inner_x, y), line, font=trf, fill=(70, 70, 70))
            y += int(w * 0.052) + 3
        y += max(4, h // 60)
        d.line([inner_x, y, inner_x + inner_w, y], fill=(180, 175, 162), width=1)
        y += max(6, h // 50)

    chip = int(w * 0.10)
    footer_y = h - pad - chip
    body_max_y = footer_y - int(h * 0.02)

    text = (card.get("text") or "").strip()
    if text:
        _draw_rich(d, text, inner_x, y, inner_w,
                   int(w * 0.05), (30, 30, 30), body_max_y)

    rx = inner_x
    rf = _font(int(chip * 0.62))
    for field, (letter, col) in RESOURCE_STYLE.items():
        n = card.get(field) or 0
        for _ in range(n):
            d.rounded_rectangle([rx, footer_y, rx + chip, footer_y + chip],
                                radius=max(3, chip // 6), fill=col)
            lb = d.textbbox((0, 0), letter, font=rf)
            d.text((rx + chip / 2 - (lb[2] - lb[0]) / 2 - lb[0],
                    footer_y + chip / 2 - (lb[3] - lb[1]) / 2 - lb[1]),
                   letter, font=rf, fill=(245, 245, 245))
            rx += chip + max(3, chip // 5)

    hint = "no image" if lang == "en" else "kein Bild"
    hf = _font(int(w * 0.042))
    hb = d.textbbox((0, 0), hint, font=hf)
    d.text((w - pad - (hb[2] - hb[0]), footer_y + chip - (hb[3] - hb[1]) - hb[1]),
           hint, font=hf, fill=(150, 145, 132))
    return img


def _load_card_img(code, w, h, card=None, lang="de"):
    path = _cache_path(code, lang)
    if path.exists():
        try:
            return Image.open(path).convert("RGB").resize((w, h), Image.LANCZOS)
        except Exception:  # noqa: BLE001
            pass
    if card is not None:
        return _generate_placeholder(card, w, h, lang)
    return Image.new("RGB", (w, h), (60, 60, 66))


# --------------------------------------------------------------------------- #
# Canvas-Hilfen
# --------------------------------------------------------------------------- #

def _round_mask(w, h, r):
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
    return m


def _paste_card(canvas, img, x, y):
    r = max(5, int(img.width * 0.05))
    ImageDraw.Draw(canvas).rounded_rectangle(
        [x - 1, y - 1, x + img.width, y + img.height], radius=r + 1, fill=(12, 12, 14))
    canvas.paste(img, (x, y), _round_mask(img.width, img.height, r))


def _gradient_bg(w, h, accent):
    top = (15, 15, 19)
    ar, ag, ab = accent
    bottom = (min(255, 15 + ar * 4 // 25), min(255, 15 + ag * 4 // 25),
              min(255, 15 + ab * 4 // 25))
    strip = Image.new("RGB", (1, h))
    px = strip.load()
    span = max(1, h - 1)
    for yy in range(h):
        t = yy / span
        px[0, yy] = (int(top[0] + (bottom[0] - top[0]) * t),
                     int(top[1] + (bottom[1] - top[1]) * t),
                     int(top[2] + (bottom[2] - top[2]) * t))
    base = strip.resize((w, h)).convert("RGBA")

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    line = (min(255, ar), min(255, ag), min(255, ab), 12)
    step = 48
    for x in range(-h, w, step):
        od.line([(x, 0), (x + h, h)], fill=line, width=2)
    base = Image.alpha_composite(base, overlay)
    return base.convert("RGB")


# --------------------------------------------------------------------------- #
# Layout-Planung
# --------------------------------------------------------------------------- #

def _stack_off(ch):
    return round(ch * 0.15)


def _stack_h(qty, ch):
    return ch + (qty - 1) * _stack_off(ch)


def _inner_cols(n, cw):
    """Innenspalten: höchstens so viele, wie Karten der Breite `cw` in einen
    Sektionsblock (BLOCK_W) passen – Querformat-Karten sind breiter, daher
    passen davon weniger nebeneinander."""
    fit = max(1, (BLOCK_W + GAP_X) // (cw + GAP_X))
    return max(1, min(n, INNER_COLS, fit))


def _section_inner(items, cw, ch):
    """Verteilt die Karten(stapel) platzsparend per Masonry auf die
    Innenspalten (jeweils in die aktuell kürzeste Spalte). Die Karten werden
    dabei nach Stapelhöhe absteigend eingefügt; bei gleicher Höhe – also für
    die vielen Einzelkopien – bleibt dank stabiler Sortierung die von
    `group_sort` vorgegebene Reihenfolge (Kartenart, alphabetisch) erhalten."""
    ic = _inner_cols(len(items), cw)
    col_h = [0] * ic
    placed = []
    for card, qty in sorted(items, key=lambda cq: _stack_h(cq[1], ch), reverse=True):
        k = min(range(ic), key=lambda i: col_h[i])
        placed.append((card, qty, k, col_h[k]))
        col_h[k] += _stack_h(qty, ch) + GAP_Y
    content_h = max(col_h) if placed else 0
    return ic, placed, content_h


def _block_height(items, cw, ch):
    return SECTION_HEADER_H + _section_inner(items, cw, ch)[2]


def _plan_layout(sections, hero_h, macro_cols):
    macro_cols = max(1, macro_cols)
    content_w = macro_cols * BLOCK_W + (macro_cols - 1) * MACRO_GAP
    col_x = [MARGIN + i * (BLOCK_W + MACRO_GAP) for i in range(macro_cols)]
    col_y = [MARGIN] * macro_cols

    placements = [("hero", None, col_x[0], col_y[0])]
    col_y[0] += hero_h + BLOCK_GAP
    by_height = sorted(sections, key=lambda s: _block_height(s[1], s[2], s[3]),
                       reverse=True)
    for label, items, cw, ch in by_height:
        ci = min(range(macro_cols), key=lambda k: col_y[k])
        placements.append(("section", (label, items, cw, ch), col_x[ci], col_y[ci]))
        col_y[ci] += _block_height(items, cw, ch) + BLOCK_GAP

    canvas_w = MARGIN * 2 + content_w
    canvas_h = max(col_y) - BLOCK_GAP + MARGIN
    return canvas_w, canvas_h, placements


# --------------------------------------------------------------------------- #
# Rendern (synchron, im Thread auszuführen)
# --------------------------------------------------------------------------- #

def _render(deck, hero_card, ids, cards, deck_size, lang="de", set_hidden=False) -> bytes:
    title_font = _font(round(28 * SCALE))
    section_font = _font(round(21 * SCALE))
    info_font = _font(round(17 * SCALE))

    card_imgs = {}
    for card, _ in cards:
        code = card["code"]
        if code not in card_imgs:
            cw, ch = _card_size(card.get("type_code", ""))
            card_imgs[code] = _load_card_img(code, cw, ch, card, lang)

    # Identitätskarten (Held, ggf. 2. Heldenform, Alter Ego) im Kopfblock
    ident_imgs = [_load_card_img(c["code"], IDENT_W, IDENT_H, c, lang) for c in ids]

    grouped = group_sort(cards)

    sections = []  # (label, [ (card, qty) ... ], cw, ch)
    current_type = None
    for card, qty in grouped:
        tc = card.get("type_code", "")
        if tc != current_type:
            current_type = tc
            if lang == "en":
                label = TYPE_HEADERS_EN.get(tc) or TYPE_LABELS_EN.get(tc) or (tc.capitalize() or "Other")
            else:
                label = TYPE_HEADERS.get(tc) or TYPE_LABELS.get(tc) or (tc.capitalize() or "Sonstige")
            cw, ch = _card_size(tc)
            sections.append((label, [], cw, ch))
        sections[-1][1].append((card, qty))

    aspect = ""
    try:
        aspect = json.loads(deck.get("meta") or "{}").get("aspect", "")
    except (ValueError, TypeError):
        pass

    # Kopftext des Identitätsblocks (Deckname, Held·Aspekt, Deck-ID·Kartenzahl)
    # Deckname: frei vergeben, bleibt. Heldenname: auf Englisch aus der Karte
    # (`hero_card` ist dann bereits lokalisiert), sonst wie von marvelcdb.
    if lang == "en":
        sub = hero_card.get("name", "") or deck.get("hero_name", "")
        aspect_labels = _ASPECT_LABELS_EN
        info = f"Deck {deck.get('id', '')}  ·  {deck_size} cards"
        if set_hidden:
            info += "  ·  without hero set"
    else:
        sub = deck.get("hero_name") or hero_card.get("name", "")
        aspect_labels = _ASPECT_LABELS_DE
        info = f"Deck {deck.get('id', '')}  ·  {deck_size} Karten"
        if set_hidden:
            info += "  ·  ohne Heldenset"
    if aspect:
        sub += f"  ·  {aspect_labels.get(aspect, aspect.capitalize())}"
    header_lines = (
        (title_font, deck.get("name", ""), FG, round(36 * SCALE), round(6 * SCALE)),
        (section_font, sub, (190, 190, 198), round(27 * SCALE), round(6 * SCALE)),
        (info_font, info, (150, 150, 158), round(22 * SCALE), 0),
    )
    _measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    header_h = sum(lh * max(1, len(_wrap(_measure, txt, fnt, BLOCK_W))) + gap
                   for fnt, txt, _col, lh, gap in header_lines)

    hero_block_h = header_h + IDENT_GAP + IDENT_H

    accent = FACTION_COLORS.get(
        aspect, FACTION_COLORS.get(hero_card.get("faction_code"),
                                   FACTION_COLORS["hero"]))[0]
    heading_col = tuple(min(255, 120 + c // 2) for c in accent)

    candidates = range(1, min(AUTO_MAX_COLS, max(1, len(sections))) + 1)
    plans = []
    for mc in candidates:
        w, h, pl = _plan_layout(sections, hero_block_h, mc)
        score = abs((w / h) - TARGET_ASPECT)
        plans.append((score, mc, w, h, pl))
    _, _, canvas_w, canvas_h, placements = min(plans, key=lambda p: p[0])

    canvas = _gradient_bg(canvas_w, canvas_h, accent).convert("RGBA")

    panel = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(panel)
    for kind, payload, x, y in placements:
        if kind == "hero":
            fw, fh = BLOCK_W, hero_block_h
        else:
            _, items, cw, ch = payload
            ic, _, content_h = _section_inner(items, cw, ch)
            fw = ic * cw + (ic - 1) * GAP_X
            fh = SECTION_HEADER_H + content_h - GAP_Y
        pdraw.rounded_rectangle(
            [x - FRAME_PAD, y - FRAME_PAD, x + fw + FRAME_PAD, y + fh + FRAME_PAD],
            radius=FRAME_RADIUS, fill=(255, 255, 255, 8),
            outline=(*heading_col, 115), width=2)
    canvas = Image.alpha_composite(canvas, panel).convert("RGB")
    draw = ImageDraw.Draw(canvas)

    def draw_identity(x, y):
        # Kopftext oben über die volle Blockbreite
        ty = y
        for fnt, txt, col, lh, gap in header_lines:
            for ln in _wrap(draw, txt, fnt, BLOCK_W):
                draw.text((x, ty), ln, font=fnt, fill=col)
                ty += lh
            ty += gap
        # Identitätskarten als gleich große Reihe darunter
        cx = x
        cy = y + header_h + IDENT_GAP
        for img in ident_imgs:
            _paste_card(canvas, img, cx, cy)
            cx += IDENT_W + GAP_X

    def draw_section(label, items, cw, ch, x, y):
        draw.text((x, y), label, font=section_font, fill=heading_col)
        top = y + SECTION_HEADER_H
        soff = _stack_off(ch)
        _, placed, _ = _section_inner(items, cw, ch)
        for card, qty, col, yoff in placed:
            xx = x + col * (cw + GAP_X)
            img = card_imgs[card["code"]]
            for i in range(qty):
                _paste_card(canvas, img, xx, top + yoff + i * soff)

    for kind, payload, x, y in placements:
        if kind == "hero":
            draw_identity(x, y)
        else:
            draw_section(payload[0], payload[1], payload[2], payload[3], x, y)

    # JPEG statt PNG: Die Grafik besteht überwiegend aus fotografischen
    # Kartenbildern, für die PNG sehr groß wird (bei nativer Auflösung >7 MB,
    # nahe Discords Upload-Limit). JPEG q90 liefert praktisch dieselbe Qualität
    # bei einem Bruchteil der Größe (~2 MB).
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Öffentlicher Einstiegspunkt
# --------------------------------------------------------------------------- #

async def render_deck_image(
    deck: dict,
    cards_by_code: dict,
    session,
    *,
    include_hero_set: bool = False,
    lang: str = "de",
    en_images: dict[str, str] | None = None,
) -> bytes | None:
    """Erzeugt die Deck-Grafik als PNG-Bytes oder `None` bei Fehler.

    `include_hero_set`: Signaturkarten des Helden mit ins Raster nehmen
    (Standard: nein – Held und Alter Ego stehen ohnehin im Kopfblock).
    `lang`: "de" (Bilder von mc.yl.gs) oder "en" (Bilder von marvelcdb.com,
    dafür `en_images` aus `load_en_images`; Beschriftungen englisch).

    Ohne installiertes Pillow wird `None` zurückgegeben; der Aufrufer fällt
    dann auf die Text-Kartenliste zurück."""
    if not _PIL_OK:
        return None
    try:
        hero_code = deck.get("hero_code")
        hero_card = cards_by_code.get(hero_code)
        if hero_card is None:
            log.warning("Held %s nicht im Karten-Cache – keine Grafik.", hero_code)
            return None

        hide_set = None if include_hero_set else hero_card.get("card_set_code")
        cards = filter_cards(deck.get("slots") or {}, cards_by_code, hide_set)
        if not cards:
            return None

        ids = identity_cards(hero_card, cards_by_code)

        if lang == "en":
            def image_url(c):
                return en_image_url(c, en_images or {})
        else:
            image_url = card_image_url
        needed = [(c["code"], image_url(c)) for c in ids]
        seen = {c["code"] for c in ids}
        for card, _ in cards:
            if card["code"] not in seen:
                seen.add(card["code"])
                needed.append((card["code"], image_url(card)))

        await _ensure_images(session, needed, lang)
        deck_size = deck_card_count(deck, cards_by_code)

        # Beschriftung/Platzhalter/Sortierung in der gewählten Sprache
        hero_card = _localize(hero_card, lang)
        ids = [_localize(c, lang) for c in ids]
        cards = [(_localize(c, lang), qty) for c, qty in cards]
        return await asyncio.to_thread(_render, deck, hero_card, ids, cards, deck_size,
                                       lang, bool(hide_set))
    except Exception as e:  # noqa: BLE001
        log.warning("Deck-Grafik fehlgeschlagen: %s", e)
        return None
