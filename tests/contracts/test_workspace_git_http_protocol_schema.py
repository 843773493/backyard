"""当前 Git 差异的列表与详情分别走独立公开结构。"""
import pytest
from pydantic.json_schema import JsonSchemaValue

from app.protocol.openapi import HTTP_JSON_DESCRIPTORS, assert_public_http_schemas


@pytest.mark.parametrize(("suffix", "response_model"), [
    ("status", "WorkspaceGitStatusDTO"),
    ("comparison", "WorkspaceGitComparisonDTO"),
])
def test_git_changes_http_roots_follow_actual_routes(
    http_openapi: JsonSchemaValue, suffix: str, response_model: str,
) -> None:
    path = "/api/v1/workspaces/{workspace_id}/workspace/git/" + suffix
    response = http_openapi["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    envelope = http_openapi["components"]["schemas"][response["$ref"].rsplit("/", 1)[1]]
    assert envelope["properties"]["data"]["anyOf"][0]["$ref"].endswith("/" + response_model)
    assert response_model in HTTP_JSON_DESCRIPTORS
    assert_public_http_schemas(http_openapi)
