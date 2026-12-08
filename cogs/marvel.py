import io
import re
import asyncio
import aiohttp
import discord
from discord.ext import commands
from card_formatter import (
    build_embed, TYPE_LABELS, search_cards,
    DE_FIELDS as _DE_FIELDS, english_card as _english_card,
)
from deck_formatter import fetch_deck, build_deck_summary_embed, build_deck_list_embed, index_cards
from deck_image import render_deck_image
from rulebook_search import search_rules
from http_client import new_session

PAGE_SIZE = 20
RULE_COLOR = 0x8B0000

# Timeout pro HTTP-Anfrage (Decks von marvelcdb, Bilder von mc.yl.gs). Ohne
# das hängt der Bot, wenn ein Server langsam/down ist (kein impliziter
# aiohttp-Timeout).
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)



# Mehrseitige Karten haben Codes wie `45062a` / `45062b` (manche `…c`/`…d`).
# Wir erkennen sie an einem Buchstaben-Suffix nach den Ziffern.
_FLIP_CODE_RE = re.compile(r"^(\d+)([a-d])$")


def _flip_siblings(card: dict, cards: list[dict]) -> list[dict]:
    """Liefert alle Karten mit demselben Zahlen-Präfix wie `card`, sortiert
    nach Suffix (a → b → c → d). Leere Liste, wenn die Karte keinen
    Buchstaben-Suffix hat oder es keine weitere Seite gibt."""
    m = _FLIP_CODE_RE.match(card.get("code", ""))
    if not m:
        return []
    prefix = m.group(1)
    siblings: list[dict] = []
    seen_codes: set[str] = set()
    for c in cards:
        code = c.get("code", "")
        cm = _FLIP_CODE_RE.match(code)
        if not cm or cm.group(1) != prefix:
            continue
        if code in seen_codes:
            continue
        seen_codes.add(code)
        siblings.append(c)
    siblings.sort(key=lambda c: c["code"])
    return siblings if len(siblings) > 1 else []


def _apply_errata(card: dict, errata: dict) -> dict:
    patch = errata.get(card.get("code", ""))
    if not patch:
        return card
    card = dict(card)
    card.update({k: v for k, v in patch.items() if not k.startswith("_")})
    card["has_errata"] = True
    return card


def _has_german_overlay(card: dict) -> bool:
    """True, wenn auf diese Karte ein deutsches Overlay angewendet wurde —
    erkannt daran, dass mindestens ein `real_<field>` (englisches Original aus
    der mc.yl.gs-API) sich vom aktuellen Feld unterscheidet. Karten ohne
    `real_*`-Felder oder mit identischem Text liefern `False` – dort gibt es
    keine Englisch-Variante zum Wechseln."""
    for field in _DE_FIELDS:
        real = card.get(f"real_{field}")
        if real is None:
            continue
        if real != (card.get(field) or ""):
            return True
    return False


RULEBOOK_URL = "https://asmodee-resources.azureedge.net/media/germanyprod/Regeln/marvel-champions-lcg-4015566029613-referenzhandbuch-v1-7de.pdf"


def _split_text(text: str, limit: int) -> list[str]:
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


def _apply_custom_emojis(text: str, custom_emojis: dict) -> str:
    return re.sub(
        r":(\w+):",
        lambda m: custom_emojis.get(m.group(1).lower(), m.group(0)),
        text,
    )


def build_rule_embeds(entry: dict, custom_emojis: dict | None = None) -> list[discord.Embed]:
    title = entry["title"].title()
    text = entry.get("text", "")
    if custom_emojis:
        title = _apply_custom_emojis(title, custom_emojis)
        text = _apply_custom_emojis(text, custom_emojis)
    refs = entry.get("references") or []
    siehe = "\n\n**Siehe auch:** " + " · ".join(refs) if refs else ""

    page = entry.get("page")
    url = RULEBOOK_URL + (f"#page={page}" if page else "")
    footer = f"\n\n[Quelle: Online-Referenzhandbuch v1.7de]({url})" + (f" · Seite {page}" if page else "")

    # Try to fit everything in one embed
    if len(text + siehe + footer) <= 4096:
        return [discord.Embed(title=title, description=text + siehe + footer, color=RULE_COLOR)]

    # Split text into pages, attach "Siehe auch" and footer to the last
    pages = _split_text(text, 4096)
    last_suffix = siehe + footer
    if len(pages[-1] + last_suffix) <= 4096:
        pages[-1] += last_suffix
    else:
        pages.append(last_suffix.lstrip())

    total = len(pages)
    embeds = []
    for i, page in enumerate(pages):
        t = title if total == 1 else f"{title} ({i + 1}/{total})"
        embeds.append(discord.Embed(title=t, description=page, color=RULE_COLOR))
    return embeds


def _card_label(card: dict) -> str:
    name = card.get("name") or card.get("real_name", "?")
    subname = card.get("subname")
    unique = "★ " if card.get("is_unique") else ""
    label = f"{unique}{name}"
    if card.get("stage"):
        label += f" ({card['stage']})"
    if subname:
        label += f" - {subname}"
    return label[:100]


def _card_description(card: dict) -> str:
    type_label = TYPE_LABELS.get(card.get("type_code", ""), card.get("type_code", ""))
    faction    = card.get("faction_name", "")
    pack       = card.get("pack_name", "")
    parts = [type_label]
    if (faction and card.get("faction_code") != "encounter"
            and faction.lower() not in ("hero", "villain", "encounter",
                                        card.get("type_code", ""))):
        parts.append(faction)
    if pack:
        parts.append(pack)
    return " · ".join(parts)[:100]


class CardView(discord.ui.View):
    """Universal-View für eine angezeigte Karte mit dynamisch eingeblendeten
    Buttons. Drei mögliche Zustände, die die Buttons abdecken:

    - Englisch-only (kein DE-Overlay, keine Errata): keine Buttons → kein View
    - Englisch + Errata (selten): Errata + Verstecken
    - Englisch + Deutsch: Sprache + Verstecken
    - Englisch + Deutsch + Errata: Errata + Sprache + Verstecken

    Errata wird ausschließlich auf die deutsche Variante angewendet (das
    Errata-Dict enthält deutsche Strings). Beim Wechsel auf Englisch wird die
    Errata-Anwendung pausiert, der Schalter-State (`errata_applied`) bleibt
    aber erhalten — beim Zurückwechseln auf Deutsch sieht der User wieder
    die zuletzt gewählte Variante.
    """

    def __init__(
        self,
        card: dict,
        errata: dict,
        emojis: dict,
        requester_id: int,
        siblings: list[dict] | None = None,
    ):
        super().__init__(timeout=120)
        self.errata       = errata
        self.emojis       = emojis
        self.requester_id = requester_id
        self.message: discord.Message | None = None

        # Mehrseitige Karten: vollständige Sequenz + Index der aktuell gezeigten Seite.
        # Bei einseitigen Karten bleibt `siblings` leer und der Flip-Button erscheint nicht.
        self.siblings = siblings or []
        if self.siblings:
            self.idx = next(
                (i for i, c in enumerate(self.siblings) if c.get("code") == card.get("code")),
                0,
            )
            self.card = self.siblings[self.idx]
        else:
            self.idx  = 0
            self.card = card

        self._recompute_card_flags()

        # Initialer Zustand: zeige immer DE wenn vorhanden, mit Errata wenn vorhanden.
        self.lang            = "de"
        self.errata_applied  = self.has_errata

        self._rebuild()

    def _recompute_card_flags(self) -> None:
        """Sprach- und Errata-Verfügbarkeit hängen an der aktuell gezeigten
        Seite — beim Umdrehen müssen beide neu bestimmt werden."""
        self.has_de     = _has_german_overlay(self.card)
        self.has_errata = self.card.get("code", "") in self.errata

    def _rebuild(self) -> None:
        """Setzt die Buttons passend zum aktuellen State neu zusammen.

        Errata-Button erscheint nur in DE-Modus (Errata patcht deutsche Felder).
        Sprach-Button erscheint nur, wenn überhaupt eine deutsche Übersetzung
        vorhanden ist. Flip-Button nur, wenn mindestens eine weitere Seite
        existiert."""
        self.clear_items()

        if len(self.siblings) > 1:
            label = "Karte umdrehen" if self.lang == "de" else "Flip card"
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            btn.callback = self._flip
            self.add_item(btn)

        if self.has_errata and self.lang == "de":
            label = "Original anzeigen" if self.errata_applied else "Errata anzeigen"
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)
            btn.callback = self._toggle_errata
            self.add_item(btn)

        if self.has_de:
            label = "Englisch anzeigen" if self.lang == "de" else "Show in German"
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)
            btn.callback = self._toggle_lang
            self.add_item(btn)

        # Hide-Button immer dabei, wenn überhaupt einer der Toggles existiert.
        if self.has_de or self.has_errata or len(self.siblings) > 1:
            hide_label = "Buttons ausblenden" if self.lang == "de" else "Hide buttons"
            btn = discord.ui.Button(label=hide_label, style=discord.ButtonStyle.danger)
            btn.callback = self._hide
            self.add_item(btn)

    def _displayed_card(self) -> dict:
        """Aktuell angezeigte Karten-Variante anhand State."""
        if self.lang == "en":
            return _english_card(self.card)
        if self.errata_applied:
            return _apply_errata(self.card, self.errata)
        return self.card

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            msg = (
                "Nur die Person, die die Karte aufgerufen hat, darf die Buttons benutzen."
                if self.lang == "de"
                else "Only the person who looked up the card can use these buttons."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return False
        return True

    async def _flip(self, interaction: discord.Interaction):
        self.idx  = (self.idx + 1) % len(self.siblings)
        self.card = self.siblings[self.idx]
        self._recompute_card_flags()
        # Pro Seite gilt der Default: Errata anwenden, wenn vorhanden.
        self.errata_applied = self.has_errata
        self._rebuild()
        await interaction.response.edit_message(
            embed=build_embed(self._displayed_card(), self.emojis, lang=self.lang), view=self,
        )

    async def _toggle_errata(self, interaction: discord.Interaction):
        self.errata_applied = not self.errata_applied
        self._rebuild()
        await interaction.response.edit_message(
            embed=build_embed(self._displayed_card(), self.emojis, lang=self.lang), view=self,
        )

    async def _toggle_lang(self, interaction: discord.Interaction):
        self.lang = "en" if self.lang == "de" else "de"
        self._rebuild()
        await interaction.response.edit_message(
            embed=build_embed(self._displayed_card(), self.emojis, lang=self.lang), view=self,
        )

    async def _hide(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=None)
        self.stop()

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


def _deck_file(image_bytes: bytes, deck_id) -> discord.File:
    return discord.File(io.BytesIO(image_bytes), filename=f"deck_{deck_id}.jpg")


async def _post_deck(send, summary, image_bytes, list_embed, deck_id) -> None:
    """Postet ein Deck: Übersichts-Embed + Grafik. Fällt auf die
    Text-Kartenliste zurück, wenn keine Grafik erzeugt werden konnte."""
    await send(embed=summary)
    if image_bytes:
        await send(file=_deck_file(image_bytes, deck_id))
    else:
        await send(embed=list_embed)


class DeckConfirmView(discord.ui.View):
    """Rückfrage vor der Deck-Grafik – für gepostete Deck-Links (`ask=True`)
    und für `[[deck:…]]` (`ask=False`). Sichtbar für alle, Buttons nur für
    die Person, die das Deck angefragt hat.

    Zwei Schalter legen fest, wie die Grafik aussieht:
    - „Heldenset: aus/an" – Signaturkarten des Helden im Raster (Standard: aus)
    - „Sprache: Deutsch/Englisch" – Kartenbilder und Beschriftung

    „Ja, anzeigen"/„Erstellen" → Grafik wird erst jetzt gerendert und gepostet.
    „Nein"/„Abbrechen" → Prompt wird gelöscht. Timeout → nur Buttons
    verschwinden. Die (teure) Grafik wird bewusst NICHT vorab erzeugt – so wird
    nichts gerechnet, wenn keine Anzeige gewünscht ist."""

    def __init__(
        self,
        deck: dict,
        cards_by_code: dict,
        emojis: dict,
        summary: discord.Embed,
        deck_id: str,
        requester_id: int,
        channel: discord.abc.Messageable,
        *,
        ask: bool,
        get_en_images,
    ):
        super().__init__(timeout=300)
        self.deck          = deck
        self.cards_by_code = cards_by_code
        self.emojis        = emojis
        self.summary       = summary
        self.deck_id       = deck_id
        self.requester_id  = requester_id
        self.channel       = channel
        self.ask           = ask
        self.get_en_images = get_en_images   # async () -> dict, lädt bei Bedarf
        self.message: discord.Message | None = None

        self.include_hero_set = False
        self.lang = "de"
        self._rebuild()

    def _rebuild(self) -> None:
        """Buttons passend zum aktuellen Schalter-Zustand neu aufbauen."""
        self.clear_items()

        hero_set = discord.ui.Button(
            label=f"Heldenset: {'an' if self.include_hero_set else 'aus'}",
            style=discord.ButtonStyle.secondary, row=0,
        )
        hero_set.callback = self._toggle_hero_set
        self.add_item(hero_set)

        lang = discord.ui.Button(
            label=f"Sprache: {'Englisch' if self.lang == 'en' else 'Deutsch'}",
            style=discord.ButtonStyle.secondary, row=0,
        )
        lang.callback = self._toggle_lang
        self.add_item(lang)

        yes = discord.ui.Button(label="Ja, anzeigen" if self.ask else "Erstellen",
                                style=discord.ButtonStyle.success, row=1)
        yes.callback = self._yes
        self.add_item(yes)

        no = discord.ui.Button(label="Nein" if self.ask else "Abbrechen",
                               style=discord.ButtonStyle.danger, row=1)
        no.callback = self._no
        self.add_item(no)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Nur die Person, die das Deck angefragt hat, darf entscheiden.",
                ephemeral=True,
            )
            return False
        return True

    async def _toggle_hero_set(self, interaction: discord.Interaction):
        self.include_hero_set = not self.include_hero_set
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def _toggle_lang(self, interaction: discord.Interaction):
        self.lang = "en" if self.lang == "de" else "de"
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def _yes(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content="✓ Deck wird erzeugt …", embed=None, view=None,
        )
        en_images = await self.get_en_images() if self.lang == "en" else None
        async with new_session(HTTP_TIMEOUT) as session:
            image_bytes = await render_deck_image(
                self.deck, self.cards_by_code, session,
                include_hero_set=self.include_hero_set,
                lang=self.lang,
                en_images=en_images,
            )
        list_embed = build_deck_list_embed(self.deck, self.cards_by_code, self.emojis)
        await _post_deck(self.channel.send, self.summary, image_bytes,
                         list_embed, self.deck_id)
        self.stop()

    async def _no(self, interaction: discord.Interaction):
        await interaction.response.defer()
        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass
        self.stop()

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


async def _send_card(
    send,
    card: dict,
    errata: dict,
    emojis: dict,
    requester_id: int,
    all_cards: list[dict] | None = None,
) -> None:
    has_de     = _has_german_overlay(card)
    has_errata = card.get("code", "") in errata
    siblings   = _flip_siblings(card, all_cards) if all_cards else []

    # Initiale Anzeige spiegelt den Default-State der View: DE + (Errata wenn vorhanden).
    initial = _apply_errata(card, errata) if has_errata else card
    embed   = build_embed(initial, emojis)

    if has_de or has_errata or siblings:
        view = CardView(card, errata, emojis, requester_id, siblings=siblings)
        view.message = await send(embed=embed, view=view)
    else:
        await send(embed=embed)


class CardSelectView(discord.ui.View):
    def __init__(
        self,
        matches: list[dict],
        offset: int,
        requester_id: int,
        future: asyncio.Future | None = None,
        custom_emojis: dict | None = None,
        errata: dict | None = None,
        all_cards: list[dict] | None = None,
    ):
        super().__init__(timeout=60)
        self.matches       = matches
        self.offset        = offset
        self.requester_id  = requester_id
        self.future        = future
        self.custom_emojis = custom_emojis or {}
        self.errata        = errata or {}
        self.all_cards     = all_cards or []

        page    = matches[offset:offset + PAGE_SIZE]
        total   = len(matches)
        options = []

        if offset > 0:
            prev_count = min(offset, PAGE_SIZE)
            options.append(discord.SelectOption(
                label=f"⬅ Die vorherigen {prev_count} Ergebnisse anzeigen...",
                value="__prev__",
            ))

        for i, c in enumerate(page):
            options.append(discord.SelectOption(
                label=_card_label(c),
                description=_card_description(c),
                value=str(offset + i),
            ))

        remaining = total - offset - PAGE_SIZE
        if remaining > 0:
            next_count = min(remaining, PAGE_SIZE)
            options.append(discord.SelectOption(
                label=f"➡ Die nächsten {next_count} Ergebnisse anzeigen...",
                value="__next__",
            ))

        select = discord.ui.Select(placeholder="Karte auswählen ...", options=options)
        select.callback = self._on_select
        self.select = select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Nur die Person, die gesucht hat, darf eine Karte auswählen.",
                ephemeral=True,
            )
            return

        value = self.select.values[0]

        if value == "__prev__":
            new_view = CardSelectView(self.matches, max(0, self.offset - PAGE_SIZE),
                                      self.requester_id, self.future, self.custom_emojis, self.errata,
                                      all_cards=self.all_cards)
            await interaction.response.edit_message(view=new_view)
            return

        if value == "__next__":
            new_view = CardSelectView(self.matches, self.offset + PAGE_SIZE,
                                      self.requester_id, self.future, self.custom_emojis, self.errata,
                                      all_cards=self.all_cards)
            await interaction.response.edit_message(view=new_view)
            return

        card = self.matches[int(value)]
        self.select.disabled = True

        if self.future and not self.future.done():
            # Multi-Modus: Future auflösen, Bestätigung anzeigen
            name = card.get("name") or card.get("real_name", "?")
            await interaction.response.edit_message(
                content=f"✓ *{name}* ausgewählt.", view=None
            )
            self.future.set_result(card)
        else:
            # Einzel-Modus: Embed direkt senden
            await interaction.response.edit_message(content=None, view=self)
            await _send_card(interaction.followup.send, card, self.errata, self.custom_emojis,
                             self.requester_id, all_cards=self.all_cards)

        self.stop()

    async def on_timeout(self):
        self.select.disabled = True
        if self.future and not self.future.done():
            self.future.cancel()


class RuleSelectView(discord.ui.View):
    def __init__(self, matches: list[dict], requester_id: int, custom_emojis: dict | None = None):
        super().__init__(timeout=60)
        self.matches       = matches
        self.requester_id  = requester_id
        self.custom_emojis = custom_emojis or {}

        options = [
            discord.SelectOption(
                label=re.sub(r":\w+:", "", e["title"].title()).strip()[:100],
                value=str(i),
            )
            for i, e in enumerate(matches[:25])
        ]
        select = discord.ui.Select(placeholder="Regel auswählen …", options=options)
        select.callback = self._on_select
        self.select = select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Nur die Person, die gesucht hat, darf eine Regel auswählen.",
                ephemeral=True,
            )
            return

        entry = self.matches[int(self.select.values[0])]
        self.select.disabled = True
        await interaction.response.edit_message(content=None, view=self)
        for embed in build_rule_embeds(entry, self.custom_emojis):
            await interaction.followup.send(embed=embed)
        self.stop()

    async def on_timeout(self):
        self.select.disabled = True


class Marvel(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _custom_emojis(self) -> dict:
        return {e.name: str(e) for e in self.bot.emojis}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return

        rule_queries = re.findall(r'\[\((.+?)\)\]', message.content)
        if rule_queries:
            for query in rule_queries:
                await self._handle_rule(message, query.strip())
            return

        deck_queries = re.findall(r'\[\[deck:(\d+)]]', message.content, re.IGNORECASE)
        url_decks = re.findall(
            r'https?://(?:[a-z0-9-]+\.)?marvelcdb\.com/(deck|decklist)/view/(\d+)',
            message.content,
            re.IGNORECASE,
        )
        # Schlüssel inkl. Art, da Decks und Decklisten getrennte ID-Räume haben
        # (dieselbe Zahl kann beides sein).
        seen_decks: set[tuple[str, str]] = set()
        for deck_id in deck_queries:
            if ("bracket", deck_id) in seen_decks:
                continue
            seen_decks.add(("bracket", deck_id))
            await self._handle_deck(message, deck_id, ask=False)
        for kind, deck_id in url_decks:
            kind = kind.lower()
            if (kind, deck_id) in seen_decks:
                continue
            seen_decks.add((kind, deck_id))
            await self._handle_deck(message, deck_id, kind=kind, ask=True)

        queries = re.findall(r'\[\[(?!deck:)(.+?)]]', message.content, re.IGNORECASE)
        if not queries:
            return

        async with message.channel.typing():
            try:
                cards = await self.bot.get_de_cards()
            except Exception as e:
                await message.channel.send(f"Fehler beim Laden der Karten: {e}")
                return

        # Einzelne Abfrage: bisheriges Verhalten
        if len(queries) == 1:
            await self._handle_single(message, cards, queries[0].strip())
            return

        # Mehrere Abfragen: erst alle lösen, dann gemeinsam anzeigen
        await self._handle_multi(message, cards, [q.strip() for q in queries])

    async def _handle_rule(self, message: discord.Message, query: str):
        if len(query) < 2:
            await message.channel.send(f'"{query}": Bitte mindestens 2 Buchstaben angeben.')
            return

        kind, matches = search_rules(query)
        if not matches:
            await message.channel.send(f'Keine Regel gefunden für „{query}".')
            return

        emojis = self._custom_emojis()
        if len(matches) == 1 and kind != "fuzzy":
            for embed in build_rule_embeds(matches[0], emojis):
                await message.channel.send(embed=embed)
            return

        if kind == "fuzzy":
            prompt = f'Keine direkten Treffer für „{query}" – ähnlichste Regeln:'
        else:
            prompt = f'**{len(matches)} Treffer** für „{query}" – bitte eine Regel wählen:'
        view = RuleSelectView(matches, requester_id=message.author.id, custom_emojis=emojis)
        await message.channel.send(prompt, view=view)

    async def _handle_deck(self, message: discord.Message, deck_id: str, *,
                           ask: bool, kind: str | None = None):
        """Lädt das Deck und postet eine Rückfrage mit Schaltern (Heldenset,
        Sprache); die Grafik entsteht erst nach Bestätigung (`DeckConfirmView`).
        `ask=True` (geposteter marvelcdb-Link): „Soll … angezeigt werden?" mit
        Ja/Nein. `ask=False` (`[[deck:…]]`): Erstellen/Abbrechen. `kind`
        ('deck'/'decklist') stammt aus der URL und wählt den API-Endpoint."""
        async with message.channel.typing():
            try:
                cards = await self.bot.get_de_cards()
            except Exception as e:
                await message.channel.send(f"Fehler beim Laden der Karten: {e}")
                return

            try:
                async with new_session(HTTP_TIMEOUT) as session:
                    deck = await fetch_deck(session, deck_id, kind)
                    if deck is None:
                        await message.channel.send(
                            f"Deck {deck_id} nicht gefunden oder nicht öffentlich."
                        )
                        return
                    cards_by_code = index_cards(cards)
                    emojis = self._custom_emojis()
                    summary = build_deck_summary_embed(deck, emojis, cards_by_code)
            except (asyncio.TimeoutError, aiohttp.ClientError):
                await message.channel.send(
                    f"marvelcdb antwortet gerade nicht – Deck {deck_id} konnte "
                    f"nicht geladen werden. Bitte später erneut versuchen."
                )
                return
            except Exception as e:
                await message.channel.send(f"Fehler beim Laden des Decks {deck_id}: {e}")
                return

        view = DeckConfirmView(
            deck=deck,
            cards_by_code=cards_by_code,
            emojis=emojis,
            summary=summary,
            deck_id=deck_id,
            requester_id=message.author.id,
            channel=message.channel,
            ask=ask,
            get_en_images=self.bot.get_en_images,
        )
        deck_name = deck.get("name") or "Deck"
        if ask:
            prompt = (
                f"{message.author.mention} Soll das verlinkte Deck (**{deck_name}**) "
                f"im Kanal angezeigt werden?"
            )
        else:
            prompt = f"{message.author.mention} Deck **{deck_name}** – wie soll die Grafik aussehen?"
        view.message = await message.channel.send(prompt, view=view)

    async def _handle_single(self, message: discord.Message, cards: list, query: str):
        if len(query) < 3:
            await message.channel.send(f'"{query}": Bitte mindestens 3 Buchstaben angeben.')
            return

        kind, matches = search_cards(cards, query)
        if not matches:
            await message.channel.send(f'Keine deutsche Karte gefunden für "{query}".')
            return

        emojis = self._custom_emojis()
        if len(matches) == 1 and kind != "fuzzy":
            await _send_card(message.channel.send, matches[0], self.bot.errata, emojis,
                             message.author.id, all_cards=cards)
            return

        if kind == "fuzzy":
            prompt = f'Keine direkten Treffer für „{query}" – ähnlichste Karten:'
        else:
            prompt = f'**{len(matches)} Treffer** für "{query}" – bitte eine Karte wählen:'
        view = CardSelectView(matches, offset=0, requester_id=message.author.id,
                              custom_emojis=emojis, errata=self.bot.errata, all_cards=cards)
        await message.channel.send(prompt, view=view)

    async def _handle_multi(self, message: discord.Message, cards: list, queries: list[str]):
        loop = asyncio.get_event_loop()
        emojis = self._custom_emojis()

        # Slot: resolved card | None (error/timeout) | asyncio.Future (pending)
        slots: list[dict | None | asyncio.Future] = []

        for query in queries:
            if len(query) < 3:
                await message.channel.send(f'"{query}": Bitte mindestens 3 Buchstaben angeben.')
                slots.append(None)
                continue

            kind, matches = search_cards(cards, query)
            if not matches:
                await message.channel.send(f'Keine deutsche Karte gefunden für "{query}".')
                slots.append(None)
                continue

            if len(matches) == 1 and kind != "fuzzy":
                slots.append(matches[0])
                continue

            future: asyncio.Future = loop.create_future()
            view = CardSelectView(matches, offset=0, requester_id=message.author.id,
                                  future=future, custom_emojis=emojis, errata=self.bot.errata,
                                  all_cards=cards)
            if kind == "fuzzy":
                prompt = f'Keine direkten Treffer für „{query}" – ähnlichste Karten:'
            else:
                prompt = f'**{len(matches)} Treffer** für "{query}" – bitte eine Karte wählen:'
            await message.channel.send(prompt, view=view)
            slots.append(future)

        # Auf alle offenen Auswahlen warten
        for i, slot in enumerate(slots):
            if isinstance(slot, asyncio.Future):
                try:
                    slots[i] = await asyncio.wait_for(asyncio.shield(slot), timeout=120)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    slots[i] = None
                    await message.channel.send(
                        f'Zeitüberschreitung für „{queries[i]}" – Karte übersprungen.'
                    )

        # Alle gefundenen Karten in Originalreihenfolge anzeigen
        for card in slots:
            if card is not None:
                await _send_card(message.channel.send, card, self.bot.errata, emojis,
                                 message.author.id, all_cards=cards)


async def setup(bot):
    await bot.add_cog(Marvel(bot))
