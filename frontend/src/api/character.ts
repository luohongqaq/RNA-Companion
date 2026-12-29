import { request, segment, type RequestOptions } from './http'
import type { Character, CharacterAssets, CharacterCard, CharacterConfig, ConfigResponse } from '../contracts/character'

export const characterPath = (id: string) => '/characters/' + segment(id)

export function listCharacters(options?: RequestOptions) {
  return request<{ items: Character[] }>('/characters', options)
}
export function getCharacterAssets(id: string, options?: RequestOptions) {
  return request<CharacterAssets>(characterPath(id) + '/assets', options)
}
export function getCharacterConfig(id: string, options?: RequestOptions) {
  return request<ConfigResponse>(characterPath(id) + '/config', options)
}
export function saveCharacterConfig(id: string, config: CharacterConfig, options?: RequestOptions) {
  return request<ConfigResponse>(characterPath(id) + '/config', { ...options, method: 'PUT', body: { config } })
}
export function getRenderedCard(id: string, options?: RequestOptions) {
  return request<CharacterCard>(characterPath(id) + '/card/rendered', options)
}
export function uploadAvatar(id: string, file: File, options?: RequestOptions) {
  const body = new FormData()
  body.set('file', file)
  return request<{ avatar_url: string }>(characterPath(id) + '/avatar', { ...options, method: 'PUT', body })
}
export function deleteAvatar(id: string, options?: RequestOptions) {
  return request<void>(characterPath(id) + '/avatar', { ...options, method: 'DELETE' })
}
export function getCharacterUsage(id: string, options?: RequestOptions) {
  return request<{
    items: {
      model: string
      count: number
      average: number
      failed: number
      timeouts: number
      input_tokens: number
      output_tokens: number
      cache_hit_tokens: number
      total_tokens: number
    }[]
  }>(characterPath(id) + '/usage', options)
}
