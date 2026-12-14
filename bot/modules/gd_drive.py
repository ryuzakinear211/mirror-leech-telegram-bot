from aiofiles.os import path as aiopath
from asyncio import Event, wait_for
from functools import partial
from html import escape
from natsort import natsorted
from pyrogram.filters import regex, user
from pyrogram.handlers import CallbackQueryHandler
from tenacity import RetryError
from time import time

from .. import DOWNLOAD_DIR, LOGGER, bot_loop
from ..core.config_manager import Config
from ..helper.ext_utils.bot_utils import new_task, sync_to_async
from ..helper.ext_utils.status_utils import (
    get_readable_file_size,
    get_readable_time,
)
from ..helper.listeners.task_listener import TaskListener
from ..helper.mirror_leech_utils.download_utils.gd_download import add_gd_download
from ..helper.mirror_leech_utils.gdrive_utils.helper import GoogleDriveHelper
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


def _resolve_item_target(item: dict) -> tuple[str, str]:
    shortcut = item.get("shortcutDetails")
    if shortcut:
        return (
            shortcut.get("targetId", item["id"]),
            shortcut.get("targetMimeType", item.get("mimeType", "")),
        )
    return item["id"], item.get("mimeType", "")


@new_task
async def _drive_callback(_, query, obj):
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
        if cmd == "pre":
            obj.iter_start = max(0, obj.iter_start - LIST_LIMIT)
            await obj.render_items()
        elif cmd == "nex":
            if obj.iter_start + LIST_LIMIT < len(obj.items_list):
                obj.iter_start += LIST_LIMIT
            await obj.render_items()
        elif cmd == "dr":
            idx = int(data[3])
            drive = obj.drives[idx]
            obj.id = drive["id"]
            obj.parents = [{"id": drive["id"], "name": drive["name"]}]
            await obj.fetch_and_render_items()
        elif cmd == "fo":
            idx = int(data[3])
            item = obj.items_list[idx]
            target_id, _ = _resolve_item_target(item)
            obj.id = target_id
            obj.parents.append({"id": target_id, "name": item["name"]})
            await obj.fetch_and_render_items()
        elif cmd == "fi":
            idx = int(data[3])
            item = obj.items_list[idx]
            target_id, mime_type = _resolve_item_target(item)
            obj.selected_item = {
                "id": target_id,
                "name": item["name"],
                "mimeType": mime_type,
                "size": float(item["size"]) if item.get("size") else 0,
                "is_folder": mime_type == obj.G_DRIVE_DIR_MIME_TYPE,
            }
            await obj.render_action()
        elif cmd == "cur":
            cur_name = obj.parents[-1]["name"] if obj.parents else obj.id
            obj.selected_item = {
                "id": obj.id,
                "name": cur_name,
                "mimeType": obj.G_DRIVE_DIR_MIME_TYPE,
                "size": 0,
                "is_folder": True,
            }
            await obj.render_action()
        elif cmd == "back_list":
            obj.selected_item = None
            await obj.render_items()
        elif cmd == "back":
            await obj.go_back()
        elif cmd == "root":
            if obj.parents:
                obj.parents = [obj.parents[0]]
                obj.id = obj.parents[0]["id"]
                await obj.fetch_and_render_items()
        elif cmd == "act":
            act = data[3] if len(data) > 3 else ""
            if act in ("local", "tg") and obj.selected_item:
                obj.action = act
                obj.event.set()
    except Exception as e:
        LOGGER.error(f"Drive index callback error: {e}")
        obj.error = str(e)
        obj.listener.is_cancelled = True
        obj.event.set()
    finally:
        obj.query_proc = False


class DriveIndexBrowser(GoogleDriveHelper):
    def __init__(self, listener, timeout: int = 240):
        super().__init__()
        self.listener = listener
        self._timeout = timeout
        self._time = time()
        self._reply_to = None
        self._storage_str = "N/A"
        self.event = Event()
        self.query_proc = False
        self.drives = []
        self.parents = []
        self.items_list = []
        self.iter_start = 0
        self.id = "root"
        self.selected_item = None
        self.action = None
        self.error = ""
        self.token_prefix = "tp:"
        self.use_sa = False

    async def _send_or_edit(self, msg: str, buttons):
        if self.listener.is_cancelled:
            return
        if self._reply_to is None:
            self._reply_to = await send_message(self.listener.message, msg, buttons)
        else:
            await edit_message(self._reply_to, msg, buttons)

    async def _resolve_token(self) -> bool:
        user_token = f"tokens/{self.listener.user_id}.pickle"
        use_user = bool(self.listener.user_dict.get("USER_TOKENS", False))
        if use_user and await aiopath.exists(user_token):
            self.token_path = user_token
            self.token_prefix = "mt:"
            self.use_sa = False
            return True
        if await aiopath.exists("token.pickle"):
            self.token_path = "token.pickle"
            self.token_prefix = "tp:"
            self.use_sa = False
            return True
        if await aiopath.exists(user_token):
            self.token_path = user_token
            self.token_prefix = "mt:"
            self.use_sa = False
            return True
        return False

    def _fetch_storage_sync(self) -> str:
        try:
            about = (
                self.service.about().get(fields="storageQuota").execute()
            )
            quota = about.get("storageQuota", {})
            usage = int(quota.get("usage", 0))
            limit = int(quota.get("limit", 0)) if quota.get("limit") else 0
            used_str = get_readable_file_size(usage)
            if limit > 0:
                return f"{used_str} / {get_readable_file_size(limit)}"
            return f"{used_str} / Unlimited"
        except Exception as e:
            LOGGER.warning(f"Failed fetching Drive storageQuota: {e}")
            return "N/A"

    def _list_drives_sync(self):
        return self.service.drives().list(pageSize=100).execute().get("drives", [])

    async def list_drives(self):
        drives = await sync_to_async(self._list_drives_sync)
        self.drives = [{"id": "root", "name": "My Drive"}]
        for d in drives:
            self.drives.append({"id": d["id"], "name": d["name"]})

        if len(self.drives) == 1:
            self.id = "root"
            self.parents = [{"id": "root", "name": "My Drive"}]
            await self.fetch_and_render_items()
            return

        self.parents = []
        mid = self.listener.mid
        buttons = ButtonMaker()
        lines = []
        for idx, d in enumerate(self.drives):
            num = idx + 1
            lines.append(f"{num}. 💾 <b>{escape(_truncate_name(d['name']))}</b>")
            buttons.data_button(str(num), f"drv {mid} dr {idx}")
        buttons.data_button("❌ Cancel", f"drv {mid} cancel", "footer", style="red")
        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        msg = (
            f"<b>Google Drive</b>\n\n"
            f"{chr(10).join(lines)}\n\n"
            f"<b>Drives:</b> {len(self.drives)}\n"
            f"<b>Storage:</b> {self._storage_str}\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, f_cols=1))

    async def go_back(self):
        if len(self.parents) > 1:
            self.parents.pop()
            self.id = self.parents[-1]["id"]
            await self.fetch_and_render_items()
        elif len(self.drives) > 1:
            await self.list_drives()
        else:
            await self.fetch_and_render_items()

    async def fetch_and_render_items(self):
        try:
            raw_items = await sync_to_async(self.get_files_by_folder_id, self.id)
        except Exception as err:
            if isinstance(err, RetryError):
                err = err.last_attempt.exception()
            raise RuntimeError(str(err).replace(">", "").replace("<", "")) from err

        folders = []
        files = []
        for item in raw_items:
            _, mime_type = _resolve_item_target(item)
            if mime_type == self.G_DRIVE_DIR_MIME_TYPE:
                folders.append(item)
            else:
                files.append(item)

        self.items_list = natsorted(folders, key=lambda x: x["name"].lower()) + natsorted(
            files, key=lambda x: x["name"].lower()
        )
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
            _, mime_type = _resolve_item_target(item)
            safe_name = escape(_truncate_name(item["name"]))
            if mime_type == self.G_DRIVE_DIR_MIME_TYPE:
                lines.append(f"{num}. 📁 <b>{safe_name}</b>")
                buttons.data_button(str(num), f"drv {mid} fo {orig_idx}")
            else:
                size_str = (
                    f" <i>({get_readable_file_size(float(item['size']))})</i>"
                    if item.get("size")
                    else ""
                )
                lines.append(f"{num}. 📄 <code>{safe_name}</code>{size_str}")
                buttons.data_button(str(num), f"drv {mid} fi {orig_idx}")

        if items_no > LIST_LIMIT:
            if self.iter_start > 0:
                buttons.data_button("⬅️ Prev", f"drv {mid} pre", "footer")
            if self.iter_start + LIST_LIMIT < items_no:
                buttons.data_button("Next ➡️", f"drv {mid} nex", "footer")

        if self.id != "root":
            buttons.data_button(
                "📦 Select Folder",
                f"drv {mid} cur",
                "footer",
                style="blue",
            )
        if len(self.parents) > 1 or len(self.drives) > 1:
            buttons.data_button("⬆️ Back", f"drv {mid} back", "footer")
        if len(self.parents) > 1:
            buttons.data_button("🏠 Root", f"drv {mid} root", "footer")
        buttons.data_button("❌ Cancel", f"drv {mid} cancel", "footer", style="red")

        cur_path = " / ".join(p["name"] for p in self.parents) or "My Drive"
        remaining = get_readable_time(max(self._timeout - (time() - self._time), 0))
        listing_body = "\n".join(lines) if lines else "<i>(Empty folder)</i>"
        msg = (
            f"<b>Google Drive</b>\n\n"
            f"{listing_body}\n\n"
            f"<b>Path:</b> <code>{escape(cur_path)}</code>\n"
            f"<b>Items:</b> {items_no} | <b>Page:</b> {page}/{pages}\n"
            f"<b>Storage:</b> {self._storage_str}\n"
            f"<i>Timeout: {remaining}</i>"
        )
        await self._send_or_edit(msg, buttons.build_menu(5, f_cols=2))

    async def render_action(self):
        item = self.selected_item
        mid = self.listener.mid
        local_dir = Config.LOCAL_DOWNLOAD_DIR or "/app/downloads"
        cur_path = " / ".join(p["name"] for p in self.parents) or "My Drive"
        item_type = "Folder" if item["is_folder"] else "File"
        size_line = (
            f"• <b>Size:</b> {get_readable_file_size(item['size'])}\n"
            if item.get("size")
            else ""
        )

        buttons = ButtonMaker()
        buttons.data_button(
            f"📁 Copy to Local ({local_dir})",
            f"drv {mid} act local",
            style="blue",
        )
        buttons.data_button(
            "📤 Upload to Telegram",
            f"drv {mid} act tg",
            style="green",
        )
        if self.items_list:
            buttons.data_button("⬅️ Back", f"drv {mid} back_list", "footer")
        buttons.data_button("❌ Cancel", f"drv {mid} cancel", "footer", style="red")

        msg = (
            f"<b>Selected Drive Item:</b>\n\n"
            f"• <b>Name:</b> <code>{escape(item['name'])}</code>\n"
            f"• <b>Type:</b> {item_type}\n"
            f"{size_line}"
            f"• <b>Path:</b> <code>{escape(cur_path)}</code>\n\n"
            f"<b>Choose Action:</b>"
        )
        await self._send_or_edit(msg, buttons.build_menu(1, f_cols=2))

    async def browse(self, initial_target: str = ""):
        if not await self._resolve_token():
            raise ValueError("token.pickle not found!")

        self.service = await sync_to_async(self.authorize)
        self._storage_str = await sync_to_async(self._fetch_storage_sync)
        mid = self.listener.mid
        pfunc = partial(_drive_callback, obj=self)
        handler = self.listener.client.add_handler(
            CallbackQueryHandler(
                pfunc,
                filters=regex(f"^drv {mid} ") & user(self.listener.user_id),
            ),
            group=-1,
        )
        try:
            if initial_target:
                target_id = self.get_id_from_url(initial_target, self.listener.user_id)
                meta = await sync_to_async(self.get_file_metadata, target_id)
                if meta.get("mimeType") == self.G_DRIVE_DIR_MIME_TYPE:
                    self.id = meta["id"]
                    self.parents = [{"id": meta["id"], "name": meta["name"]}]
                    await self.fetch_and_render_items()
                else:
                    self.parents = [{"id": "root", "name": "My Drive"}]
                    self.selected_item = {
                        "id": meta["id"],
                        "name": meta["name"],
                        "mimeType": meta.get("mimeType", ""),
                        "size": float(meta["size"]) if meta.get("size") else 0,
                        "is_folder": False,
                    }
                    await self.render_action()
            else:
                await self.list_drives()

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
        return self.selected_item, self.action, self.token_prefix


class DriveTask(TaskListener):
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

        browser = DriveIndexBrowser(self)
        try:
            selected, action, token_prefix = await browser.browse(initial_target)
        except Exception as e:
            await send_message(self.message, f"{self.tag} {escape(str(e))}")
            return

        self.link = f"{token_prefix}{selected['id']}"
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

        path = f"{DOWNLOAD_DIR}{self.mid}"
        await add_gd_download(self, path)


async def drive_index(client, message):
    bot_loop.create_task(DriveTask(client, message).new_event())
