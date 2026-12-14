"""Tests for local download destination uploader, LocalStatus, and upload selector."""

from __future__ import annotations

import asyncio
import importlib
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock


def _setup_stubs(monkeypatch, local_dir="/app/downloads"):
    root = Path(__file__).resolve().parent.parent

    async def _makedirs(path, exist_ok=False):
        os.makedirs(path, exist_ok=exist_ok)

    async def _exists(path):
        return os.path.exists(path)

    async def _isfile(path):
        return os.path.isfile(path)

    async def _isdir(path):
        return os.path.isdir(path)

    async def _remove(path):
        os.remove(path)

    async def _rmtree(path, ignore_errors=False):
        shutil.rmtree(path, ignore_errors=ignore_errors)

    aiofiles_os = types.ModuleType("aiofiles.os")
    aiofiles_os.makedirs = _makedirs
    aiofiles_os.remove = _remove
    aiofiles_os.path = types.SimpleNamespace(
        exists=_exists, isfile=_isfile, isdir=_isdir
    )

    aiofiles_mod = types.ModuleType("aiofiles")
    aiofiles_mod.__path__ = []
    aiofiles_mod.os = aiofiles_os

    aioshutil_mod = types.ModuleType("aioshutil")
    aioshutil_mod.rmtree = _rmtree

    monkeypatch.setitem(sys.modules, "aiofiles", aiofiles_mod)
    monkeypatch.setitem(sys.modules, "aiofiles.os", aiofiles_os)
    monkeypatch.setitem(sys.modules, "aioshutil", aioshutil_mod)

    pkg_paths = {
        "bot": [str(root / "bot")],
        "bot.core": [str(root / "bot" / "core")],
        "bot.helper": [str(root / "bot" / "helper")],
        "bot.helper.ext_utils": [str(root / "bot" / "helper" / "ext_utils")],
        "bot.helper.telegram_helper": [str(root / "bot" / "helper" / "telegram_helper")],
        "bot.helper.mirror_leech_utils": [str(root / "bot" / "helper" / "mirror_leech_utils")],
        "bot.helper.mirror_leech_utils.upload_utils": [
            str(root / "bot" / "helper" / "mirror_leech_utils" / "upload_utils")
        ],
        "bot.helper.mirror_leech_utils.status_utils": [
            str(root / "bot" / "helper" / "mirror_leech_utils" / "status_utils")
        ],
    }
    for name, path_list in pkg_paths.items():
        stub = types.ModuleType(name)
        stub.__path__ = path_list
        monkeypatch.setitem(sys.modules, name, stub)

    sys.modules["bot"].LOGGER = types.SimpleNamespace(
        info=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
    )

    class FakeConfig:
        LOCAL_DOWNLOAD_DIR = local_dir
        DEFAULT_UPLOAD = "gd"
        GDRIVE_ID = ""
        RCLONE_PATH = ""
        BUZZHEAVIER_ACCOUNT_ID = ""

    config_mod = types.ModuleType("bot.core.config_manager")
    config_mod.Config = FakeConfig
    monkeypatch.setitem(sys.modules, "bot.core.config_manager", config_mod)

    async def _sync_to_async(func, *args, **kwargs):
        return func(*args, **kwargs)

    def _new_task(func):
        return func

    bot_utils_mod = types.ModuleType("bot.helper.ext_utils.bot_utils")
    bot_utils_mod.sync_to_async = _sync_to_async
    bot_utils_mod.new_task = _new_task
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.bot_utils", bot_utils_mod)

    async def _count_files_and_folders(opath):
        total_files = 0
        total_folders = 0
        for _, dirs, files in os.walk(opath):
            total_files += len(files)
            total_folders += len(dirs)
        return total_folders, total_files

    files_utils_mod = types.ModuleType("bot.helper.ext_utils.files_utils")
    files_utils_mod.count_files_and_folders = _count_files_and_folders
    files_utils_mod.get_mime_type = lambda p: "text/plain"
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.files_utils", files_utils_mod)

    status_utils_mod = types.ModuleType("bot.helper.ext_utils.status_utils")
    status_utils_mod.MirrorStatus = types.SimpleNamespace(STATUS_UPLOAD="Upload")
    status_utils_mod.get_readable_file_size = lambda n: f"{int(n)}B"
    status_utils_mod.get_readable_time = lambda s: f"{int(s)}s"
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.status_utils", status_utils_mod)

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

    class FakeButtonMaker:
        def __init__(self):
            self.buttons = []
            self.menu_args = None

        def data_button(self, label, data, position=None, style=None):
            self.buttons.append((label, data, position, style))

        def build_menu(self, b_cols=1, h_cols=8, f_cols=8):
            self.menu_args = (b_cols, h_cols, f_cols)
            return list(self.buttons)

    btn_mod = types.ModuleType("bot.helper.telegram_helper.button_build")
    btn_mod.ButtonMaker = FakeButtonMaker
    monkeypatch.setitem(sys.modules, "bot.helper.telegram_helper.button_build", btn_mod)

    msg_mod = types.ModuleType("bot.helper.telegram_helper.message_utils")
    msg_mod.send_message = AsyncMock(return_value="prompt_msg")
    msg_mod.edit_message = AsyncMock()
    msg_mod.delete_message = AsyncMock()
    monkeypatch.setitem(sys.modules, "bot.helper.telegram_helper.message_utils", msg_mod)

    for m in (
        "bot.helper.mirror_leech_utils.upload_utils.local_uploader",
        "bot.helper.mirror_leech_utils.upload_utils.upload_selector",
        "bot.helper.mirror_leech_utils.status_utils.local_status",
    ):
        sys.modules.pop(m, None)

    local_mod = importlib.import_module(
        "bot.helper.mirror_leech_utils.upload_utils.local_uploader"
    )
    selector_mod = importlib.import_module(
        "bot.helper.mirror_leech_utils.upload_utils.upload_selector"
    )
    status_mod = importlib.import_module(
        "bot.helper.mirror_leech_utils.status_utils.local_status"
    )
    return local_mod, selector_mod, status_mod, FakeConfig, msg_mod


def test_resolve_local_dest(monkeypatch):
    local_mod, _, _, _, _ = _setup_stubs(monkeypatch, local_dir="/app/downloads")
    assert local_mod.resolve_local_dest("local") == "/app/downloads"
    assert local_mod.resolve_local_dest("local:") == "/app/downloads"
    assert local_mod.resolve_local_dest("local:/custom/path/") == "/custom/path"
    expected_sub = os.path.normpath(os.path.join("/app/downloads", "movies"))
    assert local_mod.resolve_local_dest("local:movies") == expected_sub


def test_local_uploader_file_and_collision(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        src_dir = os.path.join(tmp, "dl")
        dst_dir = os.path.join(tmp, "saved")
        os.makedirs(src_dir)

        local_mod, _, status_mod, _, _ = _setup_stubs(monkeypatch, local_dir=dst_dir)

        f1 = os.path.join(src_dir, "movie.mkv")
        Path(f1).write_text("first-file", encoding="utf-8")

        listener1 = types.SimpleNamespace(
            up_dest="local",
            name="movie.mkv",
            size=10,
            seed=False,
            is_cancelled=False,
            on_upload_complete=AsyncMock(),
            on_upload_error=AsyncMock(),
        )
        uploader1 = local_mod.LocalUploader(listener1, f1)
        st = status_mod.LocalStatus(listener1, uploader1, "gid123")
        assert st.status() == "Upload"
        assert st.name() == "movie.mkv"
        assert st.gid() == "gid123"
        assert st.tool == "local"

        asyncio.run(uploader1.upload())

        assert not os.path.exists(f1)
        saved1 = os.path.join(dst_dir, "movie.mkv")
        assert Path(saved1).read_text(encoding="utf-8") == "first-file"
        assert st.progress() == "100.0%"
        listener1.on_upload_complete.assert_awaited_once()
        kwargs1 = listener1.on_upload_complete.await_args.kwargs
        assert kwargs1["link"] == ""
        assert kwargs1["files"] == 1
        assert kwargs1["folders"] == 0
        assert kwargs1["rclone_path"] == saved1

        f2 = os.path.join(src_dir, "movie.mkv")
        Path(f2).write_text("second-file", encoding="utf-8")

        listener2 = types.SimpleNamespace(
            up_dest="local",
            name="movie.mkv",
            size=11,
            seed=False,
            is_cancelled=False,
            on_upload_complete=AsyncMock(),
            on_upload_error=AsyncMock(),
        )
        asyncio.run(local_mod.LocalUploader(listener2, f2).upload())

        saved2 = os.path.join(dst_dir, "movie (1).mkv")
        assert Path(saved1).read_text(encoding="utf-8") == "first-file"
        assert Path(saved2).read_text(encoding="utf-8") == "second-file"


def test_local_uploader_folder_and_seed_copy(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        src_dir = os.path.join(tmp, "dl", "album")
        sub_dir = os.path.join(src_dir, "cd1")
        dst_dir = os.path.join(tmp, "saved")
        os.makedirs(sub_dir)
        Path(os.path.join(sub_dir, "track1.mp3")).write_bytes(b"123")
        Path(os.path.join(src_dir, "cover.jpg")).write_bytes(b"456")

        local_mod, _, _, _, _ = _setup_stubs(monkeypatch, local_dir=dst_dir)

        listener = types.SimpleNamespace(
            up_dest="local",
            name="album",
            size=6,
            seed=True,
            is_cancelled=False,
            on_upload_complete=AsyncMock(),
            on_upload_error=AsyncMock(),
        )
        uploader = local_mod.LocalUploader(listener, src_dir)
        asyncio.run(uploader.upload())

        assert uploader.processed_bytes == 6
        assert os.path.exists(os.path.join(sub_dir, "track1.mp3"))
        saved_dir = os.path.join(dst_dir, "album")
        assert os.path.exists(os.path.join(saved_dir, "cd1", "track1.mp3"))
        kwargs = listener.on_upload_complete.await_args.kwargs
        assert kwargs["mime_type"] == "Folder"
        assert kwargs["folders"] == 1
        assert kwargs["files"] == 2


def test_local_uploader_flat_dir(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        src_dir = os.path.join(tmp, "dl", "season1_pack")
        sub_dir = os.path.join(src_dir, "nested")
        dst_dir = os.path.join(tmp, "saved")
        os.makedirs(sub_dir)
        os.makedirs(dst_dir)
        Path(os.path.join(dst_dir, "ep01.srt")).write_bytes(b"existing")
        Path(os.path.join(sub_dir, "ep01.srt")).write_bytes(b"1234")
        Path(os.path.join(src_dir, "ep02.srt")).write_bytes(b"56789")

        local_mod, _, _, _, _ = _setup_stubs(monkeypatch, local_dir=dst_dir)

        listener = types.SimpleNamespace(
            up_dest="local",
            name="season1_pack",
            size=9,
            seed=False,
            local_flat=True,
            is_cancelled=False,
            on_upload_complete=AsyncMock(),
            on_upload_error=AsyncMock(),
        )
        uploader = local_mod.LocalUploader(listener, src_dir)
        asyncio.run(uploader.upload())

        assert uploader.processed_bytes == 9
        assert Path(os.path.join(dst_dir, "ep01.srt")).read_bytes() == b"existing"
        assert Path(os.path.join(dst_dir, "ep01 (1).srt")).read_bytes() == b"1234"
        assert Path(os.path.join(dst_dir, "ep02.srt")).read_bytes() == b"56789"
        assert not os.path.exists(os.path.join(dst_dir, "season1_pack"))
        kwargs = listener.on_upload_complete.await_args.kwargs
        assert kwargs["mime_type"] == "Files"
        assert kwargs["folders"] == 0
        assert kwargs["files"] == 2
        assert kwargs["rclone_path"] == dst_dir


def test_upload_selector_local_and_gdrive_buttons(monkeypatch):
    _, selector_mod, _, FakeConfig, msg_mod = _setup_stubs(
        monkeypatch, local_dir="/app/downloads"
    )
    FakeConfig.GDRIVE_ID = "root"

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    listener = types.SimpleNamespace(
        mid=42,
        user_id=1001,
        user_dict={},
        message="orig_msg",
        client=FakeClient(),
        is_cancelled=False,
        _dest_msg=None,
    )

    async def run():
        selector = selector_mod.UploadDestinationSelector(listener, timeout=5)
        task = asyncio.create_task(selector.choose())
        await asyncio.sleep(0.05)

        sent_buttons = msg_mod.send_message.await_args.args[2]
        btn_datas = [b[1] for b in sent_buttons]
        btn_styles = {b[1]: b[3] for b in sent_buttons}
        assert "updest 42 local" in btn_datas
        assert "updest 42 gd" in btn_datas
        assert "updest 42 cancel" in btn_datas
        assert btn_styles["updest 42 local"] == "blue"
        assert btn_styles["updest 42 gd"] == "green"
        assert btn_styles["updest 42 cancel"] == "red"

        fake_query = types.SimpleNamespace(
            data="updest 42 local",
            message="prompt_msg",
            answer=AsyncMock(),
        )
        await captured["handler"].callback(None, fake_query)
        result = await task
        assert result == "local"
        msg_mod.delete_message.assert_awaited_once_with("prompt_msg")
        msg_mod.edit_message.assert_not_awaited()
        assert captured.get("removed") is True

    asyncio.run(run())


def test_upload_selector_hides_gd_when_not_configured_and_handles_cancel(monkeypatch):
    _, selector_mod, _, FakeConfig, msg_mod = _setup_stubs(
        monkeypatch, local_dir="/app/downloads"
    )
    FakeConfig.GDRIVE_ID = ""

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    listener = types.SimpleNamespace(
        mid=99,
        user_id=1001,
        user_dict={},
        message="orig_msg",
        client=FakeClient(),
        is_cancelled=False,
        _dest_msg=None,
    )

    async def run():
        selector = selector_mod.UploadDestinationSelector(listener, timeout=5)
        selector._has_gdrive_token = AsyncMock(return_value=False)
        task = asyncio.create_task(selector.choose())
        await asyncio.sleep(0.05)

        sent_buttons = msg_mod.send_message.await_args.args[2]
        btn_datas = [b[1] for b in sent_buttons]
        assert "updest 99 local" in btn_datas
        assert "updest 99 gd" not in btn_datas
        assert "updest 99 gdl" not in btn_datas

        fake_query = types.SimpleNamespace(
            data="updest 99 cancel",
            message="prompt_msg",
            answer=AsyncMock(),
        )
        await captured["handler"].callback(None, fake_query)
        try:
            await task
            raise AssertionError("Expected ValueError on cancel")
        except ValueError as e:
            assert "cancelled" in str(e).lower()
        assert listener.is_cancelled is True

    asyncio.run(run())
