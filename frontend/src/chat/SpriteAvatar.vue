<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { analyzeSpriteBox, getCachedSpriteMetrics, type SpriteMetrics } from './spriteBox'

const props = defineProps<{ src?: string; alt?: string; custom?: boolean }>()
const metrics = ref<SpriteMetrics>()
let request = 0

watch(
  () => [props.src, props.custom] as const,
  async ([url, custom]) => {
    const owner = ++request
    if (!url || custom) {
      metrics.value = undefined
      return
    }
    const cached = getCachedSpriteMetrics(url)
    if (cached) {
      metrics.value = cached
      return
    }
    metrics.value = undefined
    try {
      await analyzeSpriteBox(url)
      if (owner === request) metrics.value = getCachedSpriteMetrics(url)
    } catch {
      if (owner === request) metrics.value = undefined
    }
  },
  { immediate: true },
)

/** 按可见像素框居中并从头顶裁切，兼容不同画布比例与透明留白的角色立绘。 */
const cropStyle = computed<Record<string, string> | undefined>(() => {
  const current = metrics.value
  if (!current) return undefined
  const { box, ratio } = current
  const visibleWidth = Math.max(0.18, box.right - box.left)
  const widthPct = 100 / visibleWidth
  const heightPct = widthPct / Math.max(0.2, ratio)
  return {
    width: `${widthPct.toFixed(2)}%`,
    height: 'auto',
    left: `${(50 - box.centerX * widthPct).toFixed(2)}%`,
    top: `${(-box.top * heightPct).toFixed(2)}%`,
  }
})
</script>

<template>
  <img
    v-if="src"
    class="sprite-avatar-img"
    :class="{ 'is-cropped': !!cropStyle, 'is-custom': !!custom }"
    :style="cropStyle"
    :src="src"
    :alt="alt ?? ''"
  >
</template>

<style scoped>
.sprite-avatar-img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: center top;
}
.sprite-avatar-img.is-custom {
  object-position: center;
}
.sprite-avatar-img.is-cropped {
  position: absolute;
  max-width: none;
  max-height: none;
  object-fit: fill;
}
</style>
