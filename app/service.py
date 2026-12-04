"""Application resources, task workers and inbox wiring."""
import asyncio
import logging

import httpx

from app.config import Settings
from app.db import Database
from app.services.atomic import run_file_op
from app.services.downloader import Downloader
from app.services.ncm_jobs import NcmJobs
from app.services.netease_client import NeteaseClient, NotLoggedIn, call
from app.services.watcher import InboxWatcher, file_version, inbox_files, source_key

logger = logging.getLogger(__name__)


class AppService:
    def __init__(self, settings: Settings, *, provider=None, transport=None):
        self.settings = settings
        self.db = Database(settings)
        self.client = provider if provider is not None else NeteaseClient(settings)
        self.transport = transport
        self.http = None
        self.downloader = None
        self.ncm = None
        self.watcher = None
        self.workers = []
        self._changed = asyncio.Condition()
        self._revision = 0

    async def start(self):
        for path in (self.settings.data_dir, self.settings.music_dir, self.settings.ncm_inbox_dir):
            path.mkdir(parents=True, exist_ok=True)
        await self.db.initialize()
        try:
            await call(self.client.restore)
        except NotLoggedIn:
            logger.info("Saved NetEase session is no longer valid")
        except Exception as exc:
            logger.warning("NetEase session restore did not complete: %s", type(exc).__name__)

        self.http = httpx.AsyncClient(
            follow_redirects=False,
            timeout=self.settings.download_timeout,
            transport=self.transport,
        )
        self.downloader = Downloader(
            self.settings, self.db, self.fetch, self.http, lyrics=self.lyrics
        )
        self.ncm = NcmJobs(self.settings, self.db, self.http)
        for index in range(self.settings.download_concurrency):
            self.workers.append(asyncio.create_task(self.worker("download"), name=f"download-{index}"))
        self.workers.append(asyncio.create_task(self.worker("decrypt"), name="decrypt"))
        if self.settings.watch_inbox_enabled:
            self.watcher = InboxWatcher(self.settings, self.enqueue_ncm)
            await self.watcher.start()

    async def stop(self):
        if self.watcher:
            await self.watcher.stop()
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()
        if self.http:
            await self.http.aclose()
        await call(self.client.close)

    async def fetch(self, song_id, level):
        return await call(self.client.audio, song_id, level)

    async def lyrics(self, song_id):
        return await call(self.client.lyrics, song_id)

    async def wake(self):
        async with self._changed:
            self._revision += 1
            self._changed.notify_all()

    async def login_ready(self):
        if self.downloader.pause_reason == "login":
            self.downloader.resume()
            await self.wake()

    async def worker(self, kind):
        while True:
            revision = self._revision
            try:
                if kind == "decrypt" or not self.downloader.paused:
                    task_id = await self.db.next_pending(kind)
                    if task_id is not None:
                        if await self.db.claim(task_id, kind):
                            if kind == "download":
                                await self.downloader.run(task_id, claimed=True)
                            else:
                                operation = asyncio.create_task(self.ncm.run(task_id))
                                try:
                                    await asyncio.shield(operation)
                                except asyncio.CancelledError:
                                    await asyncio.gather(operation, return_exceptions=True)
                                    raise
                        continue
                async with self._changed:
                    await self._changed.wait_for(lambda: self._revision != revision)
            except Exception:
                logger.exception("Could not process queue for %s", kind)
                await asyncio.sleep(1)

    async def enqueue_ncm(self, path, version):
        if await run_file_op(file_version, path) != version:
            return None
        task_id, created = await self.db.create_decrypt(
            {"name": path.name, "version": version}, source_key(path, version)
        )
        if created:
            await self.wake()
        return {"name": path.name, "task_id": task_id, "queued": created}

    async def inbox(self):
        return await run_file_op(inbox_files, self.settings.ncm_inbox_dir.resolve())

    async def scan(self):
        result = []
        for path, version in (await self.inbox()).items():
            if item := await self.enqueue_ncm(path, version):
                result.append(item)
        return result
