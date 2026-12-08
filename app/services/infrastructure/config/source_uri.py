"""配置文件 URI 的唯一构造点；逻辑来源层与实际文件载体分开。

尾段使用不含扩展名的逻辑文件名，统一走公共 grammar。运行时来源仍只为
可寻址文件提供 URI；共享 SQLite carrier 与无文件的 runtime override 不造地址。
离线诊断可以引用实际读取的用户或工作区 JSONC 文件，不改变 ConfigSource 合同。
"""

from __future__ import annotations

from pathlib import Path

from app.core.distribution_identity import load_distribution_id
from app.core.resource_uri import resource_display_uri
from configs.installer import resolve_config_resource_source

__all__ = ["config_file_uri", "inline_config_source_uri", "release_inline_config_uri_for_file"]


def config_file_uri(*, scope: str, scope_id: str, logical_name: str) -> str:
    """按真实归属构造单个配置文件的地址，不访问或注册原生文件。"""
    return resource_display_uri(
        scope=scope,
        scope_id=scope_id,
        kind="config",
        tail_segments=(logical_name,),
    )


def inline_config_source_uri(*, logical_name: str) -> str:
    """发行文件沿既有 manifest owner 推导身份；缺失时明确失败。"""
    return config_file_uri(
        scope="inline",
        scope_id=load_distribution_id(),
        logical_name=logical_name,
    )


def release_inline_config_uri_for_file(
    effective_path: Path | None,
    *,
    release_config_name: str,
) -> str | None:
    """生效文件若与发行包同名配置内容一致，返回其 inline URI，否则 None。

    安装链路把发行包内配置与 schema **原字节拷贝**到用户配置目录（`configs/installer.py`
    的 `atomic_write(target, source.read_bytes())`），故「真属发行包 inline 层」的正确
    判据是**与发行包资源内容一致**，而非路径相等——路径相等会把正常安装的拷贝误判为非
    inline。判据失败（路径缺失、不可读、内容不同）一律返回 None，MUST NOT 抛错：调用方
    以 null 对外表达不可寻址，故含点号或非法字符的用户自定义文件名永不进入 URI 构造。
    URI 尾段取发行包资源的逻辑名（`release_config_name` 去扩展名），MUST NOT 取生效文件 stem。
    """
    if effective_path is None:
        return None
    try:
        release_path = resolve_config_resource_source(release_config_name)
    except FileNotFoundError:
        return None
    try:
        if effective_path.read_bytes() != release_path.read_bytes():
            return None
    except OSError:
        return None
    return inline_config_source_uri(logical_name=Path(release_config_name).stem)
