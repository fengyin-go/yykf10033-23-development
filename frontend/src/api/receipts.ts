import { request } from './client'
import type {
  CreditPosition,
  CreditTodo,
  LedgerSnapshot,
  Receipt,
  ReceiptActionResult,
} from '@/data/types'

/**
 * 放款回执台账接口：银行回执、授信占额与对账。
 * 路径统一走 /api/disburse/receipts，避免落到通用的 /api/{module}/{entry_id}。
 */
export async function listReceipts(query: {
  放款单号?: string
  银行流水号?: string
  customer?: string
  status?: string
} = {}): Promise<{ items: Receipt[]; total: number }> {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value) params.set(key, value)
  }
  const suffix = params.toString() ? `?${params.toString()}` : ''
  const response = await request(`/api/disburse/receipts${suffix}`)
  if (!response.ok) throw new Error('放款回执读取失败')
  return await response.json()
}

export async function receiveReceipt(values: Record<string, string | number>): Promise<ReceiptActionResult> {
  const response = await request('/api/disburse/receipts', {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  if (!response.ok) throw new Error((await response.json().catch(() => ({ detail: '回执入账失败' }))).detail)
  return await response.json()
}

export async function reconcileReceipt(
  id: number,
  values: { 核对金额?: number; 备注?: string } = {},
  operator = '',
): Promise<ReceiptActionResult> {
  const response = await request(`/api/disburse/receipts/${id}/reconcile`, {
    method: 'POST',
    body: JSON.stringify({ values, operator }),
  })
  if (!response.ok) throw new Error((await response.json().catch(() => ({ detail: '对账失败' }))).detail)
  return await response.json()
}

export async function reverseReceipt(id: number, remark = ''): Promise<ReceiptActionResult> {
  const response = await request(`/api/disburse/receipts/${id}/reverse`, {
    method: 'POST',
    body: JSON.stringify({ values: { 备注: remark } }),
  })
  if (!response.ok) throw new Error((await response.json().catch(() => ({ detail: '冲正失败' }))).detail)
  return await response.json()
}

export async function loadLedger(): Promise<LedgerSnapshot> {
  const response = await request('/api/disburse/receipts/ledger')
  if (!response.ok) throw new Error('回执账簿读取失败')
  return await response.json()
}

export async function loadCreditPosition(creditLineId: number): Promise<{
  credit_line: Record<string, string | number | boolean>
  position: CreditPosition
  todos: CreditTodo[]
  receipts: Receipt[]
}> {
  const response = await request(`/api/credit_line/${creditLineId}/position`)
  if (!response.ok) throw new Error('授信占额读取失败')
  return await response.json()
}

export async function approveCreditRequest(values: Record<string, string | number>): Promise<{
  ok: boolean
  message: string
  credit: CreditPosition
}> {
  const response = await request('/api/credit_line/approvals', {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  if (!response.ok) throw new Error((await response.json().catch(() => ({ detail: '审批失败' }))).detail)
  return await response.json()
}
