"""内存数据仓库：给每个业务模块准备一份可筛选、可流转的示例数据。

真实项目里这里会换成数据库访问层；当前实现只依赖标准库，保证克隆下来就能起。
新建或流转过的放款单、额度单会同时写入 SQLite 覆盖表，进程重启后先读覆盖再
读示例数据，保证经办重进页面仍能看到中断前的单据。
"""
from __future__ import annotations

from typing import Any

from app.seed import SEED_ROWS


class Store:
    def __init__(self) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()
        }
        self._load_persisted_rows()

    def _load_persisted_rows(self) -> None:
        try:
            from app import db

            persisted = db.load_module_rows()
        except Exception:  # 数据库尚未就绪时仍允许内存模式运行
            return
        for module, payload in persisted:
            rows = self.rows(module)
            entry_id = int(payload.get("id") or 0)
            for index, row in enumerate(rows):
                if int(row.get("id", 0)) == entry_id:
                    merged = dict(row)
                    merged.update(payload)
                    rows[index] = merged
                    break
            else:
                rows.append(dict(payload))

    def module_names(self) -> list[str]:
        return sorted(self._tables)

    def rows(self, module: str) -> list[dict[str, Any]]:
        return self._tables.setdefault(module, [])

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        for row in self.rows(module):
            if int(row.get("id", 0)) == entry_id:
                return row
        return None

    def persist(self, module: str, row: dict[str, Any] | None = None) -> None:
        """把放款单/额度单等需要跨重启保留的行写进覆盖表。"""
        if module not in ("disburse", "credit_line"):
            return
        from app import db

        if row is not None:
            db.save_module_row(module, row)
            return
        for item in self.rows(module):
            db.save_module_row(module, item)

    def persist_all(self) -> None:
        for module in ("disburse", "credit_line"):
            self.persist(module)

    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}


store = Store()
