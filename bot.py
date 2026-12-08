import os
import json
import asyncio
import aiohttp
import discord
from discord.ext import commands
from dotenv import load_dotenv

from http_client import new_session
from deck_image import load_en_images

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

# Deutsche Kartendatenbank mit MarvelCDB-kompatibler API. `?encounter=1`
# liefert Spieler- UND Begegnungskarten (alle deutsch, mit `real_*`-Feldern
# für das englische Original und deutschen Kartenbildern).
CARDS_API_URL = "https://mc.yl.gs/api/public/cards/?encounter=1"

# Felder, die der Bot nie liest. Werden nach dem Laden entfernt, um den
# Speicher im Dauerbetrieb klein zu halten (`linked_card` ist eine komplette
# verschachtelte Kopie der verknüpften Karte).
_UNUSED_FIELDS = ("linked_card", "meta", "ability_types", "keywords", "image_variants", "octgn_id")

# Timeout pro HTTP-Anfrage, damit der Bot nicht hängt, wenn die Karten-API
# langsam oder nicht erreichbar ist (aiohttp hat sonst keinen Timeout).
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30)


class MarvelBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)
        self._cards_cache: list | None = None
        self._cache_lock = asyncio.Lock()
        self._en_images_cache: dict[str, str] | None = None
        self._en_images_lock = asyncio.Lock()
        errata_path = os.path.join(os.path.dirname(__file__), "errata.json")
        try:
            with open(errata_path, encoding="utf-8") as f:
                self.errata: dict = json.load(f)
        except FileNotFoundError:
            self.errata: dict = {}

    async def setup_hook(self):
        await self.load_extension("cogs.marvel")

    async def get_de_cards(self) -> list:
        """Alle Karten (einmal pro Bot-Start geladen, danach aus dem Speicher)."""
        async with self._cache_lock:
            if self._cards_cache is not None:
                return self._cards_cache

            async with new_session(HTTP_TIMEOUT) as session:
                async with session.get(CARDS_API_URL) as resp:
                    resp.raise_for_status()
                    cards = await resp.json(content_type=None)

            for card in cards:
                for field in _UNUSED_FIELDS:
                    card.pop(field, None)

            self._cards_cache = cards
            return self._cards_cache

    async def get_en_images(self) -> dict[str, str]:
        """Code → englische Bild-URL (marvelcdb.com) für die Deck-Grafik auf
        Englisch. Erst beim ersten Bedarf geladen, dann im Speicher gehalten;
        ein Fehlschlag wird nicht gemerkt, damit der nächste Versuch neu lädt."""
        async with self._en_images_lock:
            if self._en_images_cache is None:
                async with new_session(HTTP_TIMEOUT) as session:
                    images = await load_en_images(session)
                if not images:
                    return {}
                self._en_images_cache = images
            return self._en_images_cache


def main():
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN nicht gesetzt. Bitte .env-Datei anlegen.")
    bot = MarvelBot()
    bot.run(TOKEN)


if __name__ == "__main__":
    main()
