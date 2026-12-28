from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import portalocker

from app.core.filesystem import atomic_write_private, open_private_file
from app.core.gateway_credentials import credential_file_error
from app.core.identifier import create_prefixed_id, validate_gateway_id

DEVICE_PEER_PREFIX = "device:"


@dataclass(frozen=True, slots=True)
class FederationCredential:
    connection_id: str
    peer_gateway_id: str
    token: str
    expires_at: datetime
    issued_via_ssh_pairing: bool = False

    @property
    def expired(self) -> bool:
        return datetime.now(UTC) >= self.expires_at


class _Unchecked:
    pass


_UNCHECKED = _Unchecked()


class FederationCredentialStore:
    """独立保存 Gateway 联邦凭据，不把密钥混入工作区注册表。"""

    def __init__(self, *, storage_path: Path) -> None:
        self._storage_path = storage_path

    def issue(
        self,
        *,
        connection_id: str,
        peer_gateway_id: str,
        lifetime: timedelta = timedelta(days=30),
        issued_via_ssh_pairing: bool = False,
        renew: bool = False,
    ) -> FederationCredential:
        credential = FederationCredential(
            connection_id=connection_id,
            peer_gateway_id=peer_gateway_id,
            token=secrets.token_urlsafe(48),
            expires_at=datetime.now(UTC) + lifetime,
            issued_via_ssh_pairing=issued_via_ssh_pairing,
        )
        issued = self._update_credential(connection_id, credential, renew=renew)
        assert issued is not None
        return issued

    def put(self, credential: FederationCredential, *, expected: FederationCredential | None | _Unchecked = _UNCHECKED) -> None:
        self._update_credential(credential.connection_id, credential, expected=expected)

    def get(self, connection_id: str) -> FederationCredential:
        credential = self._load().get(connection_id)
        if credential is None:
            raise LookupError(f"远程 Gateway 连接缺少联邦凭据: {connection_id}")
        if credential.expired:
            raise PermissionError(f"远程 Gateway 联邦凭据已过期: {connection_id}")
        return credential

    def verify(self, token: str) -> FederationCredential:
        now = datetime.now(UTC)
        for credential in self._load().values():
            if (
                now < credential.expires_at
                and secrets.compare_digest(credential.token, token)
            ):
                return credential
        raise PermissionError("无效或已过期的 Gateway 联邦凭据")

    def verify_inbound(self, token: str, *, device_discovery: bool = False) -> FederationCredential:
        credential = self.verify(token)
        if device_discovery and credential.peer_gateway_id.startswith(DEVICE_PEER_PREFIX):
            return credential
        if not credential.issued_via_ssh_pairing:
            raise PermissionError("Gateway 缺少当前方向的 SSH 签发记录，请重新连接")
        return credential

    def list_valid(self) -> tuple[FederationCredential, ...]:
        now = datetime.now(UTC)
        return tuple(
            credential
            for credential in self._load().values()
            if now < credential.expires_at
        )

    def list_all(self) -> tuple[FederationCredential, ...]:
        """返回全部凭据，供控制面明确展示已授权和已过期连接。"""
        return tuple(self._load().values())

    def remove(self, connection_id: str) -> None:
        self._update_credential(connection_id, None)

    def _update_credential(
        self, connection_id: str, credential: FederationCredential | None, *, renew: bool = False,
        expected: FederationCredential | None | _Unchecked = _UNCHECKED,
    ) -> FederationCredential | None:
        # SSH 配对命令与 Gateway 可能并发写同一文件；原子替换只保护读者，
        # 读改写须共同持有独立锁文件，不能锁住即将被替换的凭据 inode。
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(self._storage_path.with_suffix(".lock"), mode="a+b", timeout=10):
            credentials = self._load()
            if expected is not _UNCHECKED and credentials.get(connection_id) != expected:
                raise PermissionError("续期期间原配对凭据已变化，请重新核验")
            if credential is not None:
                if renew:
                    current = credentials.get(connection_id)
                    if (current is None or not current.issued_via_ssh_pairing or not credential.issued_via_ssh_pairing
                            or current.peer_gateway_id != credential.peer_gateway_id):
                        raise PermissionError("原 SSH 配对已撤销或归属变化，拒绝自动续期")
                    # 上次签发响应丢失时交回已签发的有效凭据，不再次替换对端授权。
                    if not current.expired:
                        return current
                credentials[connection_id] = credential
            elif credentials.pop(connection_id, None) is None:
                return
            self._save(credentials)
            return credential

    def _load(self) -> dict[str, FederationCredential]:
        stream = open_private_file(
            self._storage_path, missing_ok=True,
            project_error=lambda stage, error: credential_file_error(
                self._storage_path, "federation_credentials", "read", stage, error,
            ),
        )
        if stream is None:
            return {}
        stage = "decode"
        try:
            with stream:
                payload = json.loads(stream.read().decode("utf-8"))
                stage = "close"
            stage = "validate"
            if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                raise ValueError("联邦凭据文件版本非法")
            result: dict[str, FederationCredential] = {}
            for item in payload.get("credentials", []):
                if not isinstance(item, dict):
                    raise TypeError("联邦凭据记录必须是对象")
                issued_via_ssh_pairing = item.get("issued_via_ssh_pairing", False)
                if not isinstance(issued_via_ssh_pairing, bool):
                    raise TypeError("联邦凭据的 SSH 配对标记必须是布尔值")
                credential = FederationCredential(
                    connection_id=str(item["connection_id"]),
                    peer_gateway_id=str(item["peer_gateway_id"]),
                    token=str(item["token"]),
                    expires_at=datetime.fromisoformat(str(item["expires_at"])),
                    issued_via_ssh_pairing=issued_via_ssh_pairing,
                )
                result[credential.connection_id] = credential
            return result
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            raise credential_file_error(self._storage_path, "federation_credentials", "read", stage, error) from error

    def _save(self, credentials: dict[str, FederationCredential]) -> None:
        payload = {
            "schema_version": 1,
            "credentials": [
                {
                    "connection_id": item.connection_id,
                    "peer_gateway_id": item.peer_gateway_id,
                    "token": item.token,
                    "expires_at": item.expires_at.isoformat(),
                    "issued_via_ssh_pairing": item.issued_via_ssh_pairing,
                }
                for item in credentials.values()
            ],
        }
        def project_error(stage: str, error: BaseException) -> BaseException:
            if isinstance(error, (OSError, ValueError, TypeError, RuntimeError)):
                return credential_file_error(
                    self._storage_path, "federation_credentials", "write", stage, error,
                )
            return error

        atomic_write_private(
            self._storage_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            sync_directory=False, project_error=project_error,
        )


def load_or_create_gateway_id(storage_path: Path, *, read_only: bool = False) -> str:
    descriptor: int | None = None
    primary_error: BaseException | None = None
    stage = "stat"
    try:
        if read_only or storage_path.exists():
            stage = "read"
            with storage_path.open("r", encoding="utf-8") as file:
                stage = "decode"
                payload = json.load(file)
                stage = "close"
            stage = "validate"
            gateway_id = payload.get("gateway_id") if isinstance(payload, dict) else None
            if not isinstance(gateway_id, str) or not gateway_id:
                raise ValueError("Gateway 身份文件缺少有效 gateway_id")
            return validate_gateway_id(gateway_id)
        stage = "prepare"
        storage_path.parent.mkdir(parents=True, exist_ok=True)
        gateway_id = create_prefixed_id("gateway")
        stage = "create"
        descriptor = os.open(storage_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        stage = "open_stream"
        file = os.fdopen(descriptor, "w", encoding="utf-8")
        descriptor = None  # stream 创建成功后才转交关闭责任，不删除失败身份或替换已有身份。
        with file:
            stage = "write"
            json.dump({"gateway_id": gateway_id}, file)
            file.write("\n")
            stage = "close"
        return gateway_id
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        primary_error = credential_file_error(storage_path, "gateway_identity", "read" if stage in {
            "stat", "read", "decode", "validate",
        } else "write", stage, error)
        raise primary_error from error
    except BaseException as error:
        primary_error = error
        raise
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as error:
                cleanup_error = credential_file_error(storage_path, "gateway_identity", "write", "close_descriptor", error)
                if primary_error is not None:
                    raise BaseExceptionGroup(
                        "Gateway 身份创建与收尾均失败: artifact=gateway_identity, stage=close_descriptor",
                        [primary_error, cleanup_error],
                    ) from primary_error
                raise cleanup_error from error
