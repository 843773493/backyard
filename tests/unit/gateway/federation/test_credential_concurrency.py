"""多个入口同时配对时，目标凭据库的读改写不能相互覆盖。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import sleep

import pytest

from app.gateway.credentials import FederationCredentialStore


def test_concurrent_pairing_preserves_every_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "credentials/federation.json"
    original = FederationCredentialStore._load
    start = Barrier(8)

    def slow_read(self):
        value = original(self)
        # 放大真实的读取到原子替换窗口；不伪造内容或替代持久写入。
        sleep(0.02)
        return value

    monkeypatch.setattr(FederationCredentialStore, "_load", slow_read)

    def pair(index: int):
        start.wait(timeout=5)
        return FederationCredentialStore(storage_path=path).issue(
            connection_id=f"remote:{index}", peer_gateway_id=f"gateway_{index}")

    with ThreadPoolExecutor(max_workers=8) as workers:
        issued = list(workers.map(pair, range(8)))
    store = FederationCredentialStore(storage_path=path)
    assert {item.connection_id for item in store.list_all()} == {item.connection_id for item in issued}
    assert all(store.verify(item.token) == item for item in issued)
