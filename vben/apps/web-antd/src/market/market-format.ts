const numberFormat = new Intl.NumberFormat('zh-CN', {
  maximumFractionDigits: 8,
  minimumFractionDigits: 2,
});
const timestampFormat = new Intl.DateTimeFormat('zh-CN', {
  day: '2-digit',
  hour: '2-digit',
  hourCycle: 'h23',
  minute: '2-digit',
  month: '2-digit',
  timeZone: 'UTC',
  year: 'numeric',
});
const shortFormat = new Intl.DateTimeFormat('zh-CN', {
  day: '2-digit',
  hour: '2-digit',
  hourCycle: 'h23',
  minute: '2-digit',
  month: '2-digit',
  timeZone: 'UTC',
});

export const formatNumber = (value: number) => numberFormat.format(value);
export const formatTime = (value: number) => timestampFormat.format(value);
export const formatShortTime = (value: number) => shortFormat.format(value);
