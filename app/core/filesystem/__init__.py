"""产品文件系统原语的公开入口。"""

from ._atomic import atomic_write, fsync_directory, fsync_file, rename_entry_exclusive
from ._permissions import (
    atomic_write_private,
    open_append_for_security_check,
    open_private_file,
    prepare_readonly_directory_removal,
    protect_readonly_file,
    require_private_file_access,
    restrict_private_path_access,
)
from ._windows import (
    entry_name,
    file_has_open_handles,
    logical_drive_roots,
    native_io_path,
    validate_portable_path_component,
)

__all__ = [
    "atomic_write",
    "atomic_write_private",
    "entry_name",
    "file_has_open_handles",
    "fsync_directory",
    "fsync_file",
    "logical_drive_roots",
    "native_io_path",
    "open_append_for_security_check",
    "open_private_file",
    "prepare_readonly_directory_removal",
    "protect_readonly_file",
    "rename_entry_exclusive",
    "require_private_file_access",
    "restrict_private_path_access",
    "validate_portable_path_component",
]
