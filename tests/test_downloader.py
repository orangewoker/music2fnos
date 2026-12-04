import asyncio
import httpx
import pytest
from app.config import Settings
from app.db import Database, Status
from app.services.downloader import Downloader


@pytest.mark.parametrize('mode', ['fallback','unavailable','trial','limit','http_limit','duplicate','existing_file','truncated'])
def test_task(tmp_path, mode):
    async def scenario():
        cfg = Settings(data_dir=tmp_path, music_dir=tmp_path/'music', request_delay_min=0, request_delay_max=0)
        db = Database(cfg)
        await db.initialize()
        calls, waits, requests = [], [], []
        async def fetch(song_id, level):
            calls.append(level)
            if mode == 'limit':
                return {'code': -460}
            item = dict(id=song_id, url='https://example.test/song', type='mp3', level=level)
            if mode == 'trial':
                item['freeTrialInfo'] = {'end': 30}
            if mode == 'truncated':
                item['size'] = 100
            if mode == 'unavailable' or (mode == 'fallback' and level == 'lossless'):
                item.update(code=-120, url=None, message='untrusted upstream text')
            return {'code': 200, 'data': item if mode in ('fallback', 'unavailable', 'trial') else [item]}
        async def sleep(seconds):
            waits.append(seconds)
        def http(request):
            requests.append(request)
            if mode == 'http_limit':
                return httpx.Response(403 if len(requests) == 1 else 429)
            return httpx.Response(200, content=b'ID3song')
        async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
            worker = Downloader(cfg, db, fetch, client, sleep)
            song = dict(id=17, title='x', artist='a', album='b', playlist='p')
            task = await worker.enqueue(song)
            if mode == 'existing_file':
                target = worker.path(song, 'flac')
                target.parent.mkdir(parents=True)
                target.write_bytes(b'fLaC')
            await worker.run(task)
            row = await db.get(task)
            if mode in ('limit', 'http_limit'):
                assert worker.paused and waits == [30,120] and row['status'] == Status.PENDING
                if mode == 'http_limit':
                    assert len(requests) == 3
            elif mode == 'truncated':
                assert row['status'] == Status.FAILED
                assert not list(cfg.music_dir.rglob('*.mp3'))
                assert not list(cfg.music_dir.rglob('*.tmp'))
            elif mode == 'unavailable':
                assert calls == ['lossless', 'exhigh', 'standard']
                assert row['status'] == Status.FAILED
                assert row['error'] == '网易云下载接口未返回完整音频（曲目代码 -120）'
                assert not cfg.music_dir.exists()
            elif mode == 'trial':
                assert row['status'] == Status.SKIPPED_TRIAL and not cfg.music_dir.exists()
            elif mode == 'existing_file':
                assert not calls and row['status'] == Status.SKIPPED_EXISTS
            else:
                assert row['status'] == Status.DONE and len(requests) == 1
                if mode == 'fallback':
                    assert calls == ['lossless','exhigh'] and row['actual_quality'] == 'exhigh'
                else:
                    assert (await db.get(await worker.enqueue(song)))['status'] == Status.SKIPPED_EXISTS
            if mode in ('trial','limit','existing_file','unavailable'):
                assert not requests
    asyncio.run(scenario())
