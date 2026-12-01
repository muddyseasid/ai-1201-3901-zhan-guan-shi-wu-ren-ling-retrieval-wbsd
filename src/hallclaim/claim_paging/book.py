"""批次台账的带锁原子 JSON 存储。

与 ``handover_book.DocumentStore`` / ``pickup_receipts.Register`` 同一套可靠性
约定：``fcntl`` 咨询锁 + 同目录临时文件 + ``os.replace`` 原子替换 + 目录 fsync。
密钥与全部批次落在一个 JSON 文档中，进程重启后凭证仍可校验、批次仍可续页。
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
from tempfile import NamedTemporaryFile

from ..model import encoded


class PageJournal:
    def __init__(self, location):
        self.data = Path(location).with_suffix(".json")
        self.data.parent.mkdir(parents=True, exist_ok=True)
        self.mutex = self.data.with_suffix(".lock")

    @contextmanager
    def transaction(self, write=False):
        with self.mutex.open("a") as gate:
            fcntl.flock(gate.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            try:
                if self.data.exists():
                    contents = json.loads(self.data.read_bytes())
                else:
                    contents = {"secret": None, "batches": {}}
                before = encoded(contents) if write else None
                yield contents
                if write and encoded(contents) != before:
                    self.commit(contents)
            finally:
                fcntl.flock(gate.fileno(), fcntl.LOCK_UN)

    def commit(self, body):
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.data.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(encoded(body).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.data)
            directory = os.open(self.data.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def secret(self):
        """返回持久签名密钥；首次调用时生成并落盘。"""
        with self.transaction(write=True) as doc:
            secret = doc.get("secret")
            if not isinstance(secret, str) or len(secret) < 32:
                secret = secrets.token_hex(32)
                doc["secret"] = secret
            return secret

    def load_batch(self, batch_id):
        from .contracts import Batch
        with self.transaction() as doc:
            raw = doc.get("batches", {}).get(batch_id)
            return Batch.from_dict(raw) if raw is not None else None

    def save_batch(self, batch):
        with self.transaction(write=True) as doc:
            doc.setdefault("batches", {})[batch.id] = batch.to_dict()

    def batch_count(self):
        with self.transaction() as doc:
            return len(doc.get("batches", {}))


# 台账类的常见命名别名。
BatchStore = PageJournal
PagingStore = PageJournal
PageStore = PageJournal
