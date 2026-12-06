# R11 Forward Status

- run mode: `real_boundary`
- forward gap count: `7`
- rejection threshold: annualized return >= `5.7%` after `20` real observations

## Conditional

- observations: `29 / 20`
- decision: `enter`
- entry IV: `102.37`
- trailing median: `38.894999999999996`
- equity: `53409.73285866097`; cumulative PnL: `3409.732858660973` USDT
- active positions: `10`; cap: `10`; margin: `4800.0` / `480.0` USDT per position; spread: `3.3613431621572305`%
- annualized: `75.06%`; Sharpe: `3.053`; maxDD: `-0.90%`; CVaR99: `-0.09%`
- gate: `comparison_ready`

## Unconditional

- observations: `32 / 20`
- decision: `unconditional`
- entry IV: `unknown`
- trailing median: `unknown`
- equity: `54344.50885285514`; cumulative PnL: `4344.508852855142` USDT
- active positions: `9`; cap: `10`; margin: `4320.0` / `480.0` USDT per position; spread: `3.3613431621572305`%
- annualized: `102.84%`; Sharpe: `2.979`; maxDD: `-0.86%`; CVaR99: `-0.10%`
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
