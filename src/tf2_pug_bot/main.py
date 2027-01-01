"""Bot entrypoint for the TF2 Highlander PUG Discord bot."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from tf2_pug_bot.bot.pug_cog import PugCog
from tf2_pug_bot.bot.status_push import StatusPushCog
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.serveme.client import ServemeClient
from tf2_pug_bot.serveme.rcon import SourceRconClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


class HighlanderPugBot(commands.Bot):
    """Custom discord.py Bot that wires up the PUG Cog and syncs slash commands."""

    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.presences = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)
        self.config = config

    async def setup_hook(self) -> None:
        serveme = ServemeClient(
            api_key=self.config.serveme_api_key,
            base_url=self.config.serveme_base_url,
        )
        rcon = SourceRconClient()
        history = PugHistoryStore(self.config.history_file)
        pugs = PugCog(self, self.config, serveme, rcon, history)
        await self.add_cog(pugs)
        if not self.config.dev_mode:
            await self.add_cog(StatusPushCog(self, pugs))
        synced = await self.tree.sync()
        logger.info("Synced %d global application command(s).", len(synced))


def run() -> None:
    """Load secrets from `.env` and settings from `settings.toml`, then start the bot."""
    config = BotConfig.load()
    if not config.discord_token:
        raise SystemExit(
            "DISCORD_TOKEN is missing. Copy .env.example to .env and fill in your credentials."
        )
    bot = HighlanderPugBot(config)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    run()
