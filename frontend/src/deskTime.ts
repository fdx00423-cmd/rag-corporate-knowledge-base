export type DeskTime = string | number | null | undefined

const beijingTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})

export function timeMillis(value: DeskTime): number {
  if (value == null || value === '') return NaN
  if (typeof value === 'number' || /^\d+(\.\d+)?$/.test(value)) return Number(value) * 1000
  // Legacy SQL timestamps without an explicit offset are stored in UTC.
  const iso = value.trim().replace(' ', 'T')
  return Date.parse(/^\d{4}-\d\d-\d\dT[\d:.]+$/.test(iso) ? iso + 'Z' : iso)
}

export function deskTime(value: DeskTime): string {
  const ms = timeMillis(value)
  return Number.isFinite(ms) ? beijingTime.format(ms) : '未记录'
}
