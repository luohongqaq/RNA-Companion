<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps<{ file: File | null; saving?: boolean }>()
const emit = defineEmits<{ cancel: []; confirm: [cropped: File] }>()

const FRAME_SIZE = 240
const OUTPUT_SIZE = 256

const imageUrl = ref('')
const naturalWidth = ref(1)
const naturalHeight = ref(1)
const zoom = ref(1)
const offsetX = ref(0)
const offsetY = ref(0)
const dragging = ref(false)
let dragStartX = 0
let dragStartY = 0
let startOffsetX = 0
let startOffsetY = 0

function revokeUrl() {
  if (imageUrl.value) {
    URL.revokeObjectURL(imageUrl.value)
    imageUrl.value = ''
  }
}

watch(
  () => props.file,
  file => {
    revokeUrl()
    zoom.value = 1
    offsetX.value = 0
    offsetY.value = 0
    if (!file) return
    const url = URL.createObjectURL(file)
    imageUrl.value = url
    const img = new Image()
    img.onload = () => {
      if (imageUrl.value !== url) return
      naturalWidth.value = img.naturalWidth || 1
      naturalHeight.value = img.naturalHeight || 1
    }
    img.src = url
  },
  { immediate: true },
)

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && props.file && !props.saving) {
    emit('cancel')
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  revokeUrl()
})

/** 以短边铺满取景框作为 zoom=1 的基准缩放。 */
const baseScale = computed(() => Math.max(FRAME_SIZE / naturalWidth.value, FRAME_SIZE / naturalHeight.value))
const displayWidth = computed(() => naturalWidth.value * baseScale.value * zoom.value)
const displayHeight = computed(() => naturalHeight.value * baseScale.value * zoom.value)

function clampOffsets(x: number, y: number) {
  const maxX = Math.max(0, (displayWidth.value - FRAME_SIZE) / 2)
  const maxY = Math.max(0, (displayHeight.value - FRAME_SIZE) / 2)
  return {
    x: Math.min(maxX, Math.max(-maxX, x)),
    y: Math.min(maxY, Math.max(-maxY, y)),
  }
}

watch(zoom, () => {
  const clamped = clampOffsets(offsetX.value, offsetY.value)
  offsetX.value = clamped.x
  offsetY.value = clamped.y
})

const imageStyle = computed<Record<string, string>>(() => ({
  width: `${displayWidth.value}px`,
  height: `${displayHeight.value}px`,
  left: `${FRAME_SIZE / 2 - displayWidth.value / 2 + offsetX.value}px`,
  top: `${FRAME_SIZE / 2 - displayHeight.value / 2 + offsetY.value}px`,
}))

function onPointerDown(event: PointerEvent) {
  dragging.value = true
  dragStartX = event.clientX
  dragStartY = event.clientY
  startOffsetX = offsetX.value
  startOffsetY = offsetY.value
  ;(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId)
}

function onPointerMove(event: PointerEvent) {
  if (!dragging.value) return
  const clamped = clampOffsets(
    startOffsetX + (event.clientX - dragStartX),
    startOffsetY + (event.clientY - dragStartY),
  )
  offsetX.value = clamped.x
  offsetY.value = clamped.y
}

function onPointerUp(event: PointerEvent) {
  if (!dragging.value) return
  dragging.value = false
  ;(event.currentTarget as HTMLElement).releasePointerCapture(event.pointerId)
}

function onWheel(event: WheelEvent) {
  event.preventDefault()
  const delta = event.deltaY < 0 ? 0.1 : -0.1
  zoom.value = Math.min(3, Math.max(1, Number((zoom.value + delta).toFixed(2))))
}

async function confirmCrop() {
  if (!imageUrl.value || props.saving) return
  const img = new Image()
  img.src = imageUrl.value
  await img.decode()
  const canvas = document.createElement('canvas')
  canvas.width = OUTPUT_SIZE
  canvas.height = OUTPUT_SIZE
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  const ratio = OUTPUT_SIZE / FRAME_SIZE
  const drawW = displayWidth.value * ratio
  const drawH = displayHeight.value * ratio
  const drawX = (OUTPUT_SIZE - drawW) / 2 + offsetX.value * ratio
  const drawY = (OUTPUT_SIZE - drawH) / 2 + offsetY.value * ratio
  ctx.drawImage(img, drawX, drawY, drawW, drawH)
  const blob = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/png'))
  if (!blob) return
  emit('confirm', new File([blob], 'avatar.png', { type: 'image/png' }))
}
</script>

<template>
  <div v-if="file" class="crop-backdrop" role="dialog" aria-modal="true" aria-label="裁剪头像" @click.self="!saving && emit('cancel')">
    <div class="crop-dialog">
      <h3>调整头像位置与大小</h3>
      <p class="crop-hint">拖动图片移动位置，滑动滚轮或滑块缩放</p>
      <div
        class="crop-frame"
        :class="{ dragging }"
        :style="{ width: FRAME_SIZE + 'px', height: FRAME_SIZE + 'px' }"
        @pointerdown="onPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="onPointerUp"
        @wheel="onWheel"
      >
        <img v-if="imageUrl" :src="imageUrl" :style="imageStyle" draggable="false" alt="">
      </div>
      <label class="crop-zoom">
        <span>缩放 <small>{{ Math.round(zoom * 100) }}%</small></span>
        <input v-model.number="zoom" type="range" min="1" max="3" step="0.02">
      </label>
      <div class="crop-actions">
        <button type="button" :disabled="saving" @click="emit('cancel')">取消</button>
        <button type="button" class="crop-confirm" :disabled="saving" @click="confirmCrop">
          {{ saving ? '保存中…' : '保存头像' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.crop-backdrop {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: grid;
  place-items: center;
  padding: 20px;
  background: rgba(38, 44, 66, 0.28);
  backdrop-filter: blur(5px);
}
.crop-dialog {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  width: min(340px, calc(100vw - 40px));
  padding: 22px 24px 20px;
  border: 1px solid #dfe5f1;
  border-radius: 18px;
  background: #fff;
  box-shadow: 0 22px 54px rgba(48, 60, 96, 0.2);
}
.crop-dialog h3 {
  margin: 0;
  font: 650 17px/1.4 var(--serif);
  color: #343d56;
}
.crop-hint {
  margin: -4px 0 2px;
  font-size: 12px;
  color: #707c96;
}
.crop-frame {
  position: relative;
  overflow: hidden;
  border: 2px solid #b7c5f3;
  border-radius: 26px;
  background: #eef2fa;
  cursor: grab;
  touch-action: none;
  user-select: none;
}
.crop-frame.dragging {
  cursor: grabbing;
}
.crop-frame img {
  position: absolute;
  max-width: none;
  max-height: none;
  pointer-events: none;
}
.crop-zoom {
  display: grid;
  gap: 4px;
  width: 100%;
  font-size: 13px;
  color: #475471;
}
.crop-zoom span {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.crop-zoom input[type='range'] {
  width: 100%;
  padding: 0;
  margin: 0;
  background: transparent;
  accent-color: #52699e;
  cursor: pointer;
}
.crop-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  width: 100%;
  margin-top: 4px;
}
.crop-actions button {
  padding: 7px 14px;
  border: 1px solid #d8e0f0;
  border-radius: 9px;
  background: #fff;
  color: #4a5775;
  font-size: 13px;
  cursor: pointer;
}
.crop-actions .crop-confirm {
  border-color: #52699e;
  background: #52699e;
  color: #fff;
  font-weight: 600;
}
.crop-actions .crop-confirm:hover:not(:disabled) {
  background: #42598d;
}
</style>
