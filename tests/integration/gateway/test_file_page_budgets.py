"""真实联邦文件查询从双根继续单根，重新分配的页预算不废弃原续点。"""

import asyncio
import json

import httpx

from app.schemas.search_federation import (
    MAX_SEARCH_OUTPUT_BYTES,
    FederatedSearchEventDTO,
)
from tests.support.federated_search import FederatedSearchNetwork
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
)
from tests.support.processes.workspace import workspace_backend_id_for_root


async def test_two_roots_resume_subset_with_new_page_budget(federated_search_network: FederatedSearchNetwork) -> None:
    gateway = await asyncio.to_thread(federated_search_network.start)
    observations = []
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{federated_search_network.gateway_port}", headers=LOCAL_TOKEN_HEADERS,
                                     timeout=25, trust_env=False) as client:
            workspace_id = workspace_backend_id_for_root(federated_search_network.workspace)
            client.headers.update({"X-Backyard-Target-Gateway-Id": federated_search_network.gateway_id,
                                   "X-Backyard-Workspace-Id": workspace_id})
            roots = await client.get("/api/v1/workspace/files/roots")
            roots.raise_for_status()
            root = roots.json()["data"]["workspace_uri"]
            owner = {"gateway_id": federated_search_network.gateway_id, "workspace_id": workspace_id}

            async def search(payload: dict[str, object], request_id: str) -> list[FederatedSearchEventDTO]:
                async with client.stream("POST", "/api/gateway/search", json=payload,
                                         headers={"X-Request-ID": request_id}) as response:
                    assert response.status_code == 200, (await response.aread()).decode()
                    assert response.headers["X-Request-ID"] == request_id
                    events = [FederatedSearchEventDTO.model_validate_json(line.removeprefix("data: "))
                              async for line in response.aiter_lines() if line.startswith("data: ")]
                assert events[0].type == "scope" and events[-1].type == "end"
                assert [event.sequence for event in events] == list(range(1, len(events) + 1))
                assert {event.request_id for event in events} == {request_id}
                assert response.num_bytes_downloaded <= MAX_SEARCH_OUTPUT_BYTES
                observations.append({"request": payload, "events": [event.model_dump(mode="json") for event in events],
                                     "output_bytes": response.num_bytes_downloaded})
                return events

            workspace = federated_search_network.workspace
            (workspace / "root-search.txt").write_text("root-search-runtime-boundary", encoding="utf-8")
            runtime = workspace / ".bkyd/root-search"
            runtime.mkdir()
            (runtime / "session-control.sqlite-wal").write_text("root-search-runtime-boundary", encoding="utf-8")
            events = await search({"scope": {"mode": "origin", "origin": owner}, "queries": [{
                "category": "file", "operation": "content", "query": "root-search-runtime-boundary", "match_mode": "literal",
                "file_targets": [{"owner": owner, "target": {"search_options": {
                    "include_globs": ["root-search.txt", "root-search/session-control.sqlite-wal"],
                }}}],
            }]}, "req_root_search_runtime_boundary")
            page, = [event.page for event in events if event.type == "page"]
            assert page is not None and page.files is not None
            assert [hit.uri for hit in page.files.matches] == [root + "/root-search.txt"]
            assert events[-1].summary is not None and events[-1].summary.state == "complete"

            # Gateway 所在 A 和目标 B 有同名文件、相反规则；查询必须由 B 原 owner 解释。
            for workspace, excluded in ((federated_search_network.workspace, "hidden.txt"), (federated_search_network.secondary, "keep.txt")):
                selected = workspace / "ignore-owner"
                selected.mkdir()
                (selected / ".gitignore").write_text(excluded + "\n", encoding="utf-8")
                for name in ("hidden.txt", "keep.txt"):
                    (selected / name).write_text("ignore-proof " + ("relay-a" if workspace == federated_search_network.workspace else "target-b"), encoding="utf-8")
            remote_id = workspace_backend_id_for_root(federated_search_network.secondary)
            remote_owner = {"gateway_id": federated_search_network.gateway_id, "workspace_id": remote_id}
            remote_roots = await client.get("/api/v1/workspace/files/roots", headers={"X-Backyard-Workspace-Id": remote_id})
            remote_roots.raise_for_status()
            remote_root = remote_roots.json()["data"]["workspace_uri"] + "/ignore-owner"
            for selected_owner, selected_root, ignore_mode, expected in (
                (owner, root + "/ignore-owner", "respect", ["keep.txt"]),
                (remote_owner, remote_root, "respect", ["hidden.txt"]),
                (remote_owner, remote_root, "none", ["hidden.txt", "keep.txt"]),
            ):
                query = {"category": "file", "operation": "content", "query": "ignore-proof", "match_mode": "literal",
                    "file_targets": [{"owner": selected_owner, "target": {"uri": selected_root,
                        "search_options": {"ignore_mode": ignore_mode, "include_globs": ["*.txt"]}}}]}
                events = await search({"scope": {"mode": "selected", "owners": [selected_owner]}, "queries": [query]},
                                      f"req_ignore_{'relay' if selected_owner == owner else 'target'}_{ignore_mode}")
                page, = [event.page for event in events if event.type == "page"]
                assert page is not None and page.files is not None and events[-1].summary is not None
                assert [hit.uri for hit in page.files.matches] == [selected_root + "/" + name for name in expected]
                assert all(("relay-a" if selected_owner == owner else "target-b") in hit.text for hit in page.files.matches)
                assert events[-1].summary.state == "complete"

            for operation in ("name", "content"):
                targets = [{"owner": owner, "target": {"uri": root + "/" + directory,
                    "search_options": {"all_matches": True, "context_lines": 1,
                        "include_globs": ["*.txt"], "excluded_resource_uris": [root + "/" + directory + "/covered.txt"]}
                    if operation == "content" else {}}} for directory in ("search-one", "search-two")]
                query = {"category": "file", "operation": operation, "query": "needle",
                         "match_mode": "literal" if operation == "content" else "fuzzy", "limit": 50, "file_targets": targets}
                first = await search({"scope": {"mode": "selected", "owners": [owner]}, "queries": [query],
                                      "max_results": 3}, f"req_budget_{operation}_first")
                assert first[0].scope is not None and first[-1].summary is not None
                frozen = first[0].scope.scope.model_dump(mode="json")
                branches = first[-1].summary.branches
                assert [branch.allocated_results for branch in branches] == [2, 1]
                assert [branch.returned_results for branch in branches] == [2, 1]
                assert all(branch.state == "limited" and branch.cursor for branch in branches)
                pages = {event.branch.branch.resource_uri: event.page for event in first
                         if event.type == "page" and event.branch is not None}
                for branch in reversed(branches):
                    assert branch.branch.resource_uri is not None
                    page = pages[branch.branch.resource_uri]
                    assert page is not None and page.files is not None
                    files = page.files
                    positions = [(hit.uri, hit.line, hit.utf16_column) for hit in files.matches]
                    resources = [entry.uri for entry in files.entries]
                    zero = await search({"scope": {"mode": "resume", "scope": frozen}, "queries": [query],
                        "continuations": [{"branch": branch.branch.model_dump(mode="json"), "cursor": branch.cursor}],
                        "max_results": 0}, f"req_budget_{operation}_zero_{branch.allocated_results}")
                    assert zero[-1].summary is not None
                    zero_branch, = zero[-1].summary.branches
                    assert (zero_branch.code, zero_branch.allocated_results, zero_branch.returned_results) == ("output_limit", 0, 0)
                    assert zero_branch.cursor == branch.cursor and not any(event.type == "page" for event in zero)

                    cursor = branch.cursor
                    # 原1条页变3条，原2条页变1条；只继续该根，不能借旧页尾跳过尾项。
                    for maximum in ((3,) if branch.allocated_results == 1 else (1, 2)):
                        continued = await search({"scope": {"mode": "resume", "scope": frozen}, "queries": [query],
                            "continuations": [{"branch": branch.branch.model_dump(mode="json"), "cursor": cursor}],
                            "max_results": maximum}, f"req_budget_{operation}_next_{branch.allocated_results}_{maximum}")
                        assert continued[0].scope is not None and continued[0].scope.scope.model_dump(mode="json") == frozen
                        assert continued[-1].summary is not None
                        following, = continued[-1].summary.branches
                        assert following.branch == branch.branch and following.allocated_results == maximum
                        assert following.state in {"complete", "limited"} and following.returned_results <= maximum
                        event, = [event for event in continued if event.type == "page"]
                        assert event.page is not None and event.page.files is not None
                        next_files = event.page.files
                        positions.extend((hit.uri, hit.line, hit.utf16_column) for hit in next_files.matches)
                        resources.extend(entry.uri for entry in next_files.entries)
                        if operation == "content":
                            assert next_files.contexts and following.returned_results == len(next_files.matches)
                        cursor = following.cursor
                        if following.state == "complete":
                            assert cursor is None
                            break
                        assert cursor
                    else:
                        raise AssertionError("原文件分支未在预期有界页数内完成")
                    if operation == "content":
                        assert positions == [(branch.branch.resource_uri + "/" + name, line, column)
                                             for name in ("needle-a.txt", "needle-b.txt") for line, column in ((1, 4), (3, 1))]
                    else:
                        assert resources == [branch.branch.resource_uri + "/" + name
                                             for name in ("needle-a.txt", "needle-b.txt", "needle-c.md")]
    finally:
        (federated_search_network.artifacts / "file-page-budgets.json").write_text(
            json.dumps(observations, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        await asyncio.to_thread(close_gateway_process, gateway)
