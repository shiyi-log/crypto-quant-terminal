type ChartPoint = readonly [x: number, y: number];

export interface DeskMarketSample {
  readonly change: string;
  readonly chart: readonly [ChartPoint, ...ChartPoint[]];
  readonly high: string;
  readonly label: string;
  readonly low: string;
  readonly price: string;
  readonly symbol: string;
}

// Fixed display samples owned by the public preview. Coordinates are SVG units.
export const deskMarketSamples = [
  {
    symbol: 'BTCUSDT',
    label: 'BTC / USDT',
    price: '67,842.10',
    change: '+1.82%',
    high: '68,210.00',
    low: '66,624.30',
    chart: [
      [0, 42],
      [22, 35],
      [44, 39],
      [66, 22],
      [88, 29],
      [110, 13],
      [132, 20],
      [154, 8],
      [176, 16],
      [198, 5],
      [220, 12],
      [242, 3],
    ],
  },
  {
    symbol: 'ETHUSDT',
    label: 'ETH / USDT',
    price: '3,142.80',
    change: '+0.94%',
    high: '3,188.50',
    low: '3,097.20',
    chart: [
      [0, 44],
      [22, 37],
      [44, 41],
      [66, 26],
      [88, 31],
      [110, 17],
      [132, 25],
      [154, 12],
      [176, 18],
      [198, 7],
      [220, 14],
      [242, 4],
    ],
  },
  {
    symbol: 'TRXUSDT',
    label: 'TRX / USDT',
    price: '0.16482',
    change: '-0.36%',
    high: '0.16704',
    low: '0.16310',
    chart: [
      [0, 20],
      [22, 25],
      [44, 18],
      [66, 32],
      [88, 28],
      [110, 39],
      [132, 33],
      [154, 42],
      [176, 35],
      [198, 46],
      [220, 39],
      [242, 48],
    ],
  },
] as const satisfies readonly DeskMarketSample[];
