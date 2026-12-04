import asyncio
import json
from time import monotonic

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.db import Status
from app.models import BatchIn, ResourceId, RetryIn

from .deps import Service
from .playlists import get_songs

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def public_task(row):
    try:
        payload = json.loads(row["payload"])
        payload = payload if isinstance(payload, dict) else {}
    except ValueError:
        payload = {}
    return {
        "id": row["id"], "kind": row["kind"], "status": row["status"],
        "song_id": str(row["song_id"]) if row["song_id"] is not None else None,
        "title": payload.get("title") or payload.get("name") or "NCM",
        "artist": payload.get("artist"),
        "requested_quality": payload.get("quality"),
        "actual_quality": row["actual_quality"], "output_path": row["output_path"],
        "error": row["error"], "updated_at": row["updated_at"],
    }


async def snapshot(service, status=None, limit=500):
    return [public_task(row) for row in await service.db.list_tasks(status, limit)]


@router.get("")
async def listing(service: Service, status: Status | None = None, limit: int = Query(500, ge=1, le=500)):
    return await snapshot(service, status, limit)


@router.get("/queue")
async def queue_state(service: Service):
    return service.downloader.state()


@router.post("/batch")
async def batch(data: BatchIn, service: Service):
    songs = await get_songs(service, data.song_ids)
    if not songs:
        raise HTTPException(404, "没有找到可入队的歌曲")
    ids = []
    for song in songs:
        song.update(id=int(song["id"]), playlist=data.playlist, quality=data.quality or service.settings.default_quality)
        ids.append(await service.downloader.enqueue(song))
        # Notify even if a later song is rejected or the client disconnects mid-batch.
        await service.wake()
    found = {song["id"] for song in songs}
    return {"task_ids": ids, "count": len(ids), "missing_ids": [str(s) for s in dict.fromkeys(data.song_ids) if s not in found]}


async def _retry(task_id, service):
    retryable = await service.db.update(task_id, Status.PENDING, expected=Status.FAILED, error=None, actual_quality=None)
    if not retryable:
        if await service.db.get(task_id) is None:
            raise HTTPException(404, "任务不存在")
        raise HTTPException(409, "只有失败任务可以重试")
    await service.wake()
    return {"ok": True}


@router.post("/retry")
async def retry(data: RetryIn, service: Service):
    return await _retry(data.task_id, service)


@router.post("/{task_id}/retry", include_in_schema=False)
async def retry_by_id(task_id: ResourceId, service: Service):
    return await _retry(task_id, service)


@router.post("/pause")
async def pause(service: Service):
    service.downloader.pause()
    await service.wake()
    return service.downloader.state()


@router.post("/resume")
async def resume(service: Service):
    service.downloader.resume()
    await service.wake()
    return service.downloader.state()


async def task_events(service):
    last, sent = None, monotonic()
    while True:
        data = json.dumps({"tasks": await snapshot(service), "queue": service.downloader.state()}, ensure_ascii=False)
        if data != last:
            yield f"event: tasks\ndata: {data}\n\n"
            last, sent = data, monotonic()
        elif monotonic() - sent >= 15:
            yield ": heartbeat\n\n"
            sent = monotonic()
        await asyncio.sleep(1)


@router.get("/stream")
async def stream(service: Service):
    return StreamingResponse(task_events(service), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
