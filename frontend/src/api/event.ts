import { endpoint } from './http'
import { conversationPath } from './conversation'

// EventSource 自动携带 Last-Event-ID。重连后由 useMessages 补查消息和任务状态。
export function openEventStream(id: string) {
  return new EventSource(endpoint(conversationPath(id) + '/events/stream'))
}
