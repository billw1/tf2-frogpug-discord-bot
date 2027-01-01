"""Bot entrypoint for the TF2 Highlander PUG Discord bot."""

from __future__ import annotations

import ctypes
import logging
import sys

import discord
from discord.ext import commands

from tf2_pug_bot.bot.planner_manager import PlanManager
from tf2_pug_bot.bot.pug_cog import PugCog
from tf2_pug_bot.bot.status_push import StatusPushCog
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.pug.planner import PugPlanStore
from tf2_pug_bot.serveme.client import ServemeClient
from tf2_pug_bot.serveme.rcon import SourceRconClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def _disable_windows_quick_edit() -> None:
    """Disable Windows Console QuickEdit Mode so clicking the window cannot freeze stdout."""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            # Clear ENABLE_QUICK_EDIT_MODE (0x0040) and set ENABLE_EXTENDED_FLAGS (0x0080)
            new_mode = (mode.value & ~0x0040) | 0x0080
            kernel32.SetConsoleMode(handle, new_mode)
    except Exception:
        pass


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
        plan_store = PugPlanStore(self.config.plans_file)
        planner = PlanManager(self, self.config, plan_store)
        planner.register_persistent_views()
        pugs = PugCog(self, self.config, serveme, rcon, history, planner=planner)
        await self.add_cog(pugs)
        if self.config.tf2esports_enabled and not self.config.dev_mode:
            await self.add_cog(StatusPushCog(self, pugs))
        synced = await self.tree.sync()
        logger.info("Synced %d global application command(s).", len(synced))


def run() -> None:
    """Load secrets from `.env` and settings from `settings.toml`, then start the bot."""
    _disable_windows_quick_edit()
    config = BotConfig.load()
    if not config.discord_token:
        raise SystemExit(
            "DISCORD_TOKEN is missing. Copy .env.example to .env and fill in your credentials."
        )
    bot = HighlanderPugBot(config)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    run()
