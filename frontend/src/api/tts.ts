import { request, fetchResponse, segment, type RequestOptions } from './http'
import { characterPath } from './character'
import type { ProviderInfo, VoiceProfile, VoiceInput, Preview } from '../contracts/tts'

export function listProviders(options?: RequestOptions) {
  return request<{ items: ProviderInfo[] }>('/tts/providers', options)
}
export function getVoice(id: string, options?: RequestOptions) {
  return request<VoiceProfile>(characterPath(id) + '/voice', options)
}
export function saveVoice(id: string, body: VoiceInput, options?: RequestOptions) {
  return request<VoiceProfile>(characterPath(id) + '/voice', { ...options, method: 'PUT', body })
}
export function deleteVoice(id: string, options?: RequestOptions) {
  return request<void>(characterPath(id) + '/voice', { ...options, method: 'DELETE' })
}

async function readAudio(path: string, options?: RequestOptions, body?: Preview) {
  const response = await fetchResponse(path, {
    timeoutMs: 120000, cache: 'no-store', ...options,
    method: body ? 'POST' : 'GET', body,
    query: typeof AudioContext === 'function' ? { stream: 'true' } : undefined,
  })
  const headers = response.headers
  const pcm = /^audio\/x-pcm;\s*rate=(\d+)$/i.exec(headers.get('Content-Type') ?? '')
  const stream = pcm && response.body ? { data: response.body, rate: Number(pcm[1]) } : null
  return {
    stream,
    blob: stream || response.status === 204 ? null : await response.blob(),
    provider: headers.get('X-TTS-Provider'),
    cacheHit: headers.get('X-TTS-Cache-Hit') === 'true',
    skipReason: headers.get('X-TTS-Skip-Reason'),
  }
}
export function getAudio(messageId: string, options?: RequestOptions) {
  return readAudio('/tts/messages/' + segment(messageId) + '/audio', options)
}
export function previewVoice(body: Preview, options?: RequestOptions) {
  return readAudio('/tts/preview', options, body)
}
