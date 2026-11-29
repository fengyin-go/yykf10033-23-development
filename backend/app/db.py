"""持久化底座：SQLite 文件，用于保存放款回执、授信占用和模块行覆盖。

内存仓库适合演示，但银行回执和授信占额必须在进程重启后仍可查询，所以
这里单独用 SQLite 落盘。数据库路径可用 ``LEDGER_DB_PATH``（或
``APP_LEDGER_DB``）覆盖，默认放在 ``backend/var/ledger.sqlite3``。

这一层不感知业务，只负责连接、建表和通用行的读写。所有写操作都使用
``BEGIN IMMEDIATE``，确保回执入账与授信待办在同一个事务里要么全写、
要么全不写。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

_LOCK = threading.RLock()
_READY_PATHS: set[str] = set()
_MEMORY_CONN: sqlite3.Connection | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS module_rows (
    module TEXT NOT NULL,
    entry_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (module, entry_id)
);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_no TEXT,
    disburse_order_no TEXT NOT NULL,
    bank_serial_no TEXT NOT NULL,
    amount REAL NOT NULL,
    bank_result TEXT,
    status TEXT NOT NULL,
    reconciliation_status TEXT NOT NULL DEFAULT '待对账',
    credit_line_id INTEGER,
    customer TEXT,
    credit_key TEXT,
    responsible_party TEXT,
    remediation TEXT,
    remark TEXT,
    received_at TEXT NOT NULL,
    posted_at TEXT,
    reconciled_at TEXT,
    payment_instruction_count INTEGER NOT NULL DEFAULT 0,
    posting_count INTEGER NOT NULL DEFAULT 0,
    hold_applied INTEGER NOT NULL DEFAULT 0,
    raw TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_receipts_bank_serial ON receipts(bank_serial_no);
CREATE INDEX IF NOT EXISTS ix_receipts_order ON receipts(disburse_order_no);
CREATE INDEX IF NOT EXISTS ix_receipts_credit ON receipts(credit_key);

CREATE TABLE IF NOT EXISTS credit_positions (
    credit_key TEXT PRIMARY KEY,
    credit_line_id INTEGER,
    customer TEXT,
    total_amount REAL NOT NULL DEFAULT 0,
    baseline_used REAL NOT NULL DEFAULT 0,
    used_amount REAL NOT NULL DEFAULT 0,
    committed_amount REAL NOT NULL DEFAULT 0,
    reserved_amount REAL NOT NULL DEFAULT 0,
    receipt_reserved_amount REAL NOT NULL DEFAULT 0,
    commitment_reserved_amount REAL NOT NULL DEFAULT 0,
    receipt_used_amount REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_commitments (
    order_key TEXT PRIMARY KEY,
    credit_key TEXT NOT NULL,
    credit_line_id INTEGER,
    disburse_order_no TEXT,
    applicant TEXT,
    amount REAL NOT NULL,
    status TEXT NOT NULL,
    remark TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_commitments_credit ON credit_commitments(credit_key);

CREATE TABLE IF NOT EXISTS credit_todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id INTEGER NOT NULL UNIQUE,
    credit_key TEXT,
    credit_line_id INTEGER,
    customer TEXT,
    disburse_order_no TEXT,
    bank_serial_no TEXT,
    amount REAL NOT NULL,
    used_deducted REAL NOT NULL DEFAULT 0,
    reconciliation_hold REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_todos_credit ON credit_todos(credit_key);

CREATE TABLE IF NOT EXISTS receipt_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id INTEGER,
    event TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
"""


def db_path() -> str:
    """当前数据库文件路径。每次调用都读取环境变量，方便测试切换到临时库。"""
    explicit = os.environ.get("LEDGER_DB_PATH") or os.environ.get("APP_LEDGER_DB")
    if explicit:
        return explicit
    return str(Path(__file__).resolve().parent.parent / "var" / "ledger.sqlite3")


def _open(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    with _LOCK:
        if path not in _READY_PATHS:
            conn.executescript(_SCHEMA)
            _READY_PATHS.add(path)
    return conn


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    """获取连接。文件库每次新开并按需关闭；内存库在进程内复用同一条连接。"""
    global _MEMORY_CONN
    path = db_path()
    if path == ":memory:":
        with _LOCK:
            if _MEMORY_CONN is None:
                _MEMORY_CONN = _open(":memory:")
            yield _MEMORY_CONN
        return
    conn = _open(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """文件库开启一个 BEGIN IMMEDIATE 事务，异常时回滚；内存库直接复用连接。

    事务覆盖“写回执 + 写待办 + 改额度”整组操作，保证进程中断时不会留下
    只入账未占额、或只占额没有凭据的半截数据。
    """
    global _MEMORY_CONN
    path = db_path()
    if path == ":memory:":
        with _LOCK:
            if _MEMORY_CONN is None:
                _MEMORY_CONN = _open(":memory:")
            conn = _MEMORY_CONN
            begin(conn)
            try:
                yield conn
                commit(conn)
            except Exception:
                rollback(conn)
                raise
        return
    conn = _open(path)
    begin(conn)
    try:
        yield conn
        commit(conn)
    except Exception:
        rollback(conn)
        raise
    finally:
        conn.close()


def reset_schema_cache() -> None:
    """测试在删除/切换库文件后可清掉建表缓存与内存连接。"""
    global _MEMORY_CONN
    with _LOCK:
        _READY_PATHS.clear()
        _MEMORY_CONN = None


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def loads(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def begin(conn: sqlite3.Connection) -> None:
    """串行化写入：回执、待办、额度三类记录都走同一个立即事务。"""
    conn.execute("BEGIN IMMEDIATE")


def commit(conn: sqlite3.Connection) -> None:
    conn.execute("COMMIT")


def rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------------------
# 通用模块行覆盖：让新建/流转过的放款单、额度单在重启后仍然存在
# ---------------------------------------------------------------------------
def save_module_row(module: str, row: dict[str, Any], conn: sqlite3.Connection | None = None) -> None:
    entry_id = int(row.get("id") or 0)
    if not entry_id:
        return
    sql = (
        "INSERT INTO module_rows(module, entry_id, payload, updated_at) "
        "VALUES(?,?,?,?) ON CONFLICT(module, entry_id) DO UPDATE SET "
        "payload=excluded.payload, updated_at=excluded.updated_at"
    )
    args = (module, entry_id, dumps(row), now())
    if conn is not None:
        conn.execute(sql, args)
        return
    with session() as own:
        begin(own)
        try:
            own.execute(sql, args)
            commit(own)
        except Exception:
            rollback(own)
            raise


def save_module_rows(module: str, rows: Iterable[dict[str, Any]]) -> None:
    for row in rows:
        save_module_row(module, row)


def load_module_rows(
    module: str | None = None, conn: sqlite3.Connection | None = None
) -> list[tuple[str, dict[str, Any]]]:
    sql = "SELECT module, payload FROM module_rows"
    args: tuple[Any, ...] = ()
    if module:
        sql += " WHERE module=?"
        args = (module,)
    sql += " ORDER BY module, entry_id"

    def _read(active: sqlite3.Connection) -> list[sqlite3.Row]:
        return active.execute(sql, args).fetchall()

    if conn is not None:
        records = _read(conn)
    else:
        with session() as own:
            records = _read(own)
    result: list[tuple[str, dict[str, Any]]] = []
    for record in records:
        payload = loads(record["payload"])
        if isinstance(payload, dict):
            result.append((str(record["module"]), payload))
    return result


def load_credit_positions() -> list[dict[str, Any]]:
    with session() as conn:
        records = conn.execute("SELECT * FROM credit_positions").fetchall()
    return [dict(record) for record in records]
