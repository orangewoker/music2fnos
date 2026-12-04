"""Decryption jobs and cleanup of successfully processed input files."""
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

from app.db import Status

from .atomic import OutputExists, run_file_op
from .ncm_decrypt import decrypt, inspect_header
from .tagger import choose_cover, clean_name
from .watcher import file_version

logger = logging.getLogger(__name__)


class SourceChanged(ValueError):
    pass


class NcmJobs:
    def __init__(self, settings, db, http):
        self.settings = settings
        self.db = db
        self.http = http
        self.root = settings.ncm_inbox_dir.resolve()
        self.music = settings.music_dir.resolve()

    def _check(self, source, version):
        if file_version(source) != version:
            raise SourceChanged("收件箱文件发生变化或已被移走")

    def _archive(self, source, version):
        self._check(source, version)
        if self.settings.delete_ncm_after_decrypt:
            source.unlink()
            return
        destination = self.root / self.settings.processed_dir.name
        destination.mkdir(exist_ok=True)
        if destination.is_symlink() or destination.resolve().parent != self.root:
            raise OSError("Processed directory is outside inbox")
        name = destination / source.name
        if name.exists() or name.is_symlink():
            name = destination / f"{clean_name(source.stem, 160)}-{uuid4().hex[:12]}.ncm"
        os.replace(source, name)

    async def run(self, task_id):
        row = await self.db.get(task_id)
        if row is None:
            return
        target = row["output_path"]
        try:
            job = json.loads(row["payload"])
            name = job.get("name") or Path(job["source"]).name
            source = self.root / name
            if source.parent != self.root or source.name != name or source.suffix.lower() != ".ncm":
                raise SourceChanged("无效的收件箱文件名")
            version = tuple(job["version"]) if "version" in job else await run_file_op(file_version, source)
            if target:
                path = Path(target).resolve()
                if not path.is_relative_to(self.music) or not path.is_file():
                    target = None
                elif await run_file_op(file_version, source) is None:
                    await self.db.update(task_id, Status.DONE, output_path=target)
                    return
            if version is None:
                raise SourceChanged("找不到待处理 NCM 文件")
            if target is None:
                await run_file_op(self._check, source, version)
                header = await run_file_op(inspect_header, source, self.settings)
                album_pic = header.metadata.get("albumPic")
                album_pic = album_pic if isinstance(album_pic, str) else None
                cover = await choose_cover(header.cover, album_pic, self.settings, self.http)
                result = await run_file_op(
                    decrypt, source, self.settings, header=header, tag=True,
                    selected_cover=cover, overwrite=False,
                    check_source=lambda: self._check(source, version),
                )
                target = str(result.path)
                await self.db.update(task_id, Status.RUNNING, output_path=target)
            await run_file_op(self._archive, source, version)
            await self.db.update(task_id, Status.DONE, output_path=target)
        except OutputExists:
            await self.db.update(task_id, Status.SKIPPED_EXISTS, error="同名音频已存在，保留原 NCM")
        except SourceChanged as exc:
            await self.db.update(task_id, Status.FAILED, error=str(exc))
        except Exception as exc:
            logger.warning("NCM task %s failed: %s", task_id, type(exc).__name__)
            reason = "音频已生成，但无法移走原 NCM；请检查收件箱权限后重试" if target else "解密失败，请检查 NCM 文件是否完整有效及目录权限"
            await self.db.update(task_id, Status.FAILED, error=reason)
