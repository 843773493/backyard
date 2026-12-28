"""通过附件 owner 的冻结引用投影消息；不改写 canonical 正文。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from html import escape
from xml.etree.ElementTree import fromstring

from app.core.resource_uri import (
    file_uri_child,
    file_uri_root,
    parse_attachment_uri,
    parse_message_attachment_uri,
)


class RolloutAttachmentProjection:
    def __init__(
        self,
        attachment_ref_projector: Callable[[str, str, str], dict[str, str]] | None,
    ) -> None:
        self._attachment_ref_projector = attachment_ref_projector

    def project_message_attachments(self, session_id: str, thread_id: str, message: dict[str, object]) -> dict[str, object]:
        """投影附件 owner 冻结的引用和可用性，不改 canonical bytes/hash。"""
        data = message.get("data")
        if not isinstance(data, Mapping):
            return message
        updates = self.message_updates(session_id, thread_id, data)
        return {**message, "data": {**data, **updates}} if updates else message

    def message_updates(self, session_id: str, thread_id: str, data: Mapping[str, object]) -> dict[str, object]:
        """历史字典和本次 LangChain 消息共用映射。仅返回需要替换的字段。"""
        if self._attachment_ref_projector is None:
            return {}
        updates = {}
        mappings: dict[str, dict[str, str]] = {}
        for field in ("content", "response_metadata"):
            if field in data:
                value = self.project_attachment_payload(session_id, thread_id, data[field], mappings=mappings)
                if value is not data[field]:
                    updates[field] = value
        return updates

    def project_attachment_payload(
        self, session_id: str, thread_id: str, payload: object, *,
        mappings: dict[str, dict[str, str]] | None = None,
    ) -> object:
        """只投影 typed 附件坐标及系统生成的 block，用户原始正文不参与替换。"""
        if self._attachment_ref_projector is None:
            return payload
        cache = {} if mappings is None else mappings

        def project(file_id: str) -> dict[str, str]:
            if file_id not in cache:
                parsed = parse_message_attachment_uri(file_id)
                if parsed.attachment_id is None:
                    return {"file_id": file_id}
                reference = self._attachment_ref_projector(session_id, thread_id, file_id)
                parse_attachment_uri(reference["file_id"], require_file=True)
                directory_uri = reference.get("directory_uri")
                if directory_uri is not None and directory_uri != file_uri_root(reference["file_id"]):
                    raise ValueError("source-mismatch: 投影附件目录与文件身份不一致")
                cache[file_id] = reference
            return cache[file_id]

        if isinstance(payload, Mapping):
            if not ("attachments" in payload or "content" in payload or "attachment_blocks" in payload):
                return payload
            projected = dict(payload)
            if "attachments" in payload:
                attachments = payload["attachments"]
                if not isinstance(attachments, list):
                    raise TypeError("message attachments 必须是 typed list")
                mapped = []
                for attachment in attachments:
                    if not isinstance(attachment, Mapping) or not isinstance(attachment.get("file_id"), str):
                        raise TypeError("message attachment projection 必须使用 typed logical file_id")
                    parsed = parse_message_attachment_uri(attachment["file_id"])
                    if attachment.get("directory_uri") is not None and (
                        parsed.attachment_id is None or attachment["directory_uri"] != file_uri_root(attachment["file_id"])
                    ):
                        raise ValueError("source-mismatch: typed 附件目录与文件不一致")
                    mapped.append({**attachment, **project(attachment["file_id"])})
                projected["attachments"] = mapped
            for field in ("content", "attachment_blocks"):
                if field in payload:
                    projected[field] = self.project_attachment_payload(session_id, thread_id, payload[field], mappings=cache)
            return projected
        if not isinstance(payload, list):
            return payload
        blocks = None
        for index, block in enumerate(payload):
            metadata = block.get("metadata") if isinstance(block, Mapping) else None
            if not isinstance(metadata, Mapping) or metadata.get("origin") != "generated" or metadata.get("kind") not in {"attachment_manifest", "attachment_preview"}:
                continue
            file_id = metadata.get("file_id")
            if not isinstance(file_id, str):
                raise TypeError("generated attachment block 必须有 typed file_id")
            parsed = parse_message_attachment_uri(file_id)
            if metadata.get("schema_version") != 1 or metadata.get("path") != file_id:
                raise ValueError("source-mismatch: generated attachment block 缺少精确 logical reference")
            if "directory_uri" in metadata and (
                parsed.attachment_id is None or metadata["directory_uri"] != file_uri_root(file_id)
            ):
                raise ValueError("source-mismatch: generated attachment block 目录与文件不一致")
            reference = project(file_id)
            projected_block = {**block, "metadata": {**metadata, **reference, "path": reference["file_id"]}}
            if metadata["kind"] == "attachment_manifest":
                text = block.get("text")
                if not isinstance(text, str):
                    raise TypeError("generated attachment manifest 必须有 text")
                element = fromstring(text + "</attachment>")
                if element.tag != "attachment" or element.attrib.get("id") != file_id or element.attrib.get("path") != file_id:
                    raise ValueError("source-mismatch: attachment manifest 与 metadata 不一致")
                original_attributes = dict(element.attrib)
                directory_uri = reference.get("directory_uri")
                if "directory_uri" in element.attrib:
                    if parsed.attachment_id is None:
                        raise ValueError("source-mismatch: 普通文件不能声明受管附件目录")
                    source_directory = file_uri_root(file_id)
                    if (element.attrib["directory_uri"] != source_directory
                            or element.attrib.get("output_directory") != file_uri_child(source_directory, "derived")):
                        raise ValueError("source-mismatch: attachment manifest 目录与文件不一致")
                elif "output_directory" in element.attrib:
                    raise ValueError("source-mismatch: attachment manifest 输出缺少目录身份")
                if directory_uri is not None:
                    element.attrib.update(directory_uri=directory_uri, output_directory=file_uri_child(directory_uri, "derived"))
                element.attrib.update(id=reference["file_id"], path=reference["file_id"])
                if element.attrib != original_attributes:
                    attributes = " ".join(f'{key}="{escape(value, quote=True)}"' for key, value in element.attrib.items())
                    projected_block["text"] = f"<attachment {attributes}>"
            if blocks is None:
                blocks = list(payload)
            blocks[index] = projected_block
        return payload if blocks is None else blocks
