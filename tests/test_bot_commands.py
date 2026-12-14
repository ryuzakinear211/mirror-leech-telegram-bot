"""Tests for automatic Telegram bot command registration on startup."""

from __future__ import annotations

import asyncio
import importlib
import re
import sys
import types
from unittest.mock import AsyncMock


def _load_set_bot_commands(monkeypatch):
    """Import bot.core.startup.set_bot_commands with minimal stubs."""

    class FakeBotCommand:
        def __init__(self, command: str, description: str):
            self.command = command
            self.description = description

    pyrogram_types = types.ModuleType("pyrogram.types")
    pyrogram_types.BotCommand = FakeBotCommand
    monkeypatch.setitem(sys.modules, "pyrogram.types", pyrogram_types)

    from pathlib import Path

    root = Path(__file__).resolve().parent.parent

    # Stub heavy transitive imports used by bot.core.startup
    pkg_paths = {
        "bot": [str(root / "bot")],
        "bot.core": [str(root / "bot" / "core")],
        "bot.helper": [str(root / "bot" / "helper")],
        "bot.helper.ext_utils": [str(root / "bot" / "helper" / "ext_utils")],
        "bot.helper.telegram_helper": [str(root / "bot" / "helper" / "telegram_helper")],
    }
    for mod_name in [
        "aiofiles",
        "aiofiles.os",
        "aioshutil",
        "bot",
        "bot.core",
        "bot.core.config_manager",
        "bot.core.telegram_manager",
        "bot.core.torrent_manager",
        "bot.helper",
        "bot.helper.ext_utils",
        "bot.helper.ext_utils.db_handler",
        "bot.helper.telegram_helper",
    ]:
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            if mod_name in pkg_paths:
                stub.__path__ = pkg_paths[mod_name]
            monkeypatch.setitem(sys.modules, mod_name, stub)

    aiofiles_mod = sys.modules["aiofiles"]
    aiofiles_mod.open = lambda *a, **kw: None
    aiofiles_os = sys.modules["aiofiles.os"]
    aiofiles_os.path = types.SimpleNamespace(exists=AsyncMock(return_value=False))
    aiofiles_os.remove = AsyncMock()
    aiofiles_os.makedirs = AsyncMock()

    sys.modules["aioshutil"].rmtree = AsyncMock()

    fake_logger = types.SimpleNamespace(info=lambda *a, **kw: None, error=lambda *a, **kw: None)
    bot_mod = sys.modules["bot"]
    for attr in [
        "aria2_options",
        "qbit_options",
        "nzb_options",
        "drives_ids",
        "drives_names",
        "index_urls",
        "user_data",
        "excluded_extensions",
        "included_extensions",
        "rss_dict",
        "sabnzbd_client",
        "auth_chats",
        "sudo_users",
    ]:
        setattr(bot_mod, attr, {})
    bot_mod.LOGGER = fake_logger

    class FakeConfig:
        CMD_SUFFIX = ""

    sys.modules["bot.core.config_manager"].Config = FakeConfig
    sys.modules["bot.helper.ext_utils.db_handler"].database = types.SimpleNamespace(db=None)
    sys.modules["bot.core.torrent_manager"].TorrentManager = types.SimpleNamespace()

    fake_bot = types.SimpleNamespace(set_bot_commands=AsyncMock())

    class FakeTgClient:
        bot = fake_bot

    sys.modules["bot.core.telegram_manager"].TgClient = FakeTgClient

    sys.modules.pop("bot.helper.telegram_helper.bot_commands", None)
    sys.modules.pop("bot.core.startup", None)

    bot_commands_mod = importlib.import_module("bot.helper.telegram_helper.bot_commands")
    startup_mod = importlib.import_module("bot.core.startup")
    return startup_mod.set_bot_commands, bot_commands_mod.BotCommands, fake_bot


def test_set_bot_commands_registers_all_commands(monkeypatch):
    set_bot_commands, BotCommands, fake_bot = _load_set_bot_commands(monkeypatch)

    asyncio.run(set_bot_commands())

    fake_bot.set_bot_commands.assert_awaited_once()
    registered = fake_bot.set_bot_commands.await_args.args[0]

    expected_primary = set()
    for name, val in vars(BotCommands).items():
        if name.startswith("_"):
            continue
        expected_primary.add(val[0] if isinstance(val, list) else val)

    actual_names = [cmd.command for cmd in registered]
    assert len(actual_names) == len(set(actual_names)), "Duplicate commands found"
    assert set(actual_names) == expected_primary
    assert len(registered) <= 100

    for cmd in registered:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", cmd.command), f"Invalid command: {cmd.command}"
        assert 3 <= len(cmd.description) <= 256, f"Invalid description for {cmd.command}"


def test_set_bot_commands_handles_api_error(monkeypatch):
    set_bot_commands, _, fake_bot = _load_set_bot_commands(monkeypatch)
    fake_bot.set_bot_commands = AsyncMock(side_effect=RuntimeError("API error"))

    # Should not raise and crash bot startup
    asyncio.run(set_bot_commands())
