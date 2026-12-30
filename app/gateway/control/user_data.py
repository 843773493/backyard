"""本机用户数据管理、逐项预览与交接。差异只存在于当前请求。"""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, replace

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import HTTPException, Request

from app.core.key_lock_pool import KeyLockPool
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.hashing import sha256_jcs
from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.control.gateway_state.user_data_writes import (
    UserDataWrite,
    UserDataWrites,
)
from app.gateway.runtime.user_files import GatewayUserFiles, UserFileConflict
from app.gateway.server.management_routes import (
    check_management_route,
    management_gateway_route,
)
from app.gateway.user_data import (
    GatewayUserData,
    UserDataBinding,
    UserDataDisabled,
    UserDataUnavailable,
)
from app.schemas.gateway.user_data import (
    GatewayUserDataFileDTO,
    GatewayUserDataFileSaveRequest,
    GatewayUserDataFilesDTO,
    GatewayUserDataImportConfirmRequest,
    GatewayUserDataImportItemDTO,
    GatewayUserDataImportPreviewDTO,
    GatewayUserDataImportResultDTO,
    Resource,
)
from app.schemas.internal_v2.agent_memory import MemoryMutation, MemoryWriteReceipt
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.agent_memory.store import AgentMemoryStore

OWN_FILES = "/api/gateway/user-data/owned-files"
MEMORY_WRITES = "/api/gateway/agent-memory/writes/"


def _unknown(operation_id: str) -> GatewayUserDataImportResultDTO:
    return GatewayUserDataImportResultDTO(operation_id=operation_id, state="unknown", reason="尚未取得原目标回执，请核验，勿重复提交")


def _conflict(operation_id: str) -> GatewayUserDataImportResultDTO:
    return GatewayUserDataImportResultDTO(operation_id=operation_id, state="conflict", reason="来源、目标或权限已变化，请重新预览")


class GatewayUserDataManagement:
    def __init__(self, gateway_id: str, selection: GatewayUserData, memory: AgentMemoryStore,
                 files: GatewayUserFiles, writes: UserDataWrites) -> None:
        self.gateway_id = gateway_id
        self.selection = selection
        self.memory = memory
        self.files = files
        self.writes = writes
        self.locks = KeyLockPool()

    async def owned_files(self, kind: Resource, name: str | None = None) -> GatewayUserDataFilesDTO:
        if kind == "memory":
            view = await run_sync_shielded(self.memory.read_view)
            files = [GatewayUserDataFileDTO(name=item.memory_id, text=item.text, revision=str(item.version),
                          writable=False, reason="请在个人记忆管理中更正或撤回") for item in view.entries]
        else:
            files = await run_sync_shielded(self.files.files, kind, name)
        return GatewayUserDataFilesDTO(gateway_id=self.gateway_id, target_gateway_id=self.gateway_id, kind=kind, files=files)

    async def publish(self, request: Request, actor: str, payload: GatewayUserDataFileSaveRequest, authorize: Callable[[], None]) -> GatewayUserDataImportResultDTO:
        op = payload.operation_id
        write = UserDataWrite(payload.kind, self.gateway_id, None, None, sha256_jcs(payload.model_dump()))
        async with self.locks.lock_for(f"{payload.kind}/{payload.name}"):
            authorize()
            if not self.writes.begin(actor, op, write):
                prior = self.writes.lookup(actor, op)
                if prior is None or prior.input_revision != write.input_revision:
                    return _conflict(op)
                return prior.result or _unknown(op)
            try:
                await run_sync_shielded(self.files.write, payload, authorize)
            except (UserFileConflict, FileExistsError, UserDataDisabled, UserDataUnavailable):
                result = _conflict(op)
            except HTTPException:
                self.writes.finish(actor, _conflict(op))
                raise
            except (PermissionError, ValueError):
                result = GatewayUserDataImportResultDTO(operation_id=op, state="failed", reason="请核对写权限、文件大小或 Skill 名称与描述")
            else:
                result = GatewayUserDataImportResultDTO(operation_id=op, state="committed", target_id=payload.name)
            self.writes.finish(actor, result)
            if result.state == "committed" and payload.kind == "skills":
                request.app.state.skill_source_owner.publish_user_files()
            return result


class UserDataRequest:
    """每次操作绑定其入口身份。远端管理不借用工作区、观察或只读发现凭据。"""

    def __init__(self, request: Request, auth: GatewayAuthContext) -> None:
        self.request = request
        self.auth = auth
        self.owner: GatewayUserDataManagement = request.app.state.user_data_management
        self.actor = "out/" + (auth.peer_gateway_id or self.owner.gateway_id)
        self.registry = request.app.state.registry

    def authorize(self) -> None:
        headers = self.request.headers
        current = verify_gateway_access(headers.get("X-Local-Token"), headers.get("X-Backyard-Federation-Token"))
        if current != self.auth:
            raise HTTPException(403, "用户数据请求身份已变化")

    def _resolve(self, kind: Resource) -> UserDataBinding:
        self.authorize()
        try:
            binding = self.owner.selection.resolve(kind)
        except UserDataUnavailable as error:
            raise HTTPException(503, "用户数据来源当前不可用，请检查连接") from error
        if self.auth.kind == "federation" and binding.connection_id is not None:
            raise HTTPException(403, "此管理请求未获第三端中继授权")
        return binding

    def _check(self, kind: Resource, binding: UserDataBinding) -> None:
        if self._resolve(kind) != binding:
            raise HTTPException(409, "有效来源已切换，请重新预览")

    async def _remote(self, route: UserDataBinding | UserDataWrite, path: str, *,
                      payload: dict | None = None, params: dict | None = None) -> dict:
        gateway_id = route.gateway_id if isinstance(route, UserDataBinding) else route.target_gateway_id
        if isinstance(route, UserDataWrite) and route.connection_id is not None:
            self.registry.require_connection_access(route.connection_id, expected_registration_id=route.registration_id)
        with ExitStack() as references:
            remote = await management_gateway_route(
                references,
                self.request,
                gateway_id=gateway_id,
                gateway_connection_id=route.connection_id,
                auth=self.auth,
            )
            if remote is None:
                raise LookupError("原登记已失效")
            async with remote.response_budget():
                response = await self.request.app.state.http_client.request(
                    "GET" if payload is None else "POST", remote.base_url + path, headers=remote.headers,
                    params=params, json=payload, timeout=15,
                )
            check_management_route(self.request, remote)
            self.authorize()
            if response.status_code in (401, 403):
                raise HTTPException(403, "目标已拒绝访问，请核对授权")
            if response.status_code == 409 and path == OWN_FILES and payload is None:
                raise UserFileConflict("目标文件无法稳定读取")
            response.raise_for_status()
            envelope = APIResponse[dict].model_validate_json(response.content)
            identity = get_request_id(self.request)
            if response.headers.get("X-Request-ID") != identity or envelope.request_id != identity or envelope.code or envelope.data is None:
                raise ValueError("用户数据响应身份不一致")
            return envelope.data

    async def _target(self, kind: Resource, binding: UserDataBinding, name: str | None = None) -> GatewayUserDataFilesDTO:
        if binding.connection_id is None:
            result = await self.owner.owned_files(kind, name)
        else:
            params = {"kind": kind}
            if name is not None:
                params["name"] = name
            result = GatewayUserDataFilesDTO.model_validate(await self._remote(binding, OWN_FILES, params=params))
            if result.gateway_id != binding.gateway_id or result.target_gateway_id != binding.gateway_id or result.kind != kind:
                raise HTTPException(502, "用户文件响应归属不符")
        self._check(kind, binding)
        if name is not None and [item.name for item in result.files] != [name]:
            raise HTTPException(502, "用户文件版本与请求不匹配")
        return result

    def _revision(self, binding: UserDataBinding, kind: Resource, file: GatewayUserDataFileDTO) -> str:
        return sha256_jcs([self.actor, asdict(binding), kind, file.name, file.revision])

    async def files(self, kind: Resource) -> GatewayUserDataFilesDTO:
        binding = self._resolve(kind)
        data = await self._target(kind, binding)
        if kind != "memory":
            self.owner.selection.publish_file_access(kind, binding, writable=any(file.writable for file in data.files))
        return GatewayUserDataFilesDTO(gateway_id=self.owner.gateway_id, target_gateway_id=binding.gateway_id, kind=kind,
                     files=[file.model_copy(update={"revision": self._revision(binding, kind, file)}) for file in data.files])

    async def receipt(self, operation_id: str) -> GatewayUserDataImportResultDTO:
        self.authorize()
        entry = self.owner.writes.lookup(self.actor, operation_id)
        if entry is None:
            return _unknown(operation_id)
        if entry.connection_id is not None and self.auth.kind == "federation":
            raise HTTPException(403, "此管理请求未获第三端中继授权")
        if entry.result is not None:
            return entry.result
        if entry.connection_id is None:
            return _unknown(operation_id)
        return await self._exchange(operation_id, entry)

    async def _exchange(
        self, operation_id: str, entry: UserDataWrite,
        payload: GatewayUserDataFileSaveRequest | MemoryMutation | None = None,
    ) -> GatewayUserDataImportResultDTO:
        # 只有首次抢占成功才带正文。其余请求始终沿同一登记按原操作查询。
        try:
            if entry.kind == "memory":
                data = await self._remote(
                    entry, MEMORY_WRITES + operation_id, payload=payload.model_dump(exclude_none=True) if payload else None,
                )
                receipt = MemoryWriteReceipt.model_validate(data)
                result = GatewayUserDataImportResultDTO(operation_id=operation_id, state=receipt.status, target_id=receipt.memory_id)
            else:
                path = OWN_FILES if payload else OWN_FILES + "/" + operation_id
                data = await self._remote(entry, path, payload=payload.model_dump() if payload else None)
                result = GatewayUserDataImportResultDTO.model_validate(data)
                if result.operation_id != operation_id:
                    return _unknown(operation_id)
        except (httpx.HTTPError, LookupError, PermissionError, ValueError):
            return _unknown(operation_id)
        self.owner.writes.finish(self.actor, result)
        return result

    async def _submit(self, binding: UserDataBinding, operation_id: str, payload: GatewayUserDataFileSaveRequest | MemoryMutation) -> GatewayUserDataImportResultDTO:
        kind: Resource = "memory" if isinstance(payload, MemoryMutation) else payload.kind
        self._check(kind, binding)
        if binding.connection_id is None:
            if not isinstance(payload, GatewayUserDataFileSaveRequest):
                raise HTTPException(409, "不允许导入到本机")
            return await self.owner.publish(self.request, self.actor, payload, lambda: self._check(kind, binding))
        registration_id = self.registry.connection_registration_id(binding.connection_id)
        entry = UserDataWrite(kind, binding.gateway_id, binding.connection_id, registration_id, sha256_jcs(payload.model_dump()))
        if not self.owner.writes.begin(self.actor, operation_id, entry):
            previous = self.owner.writes.lookup(self.actor, operation_id)
            if previous is None or replace(previous, result=None) != entry:
                return _conflict(operation_id)
            return await self.receipt(operation_id)
        return await self._exchange(operation_id, entry, payload)

    async def save(self, payload: GatewayUserDataFileSaveRequest) -> GatewayUserDataImportResultDTO:
        binding = self._resolve(payload.kind)
        file, = (await self._target(payload.kind, binding, payload.name)).files
        if not file.writable or self._revision(binding, payload.kind, file) != payload.revision:
            return _conflict(payload.operation_id)
        return await self._submit(binding, payload.operation_id, payload.model_copy(update={"revision": file.revision}))

    async def _sources(self, kind: Resource, name: str | None = None) -> list[GatewayUserDataFileDTO]:
        if kind == "memory":
            rows = await run_sync_shielded(self.owner.memory.personal_import_entries, name)
            return [GatewayUserDataFileDTO(name=memory_id, revision=str(version), text=text, writable=False,
                         reason="历史派生记忆不能独立导入" if text is None else None)
                    for memory_id, text, version in rows]
        return [file for file in (await self.owner.owned_files(kind, name)).files if file.text is not None or file.reason]

    def _operation(self, binding: UserDataBinding, kind: Resource, source: GatewayUserDataFileDTO) -> str:
        # 同一手工条目创建一次。不能因重开、重连或正文更正重置待核验的分配身份。
        identity = [self.owner.gateway_id, binding.gateway_id, kind, source.name]
        if kind != "memory":
            identity.append(source.revision)
        op = "import_" + sha256_jcs(identity).split(":")[-1]
        # 仅明确未写入的失败可由新预览重新确认，原回执仍可按原号查验。
        while (entry := self.owner.writes.lookup(self.actor, op)) is not None and entry.result is not None:
            if entry.result.state not in {"failed", "conflict"}:
                break
            op = "import_" + sha256_jcs(op).split(":")[-1]
        return op

    async def _item(self, kind: Resource, binding: UserDataBinding, source: GatewayUserDataFileDTO) -> tuple[GatewayUserDataImportItemDTO, GatewayUserDataFileDTO | None]:
        op = self._operation(binding, kind, source)
        item = GatewayUserDataImportItemDTO(operation_id=op, kind=kind, name=source.name, source_text=source.text,
                    target_text=None, preview_token=None, state="excluded", reason=source.reason)
        if source.text is None:
            return item, None
        if self.owner.writes.lookup(self.actor, op) is not None:
            prior = await self.receipt(op)
            if prior.state in {"committed", "unknown"}:
                return item.model_copy(update={"state": prior.state, "reason": prior.reason}), None
        target = None
        if kind != "memory":
            try:
                target, = (await self._target(kind, binding, source.name)).files
            except UserFileConflict:
                return item.model_copy(update={"reason": "目标文件无法稳定读取，请检查路径及链接"}), None
            item = item.model_copy(update={"target_text": target.text})
            if not target.writable:
                return item.model_copy(update={"state": "readonly", "reason": target.reason}), target
            if target.text == source.text:
                return item.model_copy(update={"state": "unchanged", "reason": "目标已有相同内容"}), target
        digest = sha256_jcs([self.actor, op, asdict(binding), source.revision, target.revision if target else None])
        token = f"{kind}:{source.name}:{digest}"
        return item.model_copy(update={
            "preview_token": token, "reason": None,
            "state": "conflict" if target and target.text is not None else "create",
        }), target

    async def preview(self) -> GatewayUserDataImportPreviewDTO:
        bindings: dict[Resource, UserDataBinding] = {}
        items = []
        for kind in ("memory", "skills", "instructions"):
            try:
                binding = self._resolve(kind)
            except UserDataDisabled:
                continue
            if binding.connection_id is None:
                raise HTTPException(409, "请先选择远端用户数据来源")
            bindings[kind] = binding
            sources = await self._sources(kind)
            if kind == "memory" and sources:
                # 读取管理资格，不上传记忆正文。已发操作的回执只按原登记查询。
                await self._target(kind, binding)
            for source in sources:
                item, _ = await self._item(kind, binding, source)
                items.append(item)
        if not bindings:
            raise HTTPException(409, "请先启用一类用户数据")
        for kind, binding in bindings.items():
            self._check(kind, binding)
        route = next(iter(bindings.values()))
        assert route.connection_id is not None
        return GatewayUserDataImportPreviewDTO(gateway_id=self.owner.gateway_id, target_gateway_id=route.gateway_id,
                       connection_id=route.connection_id, items=items)

    async def confirm(self, confirmation: GatewayUserDataImportConfirmRequest) -> GatewayUserDataImportResultDTO:
        op = confirmation.operation_id
        if self.owner.writes.lookup(self.actor, op) is not None:
            return await self.receipt(op)
        kind, _, remainder = confirmation.preview_token.partition(":")
        name, _, _ = remainder.partition(":")
        if kind not in ("memory", "skills", "instructions") or not name:
            return _conflict(op)
        try:
            binding = self._resolve(kind)
            if binding.connection_id is None:
                return _conflict(op)
            sources = await self._sources(kind, name)
            if not sources or self._operation(binding, kind, sources[0]) != op:
                return _conflict(op)
            source, = sources
            item, target = await self._item(kind, binding, source)
            if item.state in {"committed", "unknown"}:
                return await self.receipt(op)
            if item.operation_id != op or item.preview_token != confirmation.preview_token or source.text is None:
                return _conflict(op)
            if item.state == "conflict" and not confirmation.replace:
                return GatewayUserDataImportResultDTO(operation_id=op, state="skipped", reason="替换同名文件需要单独确认")
            if (item.state == "conflict") != confirmation.replace:
                return _conflict(op)
            if kind == "memory":
                # 记忆创建没有目标文件基线，先通过原回执入口核验此刻的访问权，再交接正文。
                prior = MemoryWriteReceipt.model_validate(await self._remote(binding, MEMORY_WRITES + op))
                if prior.status == "committed":
                    return await self.receipt(op)
            # 等待目标期间，源文件或记忆可能已变化。只发送最后核验通过的那份内容。
            if await self._sources(kind, name) != sources:
                return _conflict(op)
        except (UserFileConflict, UserDataDisabled):
            return _conflict(op)
        if kind == "memory":
            payload = MemoryMutation(action="create", audience="home", text=source.text)
        else:
            assert target is not None
            payload = GatewayUserDataFileSaveRequest(kind=kind, name=name, text=source.text, revision=target.revision, operation_id=op)
        return await self._submit(binding, op, payload)
