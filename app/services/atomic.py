import asyncio
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkstemp
from threading import Lock

_publication = Lock()


class OutputExists(FileExistsError):
    pass


@contextmanager
def atomic_target(target: Path, *, overwrite=True):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = mkstemp(dir=target.parent, suffix='.tmp')
    os.close(fd)
    temporary = Path(name)
    try:
        yield temporary
        with _publication:
            if not overwrite and (target.exists() or target.is_symlink()):
                raise OutputExists(target)
            os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


async def run_file_op(function, *args, **kwargs):
    """Wait for a worker thread to release its files even if the caller is cancelled."""
    operation = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await asyncio.gather(operation, return_exceptions=True)
        raise
