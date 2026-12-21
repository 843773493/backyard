"""装入由安装 owner 核验的本地 Workspace 入口。"""

import sys
from importlib.abc import MetaPathFinder
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import RLock
from types import ModuleType

from app.domain.itemized.hashing import sha256_jcs

_load_lock = RLock()


class _ArtifactSourceLoader(SourceFileLoader):
    def get_code(self, fullname: str):
        # 已发布文件是权威源码。使用普通 Python 模块语义，不读写其中的字节码缓存。
        return self.source_to_code(self.get_data(self.path), self.path)


class _ArtifactImports(MetaPathFinder):
    def __init__(self, namespace: str, directory: Path) -> None:
        self.namespace, self.directory = namespace, directory

    def find_spec(self, fullname, path=None, target=None):
        prefix, _, leaf = fullname.rpartition(".")
        if prefix != self.namespace:
            return None
        source = self.directory / f"{leaf}.py"
        if not source.is_file():
            return None
        return spec_from_file_location(fullname, source, loader=_ArtifactSourceLoader(fullname, str(source)))


def load_workspace_plugin(entrypoint: Path) -> ModuleType:
    digest = sha256_jcs(str(entrypoint)).rsplit(":", 1)[1]
    namespace = f"_backyard_workspace_{digest}"
    with _load_lock:
        loaded = sys.modules.get(namespace)
        if loaded is not None:
            return loaded
        spec = spec_from_file_location(
            namespace, entrypoint, submodule_search_locations=[],
            loader=_ArtifactSourceLoader(namespace, str(entrypoint)),
        )
        assert spec is not None and spec.loader is not None
        module = module_from_spec(spec)
        finder = _ArtifactImports(namespace, entrypoint.parent)
        sys.modules[namespace] = module
        sys.meta_path.insert(0, finder)
        try:
            spec.loader.exec_module(module)
        except BaseException:
            for name in tuple(sys.modules):
                if name == namespace or name.startswith(f"{namespace}."):
                    del sys.modules[name]
            raise
        finally:
            sys.meta_path.remove(finder)
        return module
