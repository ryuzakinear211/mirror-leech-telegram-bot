from aiofiles.os import makedirs as aiomakedirs
from asyncio import Event, wait_for
from functools import partial
from html import escape
from httpx import AsyncClient, HTTPError, Timeout
from os import listdir, makedirs, path as ospath, remove as osremove
from pyrogram.filters import regex, user
from pyrogram.handlers import CallbackQueryHandler
from re import IGNORECASE, fullmatch, search as re_search, sub as re_sub
from secrets import token_urlsafe
from shutil import move as shutil_move, rmtree as shutil_rmtree
from time import time
from urllib.parse import unquote
from zipfile import ZipFile, is_zipfile

from .. import (
    DOWNLOAD_DIR,
    LOGGER,
    bot_loop,
    task_dict,
    task_dict_lock,
)
from ..core.config_manager import Config
from ..helper.ext_utils.bot_utils import new_task, sync_to_async
from ..helper.ext_utils.status_utils import (
    MirrorStatus,
    get_readable_file_size,
    get_readable_time,
)
from ..helper.ext_utils.task_manager import check_running_tasks
from ..helper.listeners.task_listener import TaskListener
from ..helper.mirror_leech_utils.status_utils.queue_status import QueueStatus
from ..helper.telegram_helper.bot_commands import BotCommands
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
    send_status_message,
)

SUBSOURCE_API_BASE = "https://api.subsource.net/api/v1"
LIST_LIMIT = 10

_LANG_ALIASES = {
    "id": "indonesian",
    "indo": "indonesian",
    "ind": "indonesian",
    "en": "english",
    "eng": "english",
    "ms": "malay",
    "my": "malay",
    "ja": "japanese",
    "jp": "japanese",
    "ko": "korean",
    "kr": "korean",
    "zh": "chinese",
    "cn": "chinese",
    "es": "spanish",
    "fr": "french",
    "de": "german",
    "ar": "arabic",
    "vi": "vietnamese",
    "th": "thai",
    "pt": "portuguese",
    "ru": "russian",
    "tr": "turkish",
    "it": "italian",
    "nl": "dutch",
    "pl": "polish",
}

_LANG_SHORT = {
    "indonesian": "ID",
    "english": "EN",
    "malay": "MS",
    "japanese": "JA",
    "korean": "KO",
    "chinese": "ZH",
    "spanish": "ES",
    "french": "FR",
    "german": "DE",
    "arabic": "AR",
    "vietnamese": "VI",
    "thai": "TH",
    "portuguese": "PT",
    "russian": "RU",
    "turkish": "TR",
    "italian": "IT",
}


def _normalize_language(lang: str) -> str:
    cleaned = (lang or "").strip().lower()
    if not cleaned or cleaned == "all":
        return ""
    return _LANG_ALIASES.get(cleaned, cleaned)


def _lang_badge(lang: str) -> str:
    low = (lang or "").strip().lower()
    if low in _LANG_SHORT:
        return _LANG_SHORT[low]
    return low[:3].upper() if low else "?"


def _truncate_name(text: str, max_len: int = 70) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 1]}…"


def _sanitize_filename(name: str, fallback: str = "subtitle.srt") -> str:
    cleaned = ospath.basename(name or "").strip().strip('"').strip("'")
    cleaned = re_sub(r'[\\/:*?"<>|]+', "_", cleaned)
    return cleaned or fallback


def _extract_filename_from_cd(header_val: str | None, fallback: str) -> str:
    if not header_val:
        return _sanitize_filename(fallback)
    match_ext = re_search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)", header_val)
    if match_ext:
        return _sanitize_filename(unquote(match_ext.group(1)), fallback)
    match_plain = re_search(r'filename\s*=\s*"?([^";\r\n]+)"?', header_val)
    if match_plain:
        return _sanitize_filename(match_plain.group(1), fallback)
    return _sanitize_filename(fallback)


def _parse_subtitle_args(text: str) -> tuple[str, str]:
    tokens = text.split()
    if not tokens:
        return "", ""
    args = tokens[1:]
    language = ""
    query_parts = []
    idx = 0
    while idx < len(args):
        if args[idx] in ("-l", "--lang") and idx + 1 < len(args):
            language = _normalize_language(args[idx + 1])
            idx += 2
            continue
        query_parts.append(args[idx])
        idx += 1
    return " ".join(query_parts).strip(), language


def _group_search_results(movies: list[dict]) -> list[dict]:
    """Group TV series seasons under a single series entry; keep movies standalone."""
    groups = []
    tv_index = {}

    for item in movies:
        if item.get("type") == "tvseries":
            imdb_id = (item.get("imdbId") or "").strip().lower()
            title_key = (item.get("title") or "").strip().lower()
            year = item.get("releaseYear")
            group_key = ("imdb", imdb_id) if imdb_id else ("title", title_key)
            if group_key not in tv_index:
                entry = {
                    "kind": "tvseries",
                    "title": item.get("title") or "Unknown",
                    "releaseYear": year,
                    "imdbId": item.get("imdbId"),
                    "seasons": [],
                    "subtitleCount": 0,
                }
                tv_index[group_key] = entry
                groups.append(entry)
            entry = tv_index[group_key]
            entry["seasons"].append(item)
            entry["subtitleCount"] += int(item.get("subtitleCount") or 0)
            if year and (not entry["releaseYear"] or year < entry["releaseYear"]):
                entry["releaseYear"] = year
        else:
            groups.append(
                {
                    "kind": "movie",
                    "title": item.get("title") or "Unknown",
                    "releaseYear": item.get("releaseYear"),
                    "imdbId": item.get("imdbId"),
                    "movie": item,
                    "subtitleCount": int(item.get("subtitleCount") or 0),
                }
            )

    for g in groups:
        if g["kind"] == "tvseries":
            g["seasons"].sort(
                key=lambda s: (
                    s.get("season") is None,
                    s.get("season") == 0,
                    int(s["season"]) if s.get("season") is not None else 9999,
                )
            )
    return groups


def _season_label(season_item: dict) -> str:
    season_num = season_item.get("season")
    if season_num is None:
        return season_item.get("title") or "Season"
    if int(season_num) == 0:
        return "Season 0 (Specials)"
    return f"Season {season_num}"


def _list_safe_zip_members(archive_path: str) -> list[str]:
    if not is_zipfile(archive_path):
        return []
    members = []
    with ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_name = info.filename.replace("\\", "/")
            if (
                member_name.startswith("/")
                or ".." in member_name.split("/")
                or member_name.startswith("__MACOSX/")
                or ospath.basename(member_name).startswith("._")
            ):
                continue
            safe_rel = ospath.normpath(member_name.lstrip("/"))
            if safe_rel.startswith("..") or ospath.isabs(safe_rel):
                continue
            members.append(info.filename)
    return members


def _extract_subtitle_archive(
    archive_path: str, dest_dir: str, flatten: bool = False
) -> str:
    """Safely extract subtitle zip into dest_dir and return the final top-level entry name."""
    if not is_zipfile(archive_path):
        return ospath.basename(archive_path)

    stem = ospath.splitext(ospath.basename(archive_path))[0] or "subtitles"
    extracted_files = []
    temp_extract_dir = ospath.join(dest_dir, f".extract_{stem}")
    makedirs(temp_extract_dir, exist_ok=True)
    used_flat_names = set()

    with ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_name = info.filename.replace("\\", "/")
            if (
                member_name.startswith("/")
                or ".." in member_name.split("/")
                or member_name.startswith("__MACOSX/")
                or ospath.basename(member_name).startswith("._")
            ):
                continue
            safe_rel = ospath.normpath(member_name.lstrip("/"))
            if safe_rel.startswith("..") or ospath.isabs(safe_rel):
                continue

            if flatten:
                base = _sanitize_filename(ospath.basename(safe_rel), "subtitle.srt")
                cand = base
                if cand.lower() in used_flat_names:
                    b_stem, b_ext = ospath.splitext(base)
                    n = 1
                    while f"{b_stem} ({n}){b_ext}".lower() in used_flat_names:
                        n += 1
                    cand = f"{b_stem} ({n}){b_ext}"
                used_flat_names.add(cand.lower())
                out_path = ospath.join(temp_extract_dir, cand)
            else:
                out_path = ospath.join(temp_extract_dir, safe_rel)
                makedirs(ospath.dirname(out_path), exist_ok=True)

            with zf.open(info, "r") as src, open(out_path, "wb") as dst:
                dst.write(src.read())
            extracted_files.append(out_path)

    if not extracted_files:
        shutil_rmtree(temp_extract_dir, ignore_errors=True)
        return ospath.basename(archive_path)

    osremove(archive_path)
    if len(extracted_files) == 1:
        single_src = extracted_files[0]
        final_name = _sanitize_filename(ospath.basename(single_src), f"{stem}.srt")
        final_path = ospath.join(dest_dir, final_name)
        shutil_move(single_src, final_path)
        shutil_rmtree(temp_extract_dir, ignore_errors=True)
        return final_name

    if not flatten:
        top_entries = listdir(temp_extract_dir)
        if len(top_entries) == 1:
            only_entry = ospath.join(temp_extract_dir, top_entries[0])
            if ospath.isdir(only_entry):
                folder_name = _sanitize_filename(top_entries[0], stem)
                final_folder = ospath.join(dest_dir, folder_name)
                shutil_move(only_entry, final_folder)
                shutil_rmtree(temp_extract_dir, ignore_errors=True)
                return folder_name

    folder_name = _sanitize_filename(stem, "subtitles")
    final_folder = ospath.join(dest_dir, folder_name)
    shutil_move(temp_extract_dir, final_folder)
    return folder_name


@new_task
async def _extract_mode_callback(_, query, obj):
    await query.answer()
    data = query.data.split()
    choice = data[2] if len(data) > 2 else "cancel"
    if choice in ("folder", "flat"):
        obj.choice = choice
    else:
        obj.choice = None
        obj.error = "Task has been cancelled!"
        obj.listener.is_cancelled = True
    obj.event.set()


class ExtractModeSelector:
    def __init__(
        self,
        listener,
        archive_name: str,
        file_count: int,
        timeout: int = 60,
        reply_to=None,
    ):
        self.listener = listener
        self._archive_name = archive_name
        self._file_count = file_count
        self._timeout = timeout
        self._reply_to = reply_to
        self.event = Event()
        self.choice = None
        self.error = ""

    async def choose(self) -> str:
        mid = self.listener.mid
        local_dir = Config.LOCAL_DOWNLOAD_DIR or "/app/downloads"
        buttons = ButtonMaker()
        buttons.data_button(
            "📂 Extract with Folder",
            f"subext {mid} folder",
            style="blue",
        )
        buttons.data_button(
            "📄 Extract Without Folder",
            f"subext {mid} flat",
            style="green",
        )
        buttons.data_button("❌ Cancel", f"subext {mid} cancel", "footer", style="red")

        msg = (
            f"<b>Multi-File Subtitle ({self._file_count} files)</b>\n\n"
            f"• <b>Archive:</b> <code>{escape(_truncate_name(self._archive_name, 100))}</code>\n"
            f"• <b>Destination:</b> <code>{escape(local_dir)}</code>\n\n"
            f"<b>Choose Extract Mode:</b>\n"
            f"<i>Timeout: {self._timeout}s</i>"
        )

        pfunc = partial(_extract_mode_callback, obj=self)
        handler = self.listener.client.add_handler(
            CallbackQueryHandler(
                pfunc,
                filters=regex(f"^subext {mid} ") & user(self.listener.user_id),
            ),
            group=-1,
        )
        try:
            markup = buttons.build_menu(1, f_cols=1)
            if self._reply_to is None:
                self._reply_to = await send_message(
                    self.listener.message, msg, markup
                )
            else:
                await edit_message(self._reply_to, msg, markup)
            await wait_for(self.event.wait(), timeout=self._timeout)
        except Exception:
            self.choice = None
            self.error = "Timed Out. Task has been cancelled!"
            self.listener.is_cancelled = True
        finally:
            self.listener.client.remove_handler(*handler)
            if self._reply_to is not None:
                await delete_message(self._reply_to)
                self._reply_to = None

        if not self.choice:
            raise ValueError(self.error or "Task has been cancelled!")
        return self.choice


class SubSourceClient:
    def __init__(self, api_key: str):
        self._api_key = (api_key or "").strip()
        if not self._api_key:
            raise ValueError("SUBSOURCE_API_KEY is not configured!")

    def _headers(self, accept_json: bool = True) -> dict:
        headers = {
            "X-API-Key": self._api_key,
            "User-Agent": "mltb/1.0",
        }
        if accept_json:
            headers["Accept"] = "application/json"
        return headers

    async def search_movies(self, query: str) -> list[dict]:
        query = query.strip()
        if fullmatch(r"tt\d+", query, IGNORECASE):
            params = {"searchType": "imdb", "imdb": query.lower()}
        else:
            params = {"searchType": "text", "q": query}

        async with AsyncClient(timeout=Timeout(20.0)) as client:
            resp = await client.get(
                f"{SUBSOURCE_API_BASE}/movies/search",
                params=params,
                headers=self._headers(),
            )
            payload = resp.json()
            if resp.status_code != 200 or not payload.get("success", False):
                err_msg = (
                    payload.get("message")
                    or payload.get("error")
                    or f"HTTP {resp.status_code}"
                )
                raise RuntimeError(f"SubSource search failed: {err_msg}")
            return payload.get("data") or []

    async def list_subtitles(
        self,
        movie_id: int,
        language: str = "",
        page: int = 1,
        limit: int = LIST_LIMIT,
    ) -> tuple[list[dict], dict]:
        params = {
            "movieId": movie_id,
            "page": page,
            "limit": limit,
        }
        if language:
            params["language"] = language

        async with AsyncClient(timeout=Timeout(20.0)) as client:
            resp = await client.get(
                f"{SUBSOURCE_API_BASE}/subtitles",
                params=params,
                headers=self._headers(),
            )
            payload = resp.json()
            if resp.status_code != 200 or not payload.get("success", False):
                err_msg = (
                    payload.get("message")
                    or payload.get("error")
                    or f"HTTP {resp.status_code}"
                )
                raise RuntimeError(f"SubSource subtitle list failed: {err_msg}")
            return payload.get("data") or [], payload.get("pagination") or {}


class SubSourceStatus:
    def __init__(self, listener, obj, gid):
        self.listener = listener
        self._obj = obj
        self._gid = gid
        self.tool = "subsource"

    def processed_bytes(self):
        return get_readable_file_size(self._obj.processed_bytes)

    def size(self):
        total = self._obj.total_bytes or self.listener.size
        return get_readable_file_size(total)

    def status(self):
        return MirrorStatus.STATUS_DOWNLOAD

    def name(self):
        return self.listener.name

    def progress(self):
        total = self._obj.total_bytes or self.listener.size
        try:
            pct = self._obj.processed_bytes / total * 100
        except Exception:
            pct = 0
        return f"{round(min(pct, 100), 2)}%"

    def speed(self):
        return f"{get_readable_file_size(self._obj.speed)}/s"

    def eta(self):
        total = self._obj.total_bytes or self.listener.size
        try:
            seconds = (total - self._obj.processed_bytes) / self._obj.speed
            return get_readable_time(max(seconds, 0))
        except Exception:
            return "-"

    def gid(self):
        return self._gid

    def task(self):
        return self._obj


class SubSourceDownload:
    def __init__(
        self,
        listener,
        api_key: str,
        subtitle_id: int,
        dest_dir: str,
        fallback_name: str,
    ):
        self._listener = listener
        self._api_key = api_key
        self._subtitle_id = subtitle_id
        self._dest_dir = dest_dir
        self._fallback_name = fallback_name
        self._start_time = time()
        self._download_elapsed = None
        self.processed_bytes = 0
        self.total_bytes = listener.size or 0
        self.is_cancelled = False

    @property
    def speed(self):
        elapsed = (
            self._download_elapsed
            if self._download_elapsed is not None
            else (time() - self._start_time)
        )
        if elapsed <= 0:
            return 0
        return self.processed_bytes / elapsed

    async def fetch_archive(self) -> tuple[str, str]:
        await aiomakedirs(self._dest_dir, exist_ok=True)
        url = f"{SUBSOURCE_API_BASE}/subtitles/{self._subtitle_id}/download"
        headers = {
            "X-API-Key": self._api_key,
            "User-Agent": "mltb/1.0",
        }
        self._start_time = time()
        self._download_elapsed = None
        async with AsyncClient(
            follow_redirects=True, timeout=Timeout(30.0)
        ) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "ignore")[:300]
                    raise RuntimeError(
                        f"SubSource download failed (HTTP {resp.status_code}): {body}"
                    )
                content_length = resp.headers.get("Content-Length")
                if content_length and content_length.isdigit():
                    self.total_bytes = int(content_length)
                    self._listener.size = self.total_bytes

                filename = _extract_filename_from_cd(
                    resp.headers.get("Content-Disposition"),
                    self._fallback_name,
                )
                archive_path = ospath.join(self._dest_dir, filename)
                with open(archive_path, "wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if self.is_cancelled or self._listener.is_cancelled:
                            return "", ""
                        fh.write(chunk)
                        self.processed_bytes += len(chunk)

        self._download_elapsed = max(time() - self._start_time, 1e-6)
        if not self.total_bytes and self.processed_bytes:
            self.total_bytes = self.processed_bytes
            self._listener.size = self.processed_bytes
        return archive_path, filename

    async def download(
        self, prefetched_path: str | None = None, flatten: bool = False
    ):
        try:
            if prefetched_path:
                archive_path = prefetched_path
            else:
                archive_path, _ = await self.fetch_archive()
                if not archive_path:
                    return

            if self.is_cancelled or self._listener.is_cancelled:
                return

            final_name = await sync_to_async(
                _extract_subtitle_archive, archive_path, self._dest_dir, flatten
            )
            self._listener.name = final_name
            LOGGER.info(
                f"SubSource downloaded: {final_name} (id={self._subtitle_id}, flat={flatten})"
            )
            await self._listener.on_download_complete()
        except (HTTPError, Exception) as e:
            if not self.is_cancelled and not self._listener.is_cancelled:
                LOGGER.error(f"SubSource download error: {e}")
                await self._listener.on_download_error(str(e))

    async def cancel_task(self):
        self.is_cancelled = True
        self._listener.is_cancelled = True
        LOGGER.info(f"Cancelling SubSource Download: {self._listener.name}")
        await self._listener.on_download_error("Download cancelled by user!")


@new_task
async def _subtitle_callback(_, query, obj):
    await query.answer()
    data = query.data.split()
    if len(data) < 3:
        return
    cmd = data[2]
    if cmd == "cancel":
        obj.action = None
        obj.error = "Task has been cancelled!"
        obj.listener.is_cancelled = True
        obj.event.set()
        return
    if obj.query_proc:
        return
    obj.query_proc = True
    try:
        if cmd == "mpre":
            obj.group_iter_start = max(0, obj.group_iter_start - LIST_LIMIT)
            await obj.render_groups()
        elif cmd == "mnex":
            if obj.group_iter_start + LIST_LIMIT < len(obj.groups):
                obj.group_iter_start += LIST_LIMIT
            await obj.render_groups()
        elif cmd == "grp":
            idx = int(data[3])
            grp = obj.groups[idx]
            if grp["kind"] == "tvseries":
                obj.selected_series = grp
                obj.season_iter_start = 0
                await obj.render_seasons()
            else:
                obj.selected_series = None
                obj.selected_movie = grp["movie"]
                obj.sub_page = 1
                await obj.fetch_and_render_subtitles()
        elif cmd == "sepre":
            obj.season_iter_start = max(0, obj.season_iter_start - LIST_LIMIT)
            await obj.render_seasons()
        elif cmd == "senex":
            if obj.selected_series and obj.season_iter_start + LIST_LIMIT < len(
                obj.selected_series["seasons"]
            ):
                obj.season_iter_start += LIST_LIMIT
            await obj.render_seasons()
        elif cmd == "sea":
            idx = int(data[3])
            obj.selected_movie = obj.selected_series["seasons"][idx]
            obj.sub_page = 1
            await obj.fetch_and_render_subtitles()
        elif cmd == "spre":
            if obj.sub_page > 1:
                obj.sub_page -= 1
                await obj.fetch_and_render_subtitles()
        elif cmd == "snex":
            total_pages = int(obj.sub_pagination.get("pages", 1))
            if obj.sub_page < total_pages:
                obj.sub_page += 1
                await obj.fetch_and_render_subtitles()
        elif cmd == "lang":
            lang_val = data[3] if len(data) > 3 else "all"
            obj.language = _normalize_language(lang_val)
            obj.sub_page = 1
            await obj.fetch_and_render_subtitles()
        elif cmd == "pick":
            idx = int(data[3])
            obj.selected_subtitle = obj.subtitles[idx]
            await obj.render_action()
        elif cmd == "back_groups":
            obj.selected_series = None
            obj.selected_movie = None
            obj.selected_subtitle = None
            await obj.render_groups()
        elif cmd == "back_seasons":
            obj.selected_movie = None
            obj.selected_subtitle = None
            await obj.render_seasons()
        elif cmd == "back_subs":
            obj.selected_subtitle = None
            await obj.render_subtitles()
        elif cmd == "act":
            act = data[3] if len(data) > 3 else ""
            if act in ("local", "tg") and obj.selected_subtitle:
                obj.action = act
                obj.event.set()
    except Exception as e:
        LOGGER.error(f"SubSource callback error: {e}")
        obj.error = str(e)
        obj.listener.is_cancelled = True
        obj.event.set()
    finally:
        obj.query_proc = False


class SubSourceBrowser:
    def __init__(
        self,
        listener,
        client: SubSourceClient,
        query: str,
        language: str = "",
        timeout: int = 240,
    ):
        self.listener = listener
        self.api = client
        self.query = query
        self.language = _normalize_language(language)
        self._timeout = timeout
        self._time = time()
        self._reply_to = None
        self.event = Event()
        self.query_proc = False
        self.groups = []
        self.group_iter_start = 0
        self.selected_series = None
        self.season_iter_start = 0
        self.selected_movie = None
        self.subtitles = []
        self.sub_page = 1
        self.sub_pagination = {}
        self.selected_subtitle = None
        self.action = None
        self.error = ""

    async def _send_or_edit(self, msg: str, buttons):
        if self.listener.is_cancelled:
            return
        if self._reply_to is None:
            self._reply_to = await send_message(self.listener.message, msg, buttons)
        else:
            await edit_message(self._reply_to, msg, buttons)

    def _movie_display_title(self, movie: dict) -> str:
        title = movie.get("title") or "Unknown"
        season = movie.get("season")
        year = movie.get("releaseYear")
        parts = [title]
        if season is not None:
            parts.append(_season_label(movie))
        text = " — ".join(parts)
        if year:
            text += f" ({year})"
        return text

    async def render_groups(self):
        total = len(self.groups)
        pages = max(1, (total + LIST_LIMIT - 1) // LIST_LIMIT)
        if self.group_iter_start >= total:
            self.group_iter_start = 0
        page = (self.group_iter_start // LIST_LIMIT) + 1

        mid = self.listener.mid
        buttons = ButtonMaker()
        lines = []
        slice_items = self.groups[
            self.group_iter_start : self.group_iter_start + LIST_LIMIT
        ]
        for offset, grp in enumerate(slice_items):
            orig_idx = self.group_iter_start + offset
            num = orig_idx + 1
            title = grp["title"]
            year_str = f" ({grp['releaseYear']})" if grp.get("releaseYear") else ""
            safe_title = escape(_truncate_name(f"{title}{year_str}"))
            if grp["kind"] == "tvseries":
                season_cnt = len(grp["seasons"])
                s_word = "season" if season_cnt == 1 else "seasons"
                meta = f" <i>({season_cnt} {s_word} · {grp['subtitleCount']} subs)</i>"
                lines.append(f"{num}. 📺 <b>{safe_title}</b>{meta}")
            else:
                meta = f" <i>({grp['subtitleCount']} subs)</i>"
                lines.append(f"{num}. 🎬 <b>{safe_title}</b>{meta}")
            buttons.data_button(str(num), f"sub {mid} grp {orig_idx}")

        if total > LIST_LIMIT:
            if self.group_iter_start > 0:
                buttons.data_button("⬅️ Prev", f"sub {mid} mpre", "footer")
            if self.group_iter_start + LIST_LIMIT < total:
                buttons.data_button("Next ➡️", f"sub {mid} mnex", "footer")
        buttons.data_button("❌ Cancel", f"sub {mid} cancel", "footer", style="red")

        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        body = "\n".join(lines) if lines else "<i>No results found.</i>"
        msg = (
            f"<b>SubSource — Search</b>\n\n"
            f"{body}\n\n"
            f"<b>Query:</b> <code>{escape(self.query)}</code>\n"
            f"<b>Results:</b> {total} | <b>Page:</b> {page}/{pages}\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, f_cols=2))

    async def render_seasons(self):
        series = self.selected_series
        seasons = series["seasons"]
        total = len(seasons)
        pages = max(1, (total + LIST_LIMIT - 1) // LIST_LIMIT)
        if self.season_iter_start >= total:
            self.season_iter_start = 0
        page = (self.season_iter_start // LIST_LIMIT) + 1

        mid = self.listener.mid
        buttons = ButtonMaker()
        lines = []
        slice_items = seasons[
            self.season_iter_start : self.season_iter_start + LIST_LIMIT
        ]
        for offset, s_item in enumerate(slice_items):
            orig_idx = self.season_iter_start + offset
            num = orig_idx + 1
            label = escape(_season_label(s_item))
            sub_cnt = s_item.get("subtitleCount")
            cnt_str = f" <i>({sub_cnt} subs)</i>" if sub_cnt is not None else ""
            lines.append(f"{num}. 📁 <b>{label}</b>{cnt_str}")
            buttons.data_button(str(num), f"sub {mid} sea {orig_idx}")

        if total > LIST_LIMIT:
            if self.season_iter_start > 0:
                buttons.data_button("⬅️ Prev", f"sub {mid} sepre", "footer")
            if self.season_iter_start + LIST_LIMIT < total:
                buttons.data_button("Next ➡️", f"sub {mid} senex", "footer")
        if len(self.groups) > 1:
            buttons.data_button("⬆️ Back", f"sub {mid} back_groups", "footer")
        buttons.data_button("❌ Cancel", f"sub {mid} cancel", "footer", style="red")

        year_str = f" ({series['releaseYear']})" if series.get("releaseYear") else ""
        series_title = escape(f"{series['title']}{year_str}")
        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        msg = (
            f"<b>SubSource — Select Season</b>\n"
            f"📺 <b>{series_title}</b>\n\n"
            f"{chr(10).join(lines)}\n\n"
            f"<b>Seasons:</b> {total} | <b>Page:</b> {page}/{pages}\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, f_cols=2))

    async def fetch_and_render_subtitles(self):
        movie_id = self.selected_movie["movieId"]
        self.subtitles, self.sub_pagination = await self.api.list_subtitles(
            movie_id=movie_id,
            language=self.language,
            page=self.sub_page,
            limit=LIST_LIMIT,
        )
        await self.render_subtitles()

    async def render_subtitles(self):
        mid = self.listener.mid
        buttons = ButtonMaker()

        for label, code in (
            ("🇮🇩 ID", "indonesian"),
            ("🇬🇧 EN", "english"),
            ("🌐 All", "all"),
        ):
            active = (code == "all" and not self.language) or (self.language == code)
            btn_text = f"✅ {label}" if active else label
            buttons.data_button(btn_text, f"sub {mid} lang {code}", "header")

        page = int(self.sub_pagination.get("page", self.sub_page))
        total_pages = max(1, int(self.sub_pagination.get("pages", 1)))
        total_items = int(self.sub_pagination.get("total", len(self.subtitles)))
        start_num = (page - 1) * LIST_LIMIT

        lines = []
        for idx, sub in enumerate(self.subtitles):
            num = start_num + idx + 1
            releases = sub.get("releaseInfo") or []
            rel_name = releases[0] if releases else f"Subtitle #{sub.get('subtitleId')}"
            safe_rel = escape(_truncate_name(rel_name, 62))
            badge = _lang_badge(sub.get("language", ""))
            meta_parts = []
            if sub.get("size"):
                meta_parts.append(get_readable_file_size(float(sub["size"])))
            if sub.get("downloads") is not None:
                meta_parts.append(f"⬇ {sub['downloads']}")
            if sub.get("hearingImpaired"):
                meta_parts.append("HI")
            meta_str = f" <i>({' · '.join(meta_parts)})</i>" if meta_parts else ""
            lines.append(f"{num}. 📄 <code>{safe_rel}</code> [{badge}]{meta_str}")
            buttons.data_button(str(num), f"sub {mid} pick {idx}")

        if page > 1:
            buttons.data_button("⬅️ Prev", f"sub {mid} spre", "footer")
        if page < total_pages:
            buttons.data_button("Next ➡️", f"sub {mid} snex", "footer")
        if self.selected_series is not None:
            buttons.data_button("⬆️ Back", f"sub {mid} back_seasons", "footer")
        elif len(self.groups) > 1:
            buttons.data_button("⬆️ Back", f"sub {mid} back_groups", "footer")
        buttons.data_button("❌ Cancel", f"sub {mid} cancel", "footer", style="red")

        icon = "📺" if self.selected_movie.get("type") == "tvseries" else "🎬"
        mv_title = escape(self._movie_display_title(self.selected_movie))
        lang_label = self.language.title() if self.language else "All"
        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        body = (
            "\n".join(lines)
            if lines
            else f"<i>No subtitles found for language: {escape(lang_label)}</i>"
        )
        msg = (
            f"<b>SubSource — Subtitles</b>\n"
            f"{icon} <b>{mv_title}</b>\n\n"
            f"{body}\n\n"
            f"<b>Language:</b> <code>{escape(lang_label)}</code>\n"
            f"<b>Items:</b> {total_items} | <b>Page:</b> {page}/{total_pages}\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, h_cols=3, f_cols=2))

    async def render_action(self):
        sub = self.selected_subtitle
        mid = self.listener.mid
        local_dir = Config.LOCAL_DOWNLOAD_DIR or "/app/downloads"
        mv_title = self._movie_display_title(self.selected_movie)
        releases = sub.get("releaseInfo") or []
        rel_text = releases[0] if releases else f"Subtitle #{sub.get('subtitleId')}"
        lang = (sub.get("language") or "unknown").title()
        size_line = (
            f"• <b>Size:</b> {get_readable_file_size(float(sub['size']))}\n"
            if sub.get("size")
            else ""
        )
        type_parts = [
            p for p in (sub.get("releaseType"), sub.get("productionType")) if p
        ]
        type_line = (
            f"• <b>Type:</b> {escape(' / '.join(type_parts))}\n" if type_parts else ""
        )
        contributors = sub.get("contributors") or []
        uploader = contributors[0].get("displayname") if contributors else ""
        uploader_line = f"• <b>Uploader:</b> {escape(uploader)}\n" if uploader else ""
        downloads_line = (
            f"• <b>Downloads:</b> {sub['downloads']}\n"
            if sub.get("downloads") is not None
            else ""
        )

        buttons = ButtonMaker()
        buttons.data_button(
            f"📁 Copy to Local ({local_dir})",
            f"sub {mid} act local",
            style="blue",
        )
        buttons.data_button(
            "📤 Upload to Telegram",
            f"sub {mid} act tg",
            style="green",
        )
        buttons.data_button("⬅️ Back", f"sub {mid} back_subs", "footer")
        buttons.data_button("❌ Cancel", f"sub {mid} cancel", "footer", style="red")

        msg = (
            f"<b>Selected Subtitle:</b>\n\n"
            f"• <b>Title:</b> <code>{escape(mv_title)}</code>\n"
            f"• <b>Release:</b> <code>{escape(_truncate_name(rel_text, 120))}</code>\n"
            f"• <b>Language:</b> {escape(lang)}\n"
            f"{type_line}"
            f"{size_line}"
            f"{downloads_line}"
            f"{uploader_line}\n"
            f"<b>Choose Action:</b>"
        )
        await self._send_or_edit(msg, buttons.build_menu(1, f_cols=2))

    async def browse(self, keep_message_on_action: bool = False):
        raw_movies = await self.api.search_movies(self.query)
        if not raw_movies:
            raise ValueError(f"No movies or shows found for: {self.query}")

        self.groups = _group_search_results(raw_movies)

        mid = self.listener.mid
        pfunc = partial(_subtitle_callback, obj=self)
        handler = self.listener.client.add_handler(
            CallbackQueryHandler(
                pfunc,
                filters=regex(f"^sub {mid} ") & user(self.listener.user_id),
            ),
            group=-1,
        )
        try:
            if len(self.groups) == 1:
                only = self.groups[0]
                if only["kind"] == "tvseries":
                    self.selected_series = only
                    self.season_iter_start = 0
                    await self.render_seasons()
                else:
                    self.selected_movie = only["movie"]
                    self.sub_page = 1
                    await self.fetch_and_render_subtitles()
            else:
                await self.render_groups()
            await wait_for(self.event.wait(), timeout=self._timeout)
        except Exception as e:
            if not self.error:
                self.error = (
                    "Timed Out. Task has been cancelled!"
                    if isinstance(e, TimeoutError)
                    else str(e)
                )
            self.listener.is_cancelled = True
        finally:
            self.listener.client.remove_handler(*handler)
            should_keep = (
                keep_message_on_action
                and bool(self.action)
                and bool(self.selected_subtitle)
                and not self.listener.is_cancelled
            )
            if self._reply_to is not None and not should_keep:
                await delete_message(self._reply_to)
                self._reply_to = None

        if not self.action or not self.selected_subtitle or self.listener.is_cancelled:
            raise ValueError(self.error or "Task has been cancelled!")
        return self.selected_movie, self.selected_subtitle, self.action


class SubSourceTask(TaskListener):
    def __init__(self, client, message):
        self.message = message
        self.client = client
        self.multi_tag = None
        self.options = ""
        self.same_dir = {}
        self.bulk = []
        super().__init__()
        self.thumb = ""

    async def new_event(self):
        text_lines = self.message.text.split("\n")
        query, language = _parse_subtitle_args(text_lines[0])
        if not query and (reply_to := self.message.reply_to_message):
            if reply_to.text:
                query = reply_to.text.split("\n", 1)[0].strip()

        await self.get_tag(text_lines)

        if not query:
            cmd_main = BotCommands.SubtitleCommand[0]
            cmd_alias = BotCommands.SubtitleCommand[1]
            await send_message(
                self.message,
                f"<b>SubSource Subtitle Search</b>\n\n"
                f"<b>Usage:</b>\n"
                f"<code>/{cmd_main} &lt;title or IMDb ID&gt; [-l language]</code>\n"
                f"<code>/{cmd_alias} Interstellar</code>\n"
                f"<code>/{cmd_alias} Stranger Things -l id</code>\n"
                f"<code>/{cmd_alias} tt0816692 -l en</code>",
            )
            return

        api_key = (Config.SUBSOURCE_API_KEY or "").strip()
        if not api_key:
            await send_message(
                self.message,
                f"{self.tag} SUBSOURCE_API_KEY is not configured! Set it in config.py or /bsetting.",
            )
            return

        api_client = SubSourceClient(api_key)
        browser = SubSourceBrowser(self, api_client, query=query, language=language)
        try:
            movie, subtitle, action = await browser.browse(keep_message_on_action=True)
        except Exception as e:
            await send_message(self.message, f"{self.tag} {escape(str(e))}")
            return

        browser_msg = browser._reply_to
        sub_id = subtitle["subtitleId"]
        releases = subtitle.get("releaseInfo") or []
        base_label = (
            releases[0] if releases else f"{movie.get('title', 'subtitle')}_{sub_id}"
        )
        fallback_name = _sanitize_filename(
            f"{base_label}.zip", f"subtitle_{sub_id}.zip"
        )
        self.name = _sanitize_filename(base_label, f"subtitle_{sub_id}")
        self.size = int(subtitle["size"]) if subtitle.get("size") else 0

        if action == "local":
            self.is_leech = False
            self.up_dest = "local"
        else:
            self.is_leech = True
            self.up_dest = ""

        try:
            await self.before_start()
        except Exception as e:
            if browser_msg is not None:
                await delete_message(browser_msg)
            await send_message(self.message, f"{self.tag} {escape(str(e))}")
            return

        dl_dir = f"{DOWNLOAD_DIR}{self.mid}"
        downloader = SubSourceDownload(self, api_key, sub_id, dl_dir, fallback_name)
        prefetched_path = None
        flatten = False

        if self.is_local:
            if browser_msg is not None:
                await edit_message(
                    browser_msg,
                    f"<b>SubSource</b>\n\n⏳ Checking subtitle archive: <code>{escape(_truncate_name(self.name, 100))}</code>",
                )
            try:
                prefetched_path, filename = await downloader.fetch_archive()
            except (HTTPError, Exception) as e:
                if browser_msg is not None:
                    await delete_message(browser_msg)
                shutil_rmtree(dl_dir, ignore_errors=True)
                LOGGER.error(f"SubSource download error: {e}")
                await send_message(self.message, f"{self.tag} {escape(str(e))}")
                return

            if not prefetched_path or self.is_cancelled:
                if browser_msg is not None:
                    await delete_message(browser_msg)
                shutil_rmtree(dl_dir, ignore_errors=True)
                return

            zip_members = await sync_to_async(_list_safe_zip_members, prefetched_path)
            if len(zip_members) > 1:
                selector = ExtractModeSelector(
                    self, filename, len(zip_members), reply_to=browser_msg
                )
                browser_msg = None
                try:
                    mode = await selector.choose()
                except ValueError as cancel_err:
                    shutil_rmtree(dl_dir, ignore_errors=True)
                    await send_message(
                        self.message, f"{self.tag} {escape(str(cancel_err))}"
                    )
                    return
                flatten = mode == "flat"
                self.local_flat = flatten
            elif browser_msg is not None:
                await delete_message(browser_msg)
                browser_msg = None
        elif browser_msg is not None:
            await delete_message(browser_msg)
            browser_msg = None

        gid = token_urlsafe(12)
        add_to_queue, event = await check_running_tasks(self)
        if add_to_queue:
            LOGGER.info(f"Added to Queue/Download: {self.name}")
            async with task_dict_lock:
                task_dict[self.mid] = QueueStatus(self, gid, "dl")
            await self.on_download_start()
            await send_status_message(self.message)
            await event.wait()
            if self.is_cancelled:
                shutil_rmtree(dl_dir, ignore_errors=True)
                return

        async with task_dict_lock:
            task_dict[self.mid] = SubSourceStatus(self, downloader, gid)

        if add_to_queue:
            LOGGER.info(f"Start Queued SubSource Download: {self.name}")
        else:
            LOGGER.info(f"SubSource Download started: {self.name} (id={sub_id})")
            await self.on_download_start()
            await send_status_message(self.message)

        await downloader.download(prefetched_path=prefetched_path, flatten=flatten)


async def subtitle_search(client, message):
    bot_loop.create_task(SubSourceTask(client, message).new_event())
