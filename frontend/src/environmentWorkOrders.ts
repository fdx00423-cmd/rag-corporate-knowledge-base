export const orderStates = {
  pending_dispatch: '待派工',
  assigned: '待接单',
  in_progress: '维修中',
  pending_verification: '待验收',
  closed: '已关闭',
  legacy_processed: '历史已处理',
} as const

export const orderActions = {
  assign: '派工 / 转派',
  accept: '接单',
  submit: '提交维修结果',
  return: '退回返修',
  handoff_department: '返回本部门管理员',
  verify: '验收并关闭',
} as const

export type OrderState = keyof typeof orderStates
export type OrderAction = keyof typeof orderActions
export type OrderEventAction = OrderAction | 'auto_assign' | 'queue'
export function orderStateLabel(state: OrderState, currentAction?: OrderEventAction | null) {
  return state === 'in_progress' && currentAction === 'return' ? '返修中' : orderStates[state]
}
export type AlarmTarget = { id: string; device_id: string }

export interface WorkOrder extends AlarmTarget {
  device_name: string
  location: string
  mode: 'live' | 'demo'
  metric: 'temperature' | 'humidity'
  reading: number
  threshold_value: number
  state: OrderState
  revision: number
  owner: string | null
  owner_id: number | null
  owner_unavailable: boolean
  overdue: boolean
  opened_at: number
  recovered_at: number | null
  deadline_at: number | null
  resolution: string | null
}

export interface WorkOrderDetail extends WorkOrder {
  actions: OrderAction[]
  department_managers?: WorkOrderOwner[]
  verification_block?: string | null
  proof?: { value: number; received_at: number } | null
  events: {
    revision: number
    action: OrderEventAction
    actor: string
    owner: string | null
    note: string | null
    cause: string | null
    measured_value: number | null
    measured_at: number | null
    happened_at: number
  }[]
}

export interface WorkOrderOwner { id: number; username: string; department: string | null }

export const orderUrl = (alarm: AlarmTarget) => '/environment/devices/' + alarm.device_id + '/alarms/' + alarm.id + '/work-order'
export const orderTime = (seconds: number) => new Date(seconds * 1000).toLocaleString('zh-CN', { hour12: false })
export const orderMetric = { temperature: '温度', humidity: '相对湿度' }
export const orderUnit = { temperature: '℃', humidity: '%RH' }
