// 只展示已知错误的说明，避免透传上游响应、地址或查询参数。
export function marketAccessMessage(detail: unknown) {
  if (!detail || typeof detail !== 'object' || !('code' in detail)) return '';
  switch (detail.code) {
    case 'region_unavailable': {
      return '币安因地区限制拒绝了公开行情请求（HTTP 451）。请确认当前环境的访问资格。';
    }
    case 'rate_limited': {
      return '币安已限制请求频率（HTTP 429），请稍后再试。';
    }
    case 'ip_banned': {
      return '币安已暂停该网络的访问（HTTP 418），请等待限制解除。';
    }
    case 'collection_timeout':
    case 'request_timeout': {
      return '本轮币安行情采集超时，请稍后刷新。';
    }
    case 'no_snapshot': {
      return '尚未采集行情，请打开交易池或刷新市场总览。';
    }
    case 'stale_snapshot': {
      return '上次行情已过期，请刷新市场总览。';
    }
    default: {
      return '';
    }
  }
}
