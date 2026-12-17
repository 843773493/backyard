"""目标 Git 对象的按需查询；历史身份不依赖当前 index 或工作树。"""
from __future__ import annotations

import re
from typing import Literal

from app.core.resource_uri import file_uri_child
from app.schemas.internal_v2.workspace import (
    WorkspaceGitBlameRange,
    WorkspaceGitHistoryChange,
    WorkspaceGitHistoryCommit,
    WorkspaceGitHistoryRef,
    WorkspaceGitTimelineEntry,
)
from app.services.infrastructure.workspace_files.git_changes import (
    GitComparisonChanged,
    WorkspaceGitRepository,
    _git,
    _pathspec,
)

_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_HISTORY_BYTES = 4 * 1024 * 1024

GitRefSort = Literal["alphabetically", "committerdate", "creatordate"]


def history_refs(repo: WorkspaceGitRepository, *, details: bool = False, sort: GitRefSort = "alphabetically",
                 include_branch_base: bool = False,
                 ) -> tuple[WorkspaceGitHistoryRef, WorkspaceGitHistoryRef | None, WorkspaceGitHistoryRef | None,
                            list[WorkspaceGitHistoryRef]]:
    _, symbolic_head, _ = _git(repo.root, "symbolic-ref", "--quiet", "HEAD", allowed=(1,))
    head_id = symbolic_head.decode("utf-8").strip() or "HEAD"
    branch = head_id.removeprefix("refs/heads/") if head_id != "HEAD" else None
    fields = "%(refname)%00%(refname:short)%00%(objectname)%00%(*objectname)%00%(symref)%00%(upstream)%00%(objecttype)%00%(*objecttype)"
    if details:
        fields += "%00%(authorname)%00%(subject)%00%(committerdate:unix)%00%(*authorname)%00%(*subject)%00%(*committerdate:unix)"
    order = "refname" if sort == "alphabetically" else "-" + sort
    _, raw, _ = _git(repo.root, "for-each-ref", "--sort=" + order, "--format=" + fields,
        "refs/heads", "refs/remotes", "refs/tags", limit=_HISTORY_BYTES)
    refs: dict[str, WorkspaceGitHistoryRef] = {}
    upstream_ids: dict[str, str] = {}
    for row in raw.decode("utf-8").splitlines():
        identity, name, revision, peeled, symbolic, upstream, kind, peeled_kind, *extra = row.split("\0")
        tag_object = revision if identity.startswith("refs/tags/") else None
        commit = (peeled or revision) if (peeled_kind or kind) == "commit" else None
        if symbolic or (commit is None and not tag_object):
            continue
        author, subject, timestamp = (extra[3:] if peeled else extra[:3]) if details else (None, None, None)
        refs[identity] = WorkspaceGitHistoryRef(id=identity, name=name, revision=commit,
            author=author, subject=subject, timestamp=int(timestamp) * 1000 if timestamp else None, tag_object=tag_object)
        if upstream:
            upstream_ids[identity] = upstream
    head = refs.get(head_id)
    if head is None:
        code, value, _ = _git(repo.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(1,))
        revision = value.decode("ascii").strip() if code == 0 else None
        head = WorkspaceGitHistoryRef(id=revision or head_id, name=branch or revision or "HEAD", revision=revision)
    upstream = refs.get(upstream_ids.get(head_id, ""))
    base = _branch_base(repo, branch, refs, upstream_ids) if include_branch_base and branch and head.revision else None
    return head, upstream, base if base != upstream else None, list(refs.values())


def _branch_base(repo: WorkspaceGitRepository, branch: str, refs: dict[str, WorkspaceGitHistoryRef],
                 upstreams: dict[str, str]) -> WorkspaceGitHistoryRef | None:
    if not any(name.startswith("refs/remotes/") for name in refs):
        return None
    remote_prefix, local_prefix = "refs/remotes/", "refs/heads/"
    _, config, _ = _git(repo.root, "config", "--get", f"branch.{branch}.vscode-merge-base", allowed=(1,))
    configured = refs.get(remote_prefix + config.decode("utf-8").strip())
    if configured:
        return configured
    _, entries, _ = _git(repo.root, "log", "-g", "--max-count=2", "--format=%gs", "--grep-reflog=^branch: Created from ",
                          local_prefix + branch, "--", limit=_HISTORY_BYTES)
    created = entries.decode("utf-8").splitlines()
    if len(created) == 1:
        source = created[0].removeprefix("branch: Created from ")
        if source == "HEAD":
            suffix = " to " + branch
            prefix = "checkout: moving from "
            _, changes, _ = _git(repo.root, "log", "-g", "--format=%gs", "--extended-regexp",
                                 f"--grep-reflog=^{prefix}.*{re.escape(suffix)}$", "HEAD", "--", limit=_HISTORY_BYTES)
            original = changes.decode("utf-8").splitlines()
            source = original[-1].removeprefix(prefix).removesuffix(suffix) if original else ""
        source = source.removeprefix(local_prefix)
        candidate = source if source.startswith(remote_prefix) else remote_prefix + source
        if candidate in refs:
            return refs[candidate]
        tracked = upstreams.get(local_prefix + source, "")
        if tracked.startswith(remote_prefix) and tracked in refs:
            return refs[tracked]
    _, names, _ = _git(repo.root, "remote")
    remotes = names.decode("utf-8").splitlines()
    if not remotes:
        return None
    remote = "origin" if "origin" in remotes else remotes[0]
    _, target, _ = _git(repo.root, "symbolic-ref", "--quiet", remote_prefix + remote + "/HEAD", allowed=(1,))
    return refs.get(target.decode("utf-8").strip())


def _commit(repo: WorkspaceGitRepository, value: str) -> str:
    if not _OBJECT_ID.fullmatch(value):
        raise ValueError("Git 历史要求完整对象 ID")
    code, result, _ = _git(repo.root, "rev-parse", "--verify", "--quiet", value + "^{commit}", allowed=(1,))
    if code or result.decode("ascii").strip() != value:
        raise GitComparisonChanged("原 Git 提交对象已不可用")
    return value


def history_page(repo: WorkspaceGitRepository, *, revisions: tuple[str, ...], skip: int, limit: int,
                 query: str, exact: str | None) -> list[WorkspaceGitHistoryCommit]:
    if exact:
        command = ("show", "--no-patch", _commit(repo, exact))
    else:
        if not revisions:
            return []
        if not all(_OBJECT_ID.fullmatch(value) for value in revisions):
            raise ValueError("Git 图谱分页必须使用已解析的提交 ID")
        search = ("--fixed-strings", "--regexp-ignore-case", "--grep=" + query) if query else ()
        command = ("log", "--topo-order", f"--skip={skip}", f"--max-count={limit}", *search, *revisions)
    output = _git(repo.root, "-c", "i18n.logOutputEncoding=UTF-8", *command, "-z", "--no-notes",
                  "--format=%H%x00%P%x00%s%x00%B%x00%an%x00%ae%x00%at", "--", limit=_HISTORY_BYTES)[1]
    fields = iter(output.decode("utf-8").removesuffix("\0").split("\0"))
    if not output:
        return []
    return [WorkspaceGitHistoryCommit(id=identity, parents=parents.split(), subject=subject, message=message,
                                     author=author, email=email, timestamp=int(epoch) * 1000)
            for identity, parents, subject, message, author, email, epoch
            in zip(fields, fields, fields, fields, fields, fields, fields, strict=True)]


def timeline(repo: WorkspaceGitRepository, root_uri: str, relative: str, *, start: str, skip: int, limit: int,
             follow: bool) -> list[WorkspaceGitTimelineEntry]:
    options = ("--follow", "--name-status") if follow else ()
    paths = (relative,) if relative else ()
    data = _git(repo.root, "--literal-pathspecs", "-c", "i18n.logOutputEncoding=UTF-8", "log", "-z", "--no-notes",
                f"--skip={skip}", f"--max-count={limit}", "--format=%H%x00%P%x00%s%x00%B%x00%an%x00%ae%x00%at%x00%ct",
                *options, _commit(repo, start), "--", *paths, limit=_HISTORY_BYTES)[1]
    if not data:
        return []
    fields = data.decode("utf-8").removesuffix("\0").split("\0")
    entries: list[WorkspaceGitTimelineEntry] = []
    offset = 0
    while offset < len(fields):
        identity, parents, subject, message, author, email, authored, committed = fields[offset:offset + 8]
        offset += 8
        previous_path = relative
        if follow and offset < len(fields) and fields[offset].startswith("\n"):
            action = fields[offset].strip()
            previous_path = fields[offset + 1]
            if action.startswith(("R", "C")):
                relative = fields[offset + 2]
                offset += 3
            else:
                relative = previous_path
                offset += 2
        commit = WorkspaceGitHistoryCommit(id=identity, parents=parents.split(), subject=subject, message=message,
                                          author=author, email=email, timestamp=int(authored) * 1000)
        entries.append(WorkspaceGitTimelineEntry(commit=commit, committed_at=int(committed) * 1000,
            path=file_uri_child(root_uri, *relative.split("/")) if follow else None,
            previous_path=previous_path if follow else None))
        relative = previous_path
    for index, entry in enumerate(entries):
        if entry.path is not None:
            if index + 1 < len(entries):
                entry.previous_commit = entries[index + 1].commit.id
            elif entry.commit.parents:
                entry.previous_commit = entry.commit.parents[0]
    return entries


def first_parent(repo: WorkspaceGitRepository, commit: str) -> str | None:
    header = _git(repo.root, "cat-file", "commit", _commit(repo, commit), limit=_HISTORY_BYTES)[1].split(b"\n\n", 1)[0]
    first = next((line.removeprefix(b"parent ") for line in header.splitlines() if line.startswith(b"parent ")), None)
    return _commit(repo, first.decode("ascii")) if first else None


def history_changes(repo: WorkspaceGitRepository, root_uri: str, commit: str,
                    parent: str | None, *, similarity_threshold: int = 50) -> tuple[str | None, list[WorkspaceGitHistoryChange]]:
    target = _commit(repo, commit)
    parent = _commit(repo, parent) if parent else first_parent(repo, target)
    arguments = (parent, target) if parent else ("--root", target)
    rename = f"--find-renames={similarity_threshold}%" if similarity_threshold else "--find-renames"
    output = _git(repo.root, "diff-tree", "--no-commit-id", "--name-status", "-z", "-r", rename,
                  "--no-ext-diff", *arguments, "--", limit=_HISTORY_BYTES)[1]
    fields = iter(output.decode("utf-8").split("\0")[:-1])
    result = []
    for marker, path in zip(fields, fields):
        original = path if marker[0] in {"R", "C"} else None
        if original is not None:
            path = next(fields)
        result.append(WorkspaceGitHistoryChange(path=file_uri_child(root_uri, *path.split("/")),
                                                original_repository_path=original, kind=marker[0]))
    return parent, result


def history_text(repo: WorkspaceGitRepository, commit: str, relative: str) -> str | None:
    _pathspec((relative,))
    tree = _git(repo.root, "--literal-pathspecs", "ls-tree", "-z", _commit(repo, commit), "--", relative)[1]
    record = repo._blob_record(tree, relative, kind_index=False)
    return repo._blob(record[1]) if record else None


def blame(repo: WorkspaceGitRepository, revision: str, relative: str, *, ignore_whitespace: bool) -> list[WorkspaceGitBlameRange]:
    # Porcelain 在每组首行给出范围，提交的作者信息在首次出现时提供。
    arguments = ("-w",) if ignore_whitespace else ()
    output = _git(repo.root, "blame", "--no-textconv", "--porcelain", *arguments,
                  revision, "--", relative, limit=_HISTORY_BYTES)[1]
    authors: dict[str, dict[str, str]] = {}
    ranges: list[WorkspaceGitBlameRange] = []
    commit = ""
    bounds: tuple[int, int] | None = None
    metadata: dict[str, str] = {}
    for line in output.decode("utf-8", errors="replace").split("\n"):
        if line.startswith("\t"):
            if bounds:
                author = authors.setdefault(commit, metadata)
                ranges.append(WorkspaceGitBlameRange(start=bounds[0], end=bounds[1], commit=commit,
                    author=author["author"], email=author["author-mail"].removeprefix("<").removesuffix(">"),
                    timestamp=int(author["author-time"]) * 1000, subject=author["summary"]))
            bounds = None
            continue
        key, _, value = line.partition(" ")
        if _OBJECT_ID.fullmatch(key):
            commit, metadata = key, {}
            fields = value.split()
            if len(fields) == 3:
                start, count = int(fields[1]), int(fields[2])
                bounds = start, start + count
        elif key in {"author", "author-mail", "author-time", "summary"}:
            metadata[key] = value
    return ranges


def history_ancestor(repo: WorkspaceGitRepository, left: str, right: str) -> str | None:
    code, value, _ = _git(repo.root, "merge-base", _commit(repo, left), _commit(repo, right), allowed=(1,))
    return value.decode("ascii").strip() if code == 0 else None
