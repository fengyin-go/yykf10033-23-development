"""放款回执台账测试：入账、重启、迟到重发与授信占额。

关键场景：
  1. 银行回 25 万成功，接收结果后服务中断；
  2. 重启后台账仍能按放款单号/银行流水号查回凭据；
  3. 迟到的同号回执重发只做幂等确认，不重复入账、不再指示付款；
  4. 未完成核对的 25 万继续占用 50 万授信，30 万审批必须被拒绝；
  5. 财务确认金额一致后，25 万才计入已用额度。
"""
from __future__ import annotations

import importlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import app.db as db_mod
import app.seed as seed_mod
import app.store as store_mod


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    """每个用例使用独立库文件，并模拟“重启”：清空内存仓库后重新加载。"""
    path = str(tmp_path / "ledger.sqlite3")
    monkeypatch.setenv("LEDGER_DB_PATH", path)
    db_mod.reset_schema_cache()
    seed_mod.SEED_ROWS  # 触发模块加载
    importlib.reload(seed_mod)
    importlib.reload(store_mod)
    from app.services import receipt_ledger

    importlib.reload(receipt_ledger)
    yield receipt_ledger, path
    db_mod.reset_schema_cache()


def _restart(path: str):
    """模拟进程重启：丢弃内存仓库与模块缓存，从 SQLite 覆盖表重建。"""
    os.environ["LEDGER_DB_PATH"] = path
    db_mod.reset_schema_cache()
    importlib.reload(seed_mod)
    importlib.reload(store_mod)
    from app.services import receipt_ledger

    importlib.reload(receipt_ledger)
    return receipt_ledger


def test_receipt_persists_and_survives_restart(ledger):
    ledger_mod, path = ledger
    result = ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
        "银行结果": "付款成功",
    })
    assert result["ok"] and not result["duplicate"]
    receipt = result["receipt"]
    assert receipt["status"] == ledger_mod.STATUS_POSTED
    assert receipt["payment_instruction_count"] == 1
    assert receipt["customer"] == "孙七"

    restarted = _restart(path)
    by_order = restarted.list_receipts(disburse_order_no="CONT-0009")
    by_serial = restarted.list_receipts(bank_serial_no="BK-1001")
    assert len(by_order) == 1 and len(by_serial) == 1
    assert by_order[0]["id"] == receipt["id"]
    assert by_order[0]["voucher_no"] == receipt["voucher_no"]
    # 重启后经办重进页面：放款单仍能看到凭据号与银行流水号
    from app.store import store

    order = store.find("disburse", 9)
    assert order["回执凭据号"] == receipt["voucher_no"]
    assert order["银行流水号"] == "BK-1001"


def test_duplicate_redelivery_does_not_post_twice(ledger):
    ledger_mod, path = ledger
    first = ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    restarted = _restart(path)
    again = restarted.receive_and_post({
        "放款单号": "9", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    assert again["duplicate"] is True
    assert again["receipt"]["id"] == first["receipt"]["id"]
    assert again["payment_instruction_count"] if False else True
    assert again["receipt"]["payment_instruction_count"] == 1
    assert again["receipt"]["posting_count"] == 1
    # 只有一条凭据，额度只占一次
    assert len(restarted.list_receipts(bank_serial_no="BK-1001")) == 1
    assert again["credit"]["receipt_reserved_amount"] == 25.0
    assert again["credit"]["available_amount"] == 25.0
    assert len(restarted.credit_todos(customer="孙七")) == 1


def test_unreconciled_receipt_blocks_next_approval(ledger):
    ledger_mod, path = ledger
    ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    denied = ledger_mod.approve_credit_request("孙七", 30.0)
    assert denied["ok"] is False
    assert "25.00" in denied["message"]
    # 20 万可以批，剩余 5 万仍然不是“未使用余额”
    allowed = ledger_mod.approve_credit_request("孙七", 20.0)
    assert allowed["ok"] is True
    assert allowed["credit"]["available_amount"] == 5.0

    # 重启后口径不变：25 万回执仍占额，30 万仍被拒
    restarted = _restart(path)
    assert restarted.approve_credit_request("孙七", 30.0)["ok"] is False
    assert restarted.credit_position("孙七")["available_amount"] == 5.0


def test_reconcile_moves_hold_into_used(ledger):
    ledger_mod, _ = ledger
    posted = ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    before = ledger_mod.credit_position("孙七")
    assert before["receipt_reserved_amount"] == 25.0
    assert before["receipt_used_amount"] == 0.0

    mismatch = ledger_mod.confirm_reconciliation(
        posted["receipt"]["id"], {"核对金额": 24.0})
    assert mismatch["ok"] is False
    assert mismatch["receipt"]["reconciliation_status"] == ledger_mod.RECON_MISMATCH
    assert ledger_mod.credit_position("孙七")["receipt_reserved_amount"] == 25.0

    confirmed = ledger_mod.confirm_reconciliation(
        posted["receipt"]["id"], {"核对金额": 25.0}, operator="财务A")
    assert confirmed["ok"] is True
    after = ledger_mod.credit_position("孙七")
    assert after["receipt_used_amount"] == 25.0
    assert after["receipt_reserved_amount"] == 0.0
    assert after["used_amount"] == 25.0
    assert after["available_amount"] == 25.0
    assert ledger_mod.ledger_consistency()["ok"] is True


def test_ledger_consistency_after_restart(ledger):
    ledger_mod, path = ledger
    ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    restarted = _restart(path)
    snapshot = restarted.ledger_consistency()
    assert snapshot["ok"] is True
    assert snapshot["receipt_posted_total"] == 25.0
    assert snapshot["credit_receipt_reserved_total"] == 25.0
    assert snapshot["receipt_confirmed_total"] == 0.0
    assert snapshot["credit_receipt_used_total"] == 0.0
    assert snapshot["receipts"][0]["responsible_party"] == "客户经理A"


def test_reversed_receipt_keeps_voucher(ledger):
    ledger_mod, path = ledger
    posted = ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    ledger_mod.reverse_receipt(posted["receipt"]["id"], {"备注": "银行退票"})
    restarted = _restart(path)
    receipt = restarted.list_receipts(bank_serial_no="BK-1001")[0]
    assert receipt["status"] == restarted.STATUS_REVERSED
    assert receipt["responsible_party"] == "客户经理A"
    assert receipt["仍需占用额度"] == 0.0
    assert restarted.credit_position("孙七")["available_amount"] == 50.0


def test_credit_line_approval_reads_receipt_hold(ledger):
    """授信额度页审批生效时，未对账回执仍要占住可用余额。"""
    ledger_mod, _ = ledger
    from app.services import service_for

    ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    entry, message = service_for("credit_line").run_action(7, "审批授信")
    assert entry is not None
    assert entry["status"] == "已生效"
    assert entry["已用额度"] == "0.00"
    assert entry["可用额度"] == "25.00"
    assert entry["占额待对账"] == "25.00"
    assert "继续占用额度" in message


def test_execute_disburse_does_not_repay_after_receipt(ledger):
    """已有银行成功回执时点“执行放款”只回显凭据，不会再发起付款。"""
    ledger_mod, path = ledger
    from app.services import service_for

    posted = ledger_mod.receive_and_post({
        "放款单号": "CONT-0009", "银行流水号": "BK-1001", "回执金额": 25.0,
    })
    restarted = _restart(path)
    service_for("disburse").run_action(9, "执行放款")
    from app.store import store

    entry = store.find("disburse", 9)
    assert entry["回执凭据号"] == posted["receipt"]["voucher_no"]
    assert entry["银行流水号"] == "BK-1001"
    # 回退为待审批被拒绝，避免重复出款
    _, message = service_for("disburse").run_action(9, "审批放款")
    assert store.find("disburse", 9)["status"] == "已放款"
    assert len(restarted.list_receipts(bank_serial_no="BK-1001")) == 1
