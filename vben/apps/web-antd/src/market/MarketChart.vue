<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';

import type { Candle, Timeframe } from './market-feed';

import { timeframeMs } from './market-feed';
import { formatNumber, formatShortTime } from './market-format';

const props = defineProps<{ candles: readonly Candle[]; timeframe: Timeframe }>();
const container = ref<HTMLElement>();
const width = ref(320);
let observer: ResizeObserver | undefined;
const height = 316;
const plotTop = 20;
const plotBottom = 278;

onMounted(() => {
  const element = container.value;
  if (!element) return;
  width.value = Math.max(1, Math.floor(element.getBoundingClientRect().width));
  observer = new ResizeObserver(([entry]) => {
    if (entry) width.value = Math.max(1, Math.floor(entry.contentRect.width));
  });
  observer.observe(element);
});
onBeforeUnmount(() => observer?.disconnect());

const chart = computed(() => {
  const candles = props.candles;
  const first = candles[0];
  const last = candles.at(-1);
  if (!first || !last) return null;

  const highest = Math.max(...candles.map(({ high }) => high));
  const lowest = Math.min(...candles.map(({ low }) => low));
  const padding = (highest - lowest) * 0.1 || highest * 0.002;
  const min = Math.max(0, lowest - padding);
  const max = highest + padding;
  const y = (value: number) => plotBottom - ((value - min) / (max - min)) * (plotBottom - plotTop);
  const yLabels = Array.from({ length: 5 }, (_, index) => {
    const value = min + (max - min) * (index / 4);
    return { label: formatNumber(value), y: y(value) };
  });

  const plotLeft = 10;
  const gutter = Math.max(60, Math.max(...yLabels.map(({ label }) => label.length)) * 7 + 18);
  const plotRight = Math.max(plotLeft + 1, width.value - gutter);
  const interval = timeframeMs[props.timeframe];
  const timeSpan = last.time - first.time + interval;
  // 时间轴按实际时间计算位置；缺 K 线时保留空档，不插值。
  const x = (time: number) =>
    plotLeft + ((time - first.time + interval / 2) / timeSpan) * (plotRight - plotLeft);
  const body = Math.max(1, Math.min(12, (((plotRight - plotLeft) * interval) / timeSpan) * 0.62));
  const labels =
    width.value >= 525 && candles.length > 2
      ? [first, candles[Math.floor(candles.length / 2)]!, last]
      : first === last
        ? [first]
        : [first, last];
  return {
    body,
    candles: candles.map((candle) => ({
      close: y(candle.close),
      date: candle.date,
      high: y(candle.high),
      low: y(candle.low),
      open: y(candle.open),
      trend: candle.close === candle.open ? 'flat' : candle.close > candle.open ? 'up' : 'down',
      x: x(candle.time),
    })),
    labels: labels.map((candle, index) => ({
      anchor: index === 0 ? 'start' : index === labels.length - 1 ? 'end' : 'middle',
      label: formatShortTime(candle.time),
      x: index === 0 ? plotLeft : index === labels.length - 1 ? plotRight : x(candle.time),
    })),
    plotLeft,
    plotRight,
    yLabels,
  };
});
</script>

<template>
  <figure ref="container" class="market-chart">
    <svg
      v-if="chart"
      aria-hidden="true"
      class="market-chart__plot"
      :height="height"
      :viewBox="[0, 0, width, height].join(' ')"
      :width="width"
    >
      <g v-for="mark in chart.yLabels" :key="mark.y">
        <line :x1="chart.plotLeft" :x2="chart.plotRight" :y1="mark.y" :y2="mark.y" />
        <text :x="chart.plotRight + 10" :y="mark.y" dominant-baseline="middle">
          {{ mark.label }}
        </text>
      </g>
      <g
        v-for="entry in chart.candles"
        :key="entry.date"
        :data-trend="entry.trend"
        class="market-chart__candle"
      >
        <line :x1="entry.x" :x2="entry.x" :y1="entry.high" :y2="entry.low" />
        <rect
          :x="entry.x - chart.body / 2"
          :y="Math.min(entry.open, entry.close)"
          :height="Math.max(1, Math.abs(entry.open - entry.close))"
          :width="chart.body"
        />
      </g>
      <text
        v-for="(label, index) in chart.labels"
        :key="index"
        :text-anchor="label.anchor"
        :x="label.x"
        :y="height - 12"
      >
        {{ label.label }}
      </text>
    </svg>
    <figcaption>价格单位 USDT，时间为 UTC。下方表格可查看最近各根 K 线的数值。</figcaption>
  </figure>
</template>

<style scoped>
.market-chart {
  min-width: 0;
  margin: 0;
}
.market-chart__plot {
  display: block;
  max-width: 100%;
}
.market-chart__plot line {
  stroke: var(--market-divider);
}
.market-chart__plot text {
  fill: var(--market-muted);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
.market-chart__candle {
  color: var(--market-muted);
}
.market-chart__candle[data-trend='up'] {
  color: var(--market-positive);
}
.market-chart__candle[data-trend='down'] {
  color: var(--market-negative);
}
.market-chart__candle line,
.market-chart__candle rect {
  stroke: currentcolor;
}
.market-chart__candle rect {
  fill: currentcolor;
}
.market-chart__candle[data-trend='up'] rect {
  fill: var(--market-surface);
}
figcaption {
  margin: 0.25rem 0 0;
  color: var(--market-muted);
  font-size: 0.8125rem;
  line-height: 1.5;
}
</style>
