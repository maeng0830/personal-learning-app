import { object, required } from './quiz-api'

export function amount(raw: unknown) {
  required(typeof raw === 'string' && /^\d+(\.\d+)?$/.test(raw))
  return raw.includes('.') ? raw.replace(/0+$/, '').replace(/\.$/, '') : raw
}

export function readBudget(value: unknown) {
  required(object(value) && typeof value.month === 'string' && /^\d{4}-\d{2}$/.test(value.month)
    && typeof value.reconciliation_required === 'boolean')
  return {
    month: value.month, limit: amount(value.limit_usd), remaining: amount(value.remaining_usd),
    settled: amount(value.settled_usd), reserved: amount(value.reserved_usd), held: value.reconciliation_required,
  }
}
