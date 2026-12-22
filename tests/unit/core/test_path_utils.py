import os
from pathlib import Path

import pytest

from app.core.exceptions import ForbiddenError
from app.core.identifier import create_prefixed_id, create_uuid_hex
from app.core.path_utils import (
    get_backyard_home,
    get_gateway_root,
    get_session_path,
    get_sessions_dir,
    get_user_config_root,
    get_user_gateway_config_path,
    get_user_gateway_local_config_path,
    get_user_gateway_schema_path,
    get_user_workspace_config_path,
    get_user_workspace_local_config_path,
    get_user_workspace_schema_path,
    initialize_directories,
    resolve_default_workspace_root,
    resolve_native_file_path,
    safe_join,
    validate_workspace_path,
    workspace_context,
)
from app.core.workspace_identity import load_or_create_workspace_id
from tests.support.catalog_session_bundle import seed_catalog_session_bundle


def test_native_target_preserves_spaces_and_relative_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, relay = tmp_path / "workspace", tmp_path / "relay"
    workspace.mkdir()
    relay.mkdir()
    monkeypatch.chdir(relay)
    assert resolve_native_file_path(workspace, " file.txt ") == workspace / " file.txt "
    outside = tmp_path / "outside.txt"
    with pytest.raises(ForbiddenError):
        resolve_native_file_path(workspace, str(outside))
    assert resolve_native_file_path(workspace, str(outside), allow_absolute_outside=True) == outside
    with pytest.raises(ForbiddenError):
        resolve_native_file_path(workspace, "../outside.txt", allow_absolute_outside=True)


@pytest.mark.skipif(os.name != "nt", reason="必须由真实 Windows 目标解释盘符")
def test_windows_native_target_rejects_drive_relative_path(tmp_path: Path) -> None:
    assert resolve_native_file_path(tmp_path, str(tmp_path / "file.txt")) == tmp_path / "file.txt"
    with pytest.raises(ValueError, match="盘符"):
        resolve_native_file_path(tmp_path, tmp_path.drive + "file.txt", allow_absolute_outside=True)


@pytest.fixture
def initialized_workspace(tmp_path: Path):
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace_id = load_or_create_workspace_id(workspace_root)
    initialize_directories(workspace_id, workspace_root)
    with workspace_context(workspace_id, workspace_root):
        yield workspace_id, workspace_root


class TestPathUtils:
    """测试路径工具类安全功能"""

    base_path: Path

    @pytest.fixture(autouse=True)
    def _use_temporary_root(self, tmp_path: Path) -> None:
        self.base_path = tmp_path.resolve()

    def test_safe_join_filesystem_root(self):
        root = Path(self.base_path.anchor)
        assert safe_join(root, *self.base_path.parts[1:]) == self.base_path

    def test_safe_join_normal_paths(self):
        """测试正常路径拼接"""
        result = safe_join(self.base_path, "test", "file.txt")
        assert result == self.base_path / "test" / "file.txt"
        assert result.exists() is False  # 只返回路径，不创建

    def test_safe_join_directory_traversal_attack(self):
        """测试目录遍历防护 - 阻止 ../ 攻击"""
        with pytest.raises(ForbiddenError, match="Path traversal detected"):
            safe_join(self.base_path, "../etc/passwd")

        with pytest.raises(ForbiddenError, match="Path traversal detected"):
            safe_join(self.base_path, "test/../../etc/passwd")

        if os.name == "nt":
            with pytest.raises(ForbiddenError, match="Path traversal detected"):
                safe_join(self.base_path, "..\\windows\\system32")
        else:
            assert (
                safe_join(self.base_path, "..\\windows\\system32").parent
                == self.base_path
            )

    def test_safe_join_absolute_path_attack(self):
        """测试绝对路径攻击防护"""
        with pytest.raises(ForbiddenError, match="Path traversal detected"):
            safe_join(self.base_path, "/etc/passwd")

        if os.name == "nt":
            with pytest.raises(ForbiddenError, match="Path traversal detected"):
                safe_join(self.base_path, "C:\\windows\\system32")
        else:
            assert (
                safe_join(self.base_path, "C:\\windows\\system32").parent
                == self.base_path
            )

    def test_safe_join_symlink_attack(self):
        """测试符号链接攻击防护"""
        # 创建指向系统目录的符号链接
        symlink_path = self.base_path / "link"
        try:
            symlink_path.symlink_to("/etc")
        except (OSError, AttributeError):
            pytest.skip("Symlinks not supported on this platform")

        try:
            with pytest.raises(ForbiddenError, match="Path traversal detected"):
                safe_join(self.base_path, "link/passwd")
        except OSError:
            # Windows上resolve()对不存在的符号链接会抛出错误，这也是预期行为
            pytest.skip("Windows path resolution behavior differs")

    def test_safe_join_exact_base_path(self):
        """测试允许访问基础目录本身"""
        result = safe_join(self.base_path)
        assert result == self.base_path

    def test_validate_workspace_path(self):
        """测试工作区路径验证"""
        workspace_id = "00000000-0000-4000-8000-000000000001"
        with workspace_context(workspace_id, self.base_path):
            result = validate_workspace_path("test/file.txt")
            assert result == self.base_path / "test" / "file.txt"

            with pytest.raises(ForbiddenError):
                validate_workspace_path("../outside.txt")

    def test_get_session_path_resolves_physical_tree(self, initialized_workspace):
        """稳定 ID 应解析到真实层级目录，而不是拼接固定扁平路径。"""
        _, workspace_root = initialized_workspace

        from app.core.path_utils import get_session_path_resolver
        resolver = get_session_path_resolver()
        folder_name = '项目/会话:*?"<>'
        session_title = '测试/会话:*?"<>'
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, folder_name).node_id)
        # canonical ID 由 v7 唯一工厂生成（uuidv7 迁移后不再是 v4 形态常量）。
        session_id = f"ses_{create_uuid_hex()}"
        session_dir = seed_catalog_session_bundle(
            workspace_root / ".bkyd" / "sessions",
            session_id,
            title=session_title,
            parent_node_id=folder.node_id,
        ).directory

        path = get_session_path(session_id)

        assert path == session_dir
        assert path.name == session_id
        assert path != workspace_root / ".bkyd" / "sessions" / session_id
        # catalog 节点的文件夹不占用物理目录，会话目录使用日期桶布局。
        node = resolver.get_node(session_id)
        assert node.parent_node_id == folder.node_id
        assert node.name == session_title
        assert not hasattr(folder, "path")
        assert path.parent.parent.parent.parent == get_sessions_dir()
        with pytest.raises(RuntimeError, match="folder 无物理目录"):
            resolver.resolve_folder_dir(folder.node_id)

    def test_get_session_path_rejects_unknown_session(self, initialized_workspace):
        with pytest.raises(FileNotFoundError, match="会话物理目录不存在"):
            get_session_path("ses_missing")

    def test_get_session_path_detects_manual_directory_move(
        self,
        tmp_path,
        initialized_workspace,
    ):
        _, workspace_root = initialized_workspace
        from app.core.path_utils import get_session_path_resolver

        resolver = get_session_path_resolver()
        source_folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '移动前').node_id)
        resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '移动后').node_id)
        # canonical ID 由 v7 唯一工厂生成（uuidv7 迁移后不再是 v4 形态常量）。
        session_id = f"ses_{create_uuid_hex()}"
        source = seed_catalog_session_bundle(
            workspace_root / ".bkyd" / "sessions",
            session_id,
            title="手工移动",
            parent_node_id=source_folder.node_id,
        ).directory
        # 手工挪走日期桶目录后解析必须 fail closed。
        target = tmp_path / "手工挪走" / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        source.replace(target)

        with pytest.raises(RuntimeError, match="会话物理目录缺失"):
            get_session_path(session_id)

    def test_safe_join_case_sensitivity(self):
        """测试大小写敏感路径处理"""
        # 创建混合大小写目录
        mixed_dir = self.base_path / "TestDir"
        mixed_dir.mkdir()

        result = safe_join(self.base_path, "testdir")
        # 在Windows上不区分大小写，在Linux上区分
        if os.name == "nt":
            assert result.resolve() == mixed_dir.resolve()
        else:
            assert result != mixed_dir

    def test_safe_join_empty_components(self):
        """测试空路径组件处理"""
        result = safe_join(self.base_path, "", "test", "", "file.txt")
        assert result == self.base_path / "test" / "file.txt"

    def test_safe_join_special_characters(self):
        """测试特殊字符路径处理"""
        # Windows不允许路径中包含某些特殊字符，使用安全的特殊字符测试
        special_path = "test with spaces and_safe-special.chars"
        result = safe_join(self.base_path, special_path)
        assert result.name == special_path

    def test_get_user_workspace_root_uses_hidden_directory_under_home(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """测试用户级持久工作区根目录命名"""
        monkeypatch.delenv("BACKYARD_HOME")
        monkeypatch.delenv("BACKYARD_DEFAULT_USER_WORKSPACE_ROOT", raising=False)
        monkeypatch.delenv("BACKYARD_USER_WORKSPACE_ROOT", raising=False)
        root = resolve_default_workspace_root(get_backyard_home())
        assert root.name == "backyard_workspace"
        assert root.parent == Path.home().resolve() / ".backyard"

    def test_global_paths_share_backyard_home(self, tmp_path, monkeypatch):
        backyard_home = tmp_path / "backyard-home"
        monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
        monkeypatch.delenv("BACKYARD_USER_WORKSPACE_ROOT", raising=False)
        monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)

        assert get_backyard_home() == backyard_home.resolve()
        assert get_user_config_root() == backyard_home.resolve() / "config"
        assert get_user_gateway_config_path() == backyard_home / "config/gateway.jsonc"
        assert get_user_gateway_local_config_path() == (
            backyard_home / "config/gateway_local.jsonc"
        )
        assert get_user_gateway_schema_path() == (
            backyard_home / "config/gateway_schema.jsonc"
        )
        assert get_user_workspace_config_path() == (
            backyard_home / "config/workspace.jsonc"
        )
        assert get_user_workspace_local_config_path() == (
            backyard_home / "config/workspace_local.jsonc"
        )
        assert get_user_workspace_schema_path() == (
            backyard_home / "config/workspace_schema.jsonc"
        )
        assert get_gateway_root() == backyard_home.resolve() / "state" / "gateway"
