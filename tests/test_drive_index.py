"""Tests for /drive Google Drive index browser and action launcher."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock


def _load_gd_drive(monkeypatch, items_by_folder=None, token_exists=True):
    root = Path(__file__).resolve().parent.parent
    items_by_folder = items_by_folder or {}

    async def _exists(path):
        return token_exists and path == "token.pickle"

    aiofiles_os = types.ModuleType("aiofiles.os")
    aiofiles_os.path = types.SimpleNamespace(exists=_exists)
    aiofiles_mod = types.ModuleType("aiofiles")
    aiofiles_mod.__path__ = []
    aiofiles_mod.os = aiofiles_os
    monkeypatch.setitem(sys.modules, "aiofiles", aiofiles_mod)
    monkeypatch.setitem(sys.modules, "aiofiles.os", aiofiles_os)

    # natsort stub
    natsort_mod = types.ModuleType("natsort")
    natsort_mod.natsorted = lambda seq, key=None: sorted(seq, key=key)
    monkeypatch.setitem(sys.modules, "natsort", natsort_mod)

    # tenacity stub
    tenacity_mod = types.ModuleType("tenacity")

    class FakeRetryError(Exception):
        pass

    tenacity_mod.RetryError = FakeRetryError
    monkeypatch.setitem(sys.modules, "tenacity", tenacity_mod)

    # pyrogram stubs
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
        "bot.helper.mirror_leech_utils.gdrive_utils": [
            str(root / "bot" / "helper" / "mirror_leech_utils" / "gdrive_utils")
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

    async def _sync_to_async(func, *args, **kwargs):
        return func(*args, **kwargs)

    bot_utils_mod = types.ModuleType("bot.helper.ext_utils.bot_utils")
    bot_utils_mod.new_task = lambda fn: fn
    bot_utils_mod.sync_to_async = _sync_to_async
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

        async def get_tag(self, text):
            self.tag = "@tester"

        async def before_start(self):
            self.before_start_called = True

    listener_mod = types.ModuleType("bot.helper.listeners.task_listener")
    listener_mod.TaskListener = FakeTaskListener
    monkeypatch.setitem(sys.modules, "bot.helper.listeners.task_listener", listener_mod)

    add_gd_mock = AsyncMock()
    gd_dl_mod = types.ModuleType("bot.helper.mirror_leech_utils.download_utils.gd_download")
    gd_dl_mod.add_gd_download = add_gd_mock
    monkeypatch.setitem(
        sys.modules, "bot.helper.mirror_leech_utils.download_utils.gd_download", gd_dl_mod
    )

    class FakeDriveService:
        def drives(self):
            return types.SimpleNamespace(
                list=lambda pageSize=100: types.SimpleNamespace(
                    execute=lambda: {"drives": []}
                )
            )

        def about(self):
            return types.SimpleNamespace(
                get=lambda fields="storageQuota": types.SimpleNamespace(
                    execute=lambda: {
                        "storageQuota": {
                            "usage": "214748364800",
                            "limit": "5497558138880",
                        }
                    }
                )
            )

    class FakeGoogleDriveHelper:
        def __init__(self):
            self.G_DRIVE_DIR_MIME_TYPE = "application/vnd.google-apps.folder"
            self.token_path = "token.pickle"
            self.use_sa = False
            self.service = None

        def authorize(self):
            return FakeDriveService()

        def get_files_by_folder_id(self, folder_id, item_type=""):
            return list(items_by_folder.get(folder_id, []))

        def get_id_from_url(self, link, user_id=""):
            return link

        def get_file_metadata(self, file_id):
            return {"id": file_id, "name": "Direct.mkv", "mimeType": "video/x-matroska", "size": "1024"}

    gd_helper_mod = types.ModuleType("bot.helper.mirror_leech_utils.gdrive_utils.helper")
    gd_helper_mod.GoogleDriveHelper = FakeGoogleDriveHelper
    monkeypatch.setitem(
        sys.modules, "bot.helper.mirror_leech_utils.gdrive_utils.helper", gd_helper_mod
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

    sys.modules.pop("bot.modules.gd_drive", None)
    gd_drive_mod = importlib.import_module("bot.modules.gd_drive")
    return gd_drive_mod, add_gd_mock, msg_mod


def test_drive_browse_and_copy_to_local(monkeypatch):
    items = {
        "root": [
            {
                "id": "folder1",
                "name": "Movies",
                "mimeType": "application/vnd.google-apps.folder",
            },
            {
                "id": "file1",
                "name": "clip.mp4",
                "mimeType": "video/mp4",
                "size": "2048",
            },
        ],
        "folder1": [
            {
                "id": "file2",
                "name": "movie.mkv",
                "mimeType": "video/x-matroska",
                "size": "4096",
            }
        ],
    }
    gd_drive_mod, add_gd_mock, msg_mod = _load_gd_drive(monkeypatch, items)

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    message = types.SimpleNamespace(
        id=77,
        text="/drive",
        from_user=types.SimpleNamespace(id=5001),
    )

    async def run():
        task_obj = gd_drive_mod.DriveTask(FakeClient(), message)
        ev = asyncio.create_task(task_obj.new_event())
        await asyncio.sleep(0.05)

        # Verify initial message lists items in text with Storage & number buttons
        initial_msg = msg_mod.send_message.await_args.args[1]
        initial_btns = msg_mod.send_message.await_args.args[2]
        assert "<b>Google Drive</b>" in initial_msg
        assert "1. 📁 <b>Movies</b>" in initial_msg
        assert "2. 📄 <code>clip.mp4</code>" in initial_msg
        assert "<b>Path:</b> <code>My Drive</code>" in initial_msg
        assert "<b>Items:</b> 2 | <b>Page:</b> 1/1" in initial_msg
        assert "<b>Storage:</b>" in initial_msg
        assert [(b[0], b[1]) for b in initial_btns[:2]] == [
            ("1", "drv 77 fo 0"),
            ("2", "drv 77 fi 1"),
        ]

        # Open folder "Movies" (index 0 in sorted folders-first list)
        q_folder = types.SimpleNamespace(
            data="drv 77 fo 0", message="browser_msg", answer=AsyncMock()
        )
        await captured["handler"].callback(None, q_folder)
        await asyncio.sleep(0.02)

        # Pick file "movie.mkv" (index 0 inside folder1)
        q_file = types.SimpleNamespace(
            data="drv 77 fi 0", message="browser_msg", answer=AsyncMock()
        )
        await captured["handler"].callback(None, q_file)
        await asyncio.sleep(0.02)

        # Verify action buttons include Local (/app) and Telegram
        last_buttons = msg_mod.edit_message.await_args.args[2]
        datas = [b[1] for b in last_buttons]
        assert "drv 77 act local" in datas
        assert "drv 77 act tg" in datas

        # Choose Copy to Local
        q_act = types.SimpleNamespace(
            data="drv 77 act local", message="browser_msg", answer=AsyncMock()
        )
        await captured["handler"].callback(None, q_act)
        await ev

        assert task_obj.link == "tp:file2"
        assert task_obj.name == "movie.mkv"
        assert task_obj.is_leech is False
        assert task_obj.up_dest == "local"
        add_gd_mock.assert_awaited_once_with(task_obj, "/app/.tmp_downloads/77")
        assert captured.get("removed") is True

    asyncio.run(run())


def test_drive_upload_to_telegram(monkeypatch):
    items = {
        "root": [
            {
                "id": "file1",
                "name": "doc.pdf",
                "mimeType": "application/pdf",
                "size": "512",
            }
        ]
    }
    gd_drive_mod, add_gd_mock, _ = _load_gd_drive(monkeypatch, items)

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    message = types.SimpleNamespace(
        id=88,
        text="/drive",
        from_user=types.SimpleNamespace(id=5001),
    )

    async def run():
        task_obj = gd_drive_mod.DriveTask(FakeClient(), message)
        ev = asyncio.create_task(task_obj.new_event())
        await asyncio.sleep(0.05)

        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="drv 88 fi 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="drv 88 act tg", message="browser_msg", answer=AsyncMock()),
        )
        await ev

        assert task_obj.link == "tp:file1"
        assert task_obj.is_leech is True
        assert task_obj.up_dest == ""
        add_gd_mock.assert_awaited_once_with(task_obj, "/app/.tmp_downloads/88")

    asyncio.run(run())
