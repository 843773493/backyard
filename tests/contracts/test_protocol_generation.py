from backyard.gateway.v2 import public_pb2 as gateway_pb2
from backyard.workspace.v2 import (
    derived_execution_pb2,
    job_pb2,
    public_pb2,
)
from google.protobuf import descriptor_pb2


def test_current_job_and_pending_request_owner_fields_keep_distinct_wire_tags() -> None:
    for message_type in (job_pb2.Job, public_pb2.JobDTO):
        field = message_type.DESCRIPTOR.fields_by_name["thread_id"]
        assert field.number == 14
        value = message_type(job_id="job_fixture", thread_id="thr_fixture")
        decoded = message_type.FromString(value.SerializeToString())
        assert decoded.thread_id == "thr_fixture"
    fields = public_pb2.PendingRequestDTO.DESCRIPTOR.fields_by_name
    assert fields["thread_id"].number == 19
    assert fields["turn_id"].number == 20
    assert fields["execution_binding"].number == 21
    pending = public_pb2.PendingRequestDTO(thread_id="thr_fixture")
    assert not pending.HasField("turn_id")
    pending.turn_id = "turn_fixture"
    decoded = public_pb2.PendingRequestDTO.FromString(pending.SerializeToString())
    assert decoded.HasField("turn_id") and decoded.turn_id == "turn_fixture"


def test_message_owner_survives_public_binding_round_trip() -> None:
    for message_type, tag in ((public_pb2.MessageDTO, 9),):
        assert message_type.DESCRIPTOR.fields_by_name["thread_id"].number == tag
        value = message_type(session_id="ses_owner", thread_id="thr_child")
        decoded = message_type.FromString(value.SerializeToString())
        assert decoded.session_id == "ses_owner"
        assert decoded.thread_id == "thr_child"


def test_resource_navigation_wire_keeps_bounded_request_and_lightweight_nodes() -> None:
    request_fields = public_pb2.ResourceNavigationRequest.DESCRIPTOR.fields_by_name
    assert {name: field.number for name, field in request_fields.items()} == {
        "uri": 1, "operation": 2, "query": 3, "limit": 4, "max_bytes": 5,
        "cursor": 6, "timeout_ms": 7, "scan_limit": 8, "max_response_bytes": 9,
        "read_format": 10, "line_offset": 11, "max_lines": 12,
        "search_mode": 13, "file_glob": 14, "max_snippet_bytes": 15, "search_options": 16,
        "read_rules": 17, "response_envelope_bytes": 18, "response_uri_prefix_bytes": 19,
    }
    request = public_pb2.ResourceNavigationRequest(
        uri="backyard://workspace/ws-1/resources/files/root", operation="search",
        query="中文 文档", search_mode="fuzzy", limit=7, max_bytes=1024,
        cursor="opaque-cursor", timeout_ms=1500, scan_limit=200, max_response_bytes=8192,
    )
    decoded_request = type(request).FromString(request.SerializeToString())
    assert decoded_request == request and decoded_request.HasField("query") and decoded_request.HasField("cursor")
    assert not type(request)().HasField("query")
    request.query = ""
    assert type(request).FromString(request.SerializeToString()).HasField("query")

    node_fields = public_pb2.ResourceNavigationNodeDTO.DESCRIPTOR.fields_by_name
    assert {name: field.number for name, field in node_fields.items()} == {
        "uri": 1, "resource_shape": 2, "operations": 3, "child_path": 4, "stat": 5, "canonical_uri": 6,
    }
    root = public_pb2.ResourceNavigationNodeDTO(
        uri=decoded_request.uri, resource_shape="directory",
        operations=["describe", "list", "search"], child_path="file_segments",
    )
    decoded_root = type(root).FromString(root.SerializeToString())
    assert decoded_root == root and decoded_root.HasField("child_path")
    assert not decoded_root.HasField("canonical_uri")
    assert not decoded_root.HasField("stat")
    described_root = public_pb2.ResourceNavigationNodeDTO()
    described_root.CopyFrom(root)
    described_root.stat.CopyFrom(public_pb2.ResourceNavigationStatDTO(
        size=4096, modified_at_ms=1700000000123.25, changed_at_ms=1700000000456.5,
    ))
    decoded_described = type(root).FromString(described_root.SerializeToString())
    assert decoded_described.HasField("stat") and decoded_described == described_root
    file = public_pb2.ResourceNavigationNodeDTO(
        uri=root.uri + "/SKILL.md", resource_shape="file", operations=["describe", "read"],
    )
    decoded_file = type(file).FromString(file.SerializeToString())
    assert decoded_file == file and not decoded_file.HasField("child_path")
    file.canonical_uri = root.uri + "/Skill.md"
    canonical_file = type(file).FromString(file.SerializeToString())
    assert canonical_file.HasField("canonical_uri") and canonical_file.canonical_uri == root.uri + "/Skill.md"

    result_fields = public_pb2.ResourceNavigationResultDTO.DESCRIPTOR.fields_by_name
    assert {name: field.number for name, field in result_fields.items()} == {
        "node": 1, "entries": 2, "content": 3, "truncated": 4,
        "next_cursor": 5, "truncation_reason": 6, "view": 7,
        "content_encoding": 8, "media_type": 9, "mime_type": 10, "line_offset": 11,
        "matches": 12, "contexts": 14, "coverage": 15, "counts": 16,
        "skip_counts": 17, "skip_examples": 18, "effective_depth": 19,
    }
    listing = public_pb2.ResourceNavigationResultDTO(node=root, entries=[file], truncated=True,
        next_cursor="opaque-next", truncation_reason="entry_limit", view="live")
    decoded_listing = type(listing).FromString(listing.SerializeToString())
    assert decoded_listing == listing and not decoded_listing.HasField("content")
    read = public_pb2.ResourceNavigationResultDTO(node=file, content="多层正文 Ω\n")
    decoded_read = type(read).FromString(read.SerializeToString())
    assert decoded_read == read and decoded_read.HasField("content")
    read.content = ""
    assert type(read).FromString(read.SerializeToString()).HasField("content")


def test_public_wire_reserves_retired_field_names_and_numbers() -> None:
    for message_type, field_name, number in (
        (public_pb2.SessionInformationSnapshotDTO, "storage_path", 7),
        (public_pb2.LLMRequestLogRecordDTO, "file_path", 5),
        (public_pb2.RuntimeInfoDTO, "storage", 9),
        (public_pb2.RuntimeStatusDTO, "storage", 9),
        (public_pb2.SessionInformationWorkspaceDTO, "root_path", 3),
        (public_pb2.WorkspaceDTO, "root_path", 2),
        (public_pb2.WorkspaceContextDTO, "root_path", 2),
        (derived_execution_pb2.DerivedItemReferenceDTO, "content_hash", 4),
        (public_pb2.TurnMessageReferenceDTO, "content_hash", 2),
        (public_pb2.ContextContentReferenceDTO, "content_hash", 8),
        (public_pb2.ThreadItemLocationDTO, "content_hash", 8),
    ):
        descriptor = message_type.DESCRIPTOR
        assert field_name not in descriptor.fields_by_name
        shape = descriptor_pb2.DescriptorProto()
        descriptor.CopyToProto(shape)
        assert field_name in shape.reserved_name
        assert any(span.start <= number < span.end for span in shape.reserved_range)


def test_item_reference_wire_preserves_sequence_and_optional_context_presence() -> None:
    assert not public_pb2.ContextContentReferenceDTO(kind="item").HasField("item_sequence")
    for message_type, tag in (
        (derived_execution_pb2.DerivedItemReferenceDTO, 5),
        (public_pb2.TurnMessageReferenceDTO, 6),
        (public_pb2.ContextContentReferenceDTO, 9),
    ):
        assert message_type.DESCRIPTOR.fields_by_name["item_sequence"].number == tag
        value = message_type(item_id="item", item_sequence=2**32 + 1)
        assert message_type.FromString(value.SerializeToString()).item_sequence == 2**32 + 1


def test_communication_wire_uses_one_destination_for_existing_resource_and_fork_targets() -> None:
    descriptor = public_pb2.CommunicationGatewayRequest.DESCRIPTOR
    assert descriptor.fields_by_name["target"].number == 2
    assert descriptor.fields_by_name["resource_target"].number == 4
    assert descriptor.fields_by_name["fork_target"].number == 5
    assert descriptor.fields_by_name["navigation_target"].number == 6
    assert descriptor.fields_by_name["mutation_target"].number == 7
    assert {field.name for field in descriptor.oneofs_by_name["destination"].fields} == {
        "target", "resource_target", "fork_target", "navigation_target", "mutation_target",
    }
    value = public_pb2.CommunicationGatewayRequest(operation="read")
    value.target.gateway_id = "gateway-existing"
    value.target.thread_id = "thread-existing"
    assert value.WhichOneof("destination") == "target"
    decoded_target = public_pb2.CommunicationGatewayRequest.FromString(value.SerializeToString())
    assert decoded_target.WhichOneof("destination") == "target"
    assert decoded_target.target.gateway_id == "gateway-existing"
    assert decoded_target.target.thread_id == "thread-existing"

    value.resource_target.gateway_id = "gateway-resource"
    value.resource_target.resource_identity = "resource"
    value.resource_target.uri = "backyard://resources/resource"
    value.resource_target.scope = "workspace"
    assert value.WhichOneof("destination") == "resource_target"
    assert not value.HasField("target")
    decoded_resource = public_pb2.CommunicationGatewayRequest.FromString(value.SerializeToString())
    assert decoded_resource.WhichOneof("destination") == "resource_target"
    assert decoded_resource.resource_target.gateway_id == "gateway-resource"
    assert decoded_resource.resource_target.resource_identity == "resource"
    assert decoded_resource.resource_target.uri == "backyard://resources/resource"
    assert decoded_resource.resource_target.scope == "workspace"

    value.fork_target.gateway_id = "gateway-fork"
    value.fork_target.uri = "backyard://forks/fork_123/source"
    value.fork_target.fork_role = "source"
    assert value.WhichOneof("destination") == "fork_target"
    assert not value.HasField("target")
    assert not value.HasField("resource_target")
    decoded = public_pb2.CommunicationGatewayRequest.FromString(value.SerializeToString())
    assert decoded.WhichOneof("destination") == "fork_target"
    assert decoded.fork_target.gateway_id == "gateway-fork"
    assert decoded.fork_target.uri == "backyard://forks/fork_123/source"
    assert decoded.fork_target.fork_role == "source"
    assert not decoded.HasField("target")
    assert not decoded.HasField("resource_target")

    value.navigation_target.gateway_id = "gateway-navigation"
    value.navigation_target.uri = "backyard://workspace/ws-1/resources/files/root"
    navigation = public_pb2.CommunicationGatewayRequest.FromString(value.SerializeToString())
    assert navigation.WhichOneof("destination") == "navigation_target"
    assert not navigation.HasField("fork_target")
    assert navigation.navigation_target.gateway_id == "gateway-navigation"
    assert navigation.navigation_target.uri == value.navigation_target.uri


def test_gateway_v2_keeps_uuid_scoped_by_complete_owner() -> None:
    workspace_id = "00000000-0000-4000-8000-000000000001"
    owners = [
        gateway_pb2.GatewaySearchWorkspaceOwnerDTO(gateway_id=gateway_id, workspace_id=workspace_id)
        for gateway_id in ("gateway-a", "gateway-b")
    ]
    value = gateway_pb2.GatewayWorkspaceListDTO(
        active_workspace=owners[1],
        items=[gateway_pb2.GatewayWorkspaceDTO(
            gateway_id=owner.gateway_id, workspace_id=owner.workspace_id,
            parent_workspace=owners[0] if index else None,
            remote_gateways=[
                gateway_pb2.GatewayRemoteConnectionSummaryDTO(gateway_connection_id=connection_id, gateway_id=owner.gateway_id)
                for connection_id in ("connection-first", "connection-second")
            ],
        ) for index, owner in enumerate(owners)],
    )
    decoded = type(value).FromString(value.SerializeToString())
    assert decoded.DESCRIPTOR.file.package == "backyard.gateway.v2"
    assert [item.workspace_id for item in decoded.items] == [workspace_id, workspace_id]
    assert [item.gateway_id for item in decoded.items] == ["gateway-a", "gateway-b"]
    assert decoded.active_workspace == owners[1]
    assert decoded.items[1].parent_workspace == owners[0]
    assert [remote.gateway_connection_id for remote in decoded.items[1].remote_gateways] == [
        "connection-first", "connection-second",
    ]
    reorder = gateway_pb2.ReorderGatewayWorkspacesRequest(workspaces=list(reversed(owners)))
    assert type(reorder).FromString(reorder.SerializeToString()).workspaces == list(reversed(owners))
    for message_type, removed_names in (
        (gateway_pb2.GatewayWorkspaceDTO, {"backend_workspace_id", "parent_workspace_id", "remote"}),
        (gateway_pb2.GatewayWorkspaceListDTO, {"active_workspace_id"}),
        (gateway_pb2.ReorderGatewayWorkspacesRequest, {"workspace_ids"}),
        (gateway_pb2.FederationWorkspaceDTO, {"backend_workspace_id"}),
    ):
        descriptor = descriptor_pb2.DescriptorProto()
        message_type.DESCRIPTOR.CopyToProto(descriptor)
        assert removed_names <= set(descriptor.reserved_name)
        assert not removed_names.intersection(message_type.DESCRIPTOR.fields_by_name)


def test_gateway_complete_backend_group_request_and_results_preserve_wire_contract() -> None:
    request = gateway_pb2.GatewayRuntimeGroupRequest(
        expected_backend_generation="generation-current",
        expected_workspace_ids=["gateway-a", "gateway-b"],
        desired_workspace_ids=gateway_pb2.GatewayRuntimeDesiredWorkspaceSet(workspace_ids=["gateway-a", "gateway-c"]),
    )
    fields = request.DESCRIPTOR.fields_by_name
    assert {name: field.number for name, field in fields.items()} == {
        "expected_backend_generation": 1, "expected_workspace_ids": 2, "desired_workspace_ids": 4,
    }
    decoded = type(request).FromString(request.SerializeToString())
    assert decoded.HasField("expected_backend_generation")
    assert decoded.expected_backend_generation == "generation-current"
    assert list(decoded.expected_workspace_ids) == ["gateway-a", "gateway-b"]
    assert decoded.HasField("desired_workspace_ids")
    assert list(decoded.desired_workspace_ids.workspace_ids) == ["gateway-a", "gateway-c"]
    omitted = gateway_pb2.GatewayRuntimeGroupRequest()
    assert not omitted.HasField("desired_workspace_ids")
    explicit_empty = gateway_pb2.GatewayRuntimeGroupRequest(
        expected_backend_generation="generation-current", expected_workspace_ids=["gateway-a"],
        desired_workspace_ids=gateway_pb2.GatewayRuntimeDesiredWorkspaceSet(),
    )
    empty_roundtrip = type(explicit_empty).FromString(explicit_empty.SerializeToString())
    assert empty_roundtrip.HasField("desired_workspace_ids")
    assert list(empty_roundtrip.desired_workspace_ids.workspace_ids) == []
    assert not gateway_pb2.GatewayRuntimeGroupRequest().HasField("expected_backend_generation")
    blocker = gateway_pb2.GatewayRuntimeBlockerDTO(
        workspace_id="gateway-b", kind="proxy_stream", resource_id="route-b", status="active",
    )
    assert blocker.DESCRIPTOR.fields_by_name["workspace_id"].number == 6
    assert type(blocker).FromString(blocker.SerializeToString()).workspace_id == "gateway-b"
    for message_type, generation_tag, affected_tag in (
        (gateway_pb2.GatewayRuntimeRestartResultDTO, 6, 7),
        (gateway_pb2.GatewayRuntimeStateResultDTO, 5, 6),
        (gateway_pb2.GatewayWorkspaceDTO, 19, 20),
        (gateway_pb2.FederationWorkspaceDTO, 8, 9),
    ):
        fields = message_type.DESCRIPTOR.fields_by_name
        assert fields["backend_generation"].number == generation_tag
        assert fields["affected_workspace_ids"].number == affected_tag
        value = message_type(
            backend_generation="generation-current", affected_workspace_ids=["gateway-a", "gateway-b"],
        )
        decoded = message_type.FromString(value.SerializeToString())
        assert decoded.HasField("backend_generation")
        assert decoded.backend_generation == "generation-current"
        assert list(decoded.affected_workspace_ids) == ["gateway-a", "gateway-b"]
        assert not message_type().HasField("backend_generation")
    restarted = gateway_pb2.GatewayRuntimeRestartResultDTO(
        status="blocked", backend_generation="generation-current",
        affected_workspace_ids=["gateway-a", "gateway-b"], blockers=[blocker],
    )
    decoded_result = type(restarted).FromString(restarted.SerializeToString())
    assert decoded_result.status == "blocked"
    assert decoded_result.blockers[0].workspace_id == "gateway-b"


def test_text_mutation_wire_binds_one_command_and_preserves_unknown_observations():
    request = public_pb2.TextMutationRequest(timeout_ms=2700, max_response_bytes=65536)
    request.create.target = "backyard://workspace/ws/resources/files/root/new.txt"
    request.create.content = "你好\r\n"
    request.edit.target = "backyard://workspace/ws/resources/files/root/existing.txt"
    request.edit.old_string = "old"
    request.edit.new_string = "new"
    decoded = public_pb2.TextMutationRequest.FromString(request.SerializeToString())
    assert decoded.WhichOneof("command") == "edit" and not decoded.HasField("create")
    assert decoded.edit.new_string == "new" and decoded.timeout_ms == 2700
    response = public_pb2.TextMutationTransferDTO()
    response.receipt.status, response.receipt.effect = "error", "unknown"
    file = response.receipt.files.add(path=decoded.edit.target, state="unknown")
    assert not file.HasField("exists") and not file.HasField("intended_version")
    parsed = public_pb2.TextMutationTransferDTO.FromString(response.SerializeToString())
    assert parsed.receipt.effect == "unknown" and parsed.receipt.files[0] == file
    shape = descriptor_pb2.DescriptorProto()
    parsed.DESCRIPTOR.CopyToProto(shape)
    assert "snapshots" in shape.reserved_name
    assert any(span.start <= 2 < span.end for span in shape.reserved_range)


def test_fork_transfer_uses_only_frozen_file_coordinates() -> None:
    descriptor = public_pb2.SessionForkTransferRequest.DESCRIPTOR
    assert "blob_id" not in descriptor.fields_by_name
    assert descriptor.fields_by_name["file_name"].number == 7
    proto = descriptor_pb2.DescriptorProto()
    descriptor.CopyToProto(proto)
    assert "blob_id" in proto.reserved_name
    assert any(span.start <= 11 < span.end for span in proto.reserved_range)
