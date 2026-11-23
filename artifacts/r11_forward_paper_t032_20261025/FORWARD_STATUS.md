# R11 Forward Status

- run mode: `real_boundary`
- forward gap count: `6`
- rejection threshold: annualized return >= `5.7%` after `20` real observations

## Conditional

- observations: `16 / 20`
- decision: `enter`
- entry IV: `58.02`
- trailing median: `38.894999999999996`
- equity: `53833.373399224045`; cumulative PnL: `3833.373399224045` USDT
- active positions: `10`; cap: `10`; margin: `4800.0` / `480.0` USDT per position; spread: `3.3613431621572305`%
- annualized / Sharpe / maxDD / CVaR99: pending until 20 real observations

## Unconditional

- observations: `19 / 20`
- decision: `unconditional`
- entry IV: `unknown`
- trailing median: `unknown`
- equity: `54717.4457303849`; cumulative PnL: `4717.445730384898` USDT
- active positions: `10`; cap: `10`; margin: `4800.0` / `480.0` USDT per position; spread: `3.3613431621572305`%
- annualized / Sharpe / maxDD / CVaR99: pending until 20 real observations

## Missed Dates

| missed dates | gap days | reason |
|---|---:|---|
| 2026-10-28, 2026-10-29 | 2 | watchdog_down |
| 2026-11-05 | 1 | watchdog_down |
| 2026-11-08, 2026-11-09 | 2 | watchdog_down |
| 2026-11-12, 2026-11-13, 2026-11-14, 2026-11-15, 2026-11-16 | 5 | watchdog_down |
| 2026-11-18 | 1 | watchdog_down |
| 2026-11-20, 2026-11-21 | 2 | watchdog_down |
