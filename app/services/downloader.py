"""Run persisted download jobs without saving trial or partial audio."""
import asyncio
import json
import logging
import random
from contextlib import AsyncExitStack, asynccontextmanager
from time import monotonic

import httpx

from app.db import Status

from .atomic import OutputExists, atomic_target, run_file_op
from .lyrics import lyrics_text, write_lyrics
from .ncm_decrypt import detect
from .netease import RateLimited, TrialOnly, check_code, resolve_audio
from .netease_client import NotLoggedIn, ProviderError
from .tagger import choose_cover, output_path, tag_staged_audio

logger = logging.getLogger(__name__)


class Downloader:
    def __init__(self, settings, db, fetch, client, sleep=asyncio.sleep, *, lyrics=None):
        self.settings = settings
        self.db = db
        self.fetch = fetch
        self.client = client
        self.sleep = sleep
        self.lyrics = lyrics
        self.paused = False
        self.pause_reason = None
        self._strikes = 0
        self._retry_at = None
        self._launch = asyncio.Lock()
        self._song_locks = {}

    def pause(self, reason="manual"):
        self.paused, self.pause_reason = True, reason

    def resume(self):
        self.paused, self.pause_reason = False, None
        self._strikes = 0

    def state(self):
        return {
            "paused": self.paused,
            "reason": self.pause_reason,
            "rate_limit_strikes": self._strikes,
            "backoff_seconds": max(0, round(self._retry_at - monotonic())) if self._retry_at else 0,
        }

    @asynccontextmanager
    async def _song_lock(self, song_id):
        lock, users = self._song_locks.get(song_id, (asyncio.Lock(), 0))
        self._song_locks[song_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, remaining = self._song_locks[song_id]
            if remaining == 1:
                del self._song_locks[song_id]
            else:
                self._song_locks[song_id] = (lock, remaining - 1)

    def path(self, song, ext):
        return output_path(self.settings, song["playlist"], song["artist"], song["album"], song["title"], ext)

    async def exists(self, song):
        return await self.db.download_done(song["id"]) or self.path(song, "flac").is_file()

    async def enqueue(self, song):
        status = Status.SKIPPED_EXISTS if await self.exists(song) else Status.PENDING
        return await self.db.create("download", song, song["id"], status=status)

    async def _open_audio(self, song, task_id, stack):
        """Serialize new requests and the shared backoff, not audio transfers."""
        requested = song.get("quality") or self.settings.default_quality
        async with self._launch:
            while not self.paused:
                try:
                    item, quality = await resolve_audio(self.fetch, song["id"], requested)
                    if self.paused:
                        break
                    ext = str(item.get("type", "")).lower()
                    if ext not in {"flac", "mp3"}:
                        raise ValueError("网易云返回了不支持的音频格式")
                    target = self.path(song, ext)
                    if target.exists():
                        raise OutputExists(target)
                    async with AsyncExitStack() as response_stack:
                        response = await response_stack.enter_async_context(
                            self.client.stream(
                                "GET", item["url"], headers={"Accept-Encoding": "identity"}, follow_redirects=True,
                            )
                        )
                        check_code(response.status_code)
                        response.raise_for_status()
                        if response.status_code != 200:
                            raise ValueError("音频服务器未返回完整音频")
                        stack.push_async_callback(response_stack.pop_all().aclose)
                    self._strikes = 0
                    return response, target, ext, quality, item.get("size")
                except RateLimited:
                    self._strikes += 1
                    if self._strikes >= 3:
                        self.pause("rate_limit")
                        await self.db.update(task_id, Status.PENDING, error="连续三次触发限流，下载队列已暂停")
                        return None
                    seconds = (30, 120)[self._strikes - 1]
                    self._retry_at = monotonic() + seconds
                    try:
                        await self.sleep(seconds)
                    finally:
                        self._retry_at = None
                except (TrialOnly, OutputExists):
                    self._strikes = 0
                    raise
            await self.db.update(task_id, Status.PENDING)
            return None

    async def _save_audio(self, song, response, target, ext, expected_size):
        with atomic_target(target, overwrite=False) as tmp:
            with tmp.open("wb") as out:
                async for chunk in response.aiter_bytes(65536):
                    out.write(chunk)
                size = out.tell()
            if not size or (expected_size and size != int(expected_size)):
                raise ValueError("音频长度不符，未写入曲库")
            with tmp.open("rb") as stream:
                actual_format = detect(stream.read(4), None)
            if actual_format != ext:
                raise ValueError("音频格式与网易云响应不符，未写入曲库")
            cover = await choose_cover(None, song.get("albumPic"), self.settings, self.client)
            await run_file_op(tag_staged_audio, tmp, ext, song["title"], song["artist"], song["album"], cover)

    async def _save_lyrics(self, song_id, target):
        if self.settings.save_lyrics and self.lyrics is not None:
            try:
                text = lyrics_text(await self.lyrics(song_id), self.settings.merge_tlrc)
                if text:
                    await run_file_op(write_lyrics, target, text)
            except (OSError, ProviderError, RateLimited):
                logger.info("Could not save lyrics for song %s", song_id)

    async def run(self, task_id, *, claimed=False):
        if not claimed and (self.paused or not await self.db.claim(task_id, "download")):
            return
        row = await self.db.get(task_id)
        if row is None:
            return
        try:
            song = json.loads(row["payload"])
            async with self._song_lock(song["id"]):
                if self.paused:
                    await self.db.update(task_id, Status.PENDING)
                    return
                if await self.exists(song):
                    await self.db.update(task_id, Status.SKIPPED_EXISTS)
                    return
                async with AsyncExitStack() as stack:
                    opened = await self._open_audio(song, task_id, stack)
                    if opened is None:
                        return
                    response, target, ext, quality, size = opened
                    await self._save_audio(song, response, target, ext, size)
                await self._save_lyrics(song["id"], target)
                await self.db.update(task_id, Status.DONE, actual_quality=quality, output_path=str(target))
        except OutputExists:
            await self.db.update(task_id, Status.SKIPPED_EXISTS)
        except TrialOnly:
            await self.db.update(task_id, Status.SKIPPED_TRIAL)
        except NotLoggedIn:
            self.pause("login")
            await self.db.update(task_id, Status.PENDING, error="网易云尚未登录或凭据已过期")
            return
        except (ProviderError, ValueError) as exc:
            await self.db.update(task_id, Status.FAILED, error=str(exc) or "音频或歌曲信息无效")
        except httpx.HTTPError:
            await self.db.update(task_id, Status.FAILED, error="连接音频服务器失败，请重试")
        except Exception as exc:
            logger.error("Download task %s failed: %s", task_id, type(exc).__name__)
            await self.db.update(task_id, Status.FAILED, error=f"下载失败（{type(exc).__name__}）")
        await self.sleep(random.uniform(self.settings.request_delay_min, self.settings.request_delay_max))
