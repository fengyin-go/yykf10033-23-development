"""放款管理领域服务：状态流转 + 放款回执台账联动。

原来 ``审批放款`` 只是把状态改成“已放款”，银行付款成功没有凭据可查；
现在回执接收、入账、对账都落在 SQLite 台账（见 ``receipt_ledger``），
放款单自身只需要保留回执凭据号、银行流水号等可见字段。

约定：
* ``审批放款`` 允许把状态改为“已放款”，但实际入账要等银行回执；
* ``执行放款`` 是向银行发起付款的入口，若已有同号成功回执，直接返回
  该回执，不再次指示付款；
* 已入账的放款单不能回退为“待审批”，避免重复出款。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class DisburseService(BaseModuleService):
    MODULE = "disburse"
    ENTITY = "放款单"
    OPERATION_TERM = "审批放款"
    LIST_FIELDS = ["关联合同", "放款金额", "收款账户", "计划放款", "实际放款", "放款状态",
                   "经办人员", "回执凭据号", "银行流水号", "备注说明"]
    REQUIRED_FIELDS = ["关联合同", "放款金额", "收款账户"]
    STATUS_ORDER = ["草稿", "待审批", "已放款", "已冻结"]
    ACTION_RULES = {"审批放款": "已放款", "冻结放款": "已冻结", "执行放款": "待审批"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "执行放款":
            return self._execute(entry)
        return self._transition(entry, action)

    def _transition(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if target == "待审批" and entry.get("回执凭据号"):
            return entry, "该放款单已有银行成功回执，不能回退为待审批以免重复付款"
        entry["status"] = target
        entry["pending"] = target != self.STATUS_ORDER[-1]
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        if action == "审批放款":
            entry["放款状态"] = "待银行回执"
            entry["实际放款"] = "—"
        self._persist(entry)
        return entry, f"{self.ENTITY}已{action}"

    def _execute(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """向银行发起付款。已有成功回执时只回显凭据，不重复指示付款。"""
        from app.services import receipt_ledger

        existing = receipt_ledger.list_receipts(disburse_order_no=str(entry.get("id")))
        posted = [item for item in existing
                  if item["status"] not in (receipt_ledger.STATUS_REVERSED,
                                            receipt_ledger.STATUS_REJECTED)]
        if posted:
            receipt = posted[0]
            entry["status"] = "已放款"
            entry["pending"] = False
            entry["放款状态"] = "已到账"
            entry["回执凭据号"] = receipt["voucher_no"]
            entry["银行流水号"] = receipt["bank_serial_no"]
            self._persist(entry)
            return entry, (
                f"银行回执 {receipt['bank_serial_no']} 已入账，凭据 {receipt['voucher_no']}，"
                "本次不再重复指示付款"
            )
        entry["status"] = "待审批"
        entry["pending"] = True
        entry["放款状态"] = "待银行回执"
        self._persist(entry)
        return entry, f"{self.ENTITY}已提交银行付款，等待回执入账"

    def _persist(self, entry: dict[str, Any]) -> None:
        from app.store import store

        store.persist(self.MODULE, entry)


def _selfcheck() -> None:  # pragma: no cover - 仅便于手工核对字段口径
    assert "回执凭据号" in DisburseService.LIST_FIELDS
