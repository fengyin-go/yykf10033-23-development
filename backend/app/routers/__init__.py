"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import receipts, resource

# 回执路由必须放在通用资源路由之前：/api/disburse/receipts 不能被
# /api/{module}/{entry_id} 抢先匹配。
ROUTERS = [receipts, resource]
