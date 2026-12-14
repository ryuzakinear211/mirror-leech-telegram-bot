from aiofiles import open as aiopen
from aiofiles.os import path as aiopath
from asyncio import Event, gather, wait_for
from configparser import RawConfigParser
from functools import partial
from html import escape
from json import loads
from natsort import natsorted
from pyrogram.filters import regex, user
from pyrogram.handlers import CallbackQueryHandler
from time import time

from .. import DOWNLOAD_DIR, LOGGER, bot_loop
from ..core.config_manager import Config
from ..helper.ext_utils.bot_utils import cmd_exec, new_task
from ..helper.ext_utils.status_utils import (
    get_readable_file_size,
    get_readable_time,
)
from ..helper.listeners.task_listener import TaskListener
from ..helper.mirror_leech_utils.download_utils.rclone_download import (
    add_rclone_download,
)
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)

LIST_LIMIT = 10


def _truncate_name(text: str, max_len: int = 80) -> str:
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 1]}…"


@new_task
async def _rclone_callback(_, query, obj):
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
        if cmd == "owner":
            obj.config_path = "rclone.conf"
            obj.config_prefix = ""
            obj.remote = ""
            obj.path = ""
            await obj.list_remotes()
        elif cmd == "user":
            obj.config_path = obj.user_rcc_path
            obj.config_prefix = "mt:"
            obj.remote = ""
            obj.path = ""
            await obj.list_remotes()
        elif cmd == "re":
            idx = int(data[3])
            obj.remote = f"{obj.sections[idx]}:"
            obj.path = ""
            await obj.fetch_and_render_items()
        elif cmd == "pre":
            obj.iter_start = max(0, obj.iter_start - LIST_LIMIT)
            await obj.render_items()
        elif cmd == "nex":
            if obj.iter_start + LIST_LIMIT < len(obj.items_list):
                obj.iter_start += LIST_LIMIT
            await obj.render_items()
        elif cmd == "fo":
            idx = int(data[3])
            item = obj.items_list[idx]
            name = item["Path"]
            obj.path = f"{obj.path}/{name}" if obj.path else name
            await obj.fetch_and_render_items()
        elif cmd == "fi":
            idx = int(data[3])
            item = obj.items_list[idx]
            name = item["Path"]
            item_path = f"{obj.path}/{name}" if obj.path else name
            obj.selected_item = {
                "full_path": f"{obj.remote}{item_path}",
                "name": name,
                "size": float(item["Size"]) if item.get("Size", -1) >= 0 else 0,
                "is_folder": False,
            }
            await obj.render_action()
        elif cmd == "cur":
            folder_name = obj.path.rsplit("/", 1)[-1] if obj.path else obj.remote.rstrip(":")
            obj.selected_item = {
                "full_path": f"{obj.remote}{obj.path}",
                "name": folder_name,
                "size": 0,
                "is_folder": True,
            }
            await obj.render_action()
        elif cmd == "back_list":
            obj.selected_item = None
            await obj.render_items()
        elif cmd == "back":
            await obj.go_back()
        elif cmd == "back_cfg":
            await obj.list_config()
        elif cmd == "root":
            obj.path = ""
            await obj.fetch_and_render_items()
        elif cmd == "act":
            act = data[3] if len(data) > 3 else ""
            if act in ("local", "tg") and obj.selected_item:
                obj.action = act
                obj.event.set()
    except Exception as e:
        LOGGER.error(f"Rclone index callback error: {e}")
        obj.error = str(e)
        obj.listener.is_cancelled = True
        obj.event.set()
    finally:
        obj.query_proc = False


class RcloneIndexBrowser:
    def __init__(self, listener, timeout: int = 240):
        self.listener = listener
        self._timeout = timeout
        self._time = time()
        self._reply_to = None
        self._rc_owner = False
        self._rc_user = False
        self._storage_cache = {}
        self.event = Event()
        self.query_proc = False
        self.user_rcc_path = f"rclone/{self.listener.user_id}.conf"
        self.config_path = ""
        self.config_prefix = ""
        self.sections = []
        self.remote = ""
        self.path = ""
        self.items_list = []
        self.iter_start = 0
        self.selected_item = None
        self.action = None
        self.error = ""

    async def _send_or_edit(self, msg: str, buttons):
        if self.listener.is_cancelled:
            return
        if self._reply_to is None:
            self._reply_to = await send_message(self.listener.message, msg, buttons)
        else:
            await edit_message(self._reply_to, msg, buttons)

    async def _get_storage(self) -> str:
        cache_key = (self.config_path, self.remote)
        if cache_key in self._storage_cache:
            return self._storage_cache[cache_key]
        cmd = [
            "rclone",
            "about",
            "--json",
            "--config",
            self.config_path,
            self.remote,
        ]
        res, _, code = await cmd_exec(cmd)
        storage = "N/A"
        if code == 0 and res:
            try:
                data = loads(res)
                used = data.get("used")
                total = data.get("total")
                if used is not None and total:
                    storage = f"{get_readable_file_size(used)} / {get_readable_file_size(total)}"
                elif used is not None:
                    storage = f"{get_readable_file_size(used)} / Unlimited"
            except Exception:
                storage = "N/A"
        self._storage_cache[cache_key] = storage
        return storage

    async def list_config(self):
        if self._rc_user and self._rc_owner:
            mid = self.listener.mid
            buttons = ButtonMaker()
            buttons.data_button("📁 Owner Config", f"rcl {mid} owner", style="blue")
            buttons.data_button("👤 My Config", f"rcl {mid} user", style="green")
            buttons.data_button("❌ Cancel", f"rcl {mid} cancel", "footer", style="red")
            remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
            msg = (
                f"<b>Rclone</b>\n\n"
                f"Choose Rclone config:\n"
                f"<i>Timeout: {remaining}</i>"
            )
            await self._send_or_edit(msg, buttons.build_menu(1, f_cols=1))
        elif self._rc_owner:
            self.config_path = "rclone.conf"
            self.config_prefix = ""
            await self.list_remotes()
        else:
            self.config_path = self.user_rcc_path
            self.config_prefix = "mt:"
            await self.list_remotes()

    async def list_remotes(self):
        config = RawConfigParser()
        async with aiopen(self.config_path, "r") as f:
            contents = await f.read()
            config.read_string(contents)
        if config.has_section("combine"):
            config.remove_section("combine")
        self.sections = config.sections()
        if not self.sections:
            raise ValueError(f"No remotes found in {self.config_path}!")

        if len(self.sections) == 1:
            self.remote = f"{self.sections[0]}:"
            self.path = ""
            await self.fetch_and_render_items()
            return

        mid = self.listener.mid
        buttons = ButtonMaker()
        lines = []
        for idx, remote_name in enumerate(self.sections):
            num = idx + 1
            lines.append(f"{num}. ☁️ <b>{escape(_truncate_name(remote_name))}</b>")
            buttons.data_button(str(num), f"rcl {mid} re {idx}")
        if self._rc_user and self._rc_owner:
            buttons.data_button("⬆️ Back", f"rcl {mid} back_cfg", "footer")
        buttons.data_button("❌ Cancel", f"rcl {mid} cancel", "footer", style="red")
        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        msg = (
            f"<b>Rclone</b>\n\n"
            f"{chr(10).join(lines)}\n\n"
            f"<b>Remotes:</b> {len(self.sections)}\n"
            f"<b>Config:</b> <code>{escape(self.config_path)}</code>\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, f_cols=2))

    async def go_back(self):
        if self.path:
            parts = self.path.rsplit("/", 1)
            self.path = parts[0] if len(parts) > 1 else ""
            await self.fetch_and_render_items()
        elif len(self.sections) > 1:
            await self.list_remotes()
        elif self._rc_user and self._rc_owner:
            await self.list_config()
        else:
            await self.fetch_and_render_items()

    async def fetch_and_render_items(self):
        cmd = [
            "rclone",
            "lsjson",
            "--fast-list",
            "--no-mimetype",
            "--no-modtime",
            "--config",
            self.config_path,
            f"{self.remote}{self.path}",
        ]
        res, err, code = await cmd_exec(cmd)
        if code not in (0, -9):
            LOGGER.error(
                f"While rclone listing. Path: {self.remote}{self.path}. Stderr: {err}"
            )
            raise RuntimeError(err[:4000] or "Failed to list rclone path")
        if self.listener.is_cancelled:
            return

        raw_items = loads(res) if res else []
        folders = [it for it in raw_items if it.get("IsDir")]
        files = [it for it in raw_items if not it.get("IsDir")]
        self.items_list = natsorted(
            folders, key=lambda x: x["Path"].lower()
        ) + natsorted(files, key=lambda x: x["Path"].lower())
        self.iter_start = 0
        await self.render_items()

    async def render_items(self):
        items_no = len(self.items_list)
        pages = max(1, (items_no + LIST_LIMIT - 1) // LIST_LIMIT)
        if self.iter_start >= items_no:
            self.iter_start = 0
        page = (self.iter_start // LIST_LIMIT) + 1

        mid = self.listener.mid
        buttons = ButtonMaker()
        lines = []
        page_slice = self.items_list[self.iter_start : self.iter_start + LIST_LIMIT]
        for offset, item in enumerate(page_slice):
            orig_idx = self.iter_start + offset
            num = orig_idx + 1
            safe_name = escape(_truncate_name(item["Path"]))
            if item.get("IsDir"):
                lines.append(f"{num}. 📁 <b>{safe_name}</b>")
                buttons.data_button(str(num), f"rcl {mid} fo {orig_idx}")
            else:
                size_val = item.get("Size", -1)
                size_str = (
                    f" <i>({get_readable_file_size(float(size_val))})</i>"
                    if size_val is not None and size_val >= 0
                    else ""
                )
                lines.append(f"{num}. 📄 <code>{safe_name}</code>{size_str}")
                buttons.data_button(str(num), f"rcl {mid} fi {orig_idx}")

        if items_no > LIST_LIMIT:
            if self.iter_start > 0:
                buttons.data_button("⬅️ Prev", f"rcl {mid} pre", "footer")
            if self.iter_start + LIST_LIMIT < items_no:
                buttons.data_button("Next ➡️", f"rcl {mid} nex", "footer")

        if self.path:
            buttons.data_button(
                "📦 Select Folder",
                f"rcl {mid} cur",
                "footer",
                style="blue",
            )
        if self.path or len(self.sections) > 1 or (self._rc_user and self._rc_owner):
            buttons.data_button("⬆️ Back", f"rcl {mid} back", "footer")
        if self.path:
            buttons.data_button("🏠 Root", f"rcl {mid} root", "footer")
        buttons.data_button("❌ Cancel", f"rcl {mid} cancel", "footer", style="red")

        storage_str = await self._get_storage()
        cur_path = f"{self.remote}{self.path}"
        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        listing_body = "\n".join(lines) if lines else "<i>(Empty folder)</i>"
        msg = (
            f"<b>Rclone</b>\n\n"
            f"{listing_body}\n\n"
            f"<b>Path:</b> <code>{escape(cur_path)}</code>\n"
            f"<b>Items:</b> {items_no} | <b>Page:</b> {page}/{pages}\n"
            f"<b>Storage:</b> {storage_str}\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, f_cols=2))

    async def render_action(self):
        item = self.selected_item
        mid = self.listener.mid
        local_dir = Config.LOCAL_DOWNLOAD_DIR or "/app/downloads"
        item_type = "Folder" if item["is_folder"] else "File"
        size_line = (
            f"• <b>Size:</b> {get_readable_file_size(item['size'])}\n"
            if item.get("size")
            else ""
        )

        buttons = ButtonMaker()
        buttons.data_button(
            f"📁 Copy to Local ({local_dir})",
            f"rcl {mid} act local",
            style="blue",
        )
        buttons.data_button(
            "📤 Upload to Telegram",
            f"rcl {mid} act tg",
            style="green",
        )
        if self.items_list:
            buttons.data_button("⬅️ Back", f"rcl {mid} back_list", "footer")
        buttons.data_button("❌ Cancel", f"rcl {mid} cancel", "footer", style="red")

        msg = (
            f"<b>Selected Rclone Item:</b>\n\n"
            f"• <b>Name:</b> <code>{escape(item['name'])}</code>\n"
            f"• <b>Type:</b> {item_type}\n"
            f"{size_line}"
            f"• <b>Path:</b> <code>{escape(item['full_path'])}</code>\n\n"
            f"<b>Choose Action:</b>"
        )
        await self._send_or_edit(msg, buttons.build_menu(1, f_cols=2))

    async def browse(self, initial_target: str = ""):
        self._rc_user, self._rc_owner = await gather(
            aiopath.exists(self.user_rcc_path),
            aiopath.exists("rclone.conf"),
        )
        if not self._rc_owner and not self._rc_user:
            raise ValueError("Rclone config (rclone.conf) not found!")

        mid = self.listener.mid
        pfunc = partial(_rclone_callback, obj=self)
        handler = self.listener.client.add_handler(
            CallbackQueryHandler(
                pfunc,
                filters=regex(f"^rcl {mid} ") & user(self.listener.user_id),
            ),
            group=-1,
        )
        try:
            if initial_target:
                target = initial_target.strip()
                if target.startswith("mt:"):
                    if not self._rc_user:
                        raise ValueError(f"Rclone config ({self.user_rcc_path}) not found!")
                    self.config_path = self.user_rcc_path
                    self.config_prefix = "mt:"
                    target = target.split("mt:", 1)[1]
                elif self._rc_owner:
                    self.config_path = "rclone.conf"
                    self.config_prefix = ""
                else:
                    self.config_path = self.user_rcc_path
                    self.config_prefix = "mt:"

                if ":" not in target:
                    raise ValueError(
                        "Invalid rclone path! Use format: remote:path"
                    )
                remote_name, rel_path = target.split(":", 1)
                self.remote = f"{remote_name}:"
                self.path = rel_path.strip("/")

                stat_cmd = [
                    "rclone",
                    "lsjson",
                    "--fast-list",
                    "--stat",
                    "--no-mimetype",
                    "--no-modtime",
                    "--config",
                    self.config_path,
                    f"{self.remote}{self.path}",
                ]
                res, err, code = await cmd_exec(stat_cmd)
                if code != 0:
                    raise RuntimeError(err[:4000] or "Failed to stat rclone path")
                stat_data = loads(res)
                if stat_data.get("IsDir"):
                    await self.fetch_and_render_items()
                else:
                    self.selected_item = {
                        "full_path": f"{self.remote}{self.path}",
                        "name": stat_data.get("Name")
                        or self.path.rsplit("/", 1)[-1],
                        "size": float(stat_data["Size"])
                        if stat_data.get("Size", -1) >= 0
                        else 0,
                        "is_folder": False,
                    }
                    await self.render_action()
            else:
                await self.list_config()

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
            if self._reply_to is not None:
                await delete_message(self._reply_to)

        if not self.action or not self.selected_item or self.listener.is_cancelled:
            raise ValueError(self.error or "Task has been cancelled!")
        return self.selected_item, self.action, self.config_prefix


class RcloneTask(TaskListener):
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
        text = self.message.text.split("\n")
        parts = text[0].split(maxsplit=1)
        initial_target = parts[1].strip() if len(parts) > 1 else ""

        await self.get_tag(text)

        browser = RcloneIndexBrowser(self)
        try:
            selected, action, config_prefix = await browser.browse(initial_target)
        except Exception as e:
            await send_message(self.message, f"{self.tag} {escape(str(e))}")
            return

        self.name = selected["name"]
        if action == "local":
            self.is_leech = False
            self.up_dest = "local"
        else:
            self.is_leech = True
            self.up_dest = ""

        try:
            await self.before_start()
        except Exception as e:
            await send_message(self.message, f"{self.tag} {escape(str(e))}")
            return

        self.link = f"{config_prefix}{selected['full_path']}"
        path = f"{DOWNLOAD_DIR}{self.mid}/"
        await add_rclone_download(self, path)


async def rclone_index(client, message):
    bot_loop.create_task(RcloneTask(client, message).new_event())
