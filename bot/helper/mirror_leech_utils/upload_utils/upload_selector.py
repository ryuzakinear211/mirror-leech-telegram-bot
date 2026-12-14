from aiofiles.os import path as aiopath
from asyncio import Event, wait_for
from functools import partial
from html import escape
from logging import getLogger
from pyrogram.filters import regex, user
from pyrogram.handlers import CallbackQueryHandler

from ....core.config_manager import Config
from ...ext_utils.bot_utils import new_task
from ...telegram_helper.button_build import ButtonMaker
from ...telegram_helper.message_utils import (
    delete_message,
    send_message,
)

LOGGER = getLogger(__name__)


@new_task
async def _select_upload_callback(_, query, obj):
    await query.answer()
    data = query.data.split()
    choice = data[2] if len(data) > 2 else "cancel"
    await delete_message(query.message)
    if choice == "cancel":
        obj.choice = None
        obj.error = "Task has been cancelled!"
        obj.listener.is_cancelled = True
        LOGGER.info(f"Upload destination cancelled (mid={obj.listener.mid})")
    else:
        obj.choice = choice
        LOGGER.info(
            f"Upload destination selected: {choice} (mid={obj.listener.mid})"
        )
    obj.event.set()


class UploadDestinationSelector:
    def __init__(self, listener, timeout: int = 60):
        self.listener = listener
        self._timeout = timeout
        self._reply_to = None
        self.event = Event()
        self.choice = None
        self.error = ""

    async def _has_gdrive_token(self) -> bool:
        user_token = f"tokens/{self.listener.user_id}.pickle"
        for candidate in (user_token, "token.pickle", "accounts"):
            if await aiopath.exists(candidate):
                return True
        return False

    async def choose(self) -> str:
        user_dict = self.listener.user_dict
        local_dir = Config.LOCAL_DOWNLOAD_DIR or "/app/downloads"
        default_upload = user_dict.get("DEFAULT_UPLOAD", "") or Config.DEFAULT_UPLOAD

        gd_id = user_dict.get("GDRIVE_ID") or Config.GDRIVE_ID
        has_gd_token = await self._has_gdrive_token()
        rc_path = user_dict.get("RCLONE_PATH") or Config.RCLONE_PATH
        bh_account = (
            user_dict.get("BUZZHEAVIER_ACCOUNT_ID") or Config.BUZZHEAVIER_ACCOUNT_ID
        )

        mid = self.listener.mid
        buttons = ButtonMaker()
        buttons.data_button(
            f"📁 Local ({local_dir})",
            f"updest {mid} local",
            style="blue",
        )

        gd_status = "Not configured"
        if gd_id:
            buttons.data_button(
                "☁️ Google Drive",
                f"updest {mid} gd",
                style="green",
            )
            gd_status = "Configured"
        elif has_gd_token:
            buttons.data_button(
                "☁️ Google Drive",
                f"updest {mid} gdl",
                style="green",
            )
            gd_status = "Select folder"

        if rc_path:
            buttons.data_button("🌐 Rclone", f"updest {mid} rc", style="blue")
        if default_upload == "bh" and bh_account:
            buttons.data_button("⚡ BuzzHeavier", f"updest {mid} bh", style="blue")
        if default_upload == "gf":
            buttons.data_button("📦 GoFile", f"updest {mid} gf", style="blue")

        buttons.data_button("❌ Cancel", f"updest {mid} cancel", "footer", style="red")

        msg = (
            f"<b>Choose Upload Destination:</b>\n\n"
            f"• <b>Local:</b> <code>{escape(local_dir)}</code>\n"
            f"• <b>Google Drive:</b> {gd_status}\n\n"
            f"<i>Timeout: {self._timeout}s</i>"
        )

        pfunc = partial(_select_upload_callback, obj=self)
        handler = self.listener.client.add_handler(
            CallbackQueryHandler(
                pfunc,
                filters=regex(f"^updest {mid} ") & user(self.listener.user_id),
            ),
            group=-1,
        )
        try:
            self._reply_to = await send_message(
                self.listener.message, msg, buttons.build_menu(1, f_cols=1)
            )
            await wait_for(self.event.wait(), timeout=self._timeout)
        except Exception:
            if self._reply_to is not None:
                await delete_message(self._reply_to)
            self.choice = None
            self.error = "Timed Out. Task has been cancelled!"
            self.listener.is_cancelled = True
            LOGGER.info(f"Upload destination selection timed out (mid={mid})")
        finally:
            self.listener.client.remove_handler(*handler)

        if not self.choice:
            raise ValueError(self.error or "Task has been cancelled!")
        return self.choice
