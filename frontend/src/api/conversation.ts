import { request, segment, type RequestOptions } from './http'
import type { Conversation, OpenConversation, Seal, SealRequest } from '../contracts/conversation'

export const conversationPath = (id: string) => '/conversations/' + segment(id)

export function listConversations(characterId: string, options?: RequestOptions) {
  return request<{ items: Conversation[] }>('/conversations', { ...options, query: { character_id: characterId } })
}
export function getConversation(id: string, options?: RequestOptions) {
  return request<Conversation>(conversationPath(id), options)
}
export function openConversation(characterId: string, options?: RequestOptions) {
  return request<OpenConversation>('/conversations', { ...options, method: 'POST', body: { character_id: characterId } })
}
export function requestSeal(id: string, body: SealRequest, options?: RequestOptions) {
  return request<Seal>(conversationPath(id) + '/seal', { ...options, method: 'POST', body })
}
export function getSeal(id: string, options?: RequestOptions) {
  return request<{ seal: Seal | null }>(conversationPath(id) + '/seal', options)
}
export function cancelSeal(id: string, requestId: string, options?: RequestOptions) {
  return request<{ cancelled: boolean; request_id: string | null }>(conversationPath(id) + '/seal/cancel', {
    ...options, method: 'POST', body: { request_id: requestId },
  })
}
