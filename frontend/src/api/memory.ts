import { request, segment, type RequestOptions } from './http'
import type { MemoryKind, MemorySummary, MemoryDetail } from '../contracts/memory'

export function listMemories<K extends MemoryKind>(kind: K, characterId: string, page: { cursor?: string; limit?: number; snapshot_version?: number } = {}, options?: RequestOptions) {
  return request<{ items: MemorySummary<K>[]; next_cursor: string | null; snapshot_version?: number }>('/memories/' + kind, {
    ...options, query: { ...page, character_id: characterId },
  })
}
export function getMemory<K extends MemoryKind>(kind: K, characterId: string, id: string, options?: RequestOptions) {
  return request<MemoryDetail<K>>('/memories/' + kind + '/' + segment(id), {
    ...options, query: { character_id: characterId },
  })
}
export function getRevision(kind: MemoryKind, characterId: string, id: string, options?: RequestOptions) {
  return request<number>('/memories/' + kind + '/' + segment(id) + '/revision', {
    ...options, query: { character_id: characterId },
  })
}
