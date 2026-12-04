import json
from contextlib import asynccontextmanager
from enum import StrEnum

import aiosqlite

from app.config import Settings


class Status(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"
    SKIPPED_EXISTS = "SKIPPED_EXISTS"
    SKIPPED_TRIAL = "SKIPPED_TRIAL"


class Database:
    def __init__(self, settings: Settings):
        self.path = settings.db_path

    @asynccontextmanager
    async def connection(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            yield db
            await db.commit()

    async def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(f"""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('download', 'decrypt')),
                    song_id INTEGER,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK(status IN {tuple(status.value for status in Status)}),
                    actual_quality TEXT,
                    output_path TEXT,
                    error TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    source_key TEXT
                )
            """)
            columns = {row["name"] for row in await db.execute_fetchall("PRAGMA table_info(tasks)")}
            # SQLite does not allow DEFAULT CURRENT_TIMESTAMP when altering a populated table.
            for name in ("created_at", "updated_at", "source_key"):
                if name not in columns:
                    await db.execute(f"ALTER TABLE tasks ADD COLUMN {name} TEXT")
            await db.execute("DROP TRIGGER IF EXISTS tasks_updated")
            await db.execute("""
                UPDATE tasks SET created_at=COALESCE(created_at,CURRENT_TIMESTAMP),
                    updated_at=COALESCE(updated_at,CURRENT_TIMESTAMP)
                WHERE created_at IS NULL OR updated_at IS NULL
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS tasks_song_status ON tasks(song_id,status)")
            await db.execute("CREATE INDEX IF NOT EXISTS tasks_kind_status ON tasks(kind,status,id)")
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS tasks_source_key ON tasks(source_key)")
            await db.execute("""
                UPDATE tasks SET status='PENDING',updated_at=CURRENT_TIMESTAMP
                WHERE status='RUNNING'
            """)

    async def create(self, kind, payload, song_id=None, *, status=Status.PENDING):
        async with self.connection() as db:
            cursor = await db.execute("""
                INSERT INTO tasks(kind,payload,song_id,status,created_at,updated_at)
                VALUES(?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """, (kind, json.dumps(payload, ensure_ascii=False), song_id, Status(status)))
            return cursor.lastrowid

    async def create_decrypt(self, payload, source_key):
        """Return (task ID, newly created) for one version of an inbox file."""
        async with self.connection() as db:
            cursor = await db.execute("""
                INSERT INTO tasks(kind,payload,source_key,created_at,updated_at)
                VALUES('decrypt',?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
                ON CONFLICT(source_key) DO NOTHING
            """, (json.dumps(payload, ensure_ascii=False), source_key))
            if cursor.rowcount:
                return cursor.lastrowid, True
            async with db.execute("SELECT id FROM tasks WHERE source_key=?", (source_key,)) as cursor:
                return (await cursor.fetchone())["id"], False

    async def get(self, task_id):
        async with self.connection() as db, db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)) as cursor:
            return await cursor.fetchone()

    async def list_tasks(self, status=None, limit=500):
        query, args = "SELECT * FROM tasks", []
        if status is not None:
            query += " WHERE status=?"
            args.append(Status(status))
        async with self.connection() as db:
            return await db.execute_fetchall(query + " ORDER BY id DESC LIMIT ?", (*args, limit))

    async def next_pending(self, kind):
        query = "SELECT id FROM tasks WHERE kind=? AND status='PENDING' ORDER BY id LIMIT 1"
        async with self.connection() as db, db.execute(query, (kind,)) as cursor:
            row = await cursor.fetchone()
            return row["id"] if row else None

    async def claim(self, task_id, kind):
        async with self.connection() as db:
            cursor = await db.execute("""
                UPDATE tasks SET status='RUNNING',error=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE id=? AND kind=? AND status='PENDING'
            """, (task_id, kind))
            return bool(cursor.rowcount)

    async def download_done(self, song_id):
        query = "SELECT 1 FROM tasks WHERE kind='download' AND song_id=? AND status='DONE' LIMIT 1"
        async with self.connection() as db, db.execute(query, (song_id,)) as cursor:
            return await cursor.fetchone() is not None

    async def update(self, task_id, status, *, expected=None, **fields):
        allowed = {"actual_quality", "output_path", "error"}
        if fields.keys() - allowed:
            raise ValueError("Unknown task field")
        assignments = ["status=?", "updated_at=CURRENT_TIMESTAMP", *(f"{key}=?" for key in fields)]
        query = f"UPDATE tasks SET {','.join(assignments)} WHERE id=?"
        args = [Status(status), *fields.values(), task_id]
        if expected is not None:
            query += " AND status=?"
            args.append(Status(expected))
        async with self.connection() as db:
            cursor = await db.execute(query, args)
            return bool(cursor.rowcount)

    async def delete(self, task_id):
        async with self.connection() as db:
            await db.execute("DELETE FROM tasks WHERE id=?", (task_id,))



