"""冻结 view 的 Turn 坐标选集，未变化的坐标页由各选集共享。"""

import sqlite3
from collections.abc import Iterable
from hashlib import sha256
from itertools import groupby

from app.domain.itemized.hashing import canonical_json_bytes

TurnCoordinate = tuple[str, int, int | None, int | None, str | None]
StoredCoordinate = tuple[int, int, int | None, int | None, int | None]
TURN_PAGE_SIZE = 16

# LEFT JOIN 展开的坐标 view 会物化全部选集。先用 Turn 反查页，再核该页属于指定选集。
TURN_COORDINATE_LOCATION_SQL = (
    "(SELECT coordinate.page_id,coordinate.turn_ordinal FROM context_turn_page_coordinates coordinate "
    "CROSS JOIN context_turn_set_pages page ON page.page_id=coordinate.page_id "
    "AND page.set_sequence={view_set} WHERE coordinate.turn_ordinal={turn_ordinal})"
)

_COLUMNS = "turn_ordinal,logical_turn_ordinal,user_message_sequence,final_message_sequence,root_item_sequence"


def _assign_set(connection: sqlite3.Connection, view_id: str, sequence: int) -> None:
    if connection.execute(
        "UPDATE context_views SET turn_set_sequence=? WHERE view_id=?", (sequence, view_id),
    ).rowcount != 1:
        raise ValueError(f"Turn 坐标 view 不存在: {view_id}")


def _store_page(
    connection: sqlite3.Connection, sequence: int, ordinal: int, rows: list[StoredCoordinate],
) -> None:
    key = canonical_json_bytes(rows).decode()
    created = connection.execute(
        "INSERT INTO context_turn_coordinate_pages(content_key) VALUES (?) "
        "ON CONFLICT(content_key) DO NOTHING RETURNING page_id", (key,),
    ).fetchone()
    if created is None:
        page, = connection.execute(
            "SELECT page_id FROM context_turn_coordinate_pages WHERE content_key=?", (key,),
        ).fetchone()
    else:
        page, = created
        connection.executemany(
            "INSERT INTO context_turn_page_coordinates VALUES (?,?,?,?,?,?)",
            ((page, *row) for row in rows),
        )
    connection.execute(
        "INSERT INTO context_turn_set_pages VALUES (?,?,?) "
        "ON CONFLICT(set_sequence,page_ordinal) DO UPDATE SET page_id=excluded.page_id",
        (sequence, ordinal, page),
    )


def _read_page(
    connection: sqlite3.Connection, sequence: int, ordinal: int,
) -> list[StoredCoordinate]:
    return connection.execute(
        f"SELECT {_COLUMNS} FROM context_turn_set_pages ref "
        "CROSS JOIN context_turn_page_coordinates coordinate USING(page_id) "
        "WHERE ref.set_sequence=? AND ref.page_ordinal=? ORDER BY coordinate.logical_turn_ordinal",
        (sequence, ordinal),
    ).fetchall()


def freeze_turn_coordinates(
    connection: sqlite3.Connection, view_id: str, coordinates: Iterable[TurnCoordinate],
) -> None:
    """建立新视图的坐标；同一页的原始 Turn 序号和消息指针只保存一次。"""
    rows = tuple(coordinates)
    if not rows:
        return
    encoded = canonical_json_bytes(rows)
    digest = sha256(encoded).digest()
    sequence = connection.execute(
        "INSERT INTO context_turn_coordinate_sets(content_hash) VALUES (?) "
        "ON CONFLICT(content_hash) DO NOTHING RETURNING set_sequence", (digest,),
    ).fetchone()
    if sequence is None:
        sequence = connection.execute(
            "SELECT set_sequence FROM context_turn_coordinate_sets WHERE content_hash=?", (digest,),
        ).fetchone()
    else:
        stored = connection.execute(
            "SELECT turn.turn_ordinal,input.value->>1,input.value->>2,input.value->>3,"
            "CASE WHEN input.value->>4 IS NOT NULL THEN COALESCE(root.item_sequence,-1) END "
            "FROM json_each(?) input CROSS JOIN turns turn ON turn.turn_id=input.value->>0 "
            "LEFT JOIN item_catalog root ON root.item_id=input.value->>4 ORDER BY input.value->>1",
            (encoded.decode(),),
        ).fetchall()
        if len(stored) != len(rows):
            raise ValueError(f"Turn 坐标缺少历史 Turn: {view_id}")
        for ordinal, page in groupby(stored, lambda row: (row[1] - 1) // TURN_PAGE_SIZE):
            _store_page(connection, sequence[0], ordinal, list(page))
    _assign_set(connection, view_id, sequence[0])


def _writable_set(connection: sqlite3.Connection, view_id: str) -> int:
    previous, shared = connection.execute(
        "SELECT view.turn_set_sequence, EXISTS(SELECT 1 FROM context_views other "
        "WHERE other.turn_set_sequence=view.turn_set_sequence AND other.view_id<>view.view_id) "
        "FROM context_views view WHERE view.view_id=?", (view_id,),
    ).fetchone()
    if previous is not None and not shared:
        connection.execute(
            "UPDATE context_turn_coordinate_sets SET content_hash=NULL "
            "WHERE set_sequence=? AND content_hash IS NOT NULL", (previous,),
        )
        return previous
    sequence = connection.execute(
        "INSERT INTO context_turn_coordinate_sets DEFAULT VALUES RETURNING set_sequence",
    ).fetchone()[0]
    if shared:
        connection.execute(
            "INSERT INTO context_turn_set_pages SELECT ?,page_ordinal,page_id "
            "FROM context_turn_set_pages WHERE set_sequence=?", (sequence, previous),
        )
    _assign_set(connection, view_id, sequence)
    return sequence


def add_turn_coordinate(connection: sqlite3.Connection, view_id: str, row: TurnCoordinate) -> None:
    turn_id, ordinal, user, final, root = row
    turn, root_sequence = connection.execute(
        "SELECT turn_ordinal,CASE WHEN ? IS NOT NULL THEN COALESCE("
        "(SELECT item_sequence FROM item_catalog WHERE item_id=?),-1) END "
        "FROM turns WHERE turn_id=?", (root, root, turn_id),
    ).fetchone()
    sequence = _writable_set(connection, view_id)
    page = (ordinal - 1) // TURN_PAGE_SIZE
    rows = _read_page(connection, sequence, page)
    rows.append((turn, ordinal, user, final, root_sequence))
    rows.sort(key=lambda coordinate: coordinate[1])
    _store_page(connection, sequence, page, rows)


def update_turn_coordinate(
    connection: sqlite3.Connection, view_id: str, turn_id: str,
    user_message_sequence: int | None, final_message_sequence: int | None, root_item_id: str,
) -> None:
    sequence = _writable_set(connection, view_id)
    current = connection.execute(
        "SELECT coordinate.turn_ordinal,pages.page_ordinal,COALESCE("
        "(SELECT item_sequence FROM item_catalog WHERE item_id=?),-1) "
        "FROM turns turn CROSS JOIN context_turn_page_coordinates coordinate USING(turn_ordinal) "
        "CROSS JOIN context_turn_set_pages pages USING(page_id) "
        "WHERE turn.turn_id=? AND pages.set_sequence=?", (root_item_id, turn_id, sequence),
    ).fetchone()
    if current is None:
        return
    turn, page, root = current
    rows = _read_page(connection, sequence, page)
    for index, coordinate in enumerate(rows):
        if coordinate[0] == turn:
            rows[index] = (turn, coordinate[1], user_message_sequence, final_message_sequence, root)
            break
    _store_page(connection, sequence, page, rows)
