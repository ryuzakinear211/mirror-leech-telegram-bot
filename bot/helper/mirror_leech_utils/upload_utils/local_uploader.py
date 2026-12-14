from aiofiles.os import makedirs as aiomakedirs, path as aiopath
from aioshutil import rmtree as aiormtree
from errno import EXDEV
from logging import getLogger
from os import makedirs, path as ospath, replace, stat, walk
from shutil import copystat
from time import time

from ....core.config_manager import Config
from ...ext_utils.bot_utils import sync_to_async
from ...ext_utils.files_utils import (
    count_files_and_folders,
    get_mime_type,
)

LOGGER = getLogger(__name__)
CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB chunks for live progress tracking


def resolve_local_dest(up_dest: str, default_dir: str | None = None) -> str:
    base_dir = (default_dir or Config.LOCAL_DOWNLOAD_DIR or "/app/downloads").strip()
    if base_dir != "/":
        base_dir = base_dir.rstrip("/") or "/app/downloads"

    if not up_dest or up_dest == "local":
        return base_dir

    if up_dest.startswith("local:"):
        sub = up_dest.split(":", 1)[1].strip()
        if not sub:
            return base_dir
        if sub.startswith("/"):
            return sub.rstrip("/") or "/"
        joined = ospath.normpath(ospath.join(base_dir, sub.lstrip("/")))
        return joined

    return base_dir


async def _get_unique_path(dest_dir: str, name: str, is_file: bool) -> str:
    candidate = ospath.join(dest_dir, name)
    if not await aiopath.exists(candidate):
        return candidate

    if is_file:
        stem, ext = ospath.splitext(name)
    else:
        stem, ext = name, ""

    counter = 1
    while True:
        candidate = ospath.join(dest_dir, f"{stem} ({counter}){ext}")
        if not await aiopath.exists(candidate):
            return candidate
        counter += 1


class LocalUploader:
    def __init__(self, listener, path: str):
        self._listener = listener
        self._path = path
        self._start_time = time()
        self.processed_bytes = 0
        self.is_cancelled = False

    @property
    def speed(self):
        elapsed = time() - self._start_time
        if elapsed <= 0:
            return 0
        return self.processed_bytes / elapsed

    def _copy_file_with_progress(self, src: str, dst: str) -> None:
        with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
            while True:
                if self.is_cancelled or self._listener.is_cancelled:
                    raise InterruptedError("Task cancelled during local copy")
                buf = fsrc.read(CHUNK_SIZE)
                if not buf:
                    break
                fdst.write(buf)
                self.processed_bytes += len(buf)
        try:
            copystat(src, dst, follow_symlinks=True)
        except Exception:
            pass

    def _transfer_sync(self, src: str, dst: str, is_file: bool, seed: bool) -> None:
        if not seed:
            try:
                replace(src, dst)
                if is_file:
                    self.processed_bytes += stat(dst).st_size
                else:
                    self.processed_bytes = self._listener.size
                return
            except OSError as exc:
                if exc.errno != EXDEV:
                    raise

        if is_file:
            self._copy_file_with_progress(src, dst)
        else:
            makedirs(dst, exist_ok=True)
            for root, dirs, files in walk(src, followlinks=True):
                if self.is_cancelled or self._listener.is_cancelled:
                    raise InterruptedError("Task cancelled during local copy")
                rel = ospath.relpath(root, src)
                target_root = dst if rel == "." else ospath.join(dst, rel)
                makedirs(target_root, exist_ok=True)
                for d in dirs:
                    makedirs(ospath.join(target_root, d), exist_ok=True)
                for fname in files:
                    self._copy_file_with_progress(
                        ospath.join(root, fname),
                        ospath.join(target_root, fname),
                    )

    async def upload(self):
        dest_path = ""
        saved_paths = []
        try:
            self._start_time = time()
            dest_dir = resolve_local_dest(
                self._listener.up_dest, Config.LOCAL_DOWNLOAD_DIR
            )
            await aiomakedirs(dest_dir, exist_ok=True)

            is_file = await aiopath.isfile(self._path)
            is_flat = bool(getattr(self._listener, "local_flat", False)) and not is_file

            if is_flat:
                saved_paths = await self._upload_flat_dir(self._path, dest_dir)
                if self.is_cancelled or self._listener.is_cancelled:
                    for sp in saved_paths:
                        await self._cleanup_partial(sp)
                    return
                LOGGER.info(
                    f"Saved {len(saved_paths)} files flat locally into: {dest_dir}"
                )
                await self._listener.on_upload_complete(
                    link="",
                    files=len(saved_paths),
                    folders=0,
                    mime_type="Files",
                    rclone_path=dest_dir,
                )
                return

            name = ospath.basename(self._path.rstrip("/")) or self._listener.name
            dest_path = await _get_unique_path(dest_dir, name, is_file)

            LOGGER.info(f"Saving locally: {self._path} -> {dest_path}")
            await sync_to_async(
                self._transfer_sync, self._path, dest_path, is_file, self._listener.seed
            )

            if self.is_cancelled or self._listener.is_cancelled:
                await self._cleanup_partial(dest_path)
                return

            if is_file:
                mime_type = await sync_to_async(get_mime_type, dest_path)
                folders = 0
                files = 1
            else:
                mime_type = "Folder"
                folders, files = await count_files_and_folders(dest_path)

            LOGGER.info(f"Saved locally: {dest_path}")
            await self._listener.on_upload_complete(
                link="",
                files=files,
                folders=folders,
                mime_type=mime_type,
                rclone_path=dest_path,
            )
        except InterruptedError:
            LOGGER.info(f"Local save cancelled: {self._listener.name}")
            await self._cleanup_partial(dest_path)
            for sp in saved_paths:
                await self._cleanup_partial(sp)
        except Exception as e:
            LOGGER.error(f"Local upload failed: {e}")
            await self._cleanup_partial(dest_path)
            for sp in saved_paths:
                await self._cleanup_partial(sp)
            await self._listener.on_upload_error(str(e))

    async def _upload_flat_dir(self, src_dir: str, dest_dir: str) -> list[str]:
        file_list = await sync_to_async(
            lambda: [
                ospath.join(root, fname)
                for root, _, files in walk(src_dir, followlinks=True)
                for fname in sorted(files)
            ]
        )
        saved_paths = []
        for src_file in file_list:
            if self.is_cancelled or self._listener.is_cancelled:
                for sp in saved_paths:
                    await self._cleanup_partial(sp)
                raise InterruptedError("Task cancelled during flat local copy")
            fname = ospath.basename(src_file)
            dst_file = await _get_unique_path(dest_dir, fname, True)
            await sync_to_async(
                self._transfer_sync, src_file, dst_file, True, self._listener.seed
            )
            saved_paths.append(dst_file)
        return saved_paths

    async def _cleanup_partial(self, dest_path: str):
        if not dest_path:
            return
        norm = ospath.normpath(dest_path)
        if norm in ("/", "/app", "/app/downloads") or not await aiopath.exists(dest_path):
            return
        try:
            if await aiopath.isdir(dest_path):
                await aiormtree(dest_path, ignore_errors=True)
            else:
                from aiofiles.os import remove

                await remove(dest_path)
        except Exception as e:
            LOGGER.error(f"Failed cleaning partial local target {dest_path}: {e}")

    async def cancel_task(self):
        self.is_cancelled = True
        self._listener.is_cancelled = True
        LOGGER.info(f"Cancelling Local Save: {self._listener.name}")
        await self._listener.on_upload_error("Local save cancelled by user!")
