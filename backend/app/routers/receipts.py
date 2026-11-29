"""放款回执与授信占额接口。

银行回执、授信待办、对账结论都要能在进程重启后按放款单号或银行流水号查回，
所以这些接口只操作 SQLite 台账，不依赖内存仓库的临时状态。

路由顺序：本路由必须先于通用 ``/{module}/{entry_id}`` 注册，否则
``/api/disburse/receipts`` 会被当成 entry_id 解析。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.schemas import EntryPayload, ReceiptPayload, ReceiptReconcilePayload
from app.services import receipt_ledger
from app.services.receipt_ledger import ReceiptError

router = APIRouter(prefix="/api", tags=["放款回执"])


def _run(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except ReceiptError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 查询：放款回执凭据、授信待办、账簿一致性与放款单/额度单原记录
# ---------------------------------------------------------------------------
@router.get("/disburse/receipts")
def list_receipts(
    disburse_order_no: str | None = Query(default=None, alias="放款单号"),
    bank_serial_no: str | None = Query(default=None, alias="银行流水号"),
    status: str | None = Query(default=None),
    customer: str | None = Query(default=None),
) -> dict[str, Any]:
    items = receipt_ledger.list_receipts(
        disburse_order_no=disburse_order_no,
        bank_serial_no=bank_serial_no,
        status=status,
        customer=customer,
    )
    return {"items": items, "total": len(items)}


@router.get("/disburse/receipts/ledger")
def ledger() -> dict[str, Any]:
    """财务刷新账簿时的统一口径：回执总额、已对账金额、授信侧已用/预留。"""
    return receipt_ledger.ledger_consistency()


@router.get("/disburse/receipts/{receipt_id}")
def get_receipt(receipt_id: int) -> dict[str, Any]:
    receipt = receipt_ledger.get_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"放款回执 {receipt_id} 不存在")
    return receipt


def _values(payload) -> dict[str, Any]:
    """请求体既支持 ``{"values": {...}}``，也支持顶层字段直填（中英文键均可）。"""
    values = dict(payload.values or {})
    extra = dict(getattr(payload, "model_extra", None) or {})
    for key, value in extra.items():
        values.setdefault(key, value)
    for key in ("disburse_order_no", "bank_serial_no", "amount",
                "reconciled_amount", "remark"):
        value = getattr(payload, key, None)
        if value is not None and key not in values:
            values[key] = value
    return values


@router.post("/disburse/receipts")
def receive_receipt(payload: ReceiptPayload) -> dict[str, Any]:
    """接收银行付款回执并幂等入账。

    同一银行流水号无论重复投递多少次，都只返回首次入账的凭据，
    ``payment_instruction_count`` 保持为 1，不会再次指示付款。
    """
    return _run(receipt_ledger.receive_and_post, _values(payload))


@router.post("/disburse/receipts/{receipt_id}/reconcile")
def reconcile_receipt(receipt_id: int, payload: ReceiptReconcilePayload) -> dict[str, Any]:
    """财务核对回执与放款单金额：一致才计入已用额度并释放对账预留。"""
    return _run(
        receipt_ledger.confirm_reconciliation, receipt_id,
        _values(payload), operator=payload.operator or "",
    )


@router.post("/disburse/receipts/{receipt_id}/reverse")
def reverse_receipt(receipt_id: int, payload: ReceiptReconcilePayload) -> dict[str, Any]:
    """冲正尚未对账的回执，保留凭据与责任方，释放对账预留。"""
    return _run(receipt_ledger.reverse_receipt, receipt_id, _values(payload))


# ---------------------------------------------------------------------------
# 授信占额：额度单视角与审批入口
# ---------------------------------------------------------------------------
@router.get("/credit_line/{credit_line_id}/position")
def credit_position(credit_line_id: int) -> dict[str, Any]:
    from app.store import store

    line = store.find("credit_line", credit_line_id)
    if line is None:
        raise HTTPException(status_code=404, detail=f"额度单 {credit_line_id} 不存在")
    customer = str(line.get("关联客户") or "").strip()
    position = receipt_ledger.credit_position(customer, credit_line_id)
    return {
        "credit_line": line,
        "position": position,
        "todos": receipt_ledger.credit_todos(credit_line_id=credit_line_id, customer=customer),
        "receipts": receipt_ledger.list_receipts(customer=customer),
    }


@router.get("/credit_line/{credit_line_id}/todos")
def credit_todos(credit_line_id: int) -> dict[str, Any]:
    items = receipt_ledger.credit_todos(credit_line_id=credit_line_id)
    return {"items": items, "total": len(items)}


@router.post("/credit_line/approvals")
def approve_request(payload: EntryPayload) -> dict[str, Any]:
    """审批一笔新的额度请求，回执占额（含未对账）先从可用额度里扣减。"""
    values = payload.values
    client = str(values.get("关联客户") or values.get("客户") or values.get("client") or "").strip()
    amount = values.get("申请金额") or values.get("amount") or values.get("金额")
    credit_line_id = values.get("额度单id") or values.get("credit_line_id")
    return _run(
        receipt_ledger.approve_credit_request,
        client, amount,
        remark=str(values.get("备注") or values.get("remark") or ""),
        credit_line_id=int(credit_line_id) if credit_line_id else None,
        order_key=values.get("审批单号") or values.get("order_key"),
    )
