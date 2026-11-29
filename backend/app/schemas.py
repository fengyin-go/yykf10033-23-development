"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None


class ReceiptPayload(BaseModel):
    """银行回执：放款单号定位原业务，银行流水号做幂等去重键。

    ``extra="allow"`` 让调用方既可以用中文键（放款单号/银行流水号/回执金额）
    直接放在顶层，也可以走 ``values`` 包装。
    """

    model_config = ConfigDict(extra="allow")

    values: dict[str, Any] = Field(default_factory=dict)
    disburse_order_no: str | None = None
    bank_serial_no: str | None = None
    amount: float | None = None
    remark: str | None = None


class ReceiptReconcilePayload(BaseModel):
    """对账/冲正：核对金额与回执金额一致后才释放对账预留。"""

    model_config = ConfigDict(extra="allow")

    values: dict[str, Any] = Field(default_factory=dict)
    operator: str | None = None
    reconciled_amount: float | None = None
    remark: str | None = None
