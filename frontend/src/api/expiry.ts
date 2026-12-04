import { api } from './client'

export type ExpiryCycle = 'none' | 'month' | 'quarter' | 'year'

export interface ExpiryItem {
  id: number
  name: string
  site: string
  expiry_date: string
  cycle: ExpiryCycle
  amount: number | null
  remind_days: number
  note: string
  enabled: boolean
  last_notified_on?: string | null
  created_at?: string | null
  updated_at?: string | null
  days_left?: number | null
  status?: 'overdue' | 'today' | 'soon' | 'ok'
}

export interface ExpiryItemPayload {
  name: string
  site?: string
  expiry_date: string
  cycle?: ExpiryCycle
  amount?: number | null
  remind_days?: number
  note?: string
  enabled?: boolean
}

export const expiryApi = {
  /** 列出所有到期记录（按到期日升序） */
  list: () => api.get<ExpiryItem[]>('/api/expiry/'),
  /** 新增记录 */
  create: (data: ExpiryItemPayload) => api.post<ExpiryItem>('/api/expiry/', data),
  /** 更新记录 */
  update: (id: number, data: Partial<ExpiryItemPayload>) => api.put<ExpiryItem>(`/api/expiry/${id}`, data),
  /** 删除记录 */
  remove: (id: number) => api.delete(`/api/expiry/${id}`),
  /** 已续费：顺延一个周期 */
  renew: (id: number) => api.post<ExpiryItem>(`/api/expiry/${id}/renew`),
  /** 立即巡检并推送（调试/手动触发） */
  checkNow: () => api.post<{ notified: number }>('/api/expiry/check-now'),
}
