"""Track stable files across NAS and Docker Desktop bind mounts."""
import asyncio
import hashlib
import json
import logging
import os
import stat
from pathlib import Path
from time import monotonic

from watchdog.events import FileSystemEventHandler
from watchdog.observers.polling import PollingObserver

from .atomic import run_file_op

logger = logging.getLogger(__name__)


def file_version(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if path.suffix.lower() != ".ncm" or not stat.S_ISREG(info.st_mode):
        return None
    return info.st_size, info.st_mtime_ns, info.st_ino


def inbox_files(root: Path):
    found = {}
    for path in sorted(root.iterdir()):
        if version := file_version(path):
            found[path] = version
    return found


def source_key(path: Path, version):
    identifier = json.dumps([os.path.normcase(str(path)), *version], ensure_ascii=True)
    return hashlib.sha256(identifier.encode()).hexdigest()


class _ChangeHandler(FileSystemEventHandler):
    def __init__(self, notify):
        self.notify = notify

    def on_any_event(self, event):
        if not event.is_directory:
            self.notify(Path(os.fsdecode(event.src_path)))
            if event.dest_path:
                self.notify(Path(os.fsdecode(event.dest_path)))


class InboxWatcher:
    def __init__(self, settings, enqueue):
        self.root = settings.ncm_inbox_dir.resolve()
        self.period = settings.inbox_poll_seconds
        self.stable_seconds = settings.inbox_stable_seconds
        self.enqueue = enqueue
        self._observer = None
        self._task = None
        self._pending = {}
        self._loop = None

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._pending = {path: None for path in await run_file_op(inbox_files, self.root)}
        observer = PollingObserver(timeout=self.period)
        observer.schedule(_ChangeHandler(self.notify), str(self.root), recursive=False)
        observer.start()
        self._observer = observer
        # Cover a file created between the first snapshot and the observer's start.
        for path in await run_file_op(inbox_files, self.root):
            self._pending.setdefault(path, None)
        self._task = asyncio.create_task(self._run(), name="ncm-inbox")

    def notify(self, path):
        if path.parent == self.root and path.suffix.lower() == ".ncm" and self._loop is not None:
            self._loop.call_soon_threadsafe(self._pending.setdefault, path, None)

    async def _run(self):
        while True:
            now = monotonic()
            for path, previous in list(self._pending.items()):
                try:
                    version = await run_file_op(file_version, path)
                    if version is None:
                        self._pending.pop(path, None)
                    elif previous is None or previous[0] != version:
                        self._pending[path] = version, now
                    elif now - previous[1] >= self.stable_seconds:
                        await self.enqueue(path, version)
                        self._pending.pop(path, None)
                except OSError as exc:
                    logger.warning("Inbox file check failed: %s", type(exc).__name__)
                except Exception:
                    logger.exception("Inbox enqueue failed")
            await asyncio.sleep(self.period)

    async def stop(self):
        if self._observer:
            self._observer.stop()
            await run_file_op(self._observer.join)
            self._observer = None
        self._loop = None
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
