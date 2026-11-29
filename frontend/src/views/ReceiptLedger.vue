<template>
  <section class="receipt-panel">
    <header class="receipt-head">
      <div>
        <h3>放款回执台账</h3>
        <p class="page-desc">
          银行成功回执按银行流水号幂等入账；未完成对账的金额继续占用授信额度，
          财务确认两边金额一致后才计入已用额度。
        </p>
      </div>
      <button class="btn" data-testid="receipt-refresh" type="button" @click="reload">刷新账簿</button>
    </header>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">回执入账总额</span>
        <strong class="stat-value">{{ ledger?.receipt_posted_total ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已对账计入已用</span>
        <strong class="stat-value">{{ ledger?.receipt_confirmed_total ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">待对账仍占额度</span>
        <strong class="stat-value">{{ ledger?.receipt_pending_total ?? 0 }}</strong>
      </article>
      <article class="stat-card" :class="{ mismatch: !ledger?.ok }">
        <span class="stat-label">账簿口径</span>
        <strong class="stat-value">{{ ledger?.ok ? '一致' : '待核对' }}</strong>
      </article>
    </div>

    <p v-if="ledger && !ledger.ok" class="error-text">
      回执侧已用 {{ ledger.credit_receipt_used_total }} / 预留 {{ ledger.credit_receipt_reserved_total }}，
      授信待办侧 {{ ledger.credit_hold_total }}；{{ ledger.message }}
    </p>

    <form class="receipt-form" @submit.prevent="submitReceipt">
      <label>
        <span>放款单号</span>
        <input v-model="form.放款单号" data-testid="receipt-order" placeholder="放款单 id / 合同号" required />
      </label>
      <label>
        <span>银行流水号</span>
        <input v-model="form.银行流水号" data-testid="receipt-serial" placeholder="同号重发只入账一次" required />
      </label>
      <label>
        <span>回执金额</span>
        <input v-model="form.回执金额" data-testid="receipt-amount" type="number" step="0.01" required />
      </label>
      <label>
        <span>银行结果</span>
        <input v-model="form.银行结果" data-testid="receipt-result" />
      </label>
      <button class="btn primary" data-testid="receipt-submit" type="submit" :disabled="busy">
        {{ busy ? '接收中…' : '接收银行回执' }}
      </button>
    </form>

    <form class="receipt-form" @submit.prevent="search">
      <label>
        <span>按放款单号查</span>
        <input v-model="query.放款单号" data-testid="receipt-query-order" placeholder="重启后仍可查" />
      </label>
      <label>
        <span>按银行流水号查</span>
        <input v-model="query.银行流水号" data-testid="receipt-query-serial" />
      </label>
      <button class="btn" data-testid="receipt-query" type="submit">查询凭据</button>
      <button class="btn ghost" type="button" @click="resetQuery">重置</button>
    </form>

    <p v-if="message" :class="messageOk ? 'flow-count' : 'error-text'">{{ message }}</p>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="field in RECEIPT_FIELDS" :key="field">{{ RECEIPT_LABELS[field] }}</th>
          <th>仍需占用额度</th>
          <th>付款指示次数</th>
          <th>需补办</th>
          <th>处理</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="receipt in receipts" :key="receipt.id" :data-testid="`receipt-row-${receipt.id}`">
          <td v-for="field in RECEIPT_FIELDS" :key="field">
            {{ field === 'amount' ? receipt.amount.toFixed(2) : receipt[field] }}
          </td>
          <td>{{ receipt.仍需占用额度.toFixed(2) }}</td>
          <td>{{ receipt.payment_instruction_count }}</td>
          <td>{{ receipt.remediation }}</td>
          <td class="row-actions">
            <button
              v-if="receipt.reconciliation_status !== '已核对' && receipt.status !== '已冲正'"
              class="link"
              type="button"
              :data-testid="`receipt-reconcile-${receipt.id}`"
              @click="reconcile(receipt)"
            >
              确认核对
            </button>
            <button
              v-if="receipt.status !== '已冲正' && receipt.reconciliation_status !== '已核对'"
              class="link"
              type="button"
              :data-testid="`receipt-reverse-${receipt.id}`"
              @click="reverse(receipt)"
            >
              冲正
            </button>
          </td>
        </tr>
        <tr v-if="!receipts.length">
          <td :colspan="RECEIPT_FIELDS.length + 4" class="empty-state">
            暂无放款回执，收到银行成功回执后在此入账
          </td>
        </tr>
      </tbody>
    </table>

    <section v-if="positions.length" class="credit-summary">
      <h4>授信占额</h4>
      <table class="data-table">
        <thead>
          <tr>
            <th>客户</th><th>授信总额</th><th>已用额度</th><th>回执待对账</th>
            <th>审批预留</th><th>可用额度</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="position in positions" :key="position.credit_key">
            <td>{{ position.customer }}</td>
            <td>{{ position.total_amount.toFixed(2) }}</td>
            <td>{{ position.used_amount.toFixed(2) }}</td>
            <td>{{ position.receipt_reserved_amount.toFixed(2) }}</td>
            <td>{{ position.commitment_reserved_amount.toFixed(2) }}</td>
            <td>{{ position.available_amount.toFixed(2) }}</td>
          </tr>
        </tbody>
      </table>
    </section>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'

import { loadLedger, listReceipts, receiveReceipt, reconcileReceipt, reverseReceipt } from '@/api/receipts'
import { RECEIPT_FIELDS, RECEIPT_LABELS } from '@/data/modules'
import type { LedgerSnapshot, Receipt } from '@/data/types'

const receipts = ref<Receipt[]>([])
const ledger = ref<LedgerSnapshot | null>(null)
const positions = ref<LedgerSnapshot['positions']>([])
const message = ref('')
const messageOk = ref(true)
const busy = ref(false)
const form = ref({ 放款单号: '', 银行流水号: '', 回执金额: '', 银行结果: '付款成功' })
const query = ref({ 放款单号: '', 银行流水号: '' })

async function reload() {
  try {
    const [rows, snapshot] = await Promise.all([listReceipts(query.value), loadLedger()])
    receipts.value = rows.items
    ledger.value = snapshot
    positions.value = snapshot.positions
  } catch (error) {
    message.value = error instanceof Error ? error.message : '台账读取失败'
    messageOk.value = false
  }
}

async function submitReceipt() {
  busy.value = true
  message.value = ''
  try {
    const result = await receiveReceipt({
      放款单号: form.value.放款单号,
      银行流水号: form.value.银行流水号,
      回执金额: Number(form.value.回执金额),
      银行结果: form.value.银行结果,
    })
    message.value = result.duplicate
      ? `${result.message}（付款指示次数 ${result.receipt.payment_instruction_count}）`
      : result.message
    messageOk.value = true
    form.value.银行流水号 = ''
    form.value.回执金额 = ''
    await reload()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '回执入账失败'
    messageOk.value = false
  } finally {
    busy.value = false
  }
}

async function search() {
  await reload()
}

async function resetQuery() {
  query.value = { 放款单号: '', 银行流水号: '' }
  await reload()
}

async function reconcile(receipt: Receipt) {
  try {
    const result = await reconcileReceipt(receipt.id, { 核对金额: receipt.amount }, '财务')
    message.value = result.message
    messageOk.value = result.ok
    await reload()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '对账失败'
    messageOk.value = false
  }
}

async function reverse(receipt: Receipt) {
  try {
    const result = await reverseReceipt(receipt.id, '经办发起冲正')
    message.value = result.message
    messageOk.value = result.ok
    await reload()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '冲正失败'
    messageOk.value = false
  }
}

onMounted(reload)
</script>
