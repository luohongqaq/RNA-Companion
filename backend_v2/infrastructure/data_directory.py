"""在后端运行期间独占数据目录。"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from portalocker import Lock
from portalocker.exceptions import AlreadyLocked


@contextmanager
def lock_data_directory(path: Path) -> Iterator[None]:
    """取得进程锁，在所有存储资源关闭后释放锁。
    """
    path.mkdir(parents=True, exist_ok=True)
    lock = Lock(path / ".backend.lock", timeout=0, fail_when_locked=True)
    try:
        lock.acquire()
    except AlreadyLocked as exc:
        raise RuntimeError(f"V2 数据目录已被其他后端占用：{path}") from exc
    try:
        yield
    finally:
        lock.release()
