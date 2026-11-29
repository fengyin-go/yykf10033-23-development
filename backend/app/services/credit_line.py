"""授信额度领域服务：审批授信时把回执占额一并计入额度视图。

额度单不再只存一个静态“已用额度”。审批授信生效后要按回执台账重算：
已用 = 基线已用 + 已对账回执；可用 = 授信总额 - 已用 - 待对账/审批预留。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class CreditLineService(BaseModuleService):
    MODULE = "credit_line"
    ENTITY = "额度单"
    OPERATION_TERM = "审批授信"
    LIST_FIELDS = ["关联客户", "授信金额", "已用额度", "可用额度", "授信起日", "授信止日",
                   "额度状态", "占额待对账", "备注说明"]
    REQUIRED_FIELDS = ["关联客户", "授信金额", "已用额度"]
    STATUS_ORDER = ["草稿", "待审批", "已生效", "已冻结"]
    ACTION_RULES = {"审批授信": "已生效", "调整额度": "待审批", "冻结额度": "已冻结"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if action == "审批授信":
            return self._approve(entry)
        entry["status"] = target
        entry["pending"] = target != self.STATUS_ORDER[-1]
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        self._persist(entry)
        return entry, f"{self.ENTITY}已{action}"

    def _approve(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """审批授信生效：回执占额（含未对账）先从可用额度里扣掉。"""
        from app.services import receipt_ledger

        customer = str(entry.get("关联客户") or "").strip()
        entry["status"] = "已生效"
        entry["pending"] = False
        entry["abnormal"] = False
        position = receipt_ledger.credit_position(customer, int(entry.get("id") or 0))
        if position.get("total_amount", 0) > 0:
            entry["已用额度"] = f"{position['used_amount']:.2f}"
            entry["可用额度"] = f"{position['available_amount']:.2f}"
            entry["占额待对账"] = f"{position['receipt_reserved_amount']:.2f}"
        self._persist(entry)
        reserved = position.get("receipt_reserved_amount", 0.0)
        if reserved:
            return entry, (
                f"{self.ENTITY}已审批授信；{reserved:.2f} 回执尚未对账，"
                "继续占用额度，不计入可用余额"
            )
        return entry, f"{self.ENTITY}已审批授信"

    def _persist(self, entry: dict[str, Any]) -> None:
        from app.store import store

        store.persist(self.MODULE, entry)
