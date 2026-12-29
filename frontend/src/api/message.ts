import { request, type RequestOptions } from './http'
import { conversationPath } from './conversation'
import type { AcceptedMessage, MessagePage, ReplyStatus, SendMessage } from '../contracts/message'

export function sendMessage(id: string, body: SendMessage, options?: RequestOptions) {
  return request<AcceptedMessage>(conversationPath(id) + '/messages', { ...options, method: 'POST', body })
}
export function listMessages(id: string, query: { cursor?: string | null; window_id?: string; limit?: number } = {}, options?: RequestOptions) {
  return request<MessagePage>(conversationPath(id) + '/messages', { ...options, query })
}
export function getReplyStatus(id: string, options?: RequestOptions) {
  return request<ReplyStatus>(conversationPath(id) + '/reply', options)
}
export function retryReply(id: string, jobId: string, options?: RequestOptions) {
  return request<{ retried: boolean; job_id: string | null }>(conversationPath(id) + '/retry', {
    ...options, method: 'POST', query: { job_id: jobId },
  })
}
export function cancelReply(id: string, jobId: string, options?: RequestOptions) {
  return request<{ cancelled: boolean; event_id: number | null }>(conversationPath(id) + '/cancel', {
    ...options, method: 'POST', query: { job_id: jobId },
  })
}
