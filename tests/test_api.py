import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from mutagen.id3 import ID3
from pyncm.apis import login

from app.config import Settings
from app.main import create_app
from app.routers.tasks import task_events
from app.services import netease_client
from app.services.netease_client import NotLoggedIn

from test_ncm_decrypt import sample

SONG_ID = 9007199254740993  # Exercise IDs larger than JavaScript's safe integer range.
SONG = {"id": SONG_ID, "name": "测试曲", "ar": [{"name": "测试歌手"}], "al": {"name": "测试专辑"}}
MP3 = b"\xff\xfb" + bytes(510)


class FakeProvider:
    def __init__(self):
        self.account = {"logged_in": False}
        self.closed = False

    def restore(self):
        pass

    def close(self):
        self.closed = True

    def status(self):
        return self.account

    def login_cookie(self, value):
        assert value == "fixture-cookie"
        self.account = {"logged_in": True, "nickname": "测试账号"}
        return self.account

    def logout(self):
        self.account = {"logged_in": False}
        return self.account

    def playlists(self, offset, limit):
        if not self.account["logged_in"]:
            raise NotLoggedIn("请先登录")
        return {"playlist": [{"id": 100, "name": "我的喜欢", "specialType": 5, "trackCount": 2}]}

    def playlist(self, playlist_id):
        assert playlist_id == 100
        return {"playlist": {"name": "我的喜欢", "trackIds": [{"id": SONG_ID}, {"id": 55}]}}

    def detail(self, ids):
        assert all(isinstance(id_, int) for id_ in ids)
        return {"songs": [SONG] if SONG_ID in ids else []}

    def audio(self, song_id, level):
        if not self.account["logged_in"]:
            raise NotLoggedIn("请先登录")
        return {"code": 200, "data": {"id": song_id, "type": "mp3", "level": "standard",
                                     "url": "https://example.test/audio", "size": len(MP3)}}

    def lyrics(self, song_id):
        return {"lrc": {"lyric": "[00:01.50]Hello"}, "tlyric": {"lyric": "[00:01.500]你好"}}


@asynccontextmanager
async def client_for(tmp_path, *, watch=False, limit=1024 * 1024, delete=False, use_sdk=False):
    provider = None if use_sdk else FakeProvider()
    cfg = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        ncm_inbox_dir=tmp_path / "inbox",
        watch_inbox_enabled=watch,
        inbox_poll_seconds=0.03,
        inbox_stable_seconds=0.24,
        max_upload_bytes=limit,
        delete_ncm_after_decrypt=delete,
        request_delay_min=0,
        request_delay_max=0,
    )
    music_transport = httpx.MockTransport(lambda request: httpx.Response(200, content=MP3))
    app = create_app(cfg, provider=provider, transport=music_transport)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            yield client, app.state.service
    if provider is not None:
        assert provider.closed


async def wait_task(client, status, task_id=None, seconds=6):
    async with asyncio.timeout(seconds):
        while True:
            rows = (await client.get("/api/tasks")).json()
            if match := next((r for r in rows if r["status"] == status and (task_id is None or task_id == r["id"])), None):
                return match
            await asyncio.sleep(0.02)


def test_health_console_and_local_boundary(tmp_path):
    async def exercise():
        async with client_for(tmp_path) as (client, _):
            assert (await client.get("/api/health")).json() == {"ok": True}
            shell = await client.get("/")
            assert shell.status_code == 200
            assert "网易云音乐下载器" in shell.text
            assert "开始安全验证" in shell.text
            shell_csp = shell.headers["Content-Security-Policy"]
            assert "'unsafe-eval'" not in shell_csp and "frame-src http://qr.localhost;" in shell_csp
            assert "cstaticdun.126.net" not in shell_csp
            frame_url = "http://qr.localhost/auth/qr/verification"
            assert (await client.get("/auth/qr/verification", params={"parent": "http://127.0.0.1"})).status_code == 404
            frame = await client.get(frame_url, params={"parent": "http://127.0.0.1"})
            assert frame.status_code == 200 and frame.headers["Cache-Control"] == "no-store"
            assert frame.headers["Referrer-Policy"] == "no-referrer"
            frame_csp = frame.headers["Content-Security-Policy"]
            assert "sandbox allow-scripts allow-same-origin;" in frame_csp
            assert "frame-ancestors http://127.0.0.1;" in frame_csp
            assert 'data-parent-origin="http://127.0.0.1"' in frame.text
            assert "https://cstaticdun.126.net" in frame_csp
            assert "'self'" not in frame_csp.split("connect-src ", 1)[1]
            for bad_parent in (
                "https://example.test", "http://127.0.0.1:81", "http://127.0.0.1/other",
                'http://127.0.0.1" data-injected="yes', "http://user@127.0.0.1",
            ):
                assert (await client.get(frame_url, params={"parent": bad_parent})).status_code == 403
            for path in ("/", "/api/health", "/api/auth/qr", "/assets/alpine-csp.min.js", "/openapi.json"):
                assert (await client.get("http://qr.localhost" + path)).status_code == 404
            assert (await client.post(frame_url, params={"parent": "http://127.0.0.1"})).status_code == 404
            assert (await client.get("/api/auth/qr", headers={"Sec-Fetch-Site": "same-site"})).status_code == 403
            assert len((await client.get("/assets/alpine-csp.min.js")).content) > 10_000
            assert (await client.get("/assets/tailwind-utils.css")).status_code == 200
            assert (await client.get("/api/health", headers={"Host": "test.example"})).status_code == 400
            assert (await client.post("/api/tasks/pause", headers={"Origin": "https://example.test"})).status_code == 403
            invalid = await client.post("/api/auth/cookie", json={"cookie": "secret"})
            assert invalid.status_code == 422 and "secret" not in invalid.text
            assert (await client.get("/api/auth/status")).headers["Cache-Control"] == "no-store"
            schema = (await client.get("/openapi.json")).json()
            assert "multipart/form-data" in schema["paths"]["/api/ncm/upload"]["post"]["requestBody"]["content"]

    asyncio.run(exercise())


def test_qr_api_requires_verification_before_login_or_queue_resume(tmp_path, monkeypatch):
    keys = iter([{"code": 8821}, {"code": 200, "unikey": "fixture-upstream-key"}])
    calls, now = [], [100.0]
    monkeypatch.setattr(netease_client, "monotonic", lambda: now[0])
    monkeypatch.setattr(netease_client, "qr_unikey", lambda **_: next(keys))

    def check(attempt, *, session, proof, device_token):
        assert attempt.upstream_key == "fixture-upstream-key" and session is attempt.session
        calls.append((proof, device_token))
        if len(calls) == 1:
            return {"code": 802}
        if len(calls) == 2:
            return {"code": 8821, "redirectUrl": "https://example.test/untrusted"}
        assert (proof, device_token) == ("fixture-human-proof", "fixture-device-token")
        return {"code": 803, "cookie": "MUSIC_U=verified-fixture-cookie"}

    monkeypatch.setattr(netease_client, "qr_check", check)

    def status(*, session):
        assert session.cookies.get("MUSIC_U") == "verified-fixture-cookie"
        return {"code": 200, "account": {"id": 77}, "profile": {"nickname": "测试账号"}}

    monkeypatch.setattr(login, "GetCurrentLoginStatus", status)

    async def exercise():
        async with client_for(tmp_path, use_sdk=True) as (client, service):
            service.downloader.pause("login")
            unavailable = await client.get("/api/auth/qr")
            assert unavailable.status_code == 403 and unavailable.json()["code"] == 8821
            assert unavailable.headers["Cache-Control"] == "no-store"
            issued = (await client.get("/api/auth/qr")).json()
            key = issued["key"]
            assert key != "fixture-upstream-key"
            assert issued["verification_url"] == "http://qr.localhost/auth/qr/verification?parent=http%3A%2F%2F127.0.0.1"
            payload = {"key": key}
            assert (await client.post("/api/auth/qr/poll", json=payload)).json() == {"code": 802}
            # A duplicate immediate poll only sees cached waiting state.
            assert (await client.post("/api/auth/qr/poll", json=payload)).json() == {"code": 802}
            assert len(calls) == 1
            now[0] += service.settings.qr_poll_seconds
            blocked = await client.post("/api/auth/qr/poll", json=payload)
            assert blocked.status_code == 200
            assert blocked.json()["code"] == 8821 and blocked.json()["can_verify"]
            assert "redirectUrl" not in blocked.text and "example.test" not in blocked.text
            assert (await client.post("/api/auth/qr/poll", json=payload)).json() == blocked.json()
            assert len(calls) == 2
            assert (await client.get("/api/auth/status")).json() == {"logged_in": False}
            assert service.downloader.pause_reason == "login" and not service.settings.session_path.exists()

            verification = {**payload, "proof": "fixture-human-proof", "device_token": "fixture-device-token"}
            refused = await client.post("/api/auth/qr/verify", headers={"Origin": "null"}, json=verification)
            assert refused.status_code == 403 and len(calls) == 2
            bad = await client.post("/api/auth/qr/verify", json={**verification, "device_token": ""})
            assert bad.status_code == 422 and "fixture-human-proof" not in bad.text
            reply = await client.post("/api/auth/qr/verify", json=verification)
            verified = reply.json()
            assert verified["code"] == 803 and verified["account"]["logged_in"]
            assert "verified-fixture-cookie" not in reply.text
            assert "fixture-human-proof" not in reply.text
            assert reply.headers["Cache-Control"] == "no-store"
            assert not service.downloader.paused and service.settings.session_path.is_file()
            assert (await client.get("/api/auth/status")).json()["logged_in"]
            assert (await client.post("/api/auth/qr/verify", json=verification)).json() == {"code": 800}

    asyncio.run(exercise())


def test_playlist_batch_pause_resume_and_sse(tmp_path):
    async def exercise():
        async with client_for(tmp_path) as (client, service):
            assert (await client.get("/api/playlists")).status_code == 401
            assert (await client.post("/api/auth/cookie", json={"cookie": "fixture-cookie"})).json()["logged_in"]
            listing = (await client.get("/api/playlists")).json()
            assert listing["playlists"][0]["kind"] == "liked"
            assert (await client.get("/api/playlists/100/tracks?limit=1")).json()["next_offset"] == 1
            tracks = (await client.get("/api/playlists/100/tracks")).json()
            assert tracks["tracks"][0]["id"] == str(SONG_ID)
            assert tracks["missing_ids"] == ["55"]
            share = f"https://music.163.com/#/song?id={SONG_ID}"
            assert (await client.get("/api/resolve", params={"value": share})).json()["title"] == "测试曲"
            assert (await client.get("/api/resolve", params={"value": "https://other.test/song?id=1"})).status_code == 400
            assert (await client.post("/api/tasks/pause")).json()["paused"]
            batch = await client.post("/api/tasks/batch", json={"song_ids": [str(SONG_ID), 55], "playlist": "我的喜欢"})
            assert batch.status_code == 200, batch.text
            assert batch.json()["missing_ids"] == ["55"]
            task_id, = batch.json()["task_ids"]
            pending = await wait_task(client, "PENDING", task_id)
            assert pending["song_id"] == str(SONG_ID)
            async with context_events(service) as events:
                frame = await anext(events)
                assert frame.startswith("event: tasks\ndata: ") and frame.endswith("\n\n")
                update = json.loads(frame.splitlines()[1][6:])
                assert update["queue"]["paused"] and update["tasks"][0]["id"] == task_id
            assert not (await client.post("/api/tasks/resume")).json()["paused"]
            done = await wait_task(client, "DONE", task_id)
            assert done["actual_quality"] == "standard"
            output = Path(done["output_path"])
            assert ID3(output)["TPE1"].text == ["测试歌手"]
            assert output.with_suffix(".lrc").read_text(encoding="utf-8") == "[00:01.500]Hello / 你好\n"
            assert (await client.post("/api/tasks/retry", json={"task_id": task_id})).status_code == 409
            assert not (await client.post("/api/auth/logout")).json()["logged_in"]

    asyncio.run(exercise())


@asynccontextmanager
async def context_events(service):
    events = task_events(service)
    try:
        yield events
    finally:
        await events.aclose()


@pytest.mark.parametrize("delete", [False, True])
def test_ncm_upload_atomic_publish_and_original_policy(tmp_path, delete):
    async def exercise():
        async with client_for(tmp_path, limit=4096, delete=delete) as (client, service):
            assert (await client.post("/api/ncm/upload", files={"file": ("bad.txt", b"1")})).status_code == 400
            assert (await client.post("/api/ncm/upload", files={"file": ("large.ncm", bytes(4097))})).status_code == 413
            ncm = sample(MP3, {"musicName": "离线文件", "artist": [["艺人", 3]]}, b"", bytes(70))
            result = await client.post("/api/ncm/upload", files={"file": ("音频.NCM", ncm)})
            assert result.status_code == 201, result.text
            task = await wait_task(client, "DONE", result.json()["task_id"])
            assert task["kind"] == "decrypt"
            assert ID3(Path(task["output_path"]))["TIT2"].text == ["离线文件"]
            assert (await client.get("/api/ncm/inbox")).json() == []
            archived = service.settings.processed_dir / "音频.ncm"
            if delete:
                assert not archived.exists()
            else:
                assert archived.read_bytes() == ncm
            assert not list(tmp_path.rglob("*.tmp"))

    asyncio.run(exercise())


def test_watcher_stability_and_failed_task_retry(tmp_path):
    async def exercise():
        async with client_for(tmp_path, watch=True) as (client, service):
            ncm = sample(MP3, None, b"", bytes(22))
            source = service.settings.ncm_inbox_dir / "正在复制.ncm"
            source.write_bytes(ncm[:13])
            await asyncio.sleep(0.10)
            assert (await client.get("/api/tasks")).json() == []
            with source.open("ab") as stream:
                stream.write(ncm[13:])
            done = await wait_task(client, "DONE")
            assert (service.settings.processed_dir / source.name).is_file()
            assert ID3(Path(done["output_path"]))["TIT2"].text == ["正在复制"]
            bad = service.settings.ncm_inbox_dir / "bad.ncm"
            bad.write_bytes(b"broken")
            assert (await client.post("/api/ncm/scan")).json()["queued"] == 1
            assert (await client.post("/api/ncm/scan")).json()["queued"] == 0
            failed = await wait_task(client, "FAILED")
            assert failed["title"] == "bad.ncm"
            assert (await client.post("/api/tasks/retry", json={"task_id": failed["id"]})).status_code == 200
            await wait_task(client, "FAILED", failed["id"])
            assert bad.read_bytes() == b"broken"

    asyncio.run(exercise())
