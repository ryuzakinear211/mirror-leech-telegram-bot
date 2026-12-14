"""Tests for /subtitle (/sub) SubSource browser, archive extraction, and task flow."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock


def _load_subtitle_mod(monkeypatch):
    root = Path(__file__).resolve().parent.parent

    async def _makedirs(path, exist_ok=False):
        os.makedirs(path, exist_ok=exist_ok)

    aiofiles_os = types.ModuleType("aiofiles.os")
    aiofiles_os.makedirs = _makedirs
    aiofiles_mod = types.ModuleType("aiofiles")
    aiofiles_mod.__path__ = []
    aiofiles_mod.os = aiofiles_os
    monkeypatch.setitem(sys.modules, "aiofiles", aiofiles_mod)
    monkeypatch.setitem(sys.modules, "aiofiles.os", aiofiles_os)

    httpx_mod = types.ModuleType("httpx")
    httpx_mod.AsyncClient = object
    httpx_mod.HTTPError = Exception
    httpx_mod.Timeout = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "httpx", httpx_mod)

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
        "bot.helper.mirror_leech_utils.status_utils": [
            str(root / "bot" / "helper" / "mirror_leech_utils" / "status_utils")
        ],
    }
    for name, path_list in pkg_paths.items():
        stub = types.ModuleType(name)
        stub.__path__ = path_list
        monkeypatch.setitem(sys.modules, name, stub)

    bot_mod = sys.modules["bot"]
    bot_mod.DOWNLOAD_DIR = "/app/.tmp_downloads/"
    bot_mod.LOGGER = types.SimpleNamespace(
        info=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
    )
    bot_mod.bot_loop = types.SimpleNamespace(create_task=lambda coro: coro)
    bot_mod.task_dict = {}
    bot_mod.task_dict_lock = asyncio.Lock()

    class FakeConfig:
        LOCAL_DOWNLOAD_DIR = "/app/downloads"
        SUBSOURCE_API_KEY = "sk_test_dummy"
        CMD_SUFFIX = ""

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
    status_utils_mod.MirrorStatus = types.SimpleNamespace(STATUS_DOWNLOAD="Download")
    status_utils_mod.get_readable_file_size = lambda n: f"{int(n)}B"
    status_utils_mod.get_readable_time = lambda s: f"{int(s)}s"
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.status_utils", status_utils_mod)

    task_mgr_mod = types.ModuleType("bot.helper.ext_utils.task_manager")
    task_mgr_mod.check_running_tasks = AsyncMock(return_value=(False, None))
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.task_manager", task_mgr_mod)

    queue_status_mod = types.ModuleType(
        "bot.helper.mirror_leech_utils.status_utils.queue_status"
    )
    queue_status_mod.QueueStatus = object
    monkeypatch.setitem(
        sys.modules,
        "bot.helper.mirror_leech_utils.status_utils.queue_status",
        queue_status_mod,
    )

    class FakeTaskListener:
        def __init__(self):
            self.mid = self.message.id
            self.user = self.message.from_user
            self.user_id = self.user.id
            self.user_dict = {}
            self.is_cancelled = False
            self.is_leech = False
            self.is_local = False
            self.local_flat = False
            self.up_dest = ""
            self.name = ""
            self.size = 0
            self.tag = "@tester"
            self.thumb = None
            self.on_download_start = AsyncMock()
            self.on_download_complete = AsyncMock()
            self.on_download_error = AsyncMock()

        async def get_tag(self, text):
            self.tag = "@tester"

        async def before_start(self):
            self.is_local = not self.is_leech and self.up_dest == "local"

    listener_mod = types.ModuleType("bot.helper.listeners.task_listener")
    listener_mod.TaskListener = FakeTaskListener
    monkeypatch.setitem(sys.modules, "bot.helper.listeners.task_listener", listener_mod)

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
    msg_mod.send_status_message = AsyncMock()
    monkeypatch.setitem(sys.modules, "bot.helper.telegram_helper.message_utils", msg_mod)

    sys.modules.pop("bot.helper.telegram_helper.bot_commands", None)
    sys.modules.pop("bot.modules.subtitle", None)
    mod = importlib.import_module("bot.modules.subtitle")
    return mod, msg_mod


def test_parse_args_and_cd_filename(monkeypatch):
    mod, _ = _load_subtitle_mod(monkeypatch)
    assert mod._parse_subtitle_args("/sub Interstellar") == ("Interstellar", "")
    assert mod._parse_subtitle_args("/subtitle Interstellar -l id") == (
        "Interstellar",
        "indonesian",
    )
    assert mod._parse_subtitle_args("/sub tt0816692 --lang en") == (
        "tt0816692",
        "english",
    )
    assert (
        mod._extract_filename_from_cd(
            'attachment; filename="interstellar-2014_indonesian_10022637-[SubSource].zip"',
            "fallback.zip",
        )
        == "interstellar-2014_indonesian_10022637-[SubSource].zip"
    )


def test_extract_subtitle_archive_single_multi_flatten_and_zipslip(monkeypatch):
    mod, _ = _load_subtitle_mod(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        # Single file archive + unsafe entry + macOS metadata ignored
        z1 = os.path.join(tmp, "movie_id.zip")
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("Interstellar.2014.id.srt", "1\n00:00:01,000 --> 00:00:02,000\nHalo\n")
            zf.writestr("../evil.srt", "bad")
            zf.writestr("__MACOSX/._Interstellar.2014.id.srt", "junk")
        assert mod._list_safe_zip_members(z1) == ["Interstellar.2014.id.srt"]
        name1 = mod._extract_subtitle_archive(z1, tmp)
        assert name1 == "Interstellar.2014.id.srt"
        assert os.path.isfile(os.path.join(tmp, name1))
        assert not os.path.exists(z1)
        assert not os.path.exists(os.path.join(os.path.dirname(tmp), "evil.srt"))

    with tempfile.TemporaryDirectory() as tmp:
        # Multi-file pack extracts into folder (flatten=False)
        z2 = os.path.join(tmp, "season1.zip")
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr("ep01.srt", "ep1")
            zf.writestr("ep02.srt", "ep2")
        assert len(mod._list_safe_zip_members(z2)) == 2
        name2 = mod._extract_subtitle_archive(z2, tmp, flatten=False)
        assert name2 == "season1"
        assert os.path.isfile(os.path.join(tmp, "season1", "ep01.srt"))
        assert os.path.isfile(os.path.join(tmp, "season1", "ep02.srt"))

    with tempfile.TemporaryDirectory() as tmp:
        # Multi-file pack with single top-level folder unwraps cleanly (no double folder)
        z3 = os.path.join(tmp, "archive_wrapper.zip")
        with zipfile.ZipFile(z3, "w") as zf:
            zf.writestr("Stranger.Things.S01/ep01.srt", "ep1")
            zf.writestr("Stranger.Things.S01/ep02.srt", "ep2")
        name3 = mod._extract_subtitle_archive(z3, tmp, flatten=False)
        assert name3 == "Stranger.Things.S01"
        assert os.path.isfile(os.path.join(tmp, "Stranger.Things.S01", "ep01.srt"))
        assert os.path.isfile(os.path.join(tmp, "Stranger.Things.S01", "ep02.srt"))

    with tempfile.TemporaryDirectory() as tmp:
        # Multi-file pack with flatten=True flattens subfolders & deduplicates names
        z4 = os.path.join(tmp, "nested_pack.zip")
        with zipfile.ZipFile(z4, "w") as zf:
            zf.writestr("cd1/ep01.srt", "first")
            zf.writestr("cd2/ep01.srt", "dup")
            zf.writestr("cd2/ep02.srt", "second")
        name4 = mod._extract_subtitle_archive(z4, tmp, flatten=True)
        assert name4 == "nested_pack"
        out_files = sorted(os.listdir(os.path.join(tmp, "nested_pack")))
        assert out_files == ["ep01 (1).srt", "ep01.srt", "ep02.srt"]


def test_group_search_results_and_tv_season_picker(monkeypatch):
    mod, msg_mod = _load_subtitle_mod(monkeypatch)

    raw_results = [
        {
            "movieId": 404,
            "title": "Stranger Things",
            "type": "tvseries",
            "season": 4,
            "releaseYear": 2022,
            "imdbId": "tt4574334",
            "subtitleCount": 167,
        },
        {
            "movieId": 101,
            "title": "Stranger Things",
            "type": "tvseries",
            "season": 1,
            "releaseYear": 2016,
            "imdbId": "tt4574334",
            "subtitleCount": 327,
        },
        {
            "movieId": 100,
            "title": "Stranger Things",
            "type": "tvseries",
            "season": 0,
            "releaseYear": 2016,
            "imdbId": "tt4574334",
            "subtitleCount": 8,
        },
        {
            "movieId": 202,
            "title": "Stranger Things",
            "type": "tvseries",
            "season": 2,
            "releaseYear": 2017,
            "imdbId": "tt4574334",
            "subtitleCount": 209,
        },
        {
            "movieId": 999,
            "title": "Stranger Things: One Last Adventure",
            "type": "movie",
            "releaseYear": 2026,
            "imdbId": "tt9999999",
            "subtitleCount": 12,
        },
    ]

    groups = mod._group_search_results(raw_results)
    assert len(groups) == 2
    tv = groups[0]
    assert tv["kind"] == "tvseries"
    assert tv["title"] == "Stranger Things"
    assert tv["releaseYear"] == 2016
    assert tv["subtitleCount"] == 711
    assert [s["season"] for s in tv["seasons"]] == [1, 2, 4, 0]
    assert groups[1]["kind"] == "movie"

    fake_api = types.SimpleNamespace(
        search_movies=AsyncMock(return_value=raw_results),
        list_subtitles=AsyncMock(
            return_value=(
                [
                    {
                        "subtitleId": 55501,
                        "movieId": 202,
                        "language": "indonesian",
                        "releaseInfo": ["Stranger.Things.S02.ALL.WEBRip"],
                        "size": 90000,
                        "downloads": 50,
                    }
                ],
                {"page": 1, "limit": 10, "total": 1, "pages": 1},
            )
        ),
    )

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    listener = types.SimpleNamespace(
        mid=77,
        user_id=1001,
        message="orig_msg",
        client=FakeClient(),
        is_cancelled=False,
    )

    async def run():
        browser = mod.SubSourceBrowser(listener, fake_api, query="Stranger Things")
        ev = asyncio.create_task(browser.browse())
        await asyncio.sleep(0.05)

        search_msg = msg_mod.send_message.await_args.args[1]
        assert "1. 📺 <b>Stranger Things (2016)</b> <i>(4 seasons · 711 subs)</i>" in search_msg
        assert "2. 🎬 <b>Stranger Things: One Last Adventure (2026)</b>" in search_msg

        # Select TV series #1 -> should open Season picker
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="sub 77 grp 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)

        season_msg = msg_mod.edit_message.await_args.args[1]
        assert "SubSource — Select Season" in season_msg
        assert "1. 📁 <b>Season 1</b> <i>(327 subs)</i>" in season_msg
        assert "2. 📁 <b>Season 2</b> <i>(209 subs)</i>" in season_msg
        assert "3. 📁 <b>Season 4</b> <i>(167 subs)</i>" in season_msg
        assert "4. 📁 <b>Season 0 (Specials)</b> <i>(8 subs)</i>" in season_msg
        season_btns = [b[1] for b in msg_mod.edit_message.await_args.args[2]]
        assert "sub 77 sea 1" in season_btns
        assert "sub 77 back_groups" in season_btns

        # Pick Season 2 (index 1 -> movieId 202)
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="sub 77 sea 1", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)
        fake_api.list_subtitles.assert_awaited_with(
            movie_id=202, language="", page=1, limit=10
        )
        sub_btns = [b[1] for b in msg_mod.edit_message.await_args.args[2]]
        assert "sub 77 back_seasons" in sub_btns

        # Go back to seasons, then pick Season 2 again -> pick sub -> Copy to Local
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(
                data="sub 77 back_seasons", message="browser_msg", answer=AsyncMock()
            ),
        )
        await asyncio.sleep(0.02)
        assert "SubSource — Select Season" in msg_mod.edit_message.await_args.args[1]

        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="sub 77 sea 1", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="sub 77 pick 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(
                data="sub 77 act local", message="browser_msg", answer=AsyncMock()
            ),
        )

        movie, sub, action = await ev
        assert movie["movieId"] == 202
        assert movie["season"] == 2
        assert sub["subtitleId"] == 55501
        assert action == "local"
        assert captured.get("removed") is True

    asyncio.run(run())


def test_extract_mode_selector_choices_and_cancel(monkeypatch):
    mod, msg_mod = _load_subtitle_mod(monkeypatch)

    async def _run_choice(choice_cmd):
        captured = {}

        class FakeClient:
            def add_handler(self, handler, group=0):
                captured["handler"] = handler
                return (handler, group)

            def remove_handler(self, handler, group=0):
                captured["removed"] = True

        listener = types.SimpleNamespace(
            mid=88,
            user_id=1001,
            message="orig_msg",
            client=FakeClient(),
            is_cancelled=False,
        )
        selector = mod.ExtractModeSelector(
            listener, "Stranger.Things.S01.zip", file_count=8, timeout=5
        )
        task = asyncio.create_task(selector.choose())
        await asyncio.sleep(0.05)

        sent_btns = msg_mod.send_message.await_args.args[2]
        datas = [b[1] for b in sent_btns]
        assert datas == ["subext 88 folder", "subext 88 flat", "subext 88 cancel"]

        await captured["handler"].callback(
            None,
            types.SimpleNamespace(
                data=f"subext 88 {choice_cmd}",
                message="browser_msg",
                answer=AsyncMock(),
            ),
        )
        res = await task
        assert captured.get("removed") is True
        return res

    assert asyncio.run(_run_choice("folder")) == "folder"
    assert asyncio.run(_run_choice("flat")) == "flat"
    try:
        asyncio.run(_run_choice("cancel"))
        raise AssertionError("Expected ValueError on cancel")
    except ValueError as e:
        assert "cancelled" in str(e).lower()


def test_subsource_browser_search_filter_and_action(monkeypatch):
    mod, msg_mod = _load_subtitle_mod(monkeypatch)

    fake_api = types.SimpleNamespace(
        search_movies=AsyncMock(
            return_value=[
                {
                    "movieId": 47379,
                    "title": "Interstellar",
                    "type": "movie",
                    "releaseYear": 2014,
                    "subtitleCount": 356,
                },
                {
                    "movieId": 141399,
                    "title": "The Science of Interstellar",
                    "type": "movie",
                    "releaseYear": 2014,
                    "subtitleCount": 11,
                },
            ]
        ),
        list_subtitles=AsyncMock(
            return_value=(
                [
                    {
                        "subtitleId": 10022637,
                        "movieId": 47379,
                        "language": "indonesian",
                        "releaseInfo": ["Interstellar (2014)"],
                        "size": 48381,
                        "downloads": 469,
                        "releaseType": "bluray",
                        "productionType": "retail",
                        "contributors": [{"displayname": "Bhonat"}],
                    }
                ],
                {"page": 1, "limit": 10, "total": 1, "pages": 1},
            )
        ),
    )

    captured = {}

    class FakeClient:
        def add_handler(self, handler, group=0):
            captured["handler"] = handler
            return (handler, group)

        def remove_handler(self, handler, group=0):
            captured["removed"] = True

    listener = types.SimpleNamespace(
        mid=33,
        user_id=1001,
        message="orig_msg",
        client=FakeClient(),
        is_cancelled=False,
    )

    async def run():
        browser = mod.SubSourceBrowser(listener, fake_api, query="Interstellar")
        ev = asyncio.create_task(browser.browse())
        await asyncio.sleep(0.05)

        search_msg = msg_mod.send_message.await_args.args[1]
        assert "1. 🎬 <b>Interstellar (2014)</b>" in search_msg

        # Pick movie #1
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(data="sub 33 grp 0", message="browser_msg", answer=AsyncMock()),
        )
        await asyncio.sleep(0.02)

        # Filter Indonesian
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(
                data="sub 33 lang indonesian", message="browser_msg", answer=AsyncMock()
            ),
        )
        await asyncio.sleep(0.02)
        fake_api.list_subtitles.assert_awaited_with(
            movie_id=47379, language="indonesian", page=1, limit=10
        )

        # Pick subtitle #1
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(
                data="sub 33 pick 0", message="browser_msg", answer=AsyncMock()
            ),
        )
        await asyncio.sleep(0.02)

        action_btns = msg_mod.edit_message.await_args.args[2]
        datas = [b[1] for b in action_btns]
        assert "sub 33 act local" in datas
        assert "sub 33 act tg" in datas

        # Choose Copy to Local
        await captured["handler"].callback(
            None,
            types.SimpleNamespace(
                data="sub 33 act local", message="browser_msg", answer=AsyncMock()
            ),
        )
        movie, sub, action = await ev
        assert movie["movieId"] == 47379
        assert sub["subtitleId"] == 10022637
        assert action == "local"
        assert captured.get("removed") is True

    asyncio.run(run())


def test_subsource_task_waits_for_extract_mode_before_starting_status(monkeypatch):
    mod, msg_mod = _load_subtitle_mod(monkeypatch)

    with tempfile.TemporaryDirectory() as tmp:
        mod.DOWNLOAD_DIR = tmp.rstrip(os.sep) + os.sep

        captured = {}

        class FakeClient:
            def add_handler(self, handler, group=0):
                captured["handler"] = handler
                return (handler, group)

            def remove_handler(self, handler, group=0):
                captured["removed"] = True

        async def fake_browse(self, keep_message_on_action=False):
            assert keep_message_on_action is True
            self._reply_to = "browser_msg"
            return (
                {"movieId": 202, "title": "Stranger Things", "season": 2},
                {
                    "subtitleId": 55501,
                    "releaseInfo": ["Stranger.Things.S02.WEBRip"],
                    "size": 100,
                },
                "local",
            )

        async def fake_fetch_archive(self):
            os.makedirs(self._dest_dir, exist_ok=True)
            zpath = os.path.join(self._dest_dir, "Stranger.Things.S02.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("ep01.srt", "1\nhello\n")
                zf.writestr("ep02.srt", "2\nworld\n")
            self.processed_bytes = os.path.getsize(zpath)
            self.total_bytes = self.processed_bytes
            self._download_elapsed = 0.05
            return zpath, "Stranger.Things.S02.zip"

        monkeypatch.setattr(mod.SubSourceBrowser, "browse", fake_browse)
        monkeypatch.setattr(mod.SubSourceDownload, "fetch_archive", fake_fetch_archive)

        fake_msg = types.SimpleNamespace(
            id=91,
            text="/sub Stranger Things",
            reply_to_message=None,
            from_user=types.SimpleNamespace(id=1001),
        )
        task = mod.SubSourceTask(FakeClient(), fake_msg)

        async def run():
            ev = asyncio.create_task(task.new_event())
            await asyncio.sleep(0.05)

            # While waiting for user to choose extract mode, status must NOT have started.
            assert msg_mod.send_status_message.await_count == 0
            assert task.on_download_start.await_count == 0
            assert 91 not in mod.task_dict
            assert "Multi-File Subtitle (2 files)" in msg_mod.edit_message.await_args.args[1]

            # User chooses "Extract Without Folder" (flat)
            await captured["handler"].callback(
                None,
                types.SimpleNamespace(
                    data="subext 91 flat", message="browser_msg", answer=AsyncMock()
                ),
            )
            await ev

            assert task.local_flat is True
            assert task.on_download_start.await_count == 1
            assert msg_mod.send_status_message.await_count == 1
            assert task.on_download_complete.await_count == 1
            assert 91 in mod.task_dict
            extracted_dir = os.path.join(tmp, "91", task.name)
            assert sorted(os.listdir(extracted_dir)) == ["ep01.srt", "ep02.srt"]

        asyncio.run(run())


def test_subsource_task_cancel_extract_mode_never_starts_status(monkeypatch):
    mod, msg_mod = _load_subtitle_mod(monkeypatch)

    with tempfile.TemporaryDirectory() as tmp:
        mod.DOWNLOAD_DIR = tmp.rstrip(os.sep) + os.sep

        captured = {}

        class FakeClient:
            def add_handler(self, handler, group=0):
                captured["handler"] = handler
                return (handler, group)

            def remove_handler(self, handler, group=0):
                captured["removed"] = True

        async def fake_browse(self, keep_message_on_action=False):
            self._reply_to = "browser_msg"
            return (
                {"movieId": 202, "title": "Stranger Things", "season": 2},
                {"subtitleId": 55501, "releaseInfo": ["Pack"], "size": 100},
                "local",
            )

        async def fake_fetch_archive(self):
            os.makedirs(self._dest_dir, exist_ok=True)
            zpath = os.path.join(self._dest_dir, "Pack.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("ep01.srt", "1")
                zf.writestr("ep02.srt", "2")
            return zpath, "Pack.zip"

        monkeypatch.setattr(mod.SubSourceBrowser, "browse", fake_browse)
        monkeypatch.setattr(mod.SubSourceDownload, "fetch_archive", fake_fetch_archive)

        fake_msg = types.SimpleNamespace(
            id=92,
            text="/sub Stranger Things",
            reply_to_message=None,
            from_user=types.SimpleNamespace(id=1001),
        )
        task = mod.SubSourceTask(FakeClient(), fake_msg)

        async def run():
            ev = asyncio.create_task(task.new_event())
            await asyncio.sleep(0.05)

            assert msg_mod.send_status_message.await_count == 0
            assert task.on_download_start.await_count == 0
            assert 92 not in mod.task_dict

            await captured["handler"].callback(
                None,
                types.SimpleNamespace(
                    data="subext 92 cancel", message="browser_msg", answer=AsyncMock()
                ),
            )
            await ev

            assert msg_mod.send_status_message.await_count == 0
            assert task.on_download_start.await_count == 0
            assert task.on_download_complete.await_count == 0
            assert 92 not in mod.task_dict
            assert not os.path.exists(os.path.join(tmp, "92"))

        asyncio.run(run())
