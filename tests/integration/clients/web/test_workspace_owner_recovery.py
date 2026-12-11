"""正式工作台在同 UUID 的两个原生 Gateway 间保持文件、搜索与恢复归属。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import commentjson
import pytest

from app.gateway.federation.ports import principal_ref_for_gateway
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
)


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "-c", "commit.gpgsign=false", *args), cwd=repository, check=True, timeout=10,
                   capture_output=True, text=True).stdout


@pytest.fixture(autouse=True)
def workspace_owner_browser_environment(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    # autouse 先于网络装具运行；两台 Gateway 沿原静态页面挂载服务同一正式产物。
    assets = source_workbench_assets(request, os.getenv("BOXTEAM_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BOXTEAM_WEB_ASSETS", str(assets))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")


def test_real_workbench_restores_distinct_gateway_owners(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    context = network.context
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    if not chromium:
        pytest.fail("工作区归属恢复验收需要 Chromium")
    remote = context.runtime_root_for_node("git-remote") / "remote.git"
    remote.parent.mkdir(parents=True, exist_ok=True)
    _git(remote.parent, "init", "--bare", "--initial-branch=main", str(remote))
    # 仅准备文件查询输入；Session、Thread、关联、选择与草稿全部由产品入口产生。
    for index, root in enumerate(network.workspace_roots):
        label = "A" if index == 0 else "B"
        repository = root if index == 0 else root.parent
        if index == 1:
            (root / "clones").mkdir(exist_ok=True)
            # 仅重置这份验收专用父仓库，不接触外层项目仓库。
            if (repository / ".git").exists():
                shutil.rmtree(repository / ".git")
            (repository / "sibling-renamed.txt").unlink(missing_ok=True)
            (repository / "sibling-original.txt").write_text(f"Git 父仓库基线 {label}\n" * 20, encoding="utf-8")

        _git(repository, "init", "-q", "--initial-branch=main")
        _git(repository, "config", "user.name", "Fixture")
        _git(repository, "config", "user.email", "fixture@example.test")
        _git(repository, "config", "commit.gpgsign", "false")
        _git(repository, "config", "status.renames", "true")
        if index == 0:
            _git(repository, "commit", "--allow-empty", "-qm", "history parent")
        # 装具自己的日志与 SQLite 不影响要测的业务文件；Git 状态的内部目录语义由仓库单测单独验收。
        with (repository / ".git/info/exclude").open("a", encoding="utf-8") as ignore:
            ignore.write("\n.boxteam/\n")
        if index == 0:
            (root / ".gitignore").write_text("out/\n", encoding="utf-8")
            _git(repository, "add", "--", ".gitignore")
            for number in range(800):
                generated = root / "out" / str(number) / "a" / "b"
                generated.mkdir(parents=True)
                (generated / "generated.txt").touch()
        file = root / "identity-owner.txt"
        file.write_text(f"identityowner {label} Git 基线\n", encoding="utf-8")
        chunks = root / "scm-chunks.txt"
        split_lines = "".join(f"unchanged {number}\n" for number in range(1, 16))
        if index == 0:
            chunks.write_text("hunk first old\n" + split_lines + "hunk last old\n", encoding="utf-8")
            _git(repository, "add", "--", chunks.name)
        _git(repository, "add", "--", file.relative_to(repository).as_posix())
        conflict = root / "scm-conflict.txt"
        conflict_path = conflict.relative_to(repository).as_posix()
        if index == 1:
            conflict.write_text("merge base\n", encoding="utf-8")
            nested_file = root / "nested/nested-owner-B.txt"
            nested_file.parent.mkdir()
            nested_file.write_text("parent worktree B\n", encoding="utf-8")
            _git(repository, "add", "--", "sibling-original.txt", conflict_path, nested_file.relative_to(repository).as_posix())
        _git(repository, "commit", "-qm", "fixture")
        if index == 0:
            base = _git(repository, "rev-parse", "HEAD").strip()
            _git(repository, "tag", "-am", "network fixture", "network-fixture", base)
            _git(repository, "tag", "-am", "graph fixture", "graph-delete-tag", base)
            tree = _git(repository, "rev-parse", "HEAD^{tree}").strip()
            unmerged = _git(repository, "commit-tree", tree, "-p", base, "-m", "branch deletion fixture").strip()
            _git(repository, "branch", "unmerged-fixture", unmerged)
        if index == 1:
            _git(repository, "switch", "-c", "merge-input")
            conflict.write_text("merge incoming\n", encoding="utf-8")
            _git(repository, "commit", "-qm", "incoming", "--", conflict_path)
            _git(repository, "switch", "main")
            conflict.write_text("merge current\n", encoding="utf-8")
            _git(repository, "commit", "-qm", "current", "--", conflict_path)
            merge = subprocess.run(("git", "merge", "--no-edit", "merge-input"), cwd=repository,
                capture_output=True, timeout=10, check=False)
            assert merge.returncode == 1 and _git(repository, "diff", "--name-only", "--diff-filter=U").splitlines() == [conflict_path]
            _git(repository, "mv", "--", "sibling-original.txt", "sibling-renamed.txt")
            renamed_file = repository / "sibling-renamed.txt"
            renamed_file.write_text("Git 父仓库暂存变更\n" + renamed_file.read_text(encoding="utf-8"), encoding="utf-8")
            _git(repository, "add", "--", "sibling-renamed.txt")
        file.write_text(f"identityowner {label} 正文\n", encoding="utf-8")
        (root / f"only-owner-{label}.txt").touch()
        if index == 0:
            chunks.write_text("hunk first new\n" + split_lines + "hunk last new\n", encoding="utf-8")
            (root / "scm-write.txt").write_text("只提交显式暂存的文件\n", encoding="utf-8")
            (root / "scm-discard.txt").write_text("只在确认后删除\n", encoding="utf-8")
            (root / "scm-protected.txt").write_text("从保护分支转移提交\n", encoding="utf-8")
            for name in ("scm-ignore-first.txt", "scm-ignore-second.txt"):
                (root / name).write_text("保留原文件\n", encoding="utf-8")
            _git(repository, "remote", "add", "origin", str(remote))
            _git(repository, "config", "pull.rebase", "false")
            _git(repository, "push", "origin", "HEAD:refs/heads/palette-delete", "HEAD:refs/heads/graph-delete")
            _git(repository, "tag", "-am", "remote-only tag for deletion", "remote-delete-fixture")
            _git(repository, "push", "origin", "HEAD^:refs/heads/base-graph", "refs/tags/remote-delete-fixture")
            _git(repository, "tag", "-d", "remote-delete-fixture")
            _git(repository, "config", "branch.main.vscode-merge-base", "origin/base-graph")
        renamed = network.clients[index].patch(f"/api/gateway/workspaces/{network.workspace_id}", json={
            "name": "同名工作区 / 用于检查窄编辑器中名称的截断及目录层级",
        })
        assert renamed.status_code == 200, renamed.text
    topology = json.loads((context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    registered = network.clients[0].post("/api/gateway/remote-gateways", json={
        "name": "身份恢复远端 B", "host": "127.0.0.1", "port": 22, "username": "integration",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    })
    assert registered.status_code == 200, registered.text
    assert {(item["gateway_id"], item["workspace_id"]) for item in registered.json()["data"]["items"]} == {
        (gateway, network.workspace_id) for gateway in network.gateway_ids
    }
    remote_config = network.gateway_config_paths[1]
    policy_document = commentjson.loads(remote_config.read_text(encoding="utf-8"))
    permissions = policy_document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})
    policy = permissions.setdefault("federation", {})
    policy.setdefault("rules", []).extend({
        "capability": capability, "effect": "allow",
        "principal_ref": principal_ref_for_gateway(network.gateway_ids[0]),
    } for capability in ("configuration_read", "configuration_write"))
    remote_config.write_text(json.dumps(policy_document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    deadline = time.monotonic() + 15
    while True:
        allowed = network.clients[0].get("/api/v1/config/sources/workspace_root_mutable_override", headers={
            "X-BoxTeam-Target-Gateway-Id": network.gateway_ids[1],
            "X-BoxTeam-Workspace-Id": network.workspace_id,
        })
        if allowed.status_code == 200:
            break
        assert allowed.status_code == 403 and time.monotonic() < deadline, allowed.text
        time.sleep(0.2)
    result_path = context.artifacts_dir / "workspace-owner-result.json"
    screenshot_path = context.artifacts_dir / "workspace-owner-failure.png"
    command = ["node", "tests/integration/clients/web/workspace_owner_recovery.mjs"]
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    guarded = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "255", "--", *command]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        completed = subprocess.run(
            guarded, cwd=context.project_root, capture_output=True, text=True, timeout=285, check=False,
            env={**os.environ, **temporary,
                 "BOXTEAM_BROWSER_BASE_URL": str(network.clients[0].base_url),
                 "BOXTEAM_BROWSER_RESULT_PATH": str(result_path),
                 "BOXTEAM_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
                 "BOXTEAM_BROWSER_LOCAL_WORKSPACE": str(network.workspace_roots[0]),
                 "BOXTEAM_BROWSER_PEER_WORKSPACE": str(network.workspace_roots[1]),
                 "BOXTEAM_BROWSER_GIT_REMOTE": remote.as_uri(),
                 "BOXTEAM_BROWSER_CDP_PORT": str(integration_ports_for_file(context.test_file).port("contrast-cdp")),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
        )
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": guarded, "exit_code": completed.returncode,
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{result_path}"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["phase"] == "complete"
    assert result["firstScmMs"] <= 3000
    assert result["firstDiffMs"] <= 2000
    assert result["gitWarmBudget"]["p95"] <= 500 and result["gitWarmBudget"]["max"] <= 1500
    assert result["switches"] == [*network.gateway_ids, network.gateway_ids[0], network.gateway_ids[1]]
    assert result["restored"] == [*network.gateway_ids]
    assert result["browse"] == {
        "from": network.gateway_ids[0], "to": network.gateway_ids[1],
        "previousReply": {"status": 200, "gatewayId": network.gateway_ids[0], "workspaceId": network.workspace_id},
        "savedWorktree": True,
        "nestedWorktree": True,
    }
    assert result["pageErrors"] == []
    assert result["autoRefresh"] == {
        "externalChangeWaitedForManualRefresh": True, "nativeActionsRefreshed": True,
        "nativeMenuEnabled": True, "twoContextsReceivedUpdate": True, "manualConfigDisabled": True,
        "parentRootVerified": True,
    }
    local = network.workspace_roots[0]
    assert _git(local, "log", "-1", "--format=%s").strip() == "Workbench 本地提交"
    assert _git(local, "show", "--format=", "--name-only", "HEAD").splitlines() == ["scm-write.txt"]
    assert _git(local, "branch", "--show-current").strip() == "main"
    assert _git(local, "rev-parse", "renamed-feature-ui").strip() == _git(local, "rev-parse", "HEAD").strip()
    assert _git(local, "branch", "--list", "feature-ui", "unmerged-fixture") == ""
    assert result["branchDeletion"] == {"cancelledWithoutForce": True, "confirmed": True}
    assert _git(remote, "rev-parse", "refs/heads/main") == _git(local, "rev-parse", "HEAD")
    assert result["commitAndPush"] == {"action": "publish", "completed": ["push"]}
    assert result["nativeStatus"] == {
        "checkoutFromStatusBar": True, "publishBecameSync": True,
        "pullBeforeCheckout": True, "randomBranchName": True,
    }
    assert result["protectedCommit"] == {"keptDraftOnCancel": True, "committedOnNewBranch": True}
    assert _git(local, "rev-parse", "protected-commit^") == _git(local, "rev-parse", "renamed-feature-ui")
    assert _git(local, "show", "protected-commit:scm-protected.txt") == "从保护分支转移提交\n"
    assert result["network"] == [
        {"action": "sync", "completed": ["fetch", "pull"]},
        {"action": "push", "completed": ["push"]}, {"action": "pull", "completed": ["pull"]},
        {"action": "push", "completed": ["push"]},
        {"action": "add_remote", "completed": ["add_remote", "fetch"]},
        {"action": "remove_remote", "completed": ["remove_remote"]},
        {"action": "delete_remote_branch", "completed": ["push"]},
        {"action": "delete_remote_tag", "completed": ["push"]},
    ]
    assert _git(remote, "rev-parse", "refs/tags/network-fixture") == _git(local, "rev-parse", "refs/tags/network-fixture")
    assert result["pullTagConflict"] == {"cancelRetainsTag": True, "replaceMatchesRemote": True}
    assert _git(remote, "rev-parse", "refs/tags/acceptance-tag-conflict") == _git(local, "rev-parse", "refs/tags/acceptance-tag-conflict")
    assert _git(remote, "tag", "--list", "remote-delete-fixture") == ""
    assert _git(local, "stash", "list") == ""
    assert _git(local, "remote").splitlines() == ["origin"]
    assert result["selection"] == {"index": "hunk first new", "worktree": "hunk last new", "remaining": "hunk last old"}
    assert result["discard"] == {"cancelledWithoutWrite": True, "confirmed": True}
    assert result["history"] == {"committedBody": "identityowner A Git 基线", "comparedWithRemote": True,
                                 "comparedWithMergeBase": True}
    assert result["repositoryArtifacts"] == {"branches": True, "stashView": True, "stashUpdatedAfterDrop": True}
    assert result["graphRefActions"] == {
        "createdFromSelectedCommit": True, "deletedBranch": True, "deletedAnnotatedTag": True, "deletedRemoteBranch": True,
    }
    assert _git(remote, "branch", "--list", "graph-delete", "palette-delete") == ""
    assert _git(local, "branch", "--list", "graph-created-branch") == ""
    assert _git(local, "tag", "--list", "graph-delete-tag") == ""
    assert not (local / "scm-discard.txt").exists()
    ignored = ["scm-ignore-first.txt", "scm-ignore-second.txt"]
    assert _git(local, "check-ignore", "--", *ignored).splitlines() == ignored
    assert all((local / name).read_text(encoding="utf-8") == "保留原文件\n" for name in ignored)
    chunk_lines = (local / "scm-chunks.txt").read_text(encoding="utf-8").splitlines()
    assert (chunk_lines[0], chunk_lines[-1]) == ("hunk first new", "hunk last old")
    assert _git(local, "show", ":scm-chunks.txt") == _git(local, "show", "HEAD:scm-chunks.txt")
    peer = network.workspace_roots[1]
    conflict_file = peer / "scm-conflict.txt"
    assert conflict_file.read_text(encoding="utf-8") == "merge incoming\n"
    assert _git(peer.parent, "show", ":" + conflict_file.relative_to(peer.parent).as_posix()) == "merge incoming\n"
    assert _git(peer / "nested", "show", ":nested-owner-B.txt") == "nested index only B\n"
    assert _git(peer.parent, "show", ":" + (peer / "nested/nested-owner-B.txt").relative_to(peer.parent).as_posix()) == "nested worktree B\n"
    assert not (local / "clones" / "remote").exists()
    assert _git(peer / "clones" / "remote", "rev-parse", "HEAD^") == _git(remote, "rev-parse", "refs/heads/main")
    assert _git(peer / "clones" / "remote", "show", "HEAD:editor-commit-only.txt") == "提交前保存的文件修改\n"
    assert result["commitEditor"] == {
        "nativeInputTemplate": True, "reusedTemplate": True, "cancelledWithoutCommit": True,
        "savedAndRestaged": True, "acceptedTargetCommit": True, "nativeOutput": True,
    }
    assert not (peer / "clones" / "remote.worktrees" / "linked-acceptance").exists()
    assert _git(peer / "clones" / "remote", "branch", "--list", "linked-acceptance").strip() == "linked-acceptance"
    assert _git(peer / "clones" / "remote", "branch", "--show-current").strip() == "main"
    assert (peer / "clones" / "remote" / "linked-window-only.txt").read_text(encoding="utf-8") == "独立工作树窗口\n"
    assert _git(peer / "clones" / "remote", "stash", "list") == ""
    assert result["clone"]["gatewayId"] == network.gateway_ids[1]
    assert result["worktree"]["gatewayId"] == network.gateway_ids[1]
    assert result["worktree"]["migrated"] is True
    assert result["worktree"]["deleted"] is True
    for index, root in enumerate(network.workspace_roots):
        expected = "identityowner A 正文\n" if index == 0 else "identityowner B 正文 · 差异编辑保存\n"
        assert (root / "identity-owner.txt").read_text(encoding="utf-8") == expected
