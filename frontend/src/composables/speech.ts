import { ref, watch } from 'vue'
import { PcmPlayback } from './pcmPlayback'
import { getAudio, previewVoice } from '../api/tts'
import type { Preview } from '../contracts/tts'

export function createPlayer() {
  const current = ref('')
  const state = ref<'idle' | 'loading' | 'playing' | 'paused'>('idle')
  const notice = ref('')
  const auto = ref(localStorage.getItem('voice.auto') !== 'no')
  const volume = ref(Number(localStorage.getItem('voice.volume') ?? '0.8'))
  const interrupt = ref(localStorage.getItem('voice.interrupt') !== 'no')
  let controller: AbortController | undefined
  let audio: HTMLAudioElement | undefined
  let pcm: PcmPlayback | undefined
  let url = ''
  watch(auto, value => localStorage.setItem('voice.auto', value ? 'yes' : 'no'))
  watch(interrupt, value => localStorage.setItem('voice.interrupt', value ? 'yes' : 'no'))
  watch(volume, value => {
    localStorage.setItem('voice.volume', String(value))
    if (audio) audio.volume = value
    if (pcm) pcm.volume = value
  })
  if (typeof window !== 'undefined') {
    window.addEventListener('storage', event => {
      if (event.key === 'voice.auto') auto.value = event.newValue !== 'no'
      else if (event.key === 'voice.interrupt') interrupt.value = event.newValue !== 'no'
      else if (event.key === 'voice.volume' && event.newValue != null) {
        const parsed = Number(event.newValue)
        if (Number.isFinite(parsed)) volume.value = parsed
      }
    })
  }
  function stop() {
    controller?.abort()
    controller = undefined
    pcm?.stop()
    pcm = undefined
    if (audio) {
      audio.onended = audio.onerror = null
      audio.pause()
      audio.removeAttribute('src')
      audio = undefined
    }
    if (url) URL.revokeObjectURL(url)
    url = current.value = notice.value = ''
    state.value = 'idle'
  }
  const reasons: Record<string, string> = {
    tts_disabled: '请在设置中开启语音合成', voice_disabled: '当前角色未开启语音',
    voice_not_configured: '请先配置角色音色', empty_speech_text: '这条消息没有可朗读的内容',
  }
  async function play(id: string, preview?: Preview, automatic = false) {
    if (automatic && (!auto.value || (!interrupt.value && current.value))) return
    if (current.value === id && !preview) {
      if (automatic) return
      if (pcm && state.value !== 'loading') {
        const active = pcm
        const pause = state.value === 'playing'
        try {
          await (pause ? active.pause() : active.resume())
          if (active === pcm) state.value = pause ? 'paused' : 'playing'
        } catch {
          if (active === pcm) { stop(); notice.value = '无法控制语音播放' }
        }
        return
      }
      if (!audio) return stop()
      if (state.value === 'playing') {
        audio.pause()
        state.value = 'paused'
      } else {
        const active = audio
        try { await active.play(); if (active === audio) state.value = 'playing' }
        catch { if (active === audio) { stop(); notice.value = '无法继续播放' } }
      }
      return
    }
    stop()
    const request = new AbortController()
    controller = request
    current.value = id
    state.value = 'loading'
    const options = { signal: request.signal }
    try {
      const result = preview ? await previewVoice(preview, options) : await getAudio(id, options)
      if (request !== controller) return
      if (result.stream) {
        pcm = new PcmPlayback(volume.value, () => { if (request === controller) stop() })
        await pcm.play(result.stream.data, result.stream.rate, () => {
          if (request === controller) state.value = 'playing'
        })
        return
      }
      if (!result.blob) {
        stop()
        if (!automatic) notice.value = reasons[result.skipReason ?? ''] ?? '暂无音频'
        return
      }
      url = URL.createObjectURL(result.blob)
      audio = new Audio(url)
      audio.volume = volume.value
      audio.onended = stop
      audio.onerror = () => { if (request === controller) { stop(); notice.value = '音频格式无法播放' } }
      await audio.play()
      if (request === controller) state.value = 'playing'
    } catch (error) {
      if (request !== controller) return
      stop()
      notice.value = error instanceof Error ? error.message : '播放失败'
    }
  }
  return { auto, volume, interrupt, play, stop, notice, current, state }
}
export const speech = createPlayer()
