import re
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException, Query

from app.models import ResourceId
from app.services.netease_client import call, mapping

from .deps import Service

router = APIRouter(tags=["playlists"])


def resource_id(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", text) or int(text) > 2**63 - 1:
        return None
    return int(text)


def normalize_song(item):
    item = mapping(item)
    track_id = resource_id(item.get("id"))
    if not track_id:
        return None
    artists = item.get("ar") or item.get("artists") or []
    artist = ", ".join(str(value["name"]) for value in map(mapping, artists) if value.get("name")) if isinstance(artists, list) else ""
    album = mapping(item.get("al") or item.get("album"))
    cover = album.get("picUrl")
    return {
        "id": str(track_id),
        "title": str(item.get("name") or "未知歌曲"),
        "artist": artist or "未知歌手",
        "album": str(album.get("name") or "未知专辑"),
        "albumPic": cover if isinstance(cover, str) else None,
    }


def _songs_by_id(items):
    return {song["id"]: song for item in items or [] if (song := normalize_song(item))}


async def get_songs(service, song_ids):
    ids = list(dict.fromkeys(song_ids))
    result = await call(service.client.detail, ids)
    songs = _songs_by_id(result.get("songs"))
    return [songs[str(song_id)] for song_id in ids if str(song_id) in songs]


@router.get("/api/playlists")
@router.get("/api/playlists/me", include_in_schema=False)
async def list_playlists(service: Service, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100)):
    result = await call(service.client.playlists, offset, limit)
    items = []
    for item in result.get("playlist") or []:
        item = mapping(item)
        if playlist_id := resource_id(item.get("id")):
            items.append({
                "id": str(playlist_id),
                "name": str(item.get("name") or "未命名歌单"),
                "track_count": item.get("trackCount") or 0,
                "kind": "liked" if item.get("specialType") == 5 else "saved" if item.get("subscribed") else "created",
            })
    return {"playlists": items, "next_offset": offset + limit if items and result.get("more") else None}


@router.get("/api/playlists/{playlist_id}/tracks")
async def tracks(
    playlist_id: ResourceId, service: Service,
    offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
):
    result = await call(service.client.playlist, playlist_id)
    item = mapping(result.get("playlist"))
    if not item:
        raise HTTPException(404, "未找到歌单")
    details = _songs_by_id(item.get("tracks"))
    ids = [
        str(song_id) for track in item.get("trackIds") or []
        if (song_id := resource_id(mapping(track).get("id")))
    ] or list(details)
    page = ids[offset:offset + limit]
    missing = [int(song_id) for song_id in page if song_id not in details]
    if missing:
        details.update({song["id"]: song for song in await get_songs(service, missing)})
    return {
        "id": str(playlist_id), "name": str(item.get("name") or "网易云"),
        "tracks": [details[song_id] for song_id in page if song_id in details],
        "missing_ids": [song_id for song_id in page if song_id not in details],
        "total": len(ids),
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(ids) else None,
    }


def share_resource(value, default_kind):
    if song_id := resource_id(value.strip()):
        return default_kind, song_id
    try:
        url = urlsplit(value.strip())
        if (
            url.scheme not in {"http", "https"}
            or url.hostname not in {"music.163.com", "y.music.163.com"}
            or url.username is not None or url.port not in {None, 80, 443}
        ):
            raise ValueError
        route = urlsplit(url.fragment) if url.fragment.startswith("/") else url
        match = re.fullmatch(r"/(?:m/)?(song|playlist)(?:/([0-9]+))?/?", route.path)
        if match:
            found = resource_id(match[2] or parse_qs(route.query).get("id", [""])[0])
            if found:
                return match[1], found
    except ValueError:
        pass
    raise HTTPException(400, "请输入数字 ID，或网易云歌曲/歌单的完整分享链接")


@router.get("/api/resolve")
async def resolve(service: Service, value: str = Query(min_length=1, max_length=2048), kind: str = Query("song", pattern="^(song|playlist)$")):
    resource_kind, rid = share_resource(value, kind)
    if resource_kind == "playlist":
        return {"kind": resource_kind, "id": str(rid)}
    songs = await get_songs(service, [rid])
    if not songs:
        raise HTTPException(404, "未找到可读取的歌曲")
    return {"kind": resource_kind, **songs[0]}
