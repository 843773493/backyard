from __future__ import annotations

import base64
import errno
import shutil
from io import BytesIO
from pathlib import Path

import pytest

from app.agents.provider_capabilities import (
    detect_required_capabilities,
)
from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import read_workspace_id
from app.schemas.internal_v2.message import AttachmentRef
from app.services.business.user_content_builder import UserContentBuilder
from tests.support.diagnostic_failures import DiagnosticFailure
from tests.support.diagnostic_failures import (
    diagnostic_sink as diagnostic_sink,  # noqa: PLC0414 - 原预览异常触发真实 ENOTDIR。
)


def _image_bytes(format_name: str, size: tuple[int, int] = (80, 60)) -> bytes:
    buffer = BytesIO()
    from PIL import Image

    Image.new("RGB", size, color=(220, 160, 40)).save(buffer, format=format_name)
    return buffer.getvalue()


def _build_user_content(
    message: str,
    attachments: list[AttachmentRef],
    *,
    workspace_root: Path | None = None,
) -> str | list[dict[str, object]]:
    return UserContentBuilder(workspace_root=workspace_root).build(
        message,
        attachments,
    ).content


def _file_uri(root: Path, *parts: str) -> str:
    return resource_display_uri(
        scope="workspace", scope_id=read_workspace_id(root), kind="files",
        tail_segments=("root", *parts), gateway_authority=get_current_gateway_id(),
    )


@pytest.mark.parametrize("reference_form", ["relative", "absolute", "uri"])
def test_user_content_builder_converts_workspace_image_attachment(
    empty_workspace_scope: tuple[str, Path],
    reference_form: str,
):
    """图片附件应被转换成 OpenAI-compatible image_url content block。"""
    _, workspace_root = empty_workspace_scope
    image_path = workspace_root / "assets" / "test.jpg"
    image_path.parent.mkdir(parents=True, exist_ok=True)
    original_image_bytes = _image_bytes("JPEG", (1600, 900))
    image_path.write_bytes(original_image_bytes)
    uri = _file_uri(workspace_root, "assets", "test.jpg")
    attachment_reference_by_form = {
        "relative": "assets/test.jpg",
        "absolute": str(image_path),
        "uri": uri,
    }
    attachment_reference = attachment_reference_by_form[reference_form]

    content = _build_user_content(
        "请描述图片",
        [
            AttachmentRef(
                file_id=attachment_reference,
                name="test.jpg",
                content_type="image/jpeg",
            )
        ],
    )

    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "请描述图片"}
    assert content[1]["type"] == "text"
    assert f'path="{_file_uri(workspace_root, "assets", "test.jpg")}"' in str(content[1]["text"])
    assert "preview_status=\"available\"" in str(content[1]["text"])
    assert content[1]["metadata"]["kind"] == "attachment_manifest"
    assert content[1]["metadata"]["file_id"] == uri
    assert str(workspace_root) not in str(content)
    assert content[2]["type"] == "image_url"
    assert content[2]["metadata"]["kind"] == "attachment_preview"
    image_url = content[2]["image_url"]
    assert isinstance(image_url, dict)
    preview_url = image_url["url"]
    assert preview_url.startswith("data:image/webp;base64,")
    preview_bytes = base64.b64decode(preview_url.split(",", 1)[1])
    from PIL import Image

    with Image.open(BytesIO(preview_bytes)) as preview:
        assert preview.size == (1600, 900)
    assert len(preview_bytes) < len(original_image_bytes)
    assert image_path.read_bytes() == original_image_bytes


def test_user_content_builder_rejects_unpersisted_inline_image(
    empty_workspace_scope: tuple[str, Path],
):
    """Agent 运行时只接受已经持久化的附件定位符。"""
    data_url = "data:image/jpeg;base64,/9j/2Q=="
    _, workspace_root = empty_workspace_scope

    with pytest.raises(ValueError, match="必须先持久化"):
        _build_user_content(
            "请描述图片",
            [
                AttachmentRef(
                    file_id="inline:test.jpg",
                    name="test.jpg",
                    content_type="image/jpeg",
                    data_url=data_url,
                )
            ],
            workspace_root=workspace_root,
        )


def test_user_content_builder_converts_workspace_video_attachment_to_frames(
    empty_workspace_scope: tuple[str, Path],
):
    """视频附件应被转换成按时间顺序排列的 image_url 关键帧块。"""
    if shutil.which("ffmpeg") is None:
        pytest.skip("需要 ffmpeg 才能验证视频抽帧")

    # 真实 mp4 是只读模板资源，必须复制到隔离工作区再使用。
    video_source = (
        Path.cwd()
        / "tests"
        / "fixtures"
        / "workspaces"
        / "default_test_workspace"
        / "assets"
        / "multimodal-test.mp4"
    )
    _, workspace_root = empty_workspace_scope
    assets = workspace_root / "assets"
    assets.mkdir(exist_ok=True)
    shutil.copy2(video_source, assets / "multimodal-test.mp4")

    content = _build_user_content(
        "请描述视频",
        [
            AttachmentRef(
                file_id="assets/multimodal-test.mp4",
                name="multimodal-test.mp4",
                content_type="video/mp4",
            )
        ],
    )

    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "请描述视频"}
    assert content[1]["type"] == "text"
    assert f'path="{_file_uri(workspace_root, "assets", "multimodal-test.mp4")}"' in str(content[1]["text"])
    assert content[1]["metadata"]["kind"] == "attachment_manifest"
    image_blocks = [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") == "image_url"
    ]
    assert len(image_blocks) >= 3
    assert all(
        isinstance(block["image_url"], dict)
        and str(block["image_url"]["url"]).startswith("data:image/jpeg;base64,")
        for block in image_blocks
    )


def test_user_content_builder_labels_multiple_attachments_in_order(empty_workspace_scope):
    """多附件应向模型显式标注序号和文件名，避免最终回复把附件合并理解。"""
    _, workspace_root = empty_workspace_scope
    assets = workspace_root / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "first.jpg").write_bytes(_image_bytes("JPEG"))
    (assets / "second.png").write_bytes(_image_bytes("PNG"))
    content = _build_user_content(
        "请逐个说明附件",
        [
            AttachmentRef(
                file_id="assets/first.jpg",
                name="first.jpg",
                content_type="image/jpeg",
            ),
            AttachmentRef(
                file_id="assets/second.png",
                name="second.png",
                content_type="image/png",
            ),
        ],
        workspace_root=workspace_root,
    )

    assert isinstance(content, list)
    assert content[1]["type"] == "text"
    manifest_blocks = [
        block
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and block.get("metadata", {}).get("kind") == "attachment_manifest"
    ]
    assert [block["metadata"]["name"] for block in manifest_blocks] == [
        "first.jpg",
        "second.png",
    ]
    assert [block["metadata"]["path"] for block in manifest_blocks] == [
        _file_uri(workspace_root, "assets", "first.jpg"),
        _file_uri(workspace_root, "assets", "second.png"),
    ]


def test_detect_required_capabilities_detects_multimodal_content():
    assert detect_required_capabilities(
        [
            {"type": "text", "text": "请描述图片"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
        ]
    ) == {"text_input", "image_input"}
    assert detect_required_capabilities("请描述图片") == {"text_input"}


def test_generated_attachment_preview_is_optional_for_capability_routing():
    assert detect_required_capabilities(
        [
            {"type": "text", "text": "附件路径"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/webp;base64,preview"},
                "metadata": {
                    "origin": "generated",
                    "kind": "attachment_preview",
                    "schema_version": 1,
                    "file_id": "boxteam://workspace/019d1b4a-1111-7000-8000-000000000001/resources/session/ses_3f3af1ecebbd74108b417ec0d27bbfcb/attachments/att_7f071235805fbf58a2524f77bff76e13",
                },
            },
        ]
    ) == {"text_input"}


def test_user_content_builder_keeps_generic_file_as_manifest_only(empty_workspace_scope):
    _, workspace_root = empty_workspace_scope
    document = workspace_root / "report.pdf"
    document.write_bytes(b"%PDF-1.7")

    content = _build_user_content(
        "请分析报告",
        [
            AttachmentRef(
                file_id="report.pdf",
                name="报告.pdf",
                content_type="application/pdf",
            )
        ],
        workspace_root=workspace_root,
    )

    assert isinstance(content, list)
    assert len(content) == 2
    assert content[1]["metadata"]["kind"] == "attachment_manifest"
    assert content[1]["metadata"]["content_type"] == "application/pdf"
    assert not any(block.get("type") == "image_url" for block in content)


def test_user_content_builder_reports_preview_failure_without_losing_path(empty_workspace_scope):
    _, workspace_root = empty_workspace_scope
    broken_image_path = workspace_root / "broken.png"
    broken_image_path.write_bytes(b"not-an-image")

    content = _build_user_content(
        "请检查附件",
        [
            AttachmentRef(
                file_id=str(broken_image_path),
                name='危险"文件.png',
                content_type="image/png",
            )
        ],
        workspace_root=workspace_root,
    )

    assert isinstance(content, list)
    manifest = content[1]
    assert manifest["metadata"]["kind"] == "attachment_manifest"
    assert manifest["metadata"]["preview_status"] == "failed"
    assert 'name="危险&quot;文件.png"' in str(manifest["text"])
    assert not any(block.get("type") == "image_url" for block in content)
    assert str(workspace_root) not in str(content)


@pytest.mark.parametrize("media,error_kind", [
    ("image", "native"), ("image", "invalid"),
    ("video", "native"), ("video", "invalid"), ("video", "runtime"),
])
@pytest.mark.parametrize("failed_log", [False, True], ids=["normal-log", "failed-log"])
def test_preview_diagnostics_keep_uri_and_original_error_in_logs(
    empty_workspace_scope, monkeypatch, caplog, media, error_kind,
    diagnostic_sink: DiagnosticFailure, failed_log: bool,
):
    from app.services.infrastructure.attachment_content_service import (
        AttachmentContentService,
    )

    root = empty_workspace_scope[1]
    (root / "preview.bin").write_bytes(b"preview")
    private = r"\\private\preview\input.bin"
    if error_kind == "native":
        error = OSError(13, f"预览拒绝 {private}", private)
        error.winerror = 5
    else:
        error = (ValueError if error_kind == "invalid" else RuntimeError)(f"预览失败 {private}")
    if failed_log:
        diagnostic_sink.primary = error

    def fail_preview(_service, _attachment):
        raise error

    monkeypatch.setattr(AttachmentContentService,
        "image_preview_data_url" if media == "image" else "video_preview_data_urls", fail_preview)
    built = UserContentBuilder(workspace_root=root).build("请检查附件", [AttachmentRef(
        file_id="preview.bin", content_type="image/png" if media == "image" else "video/mp4",
    )])
    (diagnostic,) = built.diagnostics
    uri = built.attachments[0].file_id
    detail = diagnostic["detail"]
    assert isinstance(detail, str)
    assert diagnostic == {"kind": "preview_generation_failed", "file_id": uri, "detail": detail}
    assert f"file_id={uri}" in detail and f"stage={media}_preview" in detail
    assert f"error={type(error).__name__}" in detail
    if error_kind == "native":
        assert "errno=13" in detail and "winerror=5" in detail
    assert "private" not in str(built)
    (log,) = [record for record in caplog.records if record.exc_info and record.exc_info[1] is error]
    assert log.exc_info and log.exc_info[1] is error and private in str(log.exc_info[1])
    assert log.exc_text and private in log.exc_text
    if failed_log:
        assert detail.endswith(", diagnostic_sink_error=NotADirectoryError")
        assert diagnostic_sink.errors and all(item.errno == errno.ENOTDIR for item in diagnostic_sink.errors)
        assert any(str(diagnostic_sink.errors[0]) in note for note in error.__notes__)
        assert "diagnostic-log-secret" not in str(built)
    else:
        assert not diagnostic_sink.errors and "diagnostic_sink_error" not in detail
