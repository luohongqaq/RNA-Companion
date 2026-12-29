import { computed, ref, watch, type Ref } from 'vue'

export const palettes = {
  星夜: ['#161331', '#423660', '#ffdf9c'],
  深海: ['#041a34', '#164d77', '#a1e5ff'],
  月光: ['#19202b', '#56677b', '#e1edff'],
  暮色: ['#2e170f', '#724332', '#ffc88b'],
  森屿: ['#06231d', '#205749', '#a0ebce'],
} as const

export const automaticModes = ['自动匹配', '跟随角色', '跟随场景'] as const
export type ThemeMode = typeof automaticModes[number] | keyof typeof palettes

// 用饱和度给色相投票，避免透明边缘、白衬衣或大片灰墙盖过代表色。
export function dominantColor(pixels: Uint8ClampedArray) {
  const bins = Array.from({ length: 24 }, () => ({ weight: 0, channels: [0, 0, 0] }))
  for (let i = 0; i < pixels.length; i += 4) {
    const [red, green, blue, alpha] = pixels.subarray(i, i + 4)
    const high = Math.max(red, green, blue)
    const range = high - Math.min(red, green, blue)
    if (alpha < 140 || range < 13 || high < 35) continue
    let hue = (green - blue) / range
    if (high === green) hue = 2 + (blue - red) / range
    else if (high === blue) hue = 4 + (red - green) / range
    const bin = bins[Math.round((hue + 6) * 4) % 24]
    const weight = alpha * range ** 1.55
    bin.weight += weight
    bin.channels[0] += red * weight
    bin.channels[1] += green * weight
    bin.channels[2] += blue * weight
  }
  const best = bins.reduce((a, b) => a.weight > b.weight ? a : b)
  if (!best.weight) return '#8593ae'
  const low = Math.min(...best.channels)
  const span = Math.max(...best.channels) - low
  const rgb = best.channels.map(value => Math.round(255 * (value - low) / span))
  return 'rgb(' + rgb.join(',') + ')'
}

function usePortraitColor(url: Ref<string | undefined>) {
  const color = ref('#8593ae')
  const cache = new Map<string, string>()
  watch(url, async (src, _, onCleanup) => {
    let stale = false
    onCleanup(() => { stale = true })
    color.value = (src && cache.get(src)) || '#8593ae'
    if (!src || cache.has(src)) return
    const image = new Image()
    image.crossOrigin = 'anonymous'
    image.src = src
    try {
      await image.decode()
      if (stale) return
      const canvas = document.createElement('canvas')
      canvas.width = canvas.height = 64
      const ctx = canvas.getContext('2d')
      if (!ctx) return
      ctx.drawImage(image, 0, 0, 64, 64)
      color.value = dominantColor(ctx.getImageData(0, 0, 64, 64).data)
      cache.set(src, color.value)
    } catch (error) {
      // 解码或跨域限制只影响取色，仍用默认强调色展示角色。
      if (!(error instanceof DOMException)) throw error
    }
  }, { immediate: true })
  return color
}

export const THEME_STORAGE_KEY = 'rna:theme-mode'

export function loadThemeMode(): ThemeMode {
  try {
    const saved = localStorage.getItem(THEME_STORAGE_KEY)
    if (saved && (automaticModes.includes(saved as typeof automaticModes[number]) || saved in palettes)) {
      return saved as ThemeMode
    }
  } catch { /* 存储不可用时回退默认皮肤 */ }
  return '跟随角色'
}

export function saveThemeMode(mode: ThemeMode) {
  try { localStorage.setItem(THEME_STORAGE_KEY, mode) } catch { /* 忽略写入失败 */ }
}

export function useSceneTheme(scene: Ref<string>, portrait: Ref<string | undefined>) {
  const mode = ref<ThemeMode>(loadThemeMode())
  watch(mode, value => saveThemeMode(value))
  const actor = usePortraitColor(portrait)
  const style = computed(() => {
    if (mode.value in palettes) {
      const [base, tone, accent] = palettes[mode.value as keyof typeof palettes]
      return { '--scene-base': base, '--scene-tone': tone, '--scene-accent': accent }
    }
    const mix = (a: string, b: string, amount: number) =>
      `color-mix(in srgb, ${a}, ${b} ${amount}%)`
    const source = mode.value === '自动匹配' ? mix(scene.value, actor.value, 17)
      : mode.value === '跟随角色' ? actor.value : scene.value
    const accent = mode.value === '跟随场景' ? scene.value : actor.value
    return {
      '--scene-base': mix('#0a0e17', source, 12),
      '--scene-tone': mix('#1d2536', source, 27),
      '--scene-accent': mix('#fff', accent, 26),
    }
  })
  return { mode, style }
}
