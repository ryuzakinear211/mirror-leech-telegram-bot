"""Tests for /rclone index browser and task launcher."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock


def _load_rc_drive(
    monkeypatch,
    conf_text="[gdrive]\ntype = drive\n",
    lsjson_map=None,
    about_map=None,
    owner_exists=True,
    user_exists=False,
):
    root = Path(__file__).resolve().parent.parent
    lsjson_map = lsjson_map or {}
    about_map = about_map or {}

    async def _exists(path):
        if path == "rclone.conf":
            return owner_exists
        if path.startswith("rclone/"):
            return user_exists
        return False

    class FakeAioFile:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return conf_text

    aiofiles_os = types.ModuleType("aiofiles.os")
    aiofiles_os.path = types.SimpleNamespace(exists=_exists)
    aiofiles_mod = types.ModuleType("aiofiles")
    aiofiles_mod.__path__ = []
    aiofiles_mod.os = aiofiles_os
    aiofiles_mod.open = lambda *a, **kw: FakeAioFile()
    monkeypatch.setitem(sys.modules, "aiofiles", aiofiles_mod)
    monkeypatch.setitem(sys.modules, "aiofiles.os", aiofiles_os)

    natsort_mod = types.ModuleType("natsort")
    natsort_mod.natsorted = lambda seq, key=None: sorted(seq, key=key)
    monkeypatch.setitem(sys.modules, "natsort", natsort_mod)

    class FakeFilter:
        def __init__(self, spec):
            self.spec = spec

        def __and__(self, other):
            return FakeFilter((self.spec, other.spec))

    pyro_filters = types.ModuleType("pyrogram.filters")
    pyro_filters.regex = lambda pattern: FakeFilter(("regex", pattern))
    pyro_filters.user = lambda uid: FakeFilter(("user", uid))
    pyro_handlers = types.ModuleType("pyrogram.handlers")

    class FakeCallbackQueryHandler:
        def __init__(self, callback, filters=None):
            self.callback = callback
            self.filters = filters

    pyro_handlers.CallbackQueryHandler = FakeCallbackQueryHandler
    monkeypatch.setitem(sys.modules, "pyrogram.filters", pyro_filters)
    monkeypatch.setitem(sys.modules, "pyrogram.handlers", pyro_handlers)

    pkg_paths = {
        "bot": [str(root / "bot")],
        "bot.core": [str(root / "bot" / "core")],
        "bot.modules": [str(root / "bot" / "modules")],
        "bot.helper": [str(root / "bot" / "helper")],
        "bot.helper.ext_utils": [str(root / "bot" / "helper" / "ext_utils")],
        "bot.helper.listeners": [str(root / "bot" / "helper" / "listeners")],
        "bot.helper.telegram_helper": [str(root / "bot" / "helper" / "telegram_helper")],
        "bot.helper.mirror_leech_utils": [str(root / "bot" / "helper" / "mirror_leech_utils")],
        "bot.helper.mirror_leech_utils.download_utils": [
            str(root / "bot" / "helper" / "mirror_leech_utils" / "download_utils")
        ],
    }
    for name, path_list in pkg_paths.items():
        stub = types.ModuleType(name)
        stub.__path__ = path_list
        monkeypatch.setitem(sys.modules, name, stub)

    sys.modules["bot"].DOWNLOAD_DIR = "/app/.tmp_downloads/"
    sys.modules["bot"].LOGGER = types.SimpleNamespace(
        info=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
    )
    sys.modules["bot"].bot_loop = types.SimpleNamespace(create_task=lambda coro: coro)

    class FakeConfig:
        LOCAL_DOWNLOAD_DIR = "/app/downloads"

    config_mod = types.ModuleType("bot.core.config_manager")
    config_mod.Config = FakeConfig
    monkeypatch.setitem(sys.modules, "bot.core.config_manager", config_mod)

    async def _fake_cmd_exec(cmd, shell=False, cwd=None):
        if cmd[1] == "lsjson":
            target = cmd[-1]
            return json.dumps(lsjson_map.get(target, [])), "", 0
        if cmd[1] == "about":
            remote = cmd[-1]
            if remote in about_map:
                return json.dumps(about_map[remote]), "", 0
            return "", "not supported", 1
        return "", "unknown cmd", 1

    bot_utils_mod = types.ModuleType("bot.helper.ext_utils.bot_utils")
    bot_utils_mod.new_task = lambda fn: fn
    bot_utils_mod.cmd_exec = _fake_cmd_exec
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.bot_utils", bot_utils_mod)

    status_utils_mod = types.ModuleType("bot.helper.ext_utils.status_utils")
    status_utils_mod.get_readable_file_size = lambda n: f"{int(n)}B"
    status_utils_mod.get_readable_time = lambda s: f"{int(s)}s"
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.status_utils", status_utils_mod)

    class FakeTaskListener:
        def __init__(self):
            self.mid = self.message.id
            self.user = self.message.from_user
            self.user_id = self.user.id
            self.user_dict = {}
            self.is_cancelled = False
            self.is_leech = False
            self.up_dest = ""
            self.link = ""
            self.name = ""
            self.tag = "@tester"
            self.thumb = None

        async def get_tag(self, text):
            self.tag = "@tester"

        async def before_start(self):
            self.before_start_called = True

    listener_mod = types.ModuleType("bot.helper.listeners.task_listener")
    listener_mod.TaskListener = FakeTaskListener
    monkeypatch.setitem(sys.modules, "bot.helper.listeners.task_listener", listener_mod)

    add_rc_mock = AsyncMock()
    rc_dl_mod = types.ModuleType(
        "bot.helper.mirror_leech_utils.download_utils.rclone_download"
    )
    rc_dl_mod.add_rclone_download = add_rc_mock
    monkeypatch.setitem(
        sys.modules,
        "bot.helper.mirror_leech_utils.download_utils.rclone_download",
        rc_dl_mod,
    )

    class FakeButtonMaker:
        def __init__(self):
            self.buttons = []

        def data_button(self, label, data, position=None, style=None):
            self.buttons.append((label, data, position, style))

        def build_menu(self, b_cols=1, h_cols=8, f_cols=8):
            return list(self.buttons)

    btn_mod = types.ModuleType("bot.helper.telegram_helper.button_build")
    btn_mod.ButtonMaker = FakeButtonMaker
    monkeypatch.setitem(sys.modules, "bot.helper.telegram_helper.button_build", btn_mod)

    msg_mod = types.ModuleType("bot.helper.telegram_helper.message_utils")
    msg_mod.send_message = AsyncMock(return_value="browser_msg")
    msg_mod.edit_message = AsyncMock()
    msg_mod.delete_message = AsyncMock()
    monkeypatch.setitem(sys.modules, "bot.helper.telegram_helper.message_utils", msg_mod)

    sys.modules.pop("bot.modules.rc_drive", None)
    rc_drive_mod = importlib.import_module("bot.modules.rc_drive")
    return rc_drive_mod, add_rc_mock, msg_mod


def test_rclone_missing_config(monkeypatch):
    rc_drive_mod, add_rc_mock, msg_mod = _load_rc_drive(
        monkeypatch, owner_exists=False, user_exists=False
    )
    message = types.SimpleNamespace(
        id=10, text="/rclone", from_user=types.SimpleNamespace(id=5001)
    )
    asyncio.run(rc_drive_mod.RcloneTask(None, message).new_event())
    sent_text = msg_mod.send_message.await_args.args[1]
    assert "rclone.conf" in sent_text.lower()
    add_rc_mock.assert_not_awaited()


def test_rclone_browse_and_copy_to_local(monkeypatch):
    lsjson_map = {
        "gdrive:": [
            {"Path": "Movies", "Name": "Movies", "IsDir": True, "Size": -1},
            {"Path": "clip.mp4", "Name": "clip.mp4", "IsDir": False, "Size": 2048},
        ],
        "gdrive:Movies": [
            {"Path": "film.mkv", "Name": "film.mkv", "IsDir": False, "Size": 4096},
        ],
    }
    about_map = {"gdrive:": {"used": 1000, "total": 5000}}
    rc_drive_mod, add_rc_mock, msg_mod = _load_rc_drive(
        monkeypatch,
        conf_text="[gdrive]\ntype = drive\n",
        lsjson_map=lsjson_map,
        about_map=about_map,
    )

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    message = types.SimpleNamespace(
        id=55, text="/rclone", from_user=types.SimpleNamespace(id=5001)
    )

    async def run():
        task_obj = rc_drive_mod.RcloneTask(FakeClient(), message)
        ev = asyncio.create_task(task_obj.new_event())
        await asyncio.sleep(0.05)

        initial_msg = msg_mod.send_message.await_args.args[1]
        initial_btns = msg_mod.send_message.await_args.args[2]
        assert "<b>Rclone</b>" in initial_msg
        assert "1. 📁 <b>Movies</b>" in initial_msg
        assert "2. 📄 <code>clip.mp4</code>" in initial_msg
        assert "<b>Storage:</b> 1000B / 5000B" in initial_msg
        assert [(b[0], b[1]) for b in initial_btns[:2]] == [
            ("1", "rcl 55 fo 0"),
            ("2", "rcl 55 fi 1"),
        ]

        # Open Movies folder
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="rcl 55 fo 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)

        # Pick film.mkv
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="rcl 55 fi 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)

        # Choose Copy to Local
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="rcl 55 act local", message="browser_msg", answer=AsyncMock()),
        )
        await ev

        assert task_obj.link == "gdrive:Movies/film.mkv"
        assert task_obj.name == "film.mkv"
        assert task_obj.is_leech is False
        assert task_obj.up_dest == "local"
        add_rc_mock.assert_awaited_once_with(task_obj, "/app/.tmp_downloads/55/")
        assert captured.get("removed") is True

    asyncio.run(run())


def test_rclone_multi_remote_and_upload_telegram(monkeypatch):
    lsjson_map = {
        "onedrive:": [
            {"Path": "notes.pdf", "Name": "notes.pdf", "IsDir": False, "Size": 512},
        ]
    }
    rc_drive_mod, add_rc_mock, msg_mod = _load_rc_drive(
        monkeypatch,
        conf_text="[gdrive]\ntype = drive\n[onedrive]\ntype = onedrive\n",
        lsjson_map=lsjson_map,
    )

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    message = types.SimpleNamespace(
        id=66, text="/rclone", from_user=types.SimpleNamespace(id=5001)
    )

    async def run():
        task_obj = rc_drive_mod.RcloneTask(FakeClient(), message)
        ev = asyncio.create_task(task_obj.new_event())
        await asyncio.sleep(0.05)

        # Choose remote #2 (onedrive, index 1)
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="rcl 66 re 1", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)

        # Pick notes.pdf
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="rcl 66 fi 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)

        # Choose Upload to Telegram
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="rcl 66 act tg", message="browser_msg", answer=AsyncMock()),
        )
        await ev

        assert task_obj.link == "onedrive:notes.pdf"
        assert task_obj.is_leech is True
        assert task_obj.up_dest == ""
        assert task_obj.thumb == ""
        add_rc_mock.assert_awaited_once_with(task_obj, "/app/.tmp_downloads/66/")

    asyncio.run(run())
