<script setup lang="ts">
import { computed } from 'vue'
import { speech } from '../composables/speech'

const props = defineProps<{ id: string }>()
const { current, state, play, stop } = speech
const labels = { idle: '朗读', loading: '取消加载', playing: '暂停', paused: '继续' }
const activeState = computed(() => (current.value === props.id ? state.value : 'idle'))
const actionLabel = computed(() => labels[activeState.value])
</script>
<template>
  <span class="voice-controls">
    <button
      type="button"
      class="voice-icon-btn"
      :class="{ 'is-active': activeState !== 'idle' }"
      :title="actionLabel"
      :aria-label="actionLabel"
      @click.stop="play(id)"
    >
      <svg v-if="activeState === 'loading'" class="voice-spin" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M12 3a9 9 0 1 0 9 9" />
      </svg>
      <svg v-else-if="activeState === 'playing'" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M8 6h3v12H8zM13 6h3v12h-3z" fill="currentColor" stroke="none" />
      </svg>
      <svg v-else-if="activeState === 'paused'" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M8 6l10 6-10 6V6z" fill="currentColor" stroke="none" />
      </svg>
      <svg v-else viewBox="0 0 24 24" aria-hidden="true">
        <path d="M4 9.5h4l5-4v13l-5-4H4z" />
        <path d="M16.5 8.5a5 5 0 0 1 0 7" />
        <path d="M19.2 6a8.5 8.5 0 0 1 0 12" />
      </svg>
    </button>
    <button
      v-if="activeState === 'playing' || activeState === 'paused'"
      type="button"
      class="voice-icon-btn"
      title="停止"
      aria-label="停止"
      @click.stop="stop"
    >
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <rect x="7" y="7" width="10" height="10" rx="1.8" fill="currentColor" stroke="none" />
      </svg>
    </button>
  </span>
</template>
<style scoped>
.voice-controls { display: inline-flex; gap: 4px; align-items: center; margin-inline: 6px; vertical-align: middle; }
.companion .voice-controls .voice-icon-btn {
  display: inline-grid; place-items: center; width: 28px; height: 28px; padding: 0;
  color: #455e92; background: transparent; border: 0; border-radius: 6px; box-shadow: none;
  opacity: .8; transition: opacity .15s ease, transform .15s ease, color .15s ease;
}
.voice-icon-btn svg {
  width: 19px; height: 19px; fill: none; stroke: currentColor; stroke-width: 1.9;
  stroke-linecap: round; stroke-linejoin: round;
}
.voice-spin { animation: voice-spin .9s linear infinite; }
@keyframes voice-spin { to { transform: rotate(360deg); } }
.speaker .voice-controls { flex-shrink: 0; border: 0; padding: 0; margin: 0; }
.companion .speaker .voice-controls .voice-icon-btn {
  background: transparent; color: rgba(255, 255, 255, .86); border: 0;
  filter: drop-shadow(0 1px 3px rgba(0, 0, 0, .42));
}
.companion .voice-controls .voice-icon-btn:hover { opacity: 1; background: transparent; transform: scale(1.08); }
.companion .speaker .voice-controls .voice-icon-btn:hover { color: #fff; background: transparent; }
.companion .voice-controls .voice-icon-btn.is-active { opacity: 1; color: #36508a; }
.companion .speaker .voice-controls .voice-icon-btn.is-active { color: #fff; }
@media (prefers-reduced-motion: reduce) { .voice-spin { animation: none; } }
</style>
