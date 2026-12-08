"""为文件发布 owner 的测试提供已完成上游分片的固定样本。"""

from uuid import uuid4

from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileMutationIntentDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import WorkspaceUploadStart
from app.services.infrastructure.file_transfers.up2k import wire_chunk_hash
from app.services.infrastructure.workspace_service import WorkspaceService


async def deliver_upload(
    service: WorkspaceService,
    *,
    directory_path: str,
    intent: WorkspaceFileMutationIntentDTO,
    entries: list[tuple[str, bytes]],
):
    """模拟上游交付的单分片文件，仍走实际接收登记、内容核实、队列和发布。"""
    receiver = service.file_operations.upload_receiver
    manifest = WorkspaceUploadStart(
        intent=intent,
        client_id=intent.client_operation_id,
        files=[{"path": path, "size": len(data), "hashes": [wire_chunk_hash(data)]}
               for path, data in entries],
    )
    receipt = await receiver.begin(directory_path, intent.directory_key.scope, manifest, "local")
    operation_id = receipt.operation_id
    async with receiver.lock(operation_id):
        record = receiver.get(operation_id, "local")
        receiver.claim(record, manifest.files, "local")
        for index, (_, data) in enumerate(entries):
            record = receiver.get(operation_id, "local")
            part = receiver.part(record, index)
            part.directory.mkdir(parents=True)
            part.path.write_bytes(data)
            receiver._update_progress(record, index, None, [])
        return await receiver.ready(receiver.get(operation_id, "local"), "local", "req-test-verified-part-" + uuid4().hex)
