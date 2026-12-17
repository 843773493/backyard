"""为一个已核实的 Git 工作树计算底层浅监听范围。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from app.core.filesystem import native_io_path
from app.services.infrastructure.workspace_files.git_changes import (
    WorkspaceGitRepository,
    _git,
)

_CONTROL_FILES = (
    "HEAD", "index", "packed-refs", "config", "config.worktree", "MERGE_HEAD", "CHERRY_PICK_HEAD",
    "rebase-merge", "rebase-apply", "sequencer", "FETCH_HEAD", "ORIG_HEAD",
)
_REF_DIRECTORIES = ("refs", "reftable", "worktrees")


def _ignored(repo: WorkspaceGitRepository, paths: list[str]) -> set[str]:
    ignored: set[str] = set()
    for start in range(0, len(paths), 512):
        payload = b"".join(os.fsencode(path) + b"\0" for path in paths[start:start + 512])
        _, result, _ = _git(repo.root, "check-ignore", "--stdin", "--no-index", "-z", stdin=payload, allowed=(1,))
        ignored.update(os.fsdecode(path) for path in result.split(b"\0") if path)
    return ignored


def _nearest_directory(path: Path) -> Path:
    while not native_io_path(path).is_dir():
        path = path.parent
    return path


@dataclass(frozen=True, slots=True)
class GitWatchPlan:
    repo: WorkspaceGitRepository
    directories: frozenset[Path]
    tracked: frozenset[str]
    tracked_directories: frozenset[str]
    controls: frozenset[Path]
    rule_paths: frozenset[Path]
    ref_roots: tuple[Path, ...]

    @property
    def roots(self) -> tuple[Path, ...]:
        return tuple(sorted(self.directories))

    @classmethod
    def build(cls, repo: WorkspaceGitRepository) -> GitWatchPlan:
        _, index, _ = _git(repo.root, "ls-files", "--cached", "--stage", "-z", limit=32 * 1024 * 1024)
        tracked: set[str] = set()
        ancestors: set[str] = set()
        gitlinks: set[str] = set()
        for record in index.split(b"\0"):
            if not record:
                continue
            header, raw = record.split(b"\t", 1)
            name = os.fsdecode(raw)
            tracked.add(name)
            if header.startswith(b"160000 "):
                gitlinks.add(name)
            while "/" in name:
                name = name.rsplit("/", 1)[0]
                if name in ancestors:
                    break
                ancestors.add(name)

        directories = {repo.root, repo.git_dir, repo.common_dir}
        pending = [repo.root]
        while pending:
            children: dict[str, Path] = {}
            for parent in pending:
                try:
                    with os.scandir(native_io_path(parent)) as entries:
                        for entry in entries:
                            if entry.name.casefold() == ".git" or not entry.is_dir(follow_symlinks=False):
                                continue
                            path = parent / entry.name
                            name = path.relative_to(repo.root).as_posix()
                            if name not in gitlinks:
                                children[name + "/"] = path
                except FileNotFoundError:
                    continue  # 注册之后按最新树补读。
            pending = []
            ignored = _ignored(repo, list(children))
            for name, path in children.items():
                if name in ignored and name[:-1] not in ancestors:
                    continue
                if os.path.lexists(native_io_path(path / ".git")):
                    continue
                directories.add(path)
                pending.append(path)

        rules = {repo.common_dir / "info" / "exclude"}
        _, excludes, _ = _git(repo.root, "config", "--null", "--path", "--get", "core.excludesFile", allowed=(1,))
        if excludes:
            rules.add((repo.root / os.fsdecode(excludes.removesuffix(b"\0"))).resolve())
        else:
            home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
            rules.add(home / "git" / "ignore")
        _, configs, _ = _git(repo.root, "config", "--show-origin", "--null", "--list")
        rules.update((repo.root / os.fsdecode(origin[5:])).resolve()
                     for origin in configs.split(b"\0")[::2] if origin.startswith(b"file:"))
        rules.update({Path.home() / ".gitconfig",
                      Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git" / "config"})
        controls = {repo.root / ".git"}
        reference_roots = tuple(repo.common_dir / name for name in _REF_DIRECTORIES)
        for directory in {repo.git_dir, repo.common_dir}:
            controls.update(directory / name for name in _CONTROL_FILES)
        for root in reference_roots:
            for directory, _, _ in os.walk(native_io_path(root)):
                directories.add(root / Path(directory).relative_to(native_io_path(root)))
        directories.update(_nearest_directory(path.parent) for path in rules)
        return cls(repo, frozenset(directories), frozenset(tracked), frozenset(ancestors), frozenset(controls), frozenset(rules),
                   reference_roots)

    def classify(self, changes: tuple[tuple[str, Path], ...]) -> tuple[bool, bool, bool]:
        """返回状态变化、引用变化、监听范围变化。"""
        status = refs = topology = False
        files: list[str] = []
        new_directories: list[str] = []
        for kind, path in changes:
            if path in self.controls:
                status = True
                refs |= path.name in {"HEAD", "packed-refs", "config", "config.worktree"}
                topology |= path.name in {".git", "index", "config", "config.worktree"}
            elif path in self.rule_paths or kind != "edit" and any(rule.is_relative_to(path) for rule in self.rule_paths):
                topology = True
            elif root := next((root for root in self.ref_roots if path.is_relative_to(root)), None):
                if root.name != "worktrees" or path.name in {"HEAD", "gitdir"} or path == root:
                    refs |= not path.name.endswith(".lock")
                topology |= kind != "edit" and (path in self.directories or native_io_path(path).is_dir())
            elif path.is_relative_to(self.repo.root) and path.parent in self.directories:
                if path.is_relative_to(self.repo.git_dir) or path.is_relative_to(self.repo.common_dir):
                    continue
                name = path.relative_to(self.repo.root).as_posix()
                if path.name in {".git", ".gitignore", ".gitmodules"} or kind != "edit" and path in self.directories:
                    topology = True
                elif name in self.tracked:
                    status = True
                elif kind != "delete" and native_io_path(path).is_dir():
                    new_directories.append(name + "/")
                elif kind != "edit" or not native_io_path(path).is_dir():
                    files.append(name)
        ignored = _ignored(self.repo, [*files, *new_directories])
        topology |= any(name not in ignored or name[:-1] in self.tracked_directories for name in new_directories)
        return status or refs or topology or any(name not in ignored for name in files), refs, topology
