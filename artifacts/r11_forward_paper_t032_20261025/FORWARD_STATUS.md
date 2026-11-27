# R11 Forward Status

- run mode: `real_boundary`
- forward gap count: `7`
- rejection threshold: annualized return >= `5.7%` after `20` real observations

## Conditional

- observations: `20 / 20`
- decision: `enter`
- entry IV: `52.42`
- trailing median: `38.894999999999996`
- equity: `53717.34089337914`; cumulative PnL: `3717.3408933791434` USDT
- active positions: `10`; cap: `10`; margin: `4800.0` / `480.0` USDT per position; spread: `3.3613431621572305`%
- annualized: `115.95%`; Sharpe: `3.988`; maxDD: `-0.32%`; CVaR99: `-0.08%`
- gate: `comparison_ready`

## Unconditional

- observations: `23 / 20`
- decision: `unconditional`
- entry IV: `unknown`
- trailing median: `unknown`
- equity: `54617.78839893999`; cumulative PnL: `4617.7883989399925` USDT
- active positions: `10`; cap: `10`; margin: `4800.0` / `480.0` USDT per position; spread: `3.3613431621572305`%
- annualized: `158.14%`; Sharpe: `3.718`; maxDD: `-0.36%`; CVaR99: `-0.05%`
- gate: `comparison_ready`

## Missed Dates

| missed dates | gap days | reason |
|---|---:|---|
| 2026-10-28, 2026-10-29 | 2 | watchdog_down |
| 2026-11-05 | 1 | watchdog_down |
| 2026-11-08, 2026-11-09 | 2 | watchdog_down |
| 2026-11-12, 2026-11-13, 2026-11-14, 2026-11-15, 2026-11-16 | 5 | watchdog_down |
| 2026-11-18 | 1 | watchdog_down |
| 2026-11-20, 2026-11-21 | 2 | watchdog_down |
| 2026-11-23 | 1 | watchdog_down |
