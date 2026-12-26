import type { QuantDemoExecution } from '#/api/quant';

// 旧版健康接口使用 reason，设置页和模式页使用 execution_blocker。
export function demoExecutionLabel(demo?: null | QuantDemoExecution) {
  const reason = demo?.execution_blocker ?? demo?.reason;
  switch (reason) {
    case 'demo_execution_not_composed': {
      return '执行服务未接入';
    }
    case 'demo_execution_recovery_required': {
      return '订单状态待核对';
    }
    case 'demo_workflow_store_unavailable': {
      return '工作流存储不可用';
    }
    case 'demo_credentials_unavailable': {
      return '账户凭据不可用';
    }
    case 'demo_execution_standby': {
      if (demo?.execution_composed && demo.execution_ready === false) {
        return '已接入，自动交易关闭';
      }
    }
  }
  if (!reason && demo?.enabled === false) return '未启用';
  if (!reason && demo?.execution_ready === true) return '执行服务已就绪';
  return '暂时无法确认执行状态';
}
