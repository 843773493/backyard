"""原导航 owner 的 list／glob／content 执行切片；不持有目录或搜索会话状态。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

from app.core.resource_uri import (
    ParsedResourceUri,
    file_uri_child,
    resource_display_uri,
)
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationCountDTO,
    ResourceNavigationNodeDTO,
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.services.infrastructure.resource_platform.navigation_contract import (
    check_navigation_deadline,
)
from app.services.infrastructure.resource_platform.sources.resource_ripgrep import (
    Ripgrep,
    RipgrepError,
    SearchStopped,
)
from app.services.infrastructure.resource_platform.sources.resource_text_search import (
    ContentMatch,
    context_from_event,
    count_event_lines,
    event_bytes,
    matches_from_event,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    resource_navigation_node,
)

if TYPE_CHECKING:
    from app.services.infrastructure.resource_platform.sources.resource_navigation import (
        ResourceNavigation,
    )


@dataclass(frozen=True)
class Candidate:
    parsed: ParsedResourceUri
    directory: bool
    canonical_uri: str | None
    path: Path | None
    index: int
    prefix: str
    next_prefix: str
    version_source: os.stat_result | bytes

    @property
    def uri(self) -> str:
        return self.parsed.display_uri

    @cached_property
    def version(self) -> str:
        source = self.version_source
        if isinstance(source, os.stat_result):
            source = str((source.st_dev, source.st_ino, source.st_size,
                          source.st_mtime_ns, source.st_ctime_ns)).encode()
        return hashlib.sha256(source).hexdigest()

    @cached_property
    def node(self) -> ResourceNavigationNodeDTO:
        # 未命中候选不创建完整 DTO；仍由原节点合同产生实际交付节点。
        return ResourceNavigationNodeDTO.model_validate(resource_navigation_node(
            self.parsed, resource_shape='directory' if self.directory else 'file')).model_copy(
                update={'canonical_uri': self.canonical_uri})


class PageFull(Exception):
    def __init__(self, reason: str, cursor: str | None) -> None:
        self.reason, self.cursor = reason, cursor


def execute_query(owner: ResourceNavigation, parsed: ParsedResourceUri, node: ResourceNavigationNodeDTO,
                  request: ResourceNavigationRequest, deadline: float, *, gateway_id: str, root: Path | None = None,
                  path: Path | None = None,
                  excluded: frozenset = frozenset(), subtrees: frozenset = frozenset(),
                  data: bytes | None = None) -> ResourceNavigationResultDTO:
    from app.services.infrastructure.resource_platform.navigation_contract import (
        ResourceFileOperationError,
    )
    from app.services.infrastructure.resource_platform.sources.resource_navigation import (
        _MEDIA_EXTENSIONS,
        _entry_identity,
    )

    options = request.search_options
    mode = options.content_output if options is not None else "content"
    content = request.operation == "search" and request.search_mode == "content"
    # 绑定目录与工作区 URI 可指向同一根，按实际搜索目录决定是否剪掉运行数据。
    exclude_workspace_data = content and parsed.kind == "files" and path == owner._workspace_root
    binding_fields = {**request.model_dump(exclude={
        "uri", "cursor", "limit", "max_response_bytes", "response_envelope_bytes", "response_uri_prefix_bytes"}),
        "uri": parsed.display_uri, "gateway_id": gateway_id, "engine": "rg-v1"}
    if exclude_workspace_data:
        binding_fields["exclude_workspace_data"] = True
    binding = hashlib.sha256(json.dumps(binding_fields, sort_keys=True).encode()).hexdigest()
    resume = {"offset": 0, "matches": 0, "prefix": "", "version": ""}
    if request.cursor is not None:
        try:
            decoded = json.loads(base64.b64decode(request.cursor + '=' * (-len(request.cursor) % 4), altchars=b'-_', validate=True))
            if (not isinstance(decoded, dict) or set(decoded) != {"v", "binding", *resume}
                    or decoded['v'] != 3 or decoded['binding'] != binding
                    or any(type(decoded[key]) is not int or decoded[key] < 0 for key in ('offset', 'matches'))
                    or any(not isinstance(decoded[key], str) or len(decoded[key]) not in (0, 64) for key in ('prefix', 'version'))):
                raise ValueError('cursor 身份或位置无效')
            resume.update({key: decoded[key] for key in resume})
        except (ValueError, UnicodeError) as error:
            raise ResourceFileOperationError('execution_failed', 'cursor 与目标或查询不一致', reason='invalid_cursor') from error

    def encode(offset: int, matches: int, prefix: str, version: str = '') -> str:
        raw = json.dumps({'v': 3, 'binding': binding, 'offset': offset, 'matches': matches,
                          'prefix': prefix, 'version': version}, separators=(',', ':')).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip('=')

    def stale() -> None:
        raise ResourceFileOperationError('execution_failed', '路径序列或当前文件已改变，不能沿旧 cursor 续页', reason='stale_cursor')

    # 只有模型工具会预留最终 ToolMessage 信封；公共 HTTP 的 APIResponse 预留只扣减页字节。
    # 因此模型查询使用 2 秒主动工作预算，公共导航继续服从自身显式总期限。
    work_deadline = min(deadline, time.monotonic() + 2) if request.response_envelope_bytes else deadline
    work = Ripgrep(owner._project_root, work_deadline, lambda: check_navigation_deadline(deadline))
    result = ResourceNavigationResultDTO(node=node, effective_depth=1 if request.operation == 'list' else None)
    entries, matches, counts, contexts = [], [], [], {}
    skip_counts, examples = {}, []
    last_position: tuple[int, int, str, str] | None = None
    scan_limit_cursor: str | None = None
    prefix = hashlib.sha256()
    checked = request.cursor is None
    output_count = 0

    def snapshot(**changes) -> ResourceNavigationResultDTO:
        page_entries = sorted(entries, key=lambda entry: (entry.resource_shape != 'directory', unquote(entry.uri))) if request.operation == 'list' else entries
        return result.model_copy(update={'entries': tuple(page_entries), 'matches': tuple(matches), 'counts': tuple(counts),
            'contexts': tuple(contexts.values()), 'skip_counts': dict(skip_counts), 'skip_examples': tuple(examples), **changes})

    def size(value: ResourceNavigationResultDTO) -> int:
        raw = value.model_dump_json()
        envelope_size = len(raw.encode()) if not request.response_envelope_bytes else (
            len(json.dumps(raw, ensure_ascii=False).encode()) + request.response_envelope_bytes)
        return envelope_size + raw.count('"uri":') * request.response_uri_prefix_bytes

    def wire_size(text: str) -> int:
        encoded = len(text.encode()) if not request.response_envelope_bytes else len(json.dumps(text, ensure_ascii=False).encode()) - 2
        return encoded + text.count('"uri":') * request.response_uri_prefix_bytes

    # 只编码一次固定信封；每个新节点／片段只编码一次，避免小页预算变成 O(n²)。
    response_bytes = size(snapshot(truncated=True, coverage='partial',
        next_cursor=encode(request.scan_limit, request.max_bytes + 1, 'x' * 64, 'x' * 64),
        truncation_reason='response_byte_limit')) + 32

    def skip(uri: str, reason: str) -> None:
        nonlocal response_bytes
        def skip_size() -> int:
            return wire_size(json.dumps([skip_counts, examples], ensure_ascii=False, separators=(',', ':'))) + len(examples) * request.response_uri_prefix_bytes
        before = skip_size()
        skip_counts[reason] = skip_counts.get(reason, 0) + 1
        if len(examples) < 8 and uri not in examples:
            examples.append(uri)
            if response_bytes + skip_size() - before > request.max_response_bytes:
                examples.pop()
        response_bytes += skip_size() - before

    def position_before(candidate: Candidate, matches: int) -> tuple[int, int, str, str]:
        return candidate.index - 1, matches, candidate.prefix, candidate.version if matches else ''

    def accept(candidate: Candidate, hit: ContentMatch | None = None, count: int | None = None,
               match_index: int = 0) -> None:
        nonlocal output_count, last_position, response_bytes
        if output_count >= request.limit:
            raise PageFull('entry_limit', encode(*position_before(candidate, match_index)))
        new_entry = not entries or entries[-1].uri != candidate.uri
        if new_entry:
            entries.append(candidate.node)
        if hit is not None:
            matches.append(hit.match)
        if count is not None:
            counts.append(ResourceNavigationCountDTO(uri=candidate.uri, matching_lines=count))
        previous_contexts = set(contexts)
        if hit is not None:
            contexts.update({(line.uri, line.line): line for line in hit.context})
        additions = ([candidate.node] if new_entry else []) + ([hit.match] if hit is not None else []) + ([counts[-1]] if count is not None else [])
        additions.extend(contexts[key] for key in set(contexts) - previous_contexts)
        added_bytes = sum(wire_size(item.model_dump_json()) + 1 for item in additions)
        if response_bytes + added_bytes > request.max_response_bytes:
            if new_entry:
                entries.pop()
            if hit is not None:
                matches.pop()
            if count is not None:
                counts.pop()
            for key in set(contexts) - previous_contexts:
                del contexts[key]
            raise PageFull('response_byte_limit', encode(*position_before(candidate, match_index)) if output_count else None)
        response_bytes += added_bytes
        output_count += 1
        last_position = position_before(candidate, match_index + 1) if hit is not None else (
            candidate.index, 0, candidate.next_prefix, '')

    def candidates() -> Iterator[Candidate]:
        nonlocal checked, scan_limit_cursor
        directory_excludes = []
        if path is None or node.resource_shape == 'file':
            paths = (item for item in (path,))
        elif request.operation == 'list':
            def direct() -> Iterator[Path]:
                with os.scandir(path) as stream:
                    for child in stream:
                        yield path / child.name
            paths = direct()
        else:
            patterns = ((request.query,) if request.search_mode == 'glob' else ())
            if request.file_glob is not None:
                patterns += (request.file_glob,)
            # include_globs 是 OR；与独立 query/file_glob 的交集仍由原 owner 准入核对。
            if options is not None and options.include_globs and not patterns:
                patterns = options.include_globs
            excludes = []
            if options is not None:
                # 复杂模式由原 owner 匹配。rg 只列文件，还须排除被目录模式命中的整棵子树。
                for pattern in options.exclude_globs:
                    if any(char in pattern for char in "{["):
                        directory_excludes.append(owner._glob_pattern(pattern.rstrip("/") + "/**"))
                    else:
                        excludes.append('**/' + pattern.lstrip('/'))
            for identity in subtrees:
                child = Path(*identity[0])
                if child.is_relative_to(path):
                    suffix = child.relative_to(path)
                    # 排除链接入口不能同时排除它指向的独立目录项。
                    if _entry_identity(root.joinpath(*parsed.tail_segments[1:]) / suffix, child) != identity:
                        continue
                    relative = suffix.as_posix()
                    escaped = ''.join('\\' + char if char in '*?[]{}!\\' else char for char in relative)
                    excludes.append('/' + escaped)
            ignore = options.ignore_mode if options is not None else 'default'
            if ignore == 'default' and content:
                excludes.extend(('**/.git', '**/node_modules'))
            if exclude_workspace_data:
                # 只剪掉工作区根的运行数据，显式搜索其子目录时仍走原入口。
                excludes.append('/.bkyd/')
            paths = work.discover(path, patterns, tuple(excludes), ignore)
        index = 0
        after = prefix.hexdigest()
        with closing(paths):
            for index, file in enumerate(paths, 1):
                work.checkpoint()
                if index > resume['offset'] and not checked:
                    if index != resume['offset'] + 1 or after != resume['prefix']:
                        stale()
                    # 文件内续点必须等原文件通过准入并核验版本后才能继续。
                    checked = not resume['matches']
                # 已消费前缀只用于验证续点，仍受总期限约束，不占本页新候选额度。
                if index - resume['offset'] > request.scan_limit:
                    scan_limit_cursor = encode(index - 1, 0, after)
                    raise SearchStopped('scan_limit')
                relative_parts = file.parts[len(path.parts):] if file is not None and node.resource_shape == 'directory' else ()
                name = '/'.join(relative_parts) if node.resource_shape == 'directory' else parsed.tail_segments[-1]
                before = after
                prefix.update(name.encode('utf-8', errors='surrogateescape') + b'\0')
                after = prefix.hexdigest()
                if index <= resume['offset']:
                    continue
                if directory_excludes and any(pattern.match(name) for pattern in directory_excludes):
                    continue
                if file is None:
                    child = parsed
                    directory = False
                    canonical_uri = node.canonical_uri
                    if not owner._file_included(parsed.tail_segments[-1], request):
                        continue
                    version_source = data
                else:
                    parts = (*parsed.tail_segments, *relative_parts)
                    uri = (file_uri_child(node.uri, *relative_parts)
                           if node.resource_shape == "directory" and parsed.kind in {"files", "attachments"}
                           else resource_display_uri(scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                               tail_segments=parts, gateway_authority=parsed.gateway_authority))
                    child = replace(parsed, display_uri=uri, tail_segments=parts)
                    if request.read_rules and not owner._read_allowed(request, child):
                        continue
                    info = file.lstat()
                    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        file = owner._contained(root, parts[1:], parsed)
                        info = file.stat()
                        if request.operation != 'list' and stat.S_ISDIR(info.st_mode):
                            continue
                    if request.read_rules and not owner._read_allowed(request, child, resolved=(root, file)):
                        continue
                    if excluded or subtrees:
                        identity = _entry_identity(root.joinpath(*parts[1:]), file)
                        if identity in excluded or any(
                            identity[0][:len(real)] == real and identity[1][:len(entry)] == entry
                            for real, entry in subtrees
                        ):
                            continue
                    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                        continue
                    if request.operation != 'list':
                        if not owner._file_included(name, request):
                            continue
                        if request.search_mode == 'glob' and not owner._glob_pattern(request.query).match(name):
                            continue
                    if content:
                        if file.suffix.lower() in _MEDIA_EXTENSIONS:
                            skip(uri, 'media')
                            continue
                        if info.st_size > request.max_bytes:
                            skip(uri, 'file_byte_limit')
                            continue
                    version_source = info
                    directory = stat.S_ISDIR(info.st_mode)
                    canonical_uri = node.canonical_uri + uri[len(node.uri):] if node.canonical_uri is not None else None
                candidate = Candidate(child, directory, canonical_uri, file, index, before, after, version_source)
                if not checked:
                    if candidate.version != resume['version']:
                        stale()
                    checked = True
                yield candidate
        # 末尾游标没有下一个候选可核前缀；已完整消费的同一序列仍是合法结束。
        if not checked and (resume['matches'] or index != resume['offset'] or prefix.hexdigest() != resume['prefix']):
            stale()

    def argument_for(candidate: Candidate) -> str | None:
        if candidate.path is None:
            return None
        # 保留 ./ 前缀，使名为 - 的文件不会被 rg 当作 stdin。
        return (os.path.join('.', *candidate.path.parts[len(path.parts):])
                if path is not None and node.resource_shape == 'directory' else os.fspath(candidate.path))

    def run_batch(batch: list[Candidate]) -> None:
        nonlocal last_position, output_count, response_bytes
        if not batch:
            return
        current_counts = {}
        seen_matches = {}
        invalid_files = set()
        file_outcomes: dict[str, str | None] = {}
        settled_files = 0
        cwd = path if path is not None and node.resource_shape == 'directory' else owner._project_root
        # 目标 cwd 已固定；相对 argv 避免深路径挤掉批次额度，不改变任何文件归属。
        arguments = [argument for candidate in batch if (argument := argument_for(candidate)) is not None]
        by_path = {str(argument): candidate for argument, candidate in zip(arguments, batch, strict=True)} if data is None else {}
        pending_contexts = {}

        def publish_file(candidate: Candidate) -> bool:
            outcome = file_outcomes.get(candidate.uri)
            if outcome == 'match':
                accept(candidate)
            elif outcome is not None:
                skip(candidate.uri, outcome)
            return outcome is not None

        def settle_file_prefix(*, complete_batch: bool = False) -> None:
            nonlocal settled_files, last_position
            while settled_files < len(batch):
                candidate = batch[settled_files]
                if not complete_batch and candidate.uri not in file_outcomes:
                    break
                publish_file(candidate)
                last_position = candidate.index, 0, candidate.next_prefix, ''
                settled_files += 1

        try:
            with closing(work.search(arguments, request, cwd, data=data)) as events:
                for event in events:
                    work.checkpoint()
                    event_type = event['type']
                    if event_type == 'summary':
                        if mode == 'files_with_matches':
                            # rg 不为无命中文件发送 begin/end；summary 才确认整批剩余候选均已完成。
                            settle_file_prefix(complete_batch=True)
                        continue
                    body = event['data']
                    file = os.fsdecode(event_bytes(body['path']))
                    candidate = batch[0] if data is not None else by_path[file]
                    uri = candidate.uri
                    if event_type == 'begin':
                        pending_contexts.clear()
                        seen_matches[uri] = 0
                        current_counts[uri] = (0, 0)
                        continue
                    if event_type == 'end':
                        if candidate.index == resume['offset'] + 1 and resume['matches'] > seen_matches[uri]:
                            stale()
                        if mode == 'files_with_matches':
                            if body.get('binary_offset') is not None:
                                outcome = 'binary'
                            elif uri in invalid_files:
                                outcome = 'invalid_encoding'
                            else:
                                outcome = 'match' if body['stats']['matched_lines'] else None
                            file_outcomes[uri] = outcome
                            settle_file_prefix()
                            continue
                        if body.get('binary_offset') is not None:
                            skip(uri, 'binary')
                            output_count -= sum(match.uri == uri for match in matches)
                            matches[:] = [match for match in matches if match.uri != uri]
                            entries[:] = [entry for entry in entries if entry.uri != uri]
                            for key in [key for key in contexts if key[0] == uri]:
                                del contexts[key]
                        elif uri not in invalid_files and body['stats']['matched_lines']:
                            if mode == 'count':
                                accept(candidate, count=current_counts[uri][1] if options is not None and options.is_multiline else body['stats']['matched_lines'])
                        last_position = candidate.index, 0, candidate.next_prefix, ''
                        continue
                    try:
                        if event_type == 'context':
                            line = context_from_event(uri, body, request.max_snippet_bytes)
                            # 只保留最近 context_lines 行；不能按总量清空丢掉下一次命中前文。
                            for key in tuple(pending_contexts):
                                if key[0] != uri or key[1] < line.line - (options.context_lines if options else 0):
                                    del pending_contexts[key]
                            pending_contexts[(uri, line.line)] = line
                            # 原生只产生请求的相邻行；仅在已有该文件命中时提交。
                            if any(entry.uri == uri for entry in entries):
                                previous = contexts.get((uri, line.line))
                                contexts[(uri, line.line)] = line
                                added_bytes = wire_size(line.model_dump_json()) + 1 if previous is None else 0
                                if response_bytes + added_bytes > request.max_response_bytes:
                                    if previous is None:
                                        contexts.pop((uri, line.line))
                                    raise PageFull('response_byte_limit', encode(*last_position) if last_position is not None else None)
                                response_bytes += added_bytes
                            continue
                        if event_type != 'match':
                            raise RipgrepError('ripgrep 返回未知正文事件')
                        if mode == 'files_with_matches' or (mode == 'count' and not (options is not None and options.is_multiline)):
                            event_bytes(body['lines']).decode('utf-8')
                            continue
                        if mode == 'count':
                            previous_end, count = current_counts[uri]
                            end, added = count_event_lines(body, previous_end)
                            current_counts[uri] = (end, count + added)
                            continue
                        for hit in matches_from_event(uri, body, request):
                            work.checkpoint()
                            index = seen_matches[uri]
                            seen_matches[uri] += 1
                            if candidate.index == resume['offset'] + 1 and index < resume['matches']:
                                continue
                            before_lines = tuple(line for (ref, number), line in pending_contexts.items()
                                if ref == uri and hit.match.line - (options.context_lines if options else 0) <= number < hit.match.line)
                            accept(candidate, ContentMatch(hit.match, (*before_lines, *hit.context)), match_index=index)
                    except UnicodeDecodeError:
                        if uri not in invalid_files:
                            invalid_files.add(uri)
                            if mode != 'files_with_matches':
                                skip(uri, 'invalid_encoding')
                if mode == 'files_with_matches':
                    # 正常 EOF 也代表整批完成；兼容不带 summary 的等价原生输出。
                    settle_file_prefix(complete_batch=True)
        except SearchStopped:
            if mode == 'files_with_matches':
                # 并行匹配已结算的文件仍可交付；有前缀缺口时不能再给出会重复这些结果的游标。
                for candidate in batch[settled_files:]:
                    try:
                        if publish_file(candidate):
                            last_position = None
                    except PageFull:
                        break
            raise

    try:
        with closing(candidates()) as stream:
            if not content:
                for candidate in stream:
                    accept(candidate)
            else:
                # 同一引擎即使空候选也编译模式；不把非法正则伪报无匹配。
                with closing(work.search([], request, owner._project_root, data=b'')) as events:
                    for _event in events:
                        pass
                batch, argument_bytes = [], 0
                try:
                    for candidate in stream:
                        if candidate.path is None and (len(data) > request.max_bytes or b'\0' in data):
                            skip(candidate.uri, 'file_byte_limit' if len(data) > request.max_bytes else 'binary')
                            continue
                        argument = argument_for(candidate)
                        amount = len(os.fsencode(argument)) + 1 if argument is not None else 0
                        # Windows 32767 UTF-16 code units；保守为 argv 留出模式与开关空间。
                        argv_limit = 12000 if os.name == 'nt' else 65536
                        if batch and argument_bytes + amount > argv_limit:
                            run_batch(batch)
                            batch, argument_bytes = [], 0
                        batch.append(candidate)
                        argument_bytes += amount
                except SearchStopped as stopped:
                    if stopped.reason == 'scan_limit':
                        # 候选到界不撤销已准入的尾批；匹配仍服从同一时间和输出预算。
                        run_batch(batch)
                    raise
                run_batch(batch)
        if skip_counts:
            return snapshot(truncated=True, coverage='partial', truncation_reason='skipped_files')
        return snapshot()
    except PageFull as stopped:
        return snapshot(truncated=True, coverage='partial', truncation_reason=stopped.reason, next_cursor=stopped.cursor)
    except SearchStopped as stopped:
        # 候选到界时尾批已结算，故可跨过末尾已过滤的候选。尾批中止时仍使用实际续点。
        return snapshot(truncated=True, coverage='partial', truncation_reason=stopped.reason,
                        next_cursor=(scan_limit_cursor if stopped.reason == 'scan_limit' else
                                     encode(*last_position) if last_position is not None else None))
    except RipgrepError as error:
        raise ResourceFileOperationError('execution_failed', str(error), reason=error.reason) from error
