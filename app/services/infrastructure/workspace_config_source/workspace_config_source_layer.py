"""config_source_layers 权威 layer 行的读写方法族。

``WorkspaceConfigSourceLayerMixin`` 只承载本族方法，由 ``WorkspaceConfigSourceMixin``
组合装配；依赖宿主提供的 ``_database``。
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime

from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigSourceLayerRecord,
    dump_json,
    load_json_object,
    prepare_config_for_persistence,
)

__all__ = ["WorkspaceConfigSourceLayerMixin"]


class WorkspaceConfigSourceLayerMixin:
    def get_source_layer(self, config_key: str) -> ConfigSourceLayerRecord | None:
        connection = self._database.connection()
        try:
            row = connection.execute(
                """
                SELECT config_key, uri, presence, config_version,
                       payload_json, layer_revision, layer_digest,
                       source_generation, previous_digest, updated_at,
                       previous_payload_json
                FROM config_source_layers
                WHERE config_key = ?
                """,
                (config_key,),
            ).fetchone()
            if row is None:
                return None
            payload = (
                load_json_object(str(row[4]), field="source layer payload")
                if row[4] is not None
                else None
            )
            return ConfigSourceLayerRecord(
                config_key=str(row[0]),
                uri=str(row[1]) if row[1] is not None else None,
                presence=str(row[2]),  # type: ignore[arg-type]
                config_version=int(row[3]),
                payload=payload,
                layer_revision=int(row[5]),
                layer_digest=str(row[6]) if row[6] is not None else None,
                source_generation=int(row[7]),
                previous_digest=str(row[8]) if row[8] is not None else None,
                updated_at=datetime.fromisoformat(str(row[9])),
                previous_payload=(
                    load_json_object(
                        str(row[10]), field="source layer previous payload"
                    )
                    if row[10] is not None
                    else None
                ),
            )
        finally:
            connection.close()

    def sync_config_source(
        self,
        *,
        config_key: str,
        uri: str | None,
        config_version: int,
        presence: str,
        payload: dict[str, object] | None,
        layer_digest: str | None,
        expected_layer_revision: int | None = None,
        expected_layer_digest: str | None = None,
        journal_origin: str | None = None,
        source_event_id: str | None = None,
        fanout_id: str | None = None,
        config_domain: str | None = None,
        expected_active_revision: int | None = None,
        expected_active_digest: str | None = None,
        enforce_layer_cas: bool = False,
        enforce_active_cas: bool = False,
    ) -> ConfigSourceLayerRecord:
        if presence not in {"present", "absent"}:
            raise ValueError(f"未知 source layer presence: {presence}")
        if presence == "present" and payload is None:
            raise ValueError("present source layer 必须有 payload")
        if presence == "absent" and payload is not None:
            raise ValueError("absent source layer 的 payload 必须为空")
        if (expected_active_revision is None) != (expected_active_digest is None):
            raise ValueError("active CAS 必须同时提供 revision 和 digest")
        if (enforce_active_cas or expected_active_revision is not None) and not config_domain:
            raise ValueError("active CAS 必须声明 config_domain")

        with closing(self._database.connection()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if enforce_active_cas or expected_active_revision is not None:
                active = connection.execute(
                    """
                    SELECT active_revision, effective_digest
                    FROM config_active_snapshot
                    WHERE config_domain = ?
                    """,
                    (config_domain,),
                ).fetchone()
                current_active_revision = int(active[0]) if active is not None else None
                current_active_digest = str(active[1]) if active is not None else None
                if (
                    current_active_revision != expected_active_revision
                    or current_active_digest != expected_active_digest
                ):
                    raise ConfigConflictError(
                        "active snapshot CAS 冲突: "
                        f"domain={config_domain}, "
                        f"current_revision={current_active_revision}, "
                        f"current_digest={current_active_digest}"
                    )
            row = connection.execute(
                """
                SELECT layer.uri, layer.presence, layer.layer_revision, layer.layer_digest,
                       layer.source_generation, layer.payload_json, layer.previous_digest,
                       layer.previous_payload_json, event.source_event_id, event.presence,
                       event.layer_digest
                FROM config_source_layers AS layer
                LEFT JOIN config_source_journal AS event
                  ON ? IS NOT NULL AND event.source_event_id = layer.config_key || ':layer:' || layer.layer_revision
                WHERE layer.config_key = ?
                """,
                (journal_origin if source_event_id is None else None, config_key),
            ).fetchone()
            current_revision = int(row[2]) if row is not None else None
            current_digest = row[3] if row is not None else None
            if (
                (enforce_layer_cas or expected_layer_revision is not None)
                and current_revision != expected_layer_revision
            ) or (
                (enforce_layer_cas or expected_layer_digest is not None)
                and current_digest != expected_layer_digest
            ):
                raise ConfigConflictError(
                    "source layer CAS 冲突: "
                    f"key={config_key}, current_revision={current_revision}, "
                    f"current_digest={current_digest}"
                )
            # 物化正文与同修订的历史事件不一致时，发布必须推进修订。
            journal_revision_conflict = (
                row is not None and row[8] is not None
                and (row[9], row[10]) != (row[1], current_digest)
            )
            if row is None:
                layer_revision = source_generation = 1
                previous_digest = previous_payload_json = None
            elif (row[0], row[1], current_digest) == (uri, presence, layer_digest) and not journal_revision_conflict:
                layer_revision, source_generation = int(row[2]), int(row[4])
                previous_digest, previous_payload_json = row[6], row[7]
            else:
                layer_revision, source_generation = int(row[2]) + 1, int(row[4]) + 1
                previous_digest, previous_payload_json = current_digest, row[5]

            payload_json = (
                dump_json(prepare_config_for_persistence(payload))
                if payload is not None
                else None
            )
            now = utc_now_text()
            connection.execute(
                """
                INSERT INTO config_source_layers(
                    config_key, uri, presence, config_version, payload_json,
                    layer_revision, layer_digest, source_generation, previous_digest,
                    updated_at, previous_payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(config_key) DO UPDATE SET
                    uri=excluded.uri,
                    presence=excluded.presence,
                    config_version=excluded.config_version,
                    payload_json=excluded.payload_json,
                    layer_revision=excluded.layer_revision,
                    layer_digest=excluded.layer_digest,
                    source_generation=excluded.source_generation,
                    previous_digest=excluded.previous_digest,
                    updated_at=excluded.updated_at,
                    previous_payload_json=excluded.previous_payload_json
                """,
                (
                    config_key,
                    uri,
                    presence,
                    config_version,
                    payload_json,
                    layer_revision,
                    layer_digest,
                    source_generation,
                    previous_digest,
                    now,
                    previous_payload_json,
                ),
            )
            if journal_origin is not None:
                self._append_config_source_journal_in_connection(
                    connection,
                    source_key=config_key,
                    source_event_id=(
                        source_event_id or f"{config_key}:layer:{layer_revision}"
                    ),
                    uri=uri,
                    presence=presence,
                    layer_revision=layer_revision,
                    layer_digest=layer_digest,
                    previous_digest=row[10] if journal_revision_conflict else previous_digest,
                    origin=journal_origin,
                    fanout_id=(
                        fanout_id
                        or f"fanout:{config_key}:event:{config_key}:layer:{layer_revision}"
                    ),
                )
            connection.execute("COMMIT")

        record = self.get_source_layer(config_key)
        if record is None:
            raise RuntimeError(f"source layer 提交后无法读取: {config_key}")
        return record

    def update_source_generation(
        self,
        *,
        config_key: str,
        source_generation: int,
        expected_layer_revision: int,
        expected_layer_digest: str | None,
        expected_source_generation: int,
    ) -> ConfigSourceLayerRecord:
        """把本地 materialized layer 绑定到共享 source owner 的 generation。"""

        if source_generation < 1 or expected_layer_revision < 1:
            raise ValueError("source generation 或 layer revision 必须为正数")
        connection = self._database.connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT uri, presence, config_version, payload_json,
                       layer_revision, layer_digest, source_generation,
                       previous_digest, updated_at, previous_payload_json
                FROM config_source_layers
                WHERE config_key = ?
                """,
                (config_key,),
            ).fetchone()
            if row is None:
                raise ConfigConflictError(
                    f"source layer 不存在，无法绑定共享 generation: {config_key}"
                )
            current_revision = int(row[4])
            current_digest = str(row[5]) if row[5] is not None else None
            if (
                current_revision != expected_layer_revision
                or current_digest != expected_layer_digest
                or int(row[6]) != expected_source_generation
            ):
                raise ConfigConflictError(
                    "source layer generation 绑定 CAS 冲突: "
                    f"key={config_key}, revision={current_revision}, digest={current_digest}"
                )
            # 本地物化次数与共享来源代次不是同一计数；以正文和修订 CAS
            # 核实本次物化后，绑定共享 owner 的真实代次，不能比较两个计数。
            connection.execute(
                """
                UPDATE config_source_layers
                SET source_generation = ?, updated_at = ?
                WHERE config_key = ?
                """,
                (source_generation, utc_now_text(), config_key),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        record = self.get_source_layer(config_key)
        if record is None:
            raise RuntimeError(f"source layer generation 绑定后无法读取: {config_key}")
        return record
