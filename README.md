# 信贷审批协作台

客户经理、风控专员和审批主管协同受理贷款申请、执行风险评估、多层审批放款并跟踪贷后管理。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 贷款申请 | `application` | 申请单 | 申请人、身份证号、贷款金额 |
| 风险评估 | `risk_assess` | 评估单 | 关联申请、信用评分、收入负债比 |
| 审批流程 | `approval` | 审批单 | 关联申请、审批节点、审批人员 |
| 合同签订 | `contract` | 合同 | 关联申请、合同编号、借款金额 |
| 放款管理 | `disburse` | 放款单 | 关联合同、放款金额、收款账户 |
| 还款记录 | `repayment` | 还款记录 | 关联合同、应还日期、应还金额 |
| 催收管理 | `collection` | 催收单 | 关联合同、逾期金额、逾期天数 |
| 抵押物管理 | `collateral` | 抵押物 | 关联申请、抵押物类型、评估价值 |
| 客户档案 | `customer_profile` | 客户 | 客户姓名、身份证号、联系电话 |
| 授信额度 | `credit_line` | 额度单 | 关联客户、授信金额、已用额度 |
| 贷后检查 | `review_report` | 检查单 | 关联合同、检查类型、检查结论 |
| 费用管理 | `fee_mgmt` | 费用单 | 关联合同、费用类型、费用金额 |
| 担保管理 | `guarantee` | 担保单 | 关联申请、担保人、担保方式 |
| 渠道管理 | `channel_mgmt` | 渠道单 | 渠道名称、合作类型、引流数量 |
| 产品配置 | `product` | 产品单 | 产品名称、利率区间、期限范围 |
| 提前还款 | `early_settle` | 提前还款单 | 关联合同、剩余本金、申请日期 |
| 罚息管理 | `overdue_penalty` | 罚息单 | 关联合同、逾期本金、罚息天数 |
| 黑名单管理 | `blacklist` | 黑名单 | 人员姓名、身份证号、列入原因 |
| 报表统计 | `report` | 报表 | 报表名称、统计周期、放款总额 |
| 内审稽核 | `internal_audit` | 审计单 | 审计范围、审计日期、抽样笔数 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 每个模块仍保留独立`backend/app/services/<模块>.py`；纯前端保留
  `frontend/src/domain/<模块>.ts`，用于承载各模块的业务规则。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 放款回执与授信占额

放款管理除了改“已放款”状态，还维护一份落盘的银行回执台账
（`backend/app/services/receipt_ledger.py`，数据在 SQLite）。银行付款成功后，
回执和授信占额一起持久化，进程重启后仍可按原放款单号或银行流水号查询。

| 接口 | 说明 |
| --- | --- |
| `POST /api/disburse/receipts` | 接收银行回执并幂等入账；同号重发只返回首次凭据 |
| `GET /api/disburse/receipts?放款单号=…` | 按放款单号查回执（接受 id / 登记单号 / 合同号） |
| `GET /api/disburse/receipts?银行流水号=…` | 按银行流水号查回执与责任方 |
| `GET /api/disburse/receipts/ledger` | 财务刷新账簿：回执总额与授信已用/预留是否一致 |
| `POST /api/disburse/receipts/{id}/reconcile` | 财务核对金额一致后计入已用额度 |
| `POST /api/disburse/receipts/{id}/reverse` | 冲正未对账回执，凭据保留 |
| `GET /api/credit_line/{id}/position` | 额度单当前占额与回执待办 |
| `POST /api/credit_line/approvals` | 审批新额度请求，未对账回执仍先占用额度 |

口径：

- 回执以银行流水号为唯一键，一次成功回执只入账一次，`payment_instruction_count` 不会增加；
- 未对账的回执金额计入 `receipt_reserved_amount`，继续受额度控制，不算未使用余额；
- 只有财务确认“回执金额 == 放款单金额”后，才转为 `receipt_used_amount` 并释放预留；
- 可用额度 = 授信总额 − 已用额度（基线 + 已对账回执）− 预留（待对账回执 + 审批占用）；
- 台账库默认在 `backend/var/ledger.sqlite3`，可用 `LEDGER_DB_PATH` 指向其他位置。

