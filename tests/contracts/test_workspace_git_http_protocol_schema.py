"""当前 Git 差异的列表与详情分别走独立公开结构。"""
import pytest
from pydantic.json_schema import JsonSchemaValue

from app.protocol.openapi import HTTP_JSON_DESCRIPTORS, assert_public_http_schemas


@pytest.mark.parametrize(("method", "suffix", "status_code", "response_model"), [
    ("get", "status", "200", "WorkspaceGitStatusDTO"),
    ("get", "head", "200", "WorkspaceGitHeadDTO"),
    ("get", "stashes", "200", "WorkspaceGitStashesDTO"),
    ("get", "worktrees", "200", "WorkspaceGitWorktreesDTO"),
    ("get", "comparison", "200", "WorkspaceGitComparisonDTO"),
    ("get", "history/refs", "200", "WorkspaceGitHistoryRefsDTO"),
    ("get", "history/commits", "200", "WorkspaceGitHistoryPageDTO"),
    ("get", "history/timeline", "200", "WorkspaceGitTimelineDTO"),
    ("get", "history/blame", "200", "WorkspaceGitBlameDTO"),
    ("get", "history/changes", "200", "WorkspaceGitHistoryChangesDTO"),
    ("get", "history/ancestor", "200", "WorkspaceGitHistoryAncestorDTO"),
    ("get", "history/file", "200", "WorkspaceGitComparisonDTO"),
    ("get", "branches", "200", "WorkspaceGitBranchesDTO"),
    ("post", "local-action", "200", "WorkspaceGitLocalActionDTO"),
    ("get", "network-options", "200", "WorkspaceGitNetworkOptionsDTO"),
    ("get", "remote-tags", "200", "WorkspaceGitRemoteTagsDTO"),
    ("post", "network-action", "202", "WorkspaceGitNetworkStartedDTO"),
    ("post", "clone", "202", "WorkspaceGitNetworkStartedDTO"),
    ("get", "network-action/{operation_id}", "200", "WorkspaceGitNetworkDTO"),
    ("post", "network-action/{operation_id}/cancel", "200", "WorkspaceGitNetworkDTO"),
])
def test_git_changes_http_roots_follow_actual_routes(
    http_openapi: JsonSchemaValue, method: str, suffix: str, status_code: str, response_model: str,
) -> None:
    path = "/api/v1/workspaces/{workspace_id}/workspace/git/" + suffix
    response = http_openapi["paths"][path][method]["responses"][status_code]["content"]["application/json"]["schema"]
    envelope = http_openapi["components"]["schemas"][response["$ref"].rsplit("/", 1)[1]]
    assert envelope["properties"]["data"]["anyOf"][0]["$ref"].endswith("/" + response_model)
    assert response_model in HTTP_JSON_DESCRIPTORS
    assert_public_http_schemas(http_openapi)
