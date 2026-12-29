"""真实模型工具入口的默认体验、原生匹配、预算和续点。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware, FilesystemPermission

from app.agents.workspace_backend import build_workspace_backend
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationRequest,
    ResourceNavigationSearchOptions,
)


@pytest.fixture
def native_case(configure_filesystem_tools, tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    middleware = FilesystemMiddleware(backend=build_workspace_backend(workspace), tool_token_limit_before_evict=None)
    owner = configure_filesystem_tools(middleware, workspace_root=workspace)
    return workspace, owner, middleware, {tool.name: tool for tool in middleware.tools}


async def call(tools, name, **arguments):
    message = await tools[name].ainvoke({'name': name, 'args': {
        **arguments, 'runtime': SimpleNamespace(tool_call_id='call_native_search')},
        'id': 'call_native_search', 'type': 'tool_call'})
    assert len(message.model_dump_json().encode()) <= 32768
    assert message.status == 'success', message.content
    return json.loads(message.content)


async def test_default_glob_lists_one_level_and_has_no_ls(native_case):
    root, _owner, _middleware, tools = native_case
    (root / 'src/deep').mkdir(parents=True)
    (root / 'README.md').write_text('hello')
    (root / 'src/deep/hidden.txt').write_text('deep')
    assert 'ls' not in tools
    result = await call(tools, 'glob')
    assert result['effective_depth'] == 1
    assert {entry['uri'].rsplit('/', 1)[-1] for entry in result['entries']} == {'.bkyd', 'src', 'README.md'}
    assert result['coverage'] == 'complete'
    result = await call(tools, 'glob', pattern='**/*.txt')
    assert len(result['entries']) == 1


@pytest.mark.parametrize('mode', ['files_with_matches', 'count', 'content'])
async def test_grep_modes_keep_distinct_file_and_match_units(native_case, mode):
    root, _owner, _middleware, tools = native_case
    (root / 'a.txt').write_text('needle needle\n' * 1000)
    (root / 'b\nfile.txt').write_text('needle\n')
    result = await call(tools, 'grep', pattern='needle', output_mode=mode, limit=2)
    if mode == 'content':
        assert len(result['matches']) == 2
        assert result['next_cursor']
        assert len(result['entries']) == 1
    else:
        assert len(result['entries']) == 2
        assert not result['matches']
        if mode == 'count':
            assert [entry['matching_lines'] for entry in result['counts']] == [1000, 1]


def test_files_with_matches_keeps_rg_threads_enabled(native_case, monkeypatch):
    from app.services.infrastructure.resource_platform.sources import (
        resource_ripgrep,
    )

    root, owner, _middleware, _tools = native_case
    captured = []

    def frames(_self, arguments, **_kwargs):
        captured.append(arguments)
        if False:
            yield b''

    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'frames', frames)
    request = ResourceNavigationRequest(
        uri=owner.input_uri('.'), operation='search', search_mode='content', query='needle',
        search_options={'content_output': 'files_with_matches'},
    )
    executor = resource_ripgrep.Ripgrep(owner._project_root, time.monotonic() + 1, lambda: None)
    list(executor.search([], request, root, data=b''))

    arguments = captured[0]
    assert arguments[arguments.index('--threads') + 1] == '2'
    assert '--sort' not in arguments


async def test_content_search_batches_only_at_argv_byte_limit(native_case, monkeypatch):
    from app.services.infrastructure.resource_platform.sources import (
        resource_ripgrep,
    )

    root, owner, _middleware, _tools = native_case
    paths = []
    for index in range(300):
        path = root / f'{index:03}.txt'
        path.write_text('ordinary')
        paths.append(path)
    batches = []

    def discover(_self, _root, _patterns, _excludes, _ignore_mode):
        yield from paths

    def search(_self, files, _request, _cwd, *, data=None):
        if files:
            batches.append(tuple(files))
        yield {'type': 'summary', 'data': {}}

    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'discover', discover)
    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'search', search)
    page = await owner.navigate(ResourceNavigationRequest(
        uri=owner.input_uri('.'), operation='search', search_mode='content', query='absent',
        search_options={'content_output': 'files_with_matches'}, timeout_ms=5000,
    ), local_gateway_id='gateway_0123456789abcdef0123456789abcdef')

    assert page.coverage == 'complete' and not page.entries
    assert len(batches) == 1 and len(batches[0]) == len(paths)


async def test_parallel_file_match_events_settle_in_candidate_order(native_case, monkeypatch):
    from app.services.infrastructure.resource_platform.sources import (
        resource_ripgrep,
    )

    root, _owner, _middleware, tools = native_case
    for name in ('a.txt', 'b.txt', 'c.txt'):
        (root / name).write_text('needle')

    def matched(path):
        reference = {'text': str(path)}
        return (
            {'type': 'begin', 'data': {'path': reference}},
            {'type': 'match', 'data': {'path': reference, 'lines': {'text': 'needle\n'}}},
            {'type': 'end', 'data': {
                'path': reference, 'binary_offset': None, 'stats': {'matched_lines': 1},
            }},
        )

    def unordered(_self, files, _request, _cwd, *, data=None):
        if not files:
            yield {'type': 'summary', 'data': {}}
            return
        for file in reversed(files):
            yield from matched(file)
        yield {'type': 'summary', 'data': {}}

    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'search', unordered)
    page = await call(tools, 'grep', pattern='needle', glob='*.txt', output_mode='files_with_matches')

    assert [entry['uri'].rsplit('/', 1)[-1] for entry in page['entries']] == ['a.txt', 'b.txt', 'c.txt']
    assert page['coverage'] == 'complete'


@pytest.mark.parametrize("gap_hit", [False, True])
async def test_interrupted_parallel_file_matches_preserve_results_and_only_reliable_cursor(
    native_case, monkeypatch, gap_hit,
):
    from app.services.infrastructure.resource_platform.sources import (
        resource_ripgrep,
    )
    from app.services.infrastructure.resource_platform.sources.resource_ripgrep import (
        SearchStopped,
    )

    root, _owner, _middleware, tools = native_case
    for name in ('a.txt', 'b.txt', 'c.txt'):
        (root / name).write_text('needle')

    actual_calls = 0

    def matched(path):
        reference = {'text': str(path)}
        return (
            {'type': 'begin', 'data': {'path': reference}},
            {'type': 'match', 'data': {'path': reference, 'lines': {'text': 'needle\n'}}},
            {'type': 'end', 'data': {
                'path': reference, 'binary_offset': None, 'stats': {'matched_lines': 1},
            }},
        )

    def interrupted(_self, files, _request, _cwd, *, data=None):
        nonlocal actual_calls
        if not files:
            yield {'type': 'summary', 'data': {}}
            return
        actual_calls += 1
        by_name = {Path(str(file)).name: file for file in files}
        if actual_calls == 1:
            for name in (('c.txt', 'a.txt') if gap_hit else ('a.txt',)):
                yield from matched(by_name[name])
            raise SearchStopped('work_budget')
        for file in reversed(files):
            yield from matched(file)
        yield {'type': 'summary', 'data': {}}

    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'search', interrupted)
    first = await call(tools, 'grep', pattern='needle', glob='*.txt', output_mode='files_with_matches')

    assert first['coverage'] == 'partial' and first['truncation_reason'] == 'work_budget'
    assert [entry['uri'].rsplit('/', 1)[-1] for entry in first['entries']] == (
        ['a.txt', 'c.txt'] if gap_hit else ['a.txt']
    )
    if gap_hit:
        assert first['next_cursor'] is None
        return
    assert first['next_cursor']

    second = await call(tools, 'grep', pattern='needle', glob='*.txt', output_mode='files_with_matches',
                        cursor=first['next_cursor'])
    assert second['coverage'] == 'complete'
    assert [entry['uri'].rsplit('/', 1)[-1] for entry in second['entries']] == ['b.txt', 'c.txt']


async def test_unicode_regex_context_and_cursor_use_real_coordinates(native_case):
    root, _owner, _middleware, tools = native_case
    (root / 'a.txt').write_text('before\n😀needle\nafter\nneedle\n', encoding='utf-8')
    first = await call(tools, 'grep', pattern='need.e', is_regex=True, output_mode='content', limit=1, context_lines=1)
    hit = first['matches'][0]
    assert (hit['line'], hit['column'], hit['utf16_column'], hit['utf16_end_column']) == (2, 2, 3, 9)
    assert {row['line'] for row in first['contexts']} >= {1, 3}
    second = await call(tools, 'grep', pattern='need.e', is_regex=True, output_mode='content', limit=1,
                        context_lines=1, cursor=first['next_cursor'])
    assert second['matches'][0]['line'] == 4


async def test_denied_file_is_not_given_to_matcher(native_case, monkeypatch):
    root, _owner, middleware, tools = native_case
    (root / 'secret.txt').write_text('needle')
    (root / 'public.txt').write_text('needle')
    middleware._permissions = [FilesystemPermission(operations=['read'], paths=['/secret.txt'], mode='deny')]
    from app.services.infrastructure.resource_platform.sources import resource_ripgrep
    original = resource_ripgrep.Ripgrep.search
    seen = []
    def tracked(self, files, *args, **kwargs):
        seen.extend(files)
        yield from original(self, files, *args, **kwargs)
    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'search', tracked)
    result = await call(tools, 'grep', pattern='needle')
    assert len(result['entries']) == 1
    assert all(Path(file).name != 'secret.txt' for file in seen)


@pytest.mark.parametrize("denied", ["private", "link"])
async def test_directory_alias_keeps_target_read_rules(native_case, denied):
    root, owner, middleware, tools = native_case
    (root / 'private').mkdir()
    (root / 'private/secret.txt').write_text('needle')
    (root / 'private/public.txt').write_text('needle')
    (root / 'link').symlink_to(root / 'private', target_is_directory=True)
    middleware._permissions = [FilesystemPermission(operations=['read'], paths=[f'/{denied}/secret.txt'], mode='deny')]
    directory = owner.input_uri('.') + '/link'
    for path in ('link', 'private/../link', str(root / 'link'), directory):
        for name, args in [('glob', {}), ('glob', {'pattern': '*.txt'}), ('grep', {'pattern': 'needle'})]:
            result = await call(tools, name, path=path, **args)
            assert [entry['uri'] for entry in result['entries']] == [directory + '/public.txt']


async def test_cursor_cannot_cross_a_read_rule_change(native_case):
    root, _owner, middleware, tools = native_case
    for name in ("a.txt", "b.txt"):
        (root / name).write_text("needle")
    first = await call(tools, "grep", pattern="needle", limit=1)
    assert first["next_cursor"]
    middleware._permissions = [FilesystemPermission(operations=["read"], paths=["/b.txt"], mode="deny")]
    resumed = await tools["grep"].coroutine(pattern="needle", cursor=first["next_cursor"],
                                            runtime=SimpleNamespace(tool_call_id="changed_rules"))
    assert resumed.status == "error" and json.loads(resumed.content)["reason"] == "invalid_cursor"
    fresh = await call(tools, "grep", pattern="needle")
    assert [item["uri"].rsplit("/", 1)[1] for item in fresh["entries"]] == ["a.txt"]


async def test_skips_are_visible_and_zero_partial_is_not_no_match(native_case):
    root, owner, _middleware, tools = native_case
    (root / 'oversized.txt').write_bytes(b'x' * (10 * 1024 * 1024 + 1))
    result = await call(tools, 'grep', pattern='not here')
    assert result['coverage'] == 'partial'
    assert result['skip_counts'] == {'file_byte_limit': 1}
    for index in range(5):
        (root / f'{index}.txt').write_text('other')
    page = await owner.navigate(ResourceNavigationRequest(uri=owner.input_uri('.'), operation='search', query='absent',
        search_mode='content', scan_limit=2), local_gateway_id='gateway_0123456789abcdef0123456789abcdef')
    assert not page.matches and page.coverage == 'partial' and page.truncation_reason == 'scan_limit'


async def test_empty_directory_still_rejects_invalid_regex(native_case):
    _root, _owner, _middleware, tools = native_case
    result = await tools['grep'].coroutine(pattern='[', is_regex=True, runtime=SimpleNamespace(tool_call_id='bad_regex'))
    assert result.status == 'error'
    assert 'ripgrep' in result.content


async def test_native_supervisor_without_receipt_reports_structured_failure(native_case, monkeypatch):
    import shutil

    from app.services.infrastructure.resource_platform.sources import resource_ripgrep

    _root, _owner, _middleware, tools = native_case
    executable = shutil.which("true")
    if executable is None:
        pytest.skip("需要一个直接退出、不发送启动回执的程序")
    monkeypatch.setattr(resource_ripgrep, "process_supervisor_path", lambda _: Path(executable))
    message = await tools["grep"].coroutine(pattern="needle", runtime=SimpleNamespace(tool_call_id="no_receipt"))
    assert message.status == "error"
    failure = json.loads(message.content)
    assert failure["code"] == "execution_failed" and failure["reason"] == "native_search"
    assert "启动" in failure["message"]


@pytest.mark.parametrize('artifact', ['missing', 'not_executable', 'invalid_executable'])
async def test_native_artifact_failure_does_not_fall_back_to_path(native_case, artifact):
    import os
    import shutil
    if os.name == 'nt' and artifact != 'missing':
        pytest.skip('POSIX 执行权限和坏镜像错误；Windows 需独立原生验收')
    root, owner, _middleware, tools = native_case
    (root / 'a.txt').write_text('needle')
    owner._project_root = root.parent / 'broken-native-package'
    (owner._project_root / 'out/native').mkdir(parents=True)
    native = Path('out/native/process-runtime')
    shutil.copytree(Path.cwd() / native, owner._project_root / native)
    executable = owner._project_root / 'out/native/ripgrep' / ('rg.exe' if os.name == 'nt' else 'rg')
    if artifact != 'missing':
        executable.parent.mkdir(parents=True)
        executable.write_text('not a native executable')
        executable.chmod(0o600 if artifact == 'not_executable' else 0o700)
    message = await tools['grep'].coroutine(pattern='needle', runtime=SimpleNamespace(tool_call_id='bad_native'))
    assert message.status == 'error'
    failure = json.loads(message.content)
    assert failure['code'] == 'execution_failed' and failure['reason'] == 'filesystem'
    assert failure['errno'] in {2, 8, 13}


async def test_large_output_keeps_metadata_and_utf8_snippet(native_case):
    root, _owner, _middleware, tools = native_case
    for index in range(90):
        (root / (f'{index:03}-' + '长' * 20 + '.txt')).write_text('针' + '长' * 1000, encoding='utf-8')
    result = await call(tools, 'grep', pattern='针', output_mode='content', limit=1000)
    assert result['coverage'] == 'partial' and result['truncation_reason'] == 'response_byte_limit'
    assert result['matches'] and result['next_cursor']
    assert all(len(hit['text'].encode()) <= 512 for hit in result['matches'])


async def test_completed_file_changes_do_not_invalidate_next_file(native_case, monkeypatch):
    root, _owner, _middleware, tools = native_case
    (root / 'a.txt').write_text('needle')
    (root / 'b.txt').write_text('needle')
    first = await call(tools, 'grep', pattern='needle', output_mode='content', limit=1)
    (root / 'a.txt').write_text('changed after delivery')
    original_stat = Path.stat
    def observed(path, *args, **kwargs):
        assert path != root / 'a.txt', '已交付文件不得重新 stat 或准备正文匹配'
        return original_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'stat', observed)
    second = await call(tools, 'grep', pattern='needle', output_mode='content', limit=1, cursor=first['next_cursor'])
    assert second['matches'][0]['uri'].endswith('/b.txt')


async def test_glob_respects_root_ignore_even_with_positive_pattern(native_case):
    root, _owner, _middleware, tools = native_case
    (root.parent / '.ignore').write_text('public.txt\n')
    (root / '.ignore').write_text('secret.txt\nignored/\n')
    (root / 'public.txt').write_text('needle')
    (root / 'secret.txt').write_text('needle')
    (root / 'ignored').mkdir()
    (root / 'ignored/inside.txt').write_text('needle')
    (root / 'loop').symlink_to(root, target_is_directory=True)
    result = await call(tools, 'glob', pattern='**/*.txt')
    assert [entry['uri'].rsplit('/', 1)[-1] for entry in result['entries']] == ['public.txt']
    result = await call(tools, 'glob', pattern='**/*.txt', ignore_mode='none')
    assert {entry['uri'].rsplit('/', 1)[-1] for entry in result['entries']} == {'public.txt', 'secret.txt', 'inside.txt'}


@pytest.mark.parametrize('ignore_mode', ['none', 'respect'])
async def test_native_discovery_keeps_owner_brace_range_semantics(native_case, ignore_mode):
    root, owner, _middleware, tools = native_case
    for name in ('f1.txt', 'f2.txt', 'f{1..3}.txt'):
        (root / name).write_text('needle')
    found = await call(tools, 'glob', pattern='f{1..3}.txt', ignore_mode=ignore_mode)
    assert {entry['uri'].rsplit('/', 1)[-1] for entry in found['entries']} == {'f1.txt', 'f2.txt'}
    excluded = await owner.navigate(ResourceNavigationRequest(uri=owner.input_uri('.'), operation='search',
        search_mode='content', query='needle', search_options={'ignore_mode': ignore_mode,
            'exclude_globs': ['f{1..3}.txt'], 'content_output': 'files_with_matches'}),
        local_gateway_id='gateway_0123456789abcdef0123456789abcdef')
    assert len(excluded.entries) == 1 and excluded.entries[0].uri.endswith('f%7B1..3%7D.txt')


async def test_real_model_search_can_reach_beyond_old_candidate_limit(native_case, monkeypatch):
    root, _owner, _middleware, tools = native_case
    original = _owner.navigate
    async def admitted(request, **kwargs):
        assert request.scan_limit == 50000 and request.timeout_ms == 10000
        return await original(request, **kwargs)
    monkeypatch.setattr(_owner, 'navigate', admitted)
    for index in range(12000):
        (root / f'{index:05}.txt').write_text('target' if index == 11999 else 'ordinary')
    result = await call(tools, 'grep', pattern='target')
    assert result['coverage'] == 'complete', result
    assert len(result['entries']) == 1 and result['entries'][0]['uri'].endswith('/11999.txt')


async def test_model_work_budget_does_not_narrow_public_timeout(native_case, monkeypatch):
    from app.services.infrastructure.resource_platform.sources import (
        resource_file_query,
    )

    root, owner, _middleware, tools = native_case
    (root / 'a.txt').write_text('ordinary')
    deadlines = []
    original = resource_file_query.Ripgrep

    class ObservedRipgrep(original):
        def __init__(self, project_root, deadline, check_request_deadline):
            deadlines.append(deadline - time.monotonic())
            super().__init__(project_root, deadline, check_request_deadline)

    monkeypatch.setattr(resource_file_query, 'Ripgrep', ObservedRipgrep)
    await call(tools, 'grep', pattern='absent')
    await owner.navigate(ResourceNavigationRequest(
        uri=owner.input_uri('.'), operation='search', query='absent', search_mode='content', timeout_ms=5000,
    ), local_gateway_id='gateway_0123456789abcdef0123456789abcdef')

    assert 1.5 < deadlines[0] <= 2.05
    assert 4 < deadlines[1] <= 5.05


@pytest.mark.parametrize('is_multiline,pattern,expected', [(False, 'needle', 2), (True, 'needle\\r?\\nneedle', 2)])
async def test_owner_stdin_and_disk_count_share_engine(native_case, is_multiline, pattern, expected):
    from app.abstractions.resource_file_content import ResourceFileContent
    from app.core.resource_uri import session_artifact_uri
    root, owner, _middleware, _tools = native_case
    text = b'needle\r\nneedle\r\ntail'
    (root / 'disk.txt').write_bytes(text)
    uri = session_artifact_uri(owner._workspace_id, 'ses_019d1b4a111170008000000000000001',
                               'tool-results', 'tool_0123456789abcdef01234567.txt')
    def reader(address, maximum):
        assert address == uri and maximum >= len(text)
        return ResourceFileContent(data=text, content_type='text/plain')
    request = ResourceNavigationRequest(uri=uri, operation='search', search_mode='content', query=pattern,
        search_options={'is_regex': is_multiline, 'is_multiline': is_multiline, 'all_matches': True, 'content_output': 'count'})
    page = await owner.navigate(request, local_gateway_id='gateway_0123456789abcdef0123456789abcdef', artifact_reader=reader)
    disk = await owner.navigate(request.model_copy(update={'uri': owner.input_uri('disk.txt')}),
        local_gateway_id='gateway_0123456789abcdef0123456789abcdef')
    assert page.coverage == disk.coverage == 'complete'
    assert page.counts[0].matching_lines == disk.counts[0].matching_lines == expected


async def test_native_cancellation_waits_for_child_and_pipes(native_case, monkeypatch):
    import asyncio
    import sys
    from threading import Event

    from app.services.infrastructure.resource_platform.sources import resource_ripgrep
    root, owner, _middleware, _tools = native_case
    (root / 'a.txt').write_text('needle')
    original = resource_ripgrep.spawn_owned_process
    entered, processes = Event(), []
    def start(supervisor, _args, **kwargs):
        process = original(supervisor, [sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
        processes.append(process)
        entered.set()
        return process
    monkeypatch.setattr(resource_ripgrep, 'spawn_owned_process', start)
    task = asyncio.create_task(owner.navigate(ResourceNavigationRequest(uri=owner.input_uri('.'), operation='search',
        search_mode='content', query='needle'), local_gateway_id='gateway_0123456789abcdef0123456789abcdef'))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert processes and all(p.poll() is not None and p.stdout.closed and p.stderr.closed for p in processes)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)


@pytest.mark.parametrize('script,reason', [
    ("import sys; sys.stdout.buffer.write(b'x' * (1024 * 1024 + 1)); sys.stdout.flush()", 'raw_output_limit'),
    ("import sys; sys.stderr.write('native failure'); sys.exit(2)", 'failure'),
    ("import sys; sys.stderr.write('native failure\\n' * 6000); sys.exit(2)", 'failure'),
    ("import time; time.sleep(30)", 'work_budget'),
])
def test_native_output_guard_and_failure_release_process(native_case, monkeypatch, script, reason):
    import sys
    import time

    from app.services.infrastructure.resource_platform.sources import resource_ripgrep
    root, _owner, _middleware, _tools = native_case
    original = resource_ripgrep.spawn_owned_process
    processes = []
    def start(supervisor, _args, **kwargs):
        process = original(supervisor, [sys.executable, '-c', script], **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(resource_ripgrep, 'spawn_owned_process', start)
    executor = resource_ripgrep.Ripgrep(Path.cwd(), time.monotonic() + (0.05 if reason == 'work_budget' else 2), lambda: None)
    with pytest.raises(resource_ripgrep.RipgrepError if reason == 'failure' else resource_ripgrep.SearchStopped) as failure:
        list(executor.frames([], cwd=root))
    if reason != 'failure':
        assert failure.value.reason == reason
    else:
        assert len(str(failure.value).encode()) < 2048
    assert all(p.poll() is not None and p.stdout.closed and p.stderr.closed for p in processes)


async def test_p2_mixed_include_patterns_do_not_drop_complex_branch(native_case):
    root, owner, _middleware, _tools = native_case
    for name in ('simple.txt', 'f1.md', 'f2.md', 'other.md'):
        (root / name).write_text('needle')
    page = await owner.navigate(ResourceNavigationRequest(uri=owner.input_uri('.'), operation='search',
        search_mode='content', query='needle', search_options=ResourceNavigationSearchOptions(
            ignore_mode='none', include_globs=('*.txt', 'f{1..2}.md'))),
        local_gateway_id='gateway_0123456789abcdef0123456789abcdef')
    assert page.coverage == 'complete'
    assert {entry.uri.rsplit('/', 1)[-1] for entry in page.entries} == {'simple.txt', 'f1.md', 'f2.md'}


@pytest.mark.parametrize('mode', ['files_with_matches', 'count', 'content'])
async def test_p2_dash_filename_is_not_stdin(native_case, mode):
    root, _owner, _middleware, tools = native_case
    (root / '-').write_text('needle\n')
    page = await call(tools, 'grep', pattern='needle', output_mode=mode)
    assert page['coverage'] == 'complete'
    assert len(page['entries']) == 1 and page['entries'][0]['uri'].endswith('/-')


async def test_p2_long_line_coordinates_decode_source_once(native_case, monkeypatch):
    from app.services.infrastructure.resource_platform.sources import (
        resource_text_search,
    )
    root, _owner, _middleware, tools = native_case
    text = '😀' * 30000 + 'needle ' * 500
    (root / 'long.txt').write_text(text, encoding='utf-8')
    decoded = 0
    class ObservedBytes(bytes):
        def __getitem__(self, key):
            value = super().__getitem__(key)
            return ObservedBytes(value) if isinstance(value, bytes) else value
        def decode(self, *args, **kwargs):
            nonlocal decoded
            decoded += len(self)
            return super().decode(*args, **kwargs)
    original = resource_text_search.event_bytes
    monkeypatch.setattr(resource_text_search, 'event_bytes', lambda data: ObservedBytes(original(data)))
    page = await call(tools, 'grep', pattern='needle', output_mode='content', limit=1000)
    assert page['matches'] and page['matches'][0]['utf16_column'] == 60001
    assert decoded <= len(text.encode()) * 3, '同一原生事件不能为每个命中反复解码整个前缀'


@pytest.mark.parametrize('mutation', [None, 'delete', 'add_before'])
async def test_p2_resume_at_exact_end_completes_without_false_stale(native_case, monkeypatch, mutation):
    from contextlib import closing

    from app.services.infrastructure.resource_platform.sources.resource_ripgrep import (
        Ripgrep,
        SearchStopped,
    )
    root, _owner, _middleware, tools = native_case
    (root / 'only.txt').write_text('needle')
    original = Ripgrep.search
    stopped = False
    def end_budget(self, *args, **kwargs):
        nonlocal stopped
        with closing(original(self, *args, **kwargs)) as events:
            for event in events:
                yield event
                if event['type'] == 'end' and not stopped:
                    stopped = True
                    raise SearchStopped('work_budget')
    monkeypatch.setattr(Ripgrep, 'search', end_budget)
    first = await call(tools, 'grep', pattern='needle', glob='*.txt')
    assert first['coverage'] == 'partial' and first['next_cursor'] and len(first['entries']) == 1
    if mutation:
        if mutation == 'delete':
            (root / 'only.txt').unlink()
        else:
            (root / 'before.txt').write_text('needle')
        rejected = await tools['grep'].coroutine(pattern='needle', glob='*.txt', cursor=first['next_cursor'],
            runtime=SimpleNamespace(tool_call_id='stale_end'))
        assert rejected.status == 'error' and json.loads(rejected.content)['reason'] == 'stale_cursor'
    else:
        second = await call(tools, 'grep', pattern='needle', glob='*.txt', cursor=first['next_cursor'])
        assert second['coverage'] == 'complete' and second['entries'] == [] and second['next_cursor'] is None


async def test_p2_projection_honors_budget_inside_one_native_event(native_case, monkeypatch):
    from app.services.infrastructure.resource_platform.sources import (
        resource_file_query,
        resource_ripgrep,
        resource_text_search,
    )
    root, _owner, _middleware, tools = native_case
    (root / 'dense.txt').write_text('needle ' * 500)
    active = None
    search = resource_ripgrep.Ripgrep.search
    def capture(self, *args, **kwargs):
        nonlocal active
        active = self
        yield from search(self, *args, **kwargs)
    monkeypatch.setattr(resource_ripgrep.Ripgrep, 'search', capture)
    project = resource_text_search.matches_from_event
    def expire_after_first(*args, **kwargs):
        for index, hit in enumerate(project(*args, **kwargs)):
            yield hit
            if index == 0:
                active.deadline = 0
    # 执行切片导入的是同一投影函数；只推进实际查询的工作期限，不伪造原生结果。
    monkeypatch.setattr(resource_file_query, 'matches_from_event', expire_after_first)
    page = await call(tools, 'grep', pattern='needle', output_mode='content', limit=1000)
    assert page['coverage'] == 'partial' and page['truncation_reason'] == 'work_budget'
    assert len(page['matches']) == 1 and page['next_cursor']
