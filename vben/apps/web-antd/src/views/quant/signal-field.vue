<script lang="ts" setup>
import { computed } from 'vue';

type Signal = {
  symbol: string;
  side: 'long' | 'short' | 'flat';
  score: string;
  rank: number;
};

type Target = {
  symbol: string;
  side: 'long' | 'short';
  notional: string;
};

const props = defineProps<{
  signals: Signal[];
  targets: Target[] | null;
  focused: string;
  paused: boolean;
}>();

const emit = defineEmits<{
  select: [symbol: string];
}>();

const signalNodes = computed(() => {
  const count = props.signals.length;
  if (!count) return [];
  const columns = Math.max(1, Math.ceil(Math.sqrt(count * 1.35)));
  const rows = Math.ceil(count / columns);
  const rowGap = Math.min(30, Math.max(17, 220 / rows));
  const colGap = Math.min(86, Math.max(57, 290 / columns));
  const startY = 240 - ((rows - 1) * rowGap) / 2;

  return props.signals.map((signal, index) => {
    const column = index % columns;
    const row = Math.floor(index / columns);
    const score = Number.parseFloat(signal.score);
    const strength = Number.isFinite(score) ? Math.min(1, Math.abs(score)) : 0.25;
    return {
      ...signal,
      x: 62 + column * colGap,
      y: startY + row * rowGap,
      strength,
      color:
        signal.side === 'long'
          ? '#73e8de'
          : signal.side === 'short'
            ? '#e2a9d4'
            : '#7e98b9',
    };
  });
});

const targetNodes = computed(() => {
  const targets = props.targets ?? [];
  if (!targets.length) return [];
  const rows = Math.ceil(targets.length / 2);
  const gap = Math.min(54, Math.max(30, 250 / rows));
  const startY = 240 - ((rows - 1) * gap) / 2;
  return targets.map((target, index) => ({
    ...target,
    x: 812 + (index % 2) * 94,
    y: startY + Math.floor(index / 2) * gap,
    color: target.side === 'long' ? '#73e8de' : '#e2a9d4',
  }));
});

const focusedNode = computed(() =>
  signalNodes.value.find((node) => node.symbol === props.focused),
);

function focusSignal(symbol: string) {
  emit('select', symbol);
}

function handleKeydown(event: KeyboardEvent, symbol: string) {
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    focusSignal(symbol);
  }
}
</script>

<template>
  <div class="signal-field" :class="{ 'is-paused': paused }">
    <svg
      aria-label="横截面信号至目标组合决策流"
      class="signal-field__svg"
      role="img"
      viewBox="0 0 1000 480"
      preserveAspectRatio="xMidYMid meet"
    >
      <defs>
        <linearGradient id="signal-field-bg" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stop-color="#0b1729" />
          <stop offset="0.54" stop-color="#101d36" />
          <stop offset="1" stop-color="#15162e" />
        </linearGradient>
        <radialGradient id="signal-field-core">
          <stop offset="0" stop-color="#f9f1c9" stop-opacity="0.98" />
          <stop offset="0.26" stop-color="#94e9e7" stop-opacity="0.86" />
          <stop offset="0.72" stop-color="#7f8ee2" stop-opacity="0.2" />
          <stop offset="1" stop-color="#7f8ee2" stop-opacity="0" />
        </radialGradient>
        <filter id="signal-field-glow" x="-80%" y="-80%" width="260%" height="260%">
          <feGaussianBlur stdDeviation="7" result="blur" />
          <feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>
        </filter>
        <filter id="signal-field-soft" x="-80%" y="-80%" width="260%" height="260%">
          <feGaussianBlur stdDeviation="3" />
        </filter>
        <pattern id="signal-field-grid" width="40" height="40" patternUnits="userSpaceOnUse">
          <path d="M 40 0 L 0 0 0 40" fill="none" stroke="#81a0c6" stroke-opacity="0.08" stroke-width="1" />
        </pattern>
      </defs>

      <rect class="signal-field__backdrop" width="1000" height="480" rx="12" fill="url(#signal-field-bg)" />
      <rect class="signal-field__grid" width="1000" height="480" rx="12" fill="url(#signal-field-grid)" />
      <path class="signal-field__axis" d="M 36 240 H 957" />
      <path class="signal-field__axis signal-field__axis--vertical" d="M 500 60 V 420" />

      <text class="signal-field__caption" x="34" y="29">横截面候选</text>
      <text class="signal-field__caption" x="434" y="29">风险与组合约束</text>
      <text class="signal-field__caption" x="794" y="29">目标腿</text>
      <text class="signal-field__hint" x="34" y="463">15m · 1h · 4h · 1d 波动调整动量</text>
      <text class="signal-field__hint" x="792" y="463">等风险 · 12% 单币上限</text>

      <g class="signal-field__lanes" aria-hidden="true">
        <path d="M 350 240 C 390 170 420 141 470 128" />
        <path d="M 350 240 C 402 215 425 203 470 193" />
        <path d="M 350 240 C 402 264 425 278 470 287" />
        <path d="M 350 240 C 390 315 420 342 470 352" />
      </g>

      <g v-if="signalNodes.length" class="signal-field__signals">
        <g
          v-for="node in signalNodes"
          :key="node.symbol"
          class="signal-field__signal"
          :class="{ 'is-focused': node.symbol === focused }"
          :style="{ color: node.color, '--strength': node.strength }"
          :transform="`translate(${node.x} ${node.y})`"
          role="button"
          tabindex="0"
          @click="focusSignal(node.symbol)"
          @keydown="handleKeydown($event, node.symbol)"
        >
          <title>{{ node.symbol }} · {{ node.side }} · score {{ node.score }}</title>
          <circle class="signal-field__signal-halo" r="13" />
          <circle class="signal-field__signal-ring" r="5.5" />
          <circle class="signal-field__signal-dot" :r="2.3 + node.strength * 3" />
          <text class="signal-field__symbol" x="10" y="3">{{ node.symbol }}</text>
          <text class="signal-field__rank" x="10" y="14">#{{ node.rank }}</text>
          <path class="signal-field__stream" d="M 18 0 C 60 0 83 0 126 0" />
        </g>
      </g>
      <g v-else class="signal-field__empty">
        <circle cx="160" cy="240" r="34" />
        <text x="160" y="236">暂无候选信号</text>
        <text x="160" y="254">等待下一次 15 分钟决策</text>
      </g>

      <g class="signal-field__core" :class="{ 'is-focused': focusedNode }" transform="translate(500 240)">
        <circle class="signal-field__core-aura" r="92" />
        <circle class="signal-field__core-ring signal-field__core-ring--outer" r="65" />
        <circle class="signal-field__core-ring signal-field__core-ring--inner" r="42" />
        <circle class="signal-field__core-dock" r="23" />
        <circle class="signal-field__core-light" r="6" />
        <text class="signal-field__core-label" x="0" y="-8">决策</text>
        <text class="signal-field__core-label signal-field__core-label--sub" x="0" y="9">风险门</text>
      </g>

      <g class="signal-field__targets">
        <path
          v-for="target in targetNodes"
          :key="`route-${target.symbol}`"
          class="signal-field__target-route"
          :style="{ color: target.color }"
          :d="`M 532 240 C 616 240 ${target.x - 110} ${target.y} ${target.x - 12} ${target.y}`"
        />
        <g
          v-for="target in targetNodes"
          :key="target.symbol"
          class="signal-field__target"
          :style="{ color: target.color }"
          :transform="`translate(${target.x} ${target.y})`"
        >
          <circle class="signal-field__target-halo" r="17" />
          <circle class="signal-field__target-dot" r="6" />
          <text class="signal-field__target-symbol" x="12" y="4">{{ target.symbol }}</text>
          <text class="signal-field__target-notional" x="12" y="17">{{ target.side }} · {{ target.notional }}</text>
        </g>
        <g v-if="!targetNodes.length" class="signal-field__empty signal-field__empty--target">
          <rect x="760" y="208" width="176" height="64" rx="8" />
          <text x="848" y="234">暂无目标组合</text>
          <text x="848" y="252">候选需先通过风险检查</text>
        </g>
      </g>
    </svg>
  </div>
</template>

<style scoped>
.signal-field { width: 100%; overflow: hidden; border: 1px solid rgba(125, 171, 210, 0.2); border-radius: 12px; background: #0b1729; box-shadow: inset 0 0 40px rgba(58, 102, 153, 0.12), 0 15px 40px rgba(2, 7, 17, 0.22); }
.signal-field__svg { display: block; width: 100%; min-height: 260px; aspect-ratio: 2.08 / 1; font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
.signal-field__backdrop { opacity: 0.98; }
.signal-field__grid { mix-blend-mode: screen; }
.signal-field__axis { fill: none; stroke: #83cde1; stroke-width: 1; stroke-dasharray: 1 8; opacity: 0.2; }
.signal-field__axis--vertical { stroke-dasharray: 2 9; opacity: 0.14; }
.signal-field__caption { fill: #b9d7e7; font-size: 13px; font-weight: 650; letter-spacing: 0.08em; }
.signal-field__hint { fill: #8198b4; font-size: 10px; letter-spacing: 0.05em; }
.signal-field__lanes path { fill: none; stroke: #72ccd9; stroke-width: 1; stroke-dasharray: 2 12; opacity: 0.22; animation: lane-flow 7s linear infinite; }
.signal-field__lanes path:nth-child(2n) { stroke: #c09ae6; animation-duration: 8.8s; }
.signal-field__signal { cursor: pointer; outline: none; }
.signal-field__signal-halo { fill: currentColor; opacity: calc(0.08 + var(--strength) * 0.17); filter: url(#signal-field-soft); }
.signal-field__signal-ring { fill: #0d1c32; stroke: currentColor; stroke-width: 1; opacity: 0.92; }
.signal-field__signal-dot { fill: currentColor; filter: url(#signal-field-glow); opacity: 0.86; }
.signal-field__signal:hover .signal-field__signal-ring, .signal-field__signal:focus-visible .signal-field__signal-ring, .signal-field__signal.is-focused .signal-field__signal-ring { stroke: #f6f0cc; stroke-width: 2; }
.signal-field__signal.is-focused .signal-field__signal-halo { opacity: 0.55; }
.signal-field__symbol { fill: #d8e5f3; font-size: 10px; font-weight: 600; }
.signal-field__rank { fill: #7f9ab5; font-size: 8px; }
.signal-field__stream { fill: none; stroke: currentColor; stroke-width: 0.8; stroke-dasharray: 1 8; opacity: calc(0.18 + var(--strength) * 0.35); animation: stream-flow 4.6s linear infinite; }
.signal-field__core-aura { fill: url(#signal-field-core); opacity: 0.85; filter: url(#signal-field-soft); animation: core-breath 3.8s ease-in-out infinite alternate; }
.signal-field__core-ring { fill: none; stroke: #89dfdf; stroke-linecap: round; }
.signal-field__core-ring--outer { stroke-width: 1; stroke-dasharray: 3 11 1 19; opacity: 0.6; animation: core-turn 18s linear infinite; }
.signal-field__core-ring--inner { stroke: #b09ee6; stroke-width: 1.2; stroke-dasharray: 1 9 6 15; opacity: 0.74; animation: core-turn-reverse 12s linear infinite; }
.signal-field__core-dock { fill: #fff8d9; fill-opacity: 0.72; stroke: #9ce9e5; stroke-width: 1.5; filter: url(#signal-field-glow); }
.signal-field__core-light { fill: #ffffff; filter: url(#signal-field-glow); }
.signal-field__core-label { fill: #11304c; font-size: 9px; font-weight: 750; text-anchor: middle; }
.signal-field__core-label--sub { font-size: 7px; font-weight: 500; opacity: 0.75; }
.signal-field__core.is-focused .signal-field__core-ring--inner { stroke: #f3d19b; stroke-width: 2; }
.signal-field__target-route { fill: none; stroke: currentColor; stroke-width: 1; stroke-dasharray: 2 8; opacity: 0.42; animation: route-flow 5.6s linear infinite; }
.signal-field__target-halo { fill: currentColor; opacity: 0.16; filter: url(#signal-field-soft); }
.signal-field__target-dot { fill: currentColor; stroke: #d8f1ed; stroke-width: 1; filter: url(#signal-field-glow); }
.signal-field__target-symbol { fill: #d8e5f3; font-size: 10px; font-weight: 650; }
.signal-field__target-notional { fill: #839bb6; font-size: 8px; }
.signal-field__empty { fill: #263b58; stroke: #6481a3; stroke-width: 1; stroke-dasharray: 3 5; }
.signal-field__empty text { fill: #93aaca; stroke: none; text-anchor: middle; font-size: 10px; }
.signal-field__empty--target rect { fill: #111e33; }
.signal-field.is-paused * { animation-play-state: paused !important; }
@keyframes lane-flow { to { stroke-dashoffset: -120px; } }
@keyframes stream-flow { to { stroke-dashoffset: -92px; } }
@keyframes route-flow { to { stroke-dashoffset: -84px; } }
@keyframes core-turn { to { transform: rotate(360deg); transform-origin: 500px 240px; } }
@keyframes core-turn-reverse { to { transform: rotate(-360deg); transform-origin: 500px 240px; } }
@keyframes core-breath { from { transform: scale(0.88); opacity: 0.58; } to { transform: scale(1.12); opacity: 0.95; } }
@media (max-width: 680px) { .signal-field__svg { min-height: 220px; } .signal-field__symbol, .signal-field__target-symbol { font-size: 8px; } .signal-field__rank, .signal-field__target-notional { font-size: 7px; } .signal-field__caption { font-size: 10px; } .signal-field__hint { font-size: 8px; } }
@media (prefers-reduced-motion: reduce) { .signal-field * { animation: none !important; } }
</style>
