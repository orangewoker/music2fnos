import asyncio
import sqlite3

import pytest
from pydantic import ValidationError
from app.config import Settings
from app.db import Database, Status


def test_env(monkeypatch, tmp_path):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('DOWNLOAD_CONCURRENCY', '2')
    cfg = Settings(_env_file=None)
    assert cfg.download_concurrency == 2 and cfg.session_path == tmp_path/'session.json'
    monkeypatch.setenv('DOWNLOAD_CONCURRENCY', '3')
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_qr_frame_requires_a_separate_trusted_origin():
    defaults = Settings(_env_file=None)
    assert defaults.qr_frame_origin("http://127.0.0.1:8765") == "http://qr.localhost:8765"
    assert defaults.qr_frame_origin("http://qr.localhost:8765") is None
    lan = Settings(_env_file=None, allowed_hosts="console.home.test")
    assert lan.qr_frame_origin("https://console.home.test") is None
    configured = Settings(_env_file=None, allowed_hosts="console.home.test", qr_verification_host="verify.home.test")
    assert configured.qr_frame_origin("https://console.home.test") == "https://verify.home.test"
    assert configured.qr_frame_origin("http://untrusted.example:80") is None
    with pytest.raises(ValidationError, match="distinct hostname"):
        Settings(_env_file=None, allowed_hosts="console.home.test", qr_verification_host="console.home.test")


def test_recovery_and_crud(tmp_path):
    async def run():
        cfg = Settings(data_dir=tmp_path/'state')
        db = Database(cfg)
        await db.initialize()
        interrupted = await db.create('decrypt', {'source':'test.ncm'})
        finished = await db.create('download', {}, song_id=123)
        await db.update(interrupted, Status.RUNNING)
        await db.update(finished, Status.DONE, actual_quality='lossless')
        reopened = Database(cfg)
        await reopened.initialize()
        assert (await reopened.get(interrupted))['status'] == 'PENDING'
        row = await reopened.get(finished)
        assert (row['status'], row['song_id'], row['actual_quality']) == ('DONE', 123, 'lossless')
        await reopened.delete(interrupted)
        assert [r['id'] for r in await reopened.list_tasks()] == [finished]
    asyncio.run(run())


def test_upgrade_existing_job_database(tmp_path):
    config = Settings(_env_file=None, data_dir=tmp_path)
    connection = sqlite3.connect(config.db_path)
    try:
        connection.executescript("""
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, song_id INTEGER, payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING', actual_quality TEXT, output_path TEXT, error TEXT
            );
            INSERT INTO tasks VALUES (42,'download',123,'{}','RUNNING',NULL,NULL,NULL);
        """)
    finally:
        connection.close()

    async def exercise():
        db = Database(config)
        await db.initialize()
        await db.initialize()
        row = await db.get(42)
        assert row["status"] == Status.PENDING
        assert row["created_at"] and row["updated_at"]
        first, created = await db.create_decrypt({"name": "fixture.ncm"}, "fixture")
        assert created
        again, created = await db.create_decrypt({"name": "fixture.ncm"}, "fixture")
        assert again == first and not created

    asyncio.run(exercise())
