from typing import Annotated

from fastapi import APIRouter, File, HTTPException, UploadFile

from app.services.atomic import OutputExists, atomic_target, run_file_op
from app.services.tagger import clean_name
from app.services.watcher import file_version

from .deps import Service

router = APIRouter(prefix="/api/ncm", tags=["ncm"])


@router.post("/upload", status_code=201)
async def upload(file: Annotated[UploadFile, File()], service: Service):
    name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not name.lower().endswith(".ncm") or not name[:-4].strip(" ."):
        raise HTTPException(400, "仅支持 .ncm 文件")
    limit = service.settings.max_upload_bytes
    if file.size is not None and file.size > limit:
        raise HTTPException(413, "文件超过上传大小限制")
    target = service.settings.ncm_inbox_dir.resolve() / (clean_name(name[:-4], 176) + ".ncm")
    try:
        with atomic_target(target, overwrite=False) as tmp:
            with tmp.open("wb") as out:
                while chunk := await file.read(1024 * 1024):
                    if out.tell() + len(chunk) > limit:
                        raise HTTPException(413, "文件超过上传大小限制")
                    out.write(chunk)
                if not out.tell():
                    raise HTTPException(400, "文件为空")
    except OutputExists:
        raise HTTPException(409, "收件箱中已有同名文件") from None
    finally:
        await file.close()
    version = await run_file_op(file_version, target)
    task = await service.enqueue_ncm(target, version) if version else None
    return task or {"name": target.name, "task_id": None, "queued": False}


@router.get("/inbox")
async def inbox(service: Service):
    return [{"name": path.name, "size": version[0]} for path, version in (await service.inbox()).items()]


@router.post("/scan", status_code=202)
async def scan(service: Service):
    files = await service.scan()
    return {"files": files, "queued": sum(item["queued"] for item in files)}
