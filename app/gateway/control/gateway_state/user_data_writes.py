"""用户数据写入只在首次交接时登记；未结算操作永远沿原登记查询。"""

from contextlib import closing
from dataclasses import dataclass

from app.gateway.control.gateway_state import GatewayStateStore
from app.schemas.gateway.user_data import GatewayUserDataImportResultDTO, Resource


@dataclass(frozen=True, slots=True)
class UserDataWrite:
    kind: Resource
    target_gateway_id: str
    connection_id: str | None
    registration_id: str | None
    input_revision: str
    result: GatewayUserDataImportResultDTO | None = None


class UserDataWrites:
    def __init__(self, store: GatewayStateStore) -> None:
        self._store = store

    def lookup(self, actor: str, operation_id: str) -> UserDataWrite | None:
        with closing(self._store.connection()) as database:
            row = database.execute(
                "SELECT kind,target_gateway_id,connection_id,registration_id,input_revision,result_json "
                "FROM user_data_writes WHERE actor=? AND operation_id=?", (actor, operation_id),
            ).fetchone()
        return UserDataWrite(*row[:5], GatewayUserDataImportResultDTO.model_validate_json(row[5]) if row[5] else None) if row else None

    def begin(self, actor: str, operation_id: str, entry: UserDataWrite) -> bool:
        with closing(self._store.connection()) as database, database:
            return bool(database.execute(
                "INSERT INTO user_data_writes(actor,operation_id,kind,target_gateway_id,connection_id,registration_id,input_revision) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(actor,operation_id) DO NOTHING",
                (actor, operation_id, entry.kind, entry.target_gateway_id,
                 entry.connection_id, entry.registration_id, entry.input_revision),
            ).rowcount)

    def finish(self, actor: str, result: GatewayUserDataImportResultDTO) -> None:
        if result.state == "unknown":
            return
        with closing(self._store.connection()) as database, database:
            database.execute(
                "UPDATE user_data_writes SET result_json=? WHERE actor=? AND operation_id=? AND result_json IS NULL",
                (result.model_dump_json(), actor, result.operation_id),
            )
