"""Local scheduler locks. Lock files stay in place so all processes lock the same inode."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


@contextmanager
def schedule_lock(root: Path, schedule_id: str | None = None):
    """Wait for short metadata transactions. Never wait for a running job."""
    directory = root / ".keygen" / "schedule-locks"
    directory.mkdir(parents=True, exist_ok=True)
    name = "metadata" if schedule_id is None else hashlib.sha256(schedule_id.encode()).hexdigest()
    with (directory / f"{name}.lock").open("a+b") as file:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if schedule_id is not None:
                    yield False
                    return
                time.sleep(0.02)
        # Closing the handle releases the lock, including on process exit.
        yield True


def atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(payload, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            file.close()
            temp.replace(path)
        finally:
            file.close()
            temp.unlink(missing_ok=True)
