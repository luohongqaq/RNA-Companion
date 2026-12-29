import { request, segment, type RequestOptions } from './http'
import { conversationPath } from './conversation'
import type { ChatWindow, WindowMemoryState } from '../contracts/window'

const windowPath = (id: string, windowId: string) => conversationPath(id) + '/windows/' + segment(windowId)

export function listWindows(id: string, query: { cursor?: number; limit?: number } = {}, options?: RequestOptions) {
  return request<{ items: ChatWindow[]; next_cursor: number | null }>(conversationPath(id) + '/windows', { ...options, query })
}
export function renameWindow(id: string, windowId: string, title: string | null, options?: RequestOptions) {
  return request<ChatWindow>(windowPath(id, windowId), { ...options, method: 'PATCH', body: { title } })
}
export function getWindowMemory(id: string, windowId: string, options?: RequestOptions) {
  return request<{ state: WindowMemoryState }>(windowPath(id, windowId) + '/memory', options)
}
export function retryWindowMemory(id: string, windowId: string, options?: RequestOptions) {
  return request<{ reopened: number }>(windowPath(id, windowId) + '/memory/retry', { ...options, method: 'POST' })
}
