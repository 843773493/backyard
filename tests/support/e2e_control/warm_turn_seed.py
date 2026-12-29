"""热续聊诊断用的停机快照。只保存测试工作区和已核对的模型输入。"""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_control_store import SessionControlStore
from app.services.infrastructure.rollout_context.storage.schema import (
    MESSAGE_FORMAT_VERSION,
    ROLLOUT_FORMAT_VERSION,
    ROLLOUT_SCHEMA_VERSION,
)
from app.services.infrastructure.workspace_state_store import WORKSPACE_SCHEMA_VERSION

SEED_TURNS = 127


def seed_key(config: Path) -> str:
    # 与本次动态端口、产品优化和计时逻辑无关。只跟踪数据格式、生成器和工作负载。
    versions = [SEED_TURNS, SessionCatalogStore.SCHEMA_VERSION, SessionControlStore.SCHEMA_VERSION,
                WORKSPACE_SCHEMA_VERSION, ROLLOUT_SCHEMA_VERSION, ROLLOUT_FORMAT_VERSION, MESSAGE_FORMAT_VERSION]
    digest = hashlib.sha256(json.dumps(versions).encode())
    web = Path("tests/integration/clients/web")
    for path in (config, Path("configs/workspace_inline.jsonc"), Path("configs/workspace_schema.jsonc"),
                 Path("tests/fixtures/workspaces/default_test_workspace/.bkyd/workspace-identity.json"),
                 web / "test_basic_chat_tool_loop.py", web / "test_tool_continuation_history.py",
                 web / "tool_continuation_history.mjs", Path("tests/support/e2e_control/warm_turn_seed.py")):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def save_seed(path: Path, data: Path, *, key: str, history: list, catalog: list, previous: dict) -> None:
    assert len(history) == 4 * SEED_TURNS and catalog
    # 整份发布，测试被打断时仍能复用上一份。配置和 Skill 由本轮测试装具安装。
    with TemporaryDirectory(dir=path.parent) as staging:
        archive = Path(staging) / path.name
        with ZipFile(archive, "w") as output:
            for source in sorted(data.rglob("*")):
                relative = source.relative_to(data)
                if relative.parts[0] in {"workspace.jsonc", "workspace_schema.jsonc", "skills"}:
                    continue
                if source.is_file():
                    output.write(source, f"data/{relative.as_posix()}")
            output.writestr("seed.json", json.dumps({
                "key": key, "history": history, "catalog": catalog, "previous": previous,
                "files": output.namelist(),
            }, ensure_ascii=False))
        archive.replace(path)


def restore_seed(path: Path, data: Path, *, key: str) -> tuple[str, dict | None]:
    if not path.exists():
        return "missing", None
    try:
        with ZipFile(path) as archive:
            if "seed.json" not in archive.namelist():
                return "incomplete", None
            seed = json.loads(archive.read("seed.json"))
            if seed["key"] != key:
                return "changed", None
            files = seed.pop("files")
            if archive.namelist() != [*files, "seed.json"] or archive.testzip():
                return "incomplete", None
            # 只向新建的隔离工作区解包，永不把快照本身交给后端打开。
            with TemporaryDirectory(dir=data.parent) as staging:
                archive.extractall(staging, members=files)
                for child in (Path(staging) / "data").iterdir():
                    child.replace(data / child.name)
            return "hit", seed
    except BadZipFile:
        return "damaged", None
