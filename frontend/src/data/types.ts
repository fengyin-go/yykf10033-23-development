/** 纯前端数据层的公共类型：与全栈版后端返回的结构保持一致，换回后端时页面不用改。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}

/** 放款回执台账：银行成功回执、授信占额与对账待办。 */
export type Receipt = {
  id: number
  voucher_no: string
  disburse_order_no: string
  bank_serial_no: string
  amount: number
  bank_result: string
  status: string
  reconciliation_status: string
  credit_line_id: number | null
  customer: string
  responsible_party: string
  remediation: string
  remark: string
  received_at: string
  posted_at: string | null
  reconciled_at: string | null
  payment_instruction_count: number
  posting_count: number
  /** 对账完成前仍继续占用授信额度的金额 */
  仍需占用额度: number
  created_at: string
  updated_at: string
}

export type CreditPosition = {
  credit_key: string
  credit_line_id: number | null
  customer: string
  total_amount: number
  used_amount: number
  committed_amount: number
  receipt_reserved_amount: number
  commitment_reserved_amount: number
  reserved_amount: number
  available_amount: number
  receipt_used_amount: number
}

export type CreditTodo = {
  id: number
  receipt_id: number
  credit_line_id: number | null
  customer: string
  disburse_order_no: string
  bank_serial_no: string
  amount: number
  used_deducted: number
  reconciliation_hold: number
  status: string
  created_at: string
  updated_at: string
}

export type ReceiptActionResult = {
  ok: boolean
  duplicate: boolean
  message: string
  receipt: Receipt
  credit: CreditPosition
  todo: CreditTodo | null
}

export type LedgerSnapshot = {
  ok: boolean
  message: string
  receipt_posted_total: number
  receipt_confirmed_total: number
  credit_receipt_used_total: number
  receipt_pending_total: number
  credit_receipt_reserved_total: number
  credit_hold_total: number
  positions: CreditPosition[]
  todos: CreditTodo[]
  receipts: Receipt[]
}
