"""放款回执台账：银行回执的幂等入账、授信占额与对账待办。

场景说明
--------
放款管理原本只能把放款单状态改成“已放款”，但银行真正的付款回执没有落点，
财务刷新账簿时无法确认两边金额一致。这里为放款回执建立一份落盘凭据：

* 一张放款单对应一条银行成功回执，以银行流水号作为去重键；
* 回执接收、入账、对账、释放额度都在一个 SQLite 事务里完成；
* 入账成功后回执对应的授信待办同步扣减“已用额度”，并把仍在核对中的
  金额作为预留占用保留，下一笔审批不能把它当作可用余额；
* 进程中断后恢复，同一流水号的迟到重发只做幂等确认，不会再次指示付款。

术语
----
``receipt_reserved``  已入账但尚未完成对账的回执金额，仍然占用额度；
``receipt_used``      对账完成后真正计入已用额度的回执金额；
``commitment_reserved`` 审批通过但尚未拿到银行回执的额度占用；
已用额度 = 基线已用 + 回执已用；可用额度 = 授信总额 - 已用 - 预留。
"""
from __future__ import annotations

import datetime as _dt
import os
import random
import sqlite3
from typing import Any

from app import db

STATUS_RECEIVED = "已接收"
STATUS_POSTED = "已入账"
STATUS_RECONCILED = "已对账"
STATUS_REVERSED = "已冲正"
STATUS_REJECTED = "已拒绝"

RECON_PENDING = "待对账"
RECON_CONFIRMED = "已核对"
RECON_MISMATCH = "金额不符"

TODO_OPEN = "待扣减"
TODO_HOLD = "待核对"
TODO_DONE = "已对账"
TODO_REVERSED = "已冲正"


class ReceiptError(ValueError):
    """回执业务校验失败，路由层转成可读的 400/409 响应。"""


def _money(value: Any) -> float:
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _today() -> str:
    return _dt.date.today().isoformat()


def _credit_key(credit_line_id: int | None, customer: str) -> str:
    if credit_line_id:
        return f"credit_line:{credit_line_id}"
    return f"customer:{customer or '未知客户'}"


def _payment_gateway() -> str:
    """付款指示适配器。默认只记录次数，不会真的向银行发起第二次付款。"""
    return os.environ.get("BANK_PAYMENT_GATEWAY", "noop")


def payment_instruction_count(conn: sqlite3.Connection, receipt_id: int) -> int:
    return int(conn.execute(
        "SELECT payment_instruction_count FROM receipts WHERE id=?", (receipt_id,)
    ).fetchone()["payment_instruction_count"])


# ---------------------------------------------------------------------------
# 授信额度：初始化、计算与持久化
# ---------------------------------------------------------------------------
def _credit_line_by_customer(customer: str) -> dict[str, Any] | None:
    from app.store import store

    candidates = [
        row for row in store.rows("credit_line")
        if str(row.get("关联客户") or "").strip() == str(customer or "").strip()
        and row.get("status") not in ("已冻结",)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda row: int(row.get("id") or 0))
    preferred = [row for row in candidates if row.get("status") == "已生效"]
    return (preferred or candidates)[-1]


def _find_disburse(disburse_order_no: str) -> dict[str, Any] | None:
    from app.store import store

    rows = store.rows("disburse")
    for row in rows:
        if str(row.get("放款单号") or "").strip() == str(disburse_order_no).strip():
            return row
    for row in rows:
        if str(row.get("id")) == str(disburse_order_no).strip():
            return row
        if str(row.get("关联合同") or "").strip() == str(disburse_order_no).strip():
            return row
    return None


def _ensure_position(conn: sqlite3.Connection, credit_key: str,
                     credit_line_id: int | None, customer: str,
                     total_amount: float | None = None) -> dict[str, Any]:
    record = conn.execute(
        "SELECT * FROM credit_positions WHERE credit_key=?", (credit_key,)
    ).fetchone()
    if record is not None:
        return dict(record)
    line = None
    if credit_line_id:
        from app.store import store
        line = store.find("credit_line", int(credit_line_id))
    if line is None:
        line = _credit_line_by_customer(customer)
    if line is not None:
        credit_line_id = int(line.get("id") or 0) or credit_line_id
        total = _money(line.get("授信金额")) if total_amount is None else _money(total_amount)
        baseline = _money(line.get("已用额度"))
    else:
        total = _money(total_amount)
        baseline = 0.0
    now = db.now()
    conn.execute(
        "INSERT INTO credit_positions(credit_key, credit_line_id, customer, total_amount,"
        " baseline_used, used_amount, committed_amount, reserved_amount,"
        " receipt_reserved_amount, commitment_reserved_amount, receipt_used_amount, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (credit_key, credit_line_id, customer, total, baseline, baseline,
         0.0, 0.0, 0.0, 0.0, 0.0, now),
    )
    return {
        "credit_key": credit_key,
        "credit_line_id": credit_line_id,
        "customer": customer,
        "total_amount": total,
        "baseline_used": baseline,
        "used_amount": baseline,
        "committed_amount": 0.0,
        "reserved_amount": 0.0,
        "receipt_reserved_amount": 0.0,
        "commitment_reserved_amount": 0.0,
        "receipt_used_amount": 0.0,
        "updated_at": now,
    }


def _recount_position(conn: sqlite3.Connection, credit_key: str) -> dict[str, Any]:
    """按回执与待办重算占额，任何一次入账/对账/冲正后都从同一口径派生。"""
    position = conn.execute(
        "SELECT * FROM credit_positions WHERE credit_key=?", (credit_key,)
    ).fetchone()
    if position is None:
        return {}
    base = dict(position)
    receipt_used = _money(conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS v FROM receipts WHERE credit_key=?"
        " AND status=? AND reconciliation_status=?",
        (credit_key, STATUS_RECONCILED, RECON_CONFIRMED),
    ).fetchone()["v"])
    receipt_reserved = _money(conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS v FROM receipts WHERE credit_key=?"
        " AND status IN (?,?,?) AND reconciliation_status!=?",
        (credit_key, STATUS_RECEIVED, STATUS_POSTED, STATUS_RECONCILED, RECON_CONFIRMED),
    ).fetchone()["v"])
    commit_reserved = _money(conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS v FROM credit_commitments"
        " WHERE credit_key=? AND status='已占用'",
        (credit_key,),
    ).fetchone()["v"])
    used = _money(base["baseline_used"] + receipt_used)
    reserved = _money(receipt_reserved + commit_reserved)
    committed = _money(base["committed_amount"])
    conn.execute(
        "UPDATE credit_positions SET used_amount=?, committed_amount=?, reserved_amount=?,"
        " receipt_reserved_amount=?, commitment_reserved_amount=?, receipt_used_amount=?,"
        " updated_at=? WHERE credit_key=?",
        (used, committed, reserved, receipt_reserved, commit_reserved, receipt_used,
         db.now(), credit_key),
    )
    updated = conn.execute(
        "SELECT * FROM credit_positions WHERE credit_key=?", (credit_key,)
    ).fetchone()
    return dict(updated)


def _sync_credit_line_row(conn: sqlite3.Connection, position: dict[str, Any]) -> None:
    """把最新占额写回内存额度单并持久化，重启后页面读到的数字保持一致。"""
    from app.store import store

    credit_line_id = position.get("credit_line_id")
    if not credit_line_id:
        return
    row = store.find("credit_line", int(credit_line_id))
    if row is None:
        return
    used = _money(position.get("used_amount"))
    total = _money(position.get("total_amount"))
    reserved = _money(position.get("reserved_amount"))
    row["已用额度"] = f"{used:.1f}"
    row["可用额度"] = f"{max(total - used - reserved, 0.0):.1f}"
    row["额度状态"] = "有回执待对账" if reserved else "正常使用中"
    row["占额待对账"] = f"{_money(position.get('receipt_reserved_amount')):.2f}"
    row["审批预留额度"] = f"{_money(position.get('commitment_reserved_amount')):.2f}"
    db.save_module_row("credit_line", row, conn)


def _position_view(position: dict[str, Any], customer: str, credit_line_id: int | None) -> dict[str, Any]:
    total = _money(position.get("total_amount"))
    used = _money(position.get("used_amount"))
    reserved = _money(position.get("reserved_amount"))
    return {
        "credit_key": position.get("credit_key"),
        "credit_line_id": credit_line_id or position.get("credit_line_id"),
        "customer": customer or position.get("customer"),
        "total_amount": total,
        "used_amount": used,
        "committed_amount": _money(position.get("committed_amount")),
        "receipt_reserved_amount": _money(position.get("receipt_reserved_amount")),
        "commitment_reserved_amount": _money(position.get("commitment_reserved_amount")),
        "reserved_amount": reserved,
        "available_amount": _money(max(total - used - reserved, 0.0)),
        "receipt_used_amount": _money(position.get("receipt_used_amount")),
    }


def _canonical_identity(customer: str, credit_line_id: int | None) -> tuple[str, int | None, str]:
    """统一额度键：优先按额度单 id，其次按客户名，避免同一客户出现两套占额。"""
    line = None
    if credit_line_id:
        from app.store import store

        line = store.find("credit_line", int(credit_line_id))
    if line is None:
        line = _credit_line_by_customer(customer)
    if line is not None:
        credit_line_id = int(line.get("id") or 0) or credit_line_id
        customer = customer or str(line.get("关联客户") or "").strip()
    return _credit_key(credit_line_id, customer), credit_line_id, customer


def credit_position(customer: str, credit_line_id: int | None = None) -> dict[str, Any]:
    """读取某客户/额度单的当前占额，没有落盘记录时按示例数据即时计算。"""
    key, credit_line_id, customer = _canonical_identity(customer, credit_line_id)
    with db.session() as conn:
        position = _ensure_position_lazy(conn, key, credit_line_id, customer)
        return _position_view(position, customer, credit_line_id)


def _ensure_position_lazy(conn: sqlite3.Connection, key: str, credit_line_id: int | None,
                          customer: str) -> dict[str, Any]:
    position = conn.execute(
        "SELECT * FROM credit_positions WHERE credit_key=?", (key,)
    ).fetchone()
    if position is not None:
        return dict(position)
    # 只读路径不落盘，构造一个同口径的临时视图。
    line = None
    if credit_line_id:
        from app.store import store
        line = store.find("credit_line", int(credit_line_id))
    if line is None:
        line = _credit_line_by_customer(customer)
    total = _money(line.get("授信金额")) if line else 0.0
    baseline = _money(line.get("已用额度")) if line else 0.0
    receipt_used = _money(conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS v FROM receipts WHERE credit_key=?"
        " AND status=? AND reconciliation_status=?",
        (key, STATUS_RECONCILED, RECON_CONFIRMED),
    ).fetchone()["v"])
    receipt_reserved = _money(conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS v FROM receipts WHERE credit_key=?"
        " AND status IN (?,?,?) AND reconciliation_status!=?",
        (key, STATUS_RECEIVED, STATUS_POSTED, STATUS_RECONCILED, RECON_CONFIRMED),
    ).fetchone()["v"])
    commit_reserved = _money(conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS v FROM credit_commitments"
        " WHERE credit_key=? AND status='已占用'",
        (key,),
    ).fetchone()["v"])
    return {
        "credit_key": key,
        "credit_line_id": credit_line_id or (int(line.get("id")) if line else None),
        "customer": customer,
        "total_amount": total,
        "baseline_used": baseline,
        "used_amount": _money(baseline + receipt_used),
        "committed_amount": 0.0,
        "reserved_amount": _money(receipt_reserved + commit_reserved),
        "receipt_reserved_amount": receipt_reserved,
        "commitment_reserved_amount": commit_reserved,
        "receipt_used_amount": receipt_used,
    }


# ---------------------------------------------------------------------------
# 回执接收 / 入账 / 对账
# ---------------------------------------------------------------------------
def _normalise_receipt(values: dict[str, Any]) -> dict[str, Any]:
    disburse_order_no = str(
        values.get("放款单号") or values.get("disburse_order_no") or values.get("放款单据号")
        or ""
    ).strip()
    bank_serial_no = str(
        values.get("银行流水号") or values.get("bank_serial_no") or ""
    ).strip()
    if not disburse_order_no:
        raise ReceiptError("缺少放款单号：无法把回执挂到原放款业务")
    if not bank_serial_no:
        raise ReceiptError("缺少银行流水号：无法对迟到重发的同号回执去重")
    amount = _money(values.get("回执金额") or values.get("amount") or values.get("金额"))
    if amount <= 0:
        raise ReceiptError("回执金额必须大于 0")
    return {
        "disburse_order_no": disburse_order_no,
        "bank_serial_no": bank_serial_no,
        "amount": amount,
        "bank_result": str(values.get("银行结果") or values.get("bank_result") or "付款成功"),
        "customer": str(values.get("关联客户") or values.get("customer") or "").strip(),
        "credit_line_id": values.get("额度单id") or values.get("credit_line_id"),
        "remark": str(values.get("备注") or values.get("remark") or "").strip(),
    }


def _resolve_context(values: dict[str, Any]) -> dict[str, Any]:
    """把回执补全为可入账的上下文：原放款单、客户、授信额度、经办与责任方。

    放款单号既可以是放款单自身的 id，也可以是关联合同号；入账时统一记成
    放款单号，保证重启后按原放款单号还能把凭据查回来。
    """
    operator = ""
    if values["disburse_order_no"].isdigit():
        from app.store import store

        order = store.find("disburse", int(values["disburse_order_no"]))
        order_no = values["disburse_order_no"]
    else:
        order = _find_disburse(values["disburse_order_no"])
        order_no = values["disburse_order_no"]
    customer = values.get("customer") or ""
    expected_amount = None
    if order is not None:
        order_no = _order_number(order)
        customer = customer or str(order.get("收款账户") or "").split("-")[0].strip()
        expected_amount = _money(order.get("放款金额"))
        operator = str(order.get("经办人员") or "").strip()
    if not customer:
        raise ReceiptError(f"回执未关联到客户：放款单 {order_no} 找不到对应授信")
    credit_line_id = values.get("credit_line_id")
    position = credit_position(customer, int(credit_line_id) if credit_line_id else None)
    if not position.get("credit_line_id"):
        raise ReceiptError(f"客户 {customer} 没有可用授信额度，回执不能入账")
    mismatch = (
        expected_amount is not None and abs(expected_amount - values["amount"]) > 0.001
    )
    responsible_party = operator or "放款经办岗"
    remediation = (
        f"由{responsible_party}核对放款单 {order_no} 金额 {expected_amount:.2f} "
        f"与银行回执 {values['amount']:.2f} 的差异"
        if mismatch else "无需补办"
    )
    return {
        "order": order,
        "disburse_order_no": order_no,
        "customer": customer,
        "credit_line_id": position.get("credit_line_id"),
        "credit_key": position["credit_key"],
        "expected_amount": expected_amount,
        "amount_mismatch": mismatch,
        "responsible_party": responsible_party,
        "remediation": remediation,
    }


def _order_number(order: dict[str, Any]) -> str:
    """稳定的放款单号：显式登记的放款单号优先，否则用放款单 id。"""
    explicit = str(order.get("放款单号") or "").strip()
    if explicit:
        return explicit
    return str(order.get("id") or "").strip()


def _order_aliases(order: dict[str, Any]) -> set[str]:
    aliases = {str(order.get("id") or "").strip(), _order_number(order)}
    contract_no = str(order.get("关联合同") or "").strip()
    if contract_no:
        aliases.add(contract_no)
    return {alias for alias in aliases if alias}


def _receipt_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    amount = _money(data.get("amount"))
    payload = {
        "id": data.get("id"),
        "voucher_no": data.get("voucher_no"),
        "disburse_order_no": data.get("disburse_order_no"),
        "bank_serial_no": data.get("bank_serial_no"),
        "amount": amount,
        "bank_result": data.get("bank_result"),
        "status": data.get("status"),
        "reconciliation_status": data.get("reconciliation_status"),
        "credit_line_id": data.get("credit_line_id"),
        "customer": data.get("customer"),
        "credit_key": data.get("credit_key"),
        "responsible_party": data.get("responsible_party"),
        "remediation": data.get("remediation"),
        "remark": data.get("remark"),
        "received_at": data.get("received_at"),
        "posted_at": data.get("posted_at"),
        "reconciled_at": data.get("reconciled_at"),
        "payment_instruction_count": int(data.get("payment_instruction_count") or 0),
        "posting_count": int(data.get("posting_count") or 0),
        "hold_applied": bool(data.get("hold_applied")),
        "raw": db.loads(data.get("raw")) if isinstance(data.get("raw"), str) else data.get("raw"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
    }
    payload["仍需占用额度"] = (
        amount
        if payload["status"] not in (STATUS_REVERSED, STATUS_REJECTED)
        and payload["reconciliation_status"] != RECON_CONFIRMED
        else 0.0
    )
    return payload


def _order_filter_aliases(disburse_order_no: str) -> set[str]:
    """按放款单号查询时接受 id、登记单号、关联合同号三种等价写法。"""
    value = disburse_order_no.strip()
    aliases = {value}
    from app.store import store

    order = _find_disburse(value)
    if order is not None:
        aliases |= _order_aliases(order)
    return {alias for alias in aliases if alias}


def list_receipts(*, disburse_order_no: str | None = None,
                  bank_serial_no: str | None = None,
                  status: str | None = None,
                  customer: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM receipts WHERE 1=1"
    args: list[Any] = []
    if disburse_order_no:
        aliases = sorted(_order_filter_aliases(disburse_order_no))
        placeholders = ",".join("?" for _ in aliases)
        sql += f" AND disburse_order_no IN ({placeholders})"
        args.extend(aliases)
    if bank_serial_no:
        sql += " AND bank_serial_no=?"
        args.append(bank_serial_no.strip())
    if status:
        sql += " AND status=?"
        args.append(status.strip())
    if customer:
        sql += " AND customer=?"
        args.append(customer.strip())
    sql += " ORDER BY id"
    with db.session() as conn:
        records = conn.execute(sql, args).fetchall()
    return [_receipt_row(record) for record in records]


def get_receipt(receipt_id: int) -> dict[str, Any] | None:
    with db.session() as conn:
        record = conn.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
    return _receipt_row(record) if record is not None else None


def find_receipt(*, disburse_order_no: str | None = None,
                 bank_serial_no: str | None = None) -> dict[str, Any] | None:
    rows = list_receipts(disburse_order_no=disburse_order_no, bank_serial_no=bank_serial_no)
    return rows[0] if rows else None


def _voucher_no_for(conn: sqlite3.Connection, disburse_order_no: str) -> str:
    count = int(conn.execute(
        "SELECT COUNT(*) AS c FROM receipts WHERE disburse_order_no=?", (disburse_order_no,)
    ).fetchone()["c"])
    prefix = f"FR-{_dt.date.today().strftime('%Y%m%d')}"
    seq = count + 1
    while True:
        candidate = f"{prefix}-{seq:04d}"
        exists = conn.execute(
            "SELECT 1 FROM receipts WHERE voucher_no=?", (candidate,)
        ).fetchone()
        if not exists:
            return candidate
        seq += 1


def _event(conn: sqlite3.Connection, receipt_id: int | None, event: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO receipt_events(receipt_id, event, detail, created_at) VALUES(?,?,?,?)",
        (receipt_id, event, detail, db.now()),
    )


def receive_and_post(values: dict[str, Any]) -> dict[str, Any]:
    """接收银行回执并尝试入账；同一银行流水号重复投递只返回首次凭据。

    返回结构：``{"ok": bool, "duplicate": bool, "message": str, "receipt": ...,
    "credit": ..., "todo": ...}``。重复投递时 ``payment_instruction_count``
    保持不变，不会再次指示付款。
    """
    payload = _normalise_receipt(values)
    context = _resolve_context(payload)
    with db.transaction() as conn:
        # 先看银行流水号是否已经入账：迟到重发直接幂等返回。
        existing = conn.execute(
            "SELECT * FROM receipts WHERE bank_serial_no=?", (payload["bank_serial_no"],)
        ).fetchone()
        if existing is not None:
            receipt = _receipt_row(existing)
            position = _recount_position(conn, receipt["credit_key"])
            return {
                "ok": True,
                "duplicate": True,
                "message": (
                    f"银行回执 {receipt['bank_serial_no']} 已处理过，本次为迟到重发，未重复入账"
                ),
                "receipt": receipt,
                "credit": _position_view(position, receipt["customer"], receipt["credit_line_id"]),
                "todo": _todo_row(_todo_for_receipt(conn, receipt["id"])),
            }

        # 入账前再校验额度：未对账的金额也要继续占用，不能被下一笔当作可用余额。
        _ensure_position(
            conn, context["credit_key"], context["credit_line_id"], context["customer"],
        )
        position = _recount_position(conn, context["credit_key"])
        available = _money(position["total_amount"]) - _money(position["used_amount"]) \
            - _money(position["reserved_amount"])
        if payload["amount"] - available > 0.001:
            raise ReceiptError(
                f"授信可用额度不足：可用 {max(available, 0):.2f}，回执 {payload['amount']:.2f}"
            )

        now = db.now()
        voucher_no = _voucher_no_for(conn, context["disburse_order_no"])
        recon = RECON_MISMATCH if context["amount_mismatch"] else RECON_PENDING
        cursor = conn.execute(
            "INSERT INTO receipts(voucher_no, disburse_order_no, bank_serial_no, amount,"
            " bank_result, status, reconciliation_status, credit_line_id, customer,"
            " credit_key, responsible_party, remediation, remark, received_at, posted_at,"
            " payment_instruction_count, posting_count, hold_applied, raw, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (voucher_no, context["disburse_order_no"], payload["bank_serial_no"],
             payload["amount"], payload["bank_result"], STATUS_POSTED, recon,
             context["credit_line_id"], context["customer"], context["credit_key"],
             context["responsible_party"], context["remediation"], payload["remark"],
             now, now, 1, 1, 1, db.dumps({**payload, **{
                 "expected_amount": context["expected_amount"],
                 "amount_mismatch": context["amount_mismatch"],
             }}), now, now),
        )
        receipt_id = int(cursor.lastrowid)
        receipt_no = f"{voucher_no}-R{receipt_id:04d}"
        conn.execute(
            "UPDATE receipts SET voucher_no=?, updated_at=? WHERE id=?",
            (receipt_no, now, receipt_id),
        )
        _event(conn, receipt_id, "银行回执接收",
               f"银行流水 {payload['bank_serial_no']} 金额 {payload['amount']:.2f}")

        # 写入授信待办：对账前挂待核对，对账通过后再转为已对账。
        conn.execute(
            "INSERT INTO credit_todos(receipt_id, credit_key, credit_line_id, customer,"
            " disburse_order_no, bank_serial_no, amount, used_deducted, reconciliation_hold,"
            " status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (receipt_id, context["credit_key"], context["credit_line_id"], context["customer"],
             context["disburse_order_no"], payload["bank_serial_no"], payload["amount"],
             0.0, payload["amount"],
             TODO_HOLD if recon != RECON_CONFIRMED else TODO_DONE, now, now),
        )
        _event(conn, receipt_id, "写入授信待办",
               f"占额 {payload['amount']:.2f}，对账前继续受额度控制")

        position = _recount_position(conn, context["credit_key"])
        _sync_credit_line_row(conn, position)

        # 回执对应的放款单：实际放款日期与回执金额一并回填，便于经办查款。
        order = context["order"]
        if order is not None:
            order["实际放款"] = _today()
            order["放款状态"] = "已到账"
            order["回执金额"] = f"{payload['amount']:.2f}"
            order["银行流水号"] = payload["bank_serial_no"]
            order["回执凭据号"] = receipt_no
            order["放款单号"] = context["disburse_order_no"]
            db.save_module_row("disburse", order, conn)

        # 付款指示只在首次入账时触发一次；同号重发不会再走到这里。
        _event(conn, receipt_id, "付款指示",
               f"gateway={_payment_gateway()}，首次回执只指示一次")

        record = conn.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
        return {
            "ok": True,
            "duplicate": False,
            "message": f"银行回执 {payload['bank_serial_no']} 已入账，凭据 {receipt_no}",
            "receipt": _receipt_row(record),
            "credit": _position_view(position, context["customer"], context["credit_line_id"]),
            "todo": _todo_row(_todo_for_receipt(conn, receipt_id)),
        }


def _todo_for_receipt(conn: sqlite3.Connection, receipt_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM credit_todos WHERE receipt_id=?", (receipt_id,)
    ).fetchone()


def _todo_row(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    return {
        **data,
        "amount": _money(data.get("amount")),
        "used_deducted": _money(data.get("used_deducted")),
        "reconciliation_hold": _money(data.get("reconciliation_hold")),
    }


def _receipt_result(conn: sqlite3.Connection, receipt_id: int, *, message: str,
                    duplicate: bool = False, ok: bool = True) -> dict[str, Any]:
    record = conn.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
    receipt = _receipt_row(record)
    position = _recount_position(conn, receipt["credit_key"])
    return {
        "ok": ok,
        "duplicate": duplicate,
        "message": message,
        "receipt": receipt,
        "credit": _position_view(position, receipt["customer"], receipt["credit_line_id"]),
        "todo": _todo_row(_todo_for_receipt(conn, receipt_id)),
    }


def confirm_reconciliation(receipt_id: int, values: dict[str, Any] | None = None,
                           *, operator: str = "") -> dict[str, Any]:
    """财务确认回执与放款单金额一致：扣减已用额度，释放对账预留。"""
    values = values or {}
    reconciled_amount = values.get("核对金额")
    with db.transaction() as conn:
        record = conn.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
        if record is None:
            raise ReceiptError(f"回执 {receipt_id} 不存在")
        receipt = _receipt_row(record)
        if receipt["status"] in (STATUS_REVERSED, STATUS_REJECTED):
            return _receipt_result(
                conn, receipt_id, duplicate=True,
                message="回执已冲正/拒绝，对账结论保持不变",
            )
        if receipt["reconciliation_status"] == RECON_MISMATCH and reconciled_amount is None:
            raise ReceiptError(
                "该回执金额与放款单不一致，需要用核对金额重新确认或走冲正"
            )
        now = db.now()
        if (reconciled_amount is not None
                and abs(_money(reconciled_amount) - receipt["amount"]) > 0.001):
            conn.execute(
                "UPDATE receipts SET reconciliation_status=?, updated_at=? WHERE id=?",
                (RECON_MISMATCH, now, receipt_id),
            )
            conn.execute(
                "UPDATE credit_todos SET status=?, updated_at=? WHERE receipt_id=?",
                (TODO_HOLD, now, receipt_id),
            )
            _event(conn, receipt_id, "对账金额不符",
                   f"核对 {_money(reconciled_amount):.2f} != 回执 {receipt['amount']:.2f}")
            position = _recount_position(conn, receipt["credit_key"])
            _sync_credit_line_row(conn, position)
            return _receipt_result(
                conn, receipt_id, ok=False,
                message="核对金额与回执金额不一致，回执金额继续占用额度",
            )
        conn.execute(
            "UPDATE receipts SET status=?, reconciliation_status=?, reconciled_at=?, updated_at=?"
            " WHERE id=?",
            (STATUS_RECONCILED, RECON_CONFIRMED, now, now, receipt_id),
        )
        conn.execute(
            "UPDATE credit_todos SET used_deducted=?, reconciliation_hold=0, status=?,"
            " updated_at=? WHERE receipt_id=?",
            (receipt["amount"], TODO_DONE, now, receipt_id),
        )
        _event(conn, receipt_id, "对账完成",
               f"{operator or '财务'} 确认回执与放款单金额一致，扣减已用额度")
        position = _recount_position(conn, receipt["credit_key"])
        _sync_credit_line_row(conn, position)
        return _receipt_result(conn, receipt_id, message="回执已对账，金额计入已用额度")


def reverse_receipt(receipt_id: int, values: dict[str, Any] | None = None) -> dict[str, Any]:
    """冲正一笔尚未对账的回执：保留凭据与责任方，释放对账预留。"""
    values = values or {}
    with db.transaction() as conn:
        record = conn.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
        if record is None:
            raise ReceiptError(f"回执 {receipt_id} 不存在")
        receipt = _receipt_row(record)
        if receipt["status"] == STATUS_REVERSED:
            return _receipt_result(
                conn, receipt_id, duplicate=True, message="回执已冲正，本次重发不再处理",
            )
        now = db.now()
        remark = str(values.get("备注") or values.get("remark") or "").strip()
        conn.execute(
            "UPDATE receipts SET status=?, reconciliation_status=?, remark=?, updated_at=?"
            " WHERE id=?",
            (STATUS_REVERSED, "已冲正", remark or receipt["remark"], now, receipt_id),
        )
        conn.execute(
            "UPDATE credit_todos SET reconciliation_hold=0, status=?, updated_at=?"
            " WHERE receipt_id=?",
            (TODO_REVERSED, now, receipt_id),
        )
        _event(conn, receipt_id, "回执冲正", remark or "经办发起冲正")
        position = _recount_position(conn, receipt["credit_key"])
        _sync_credit_line_row(conn, position)
        return _receipt_result(conn, receipt_id, message="回执已冲正，凭据保留")


# ---------------------------------------------------------------------------
# 授信审批占用：保证下一笔审批看到的是扣掉回执预留后的可用额度
# ---------------------------------------------------------------------------
def approve_credit_request(client: str, amount: Any, *, remark: str = "",
                           credit_line_id: int | None = None,
                           order_key: str | None = None) -> dict[str, Any]:
    """审批一笔新的额度请求。回执占额（含未对账）会先从可用额度里扣掉。"""
    requested = _money(amount)
    if requested <= 0:
        raise ReceiptError("审批金额必须大于 0")
    customer = str(client or "").strip()
    if not customer:
        raise ReceiptError("缺少客户名称")
    position = credit_position(customer, credit_line_id)
    if not position.get("credit_line_id"):
        raise ReceiptError(f"客户 {customer} 没有可用授信额度")
    available = _money(position.get("available_amount"))
    if requested - available > 0.001:
        return {
            "ok": False,
            "message": (
                f"可用额度不足：授信 {position['total_amount']:.2f}，已用 {position['used_amount']:.2f}，"
                f"回执待对账占用 {position['receipt_reserved_amount']:.2f}，"
                f"可用 {available:.2f}，申请 {requested:.2f}"
            ),
            "credit": position,
            "commitment": None,
        }
    key = order_key or f"{customer}:{_dt.datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM credit_commitments WHERE order_key=?", (key,)
        ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "duplicate": True,
                "message": "该审批占用已登记，未重复扣减",
                "commitment": dict(existing),
                "credit": credit_position(customer, credit_line_id),
            }
        _ensure_position(conn, position["credit_key"], position.get("credit_line_id"), customer)
        # 在事务内重新校验一次可用额度，避免并发审批越过预留。
        live = _recount_position(conn, position["credit_key"])
        live_available = _money(live["total_amount"]) - _money(live["used_amount"]) \
            - _money(live["reserved_amount"])
        if requested - live_available > 0.001:
            return {
                "ok": False,
                "message": (
                    f"可用额度不足：可用 {max(live_available, 0):.2f}，申请 {requested:.2f}"
                ),
                "credit": _position_view(live, customer, position.get("credit_line_id")),
                "commitment": None,
            }
        now = db.now()
        conn.execute(
            "INSERT INTO credit_commitments(order_key, credit_key, credit_line_id,"
            " disburse_order_no, applicant, amount, status, remark, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (key, position["credit_key"], position.get("credit_line_id"), key,
             customer, requested, "已占用", remark, now, now),
        )
        live = _recount_position(conn, position["credit_key"])
        _sync_credit_line_row(conn, live)
        refreshed = live
    return {
        "ok": True,
        "duplicate": False,
        "message": f"审批通过，占用额度 {requested:.2f}，可用余额 {_position_view(refreshed, customer, position.get('credit_line_id'))['available_amount']:.2f}",
        "commitment": {
            "order_key": key, "customer": customer, "amount": requested,
            "status": "已占用", "remark": remark,
        },
        "credit": _position_view(refreshed, customer, position.get("credit_line_id")),
    }


def credit_todos(*, credit_line_id: int | None = None,
                 customer: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM credit_todos WHERE 1=1"
    args: list[Any] = []
    if credit_line_id:
        sql += " AND credit_line_id=?"
        args.append(int(credit_line_id))
    if customer:
        sql += " AND customer=?"
        args.append(customer)
    sql += " ORDER BY id"
    with db.session() as conn:
        records = conn.execute(sql, args).fetchall()
    return [_todo_row(record) for record in records]


def ledger_consistency() -> dict[str, Any]:
    """财务刷新账簿时的对账视图：回执口径与授信口径必须一致。"""
    with db.session() as conn:
        receipt_total = _money(conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS v FROM receipts"
            " WHERE status NOT IN (?,?)", (STATUS_REVERSED, STATUS_REJECTED)
        ).fetchone()["v"])
        confirmed_total = _money(conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS v FROM receipts"
            " WHERE status NOT IN (?,?) AND reconciliation_status=?",
            (STATUS_REVERSED, STATUS_REJECTED, RECON_CONFIRMED),
        ).fetchone()["v"])
        held_total = _money(conn.execute(
            "SELECT COALESCE(SUM(reconciliation_hold),0) AS v FROM credit_todos"
            " WHERE status!=?", (TODO_REVERSED,)
        ).fetchone()["v"])
        positions = [dict(record) for record in conn.execute(
            "SELECT * FROM credit_positions"
        ).fetchall()]
        todos = [dict(record) for record in conn.execute("SELECT * FROM credit_todos").fetchall()]
        receipts = [_receipt_row(record) for record in conn.execute(
            "SELECT * FROM receipts ORDER BY id"
        ).fetchall()]
    receipt_used_sum = _money(sum(pos["receipt_used_amount"] for pos in positions))
    receipt_reserved_sum = _money(sum(pos["receipt_reserved_amount"] for pos in positions))
    consistent = (
        abs(receipt_used_sum - confirmed_total) <= 0.001
        and abs(receipt_reserved_sum - held_total) <= 0.001
    )
    return {
        "ok": consistent,
        "message": "回执与授信占额一致" if consistent else "回执与授信占额存在差异，需财务核对",
        "receipt_posted_total": receipt_total,
        "receipt_confirmed_total": confirmed_total,
        "credit_receipt_used_total": receipt_used_sum,
        "receipt_pending_total": _money(receipt_total - confirmed_total),
        "credit_receipt_reserved_total": receipt_reserved_sum,
        "credit_hold_total": held_total,
        "positions": [_position_view(pos, pos.get("customer") or "", pos.get("credit_line_id"))
                      for pos in positions],
        "todos": [_todo_row_dict(t) for t in todos],
        "receipts": receipts,
    }


def _todo_row_dict(data: dict[str, Any]) -> dict[str, Any]:
    return {
        **data,
        "amount": _money(data.get("amount")),
        "used_deducted": _money(data.get("used_deducted")),
        "reconciliation_hold": _money(data.get("reconciliation_hold")),
    }


def seed_demo() -> None:
    """可选的演示数据：模拟一笔迟到重发的回执，不做真实付款。"""
    if os.environ.get("LEDGER_SEED_DEMO", "0") not in ("1", "true", "yes"):
        return
    try:
        receive_and_post({
            "放款单号": "CONT-0009",
            "银行流水号": f"BK{random.randint(100000, 999999)}",
            "回执金额": 25.0,
            "银行结果": "付款成功",
            "备注": "演示回执",
        })
    except Exception:
        pass
