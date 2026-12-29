import { reactive } from 'vue'
import { sendMessage } from '../api/message'
import { ApiError } from '../api/http'
import type { Conversation } from '../contracts/conversation'
import type { AcceptedMessage, SendMessage } from '../contracts/message'

interface Pending {
  body: SendMessage
  failure?: string
}

// 先按角色暂存尚未取得对话的首批输入，再整批转入对应对话的发送队列。
export function useMessageQueue(
  ensureActive: (characterId: string) => Promise<Conversation>,
  onSaved: (conversation: Conversation, receipt: AcceptedMessage) => void,
  post = sendMessage,
  onSealed?: (conversation: Conversation, contents: string[]) => void,
) {
  const waiting = reactive(new Map<string, Pending[]>())
  const queues = reactive(new Map<string, Pending[]>())
  const resolving = new Set<string>()
  const draining = new Set<string>()

  function pendingFor(characterId: string, conversationId?: string) {
    const sending = conversationId ? queues.get(conversationId) ?? [] : []
    return [...sending, ...(waiting.get(characterId) ?? [])]
  }

  function enqueue(characterId: string, content: string) {
    if (!waiting.has(characterId)) waiting.set(characterId, [])
    const pending = waiting.get(characterId)!
    pending.push({ body: { request_id: crypto.randomUUID(), character_id: characterId, content } })
    if (!pending[0].failure) void resolveConversation(characterId)
  }

  async function resolveConversation(characterId: string) {
    const batch = waiting.get(characterId)
    if (!batch?.length || resolving.has(characterId)) return
    resolving.add(characterId)
    let conversation: Conversation
    try {
      conversation = await ensureActive(characterId)
    } catch (cause) {
      batch[0].failure = cause instanceof Error ? cause.message : '无法打开对话'
      return
    } finally {
      resolving.delete(characterId)
    }
    const id = conversation.conversation_id
    waiting.delete(characterId)
    if (!queues.has(id)) queues.set(id, [])
    const queue = queues.get(id)!
    queue.push(...batch)
    if (!queue[0].failure) void drain(conversation)
  }

  async function drain(conversation: Conversation) {
    const id = conversation.conversation_id
    const queue = queues.get(id)
    if (!queue || draining.has(id)) return
    draining.add(id)
    try {
      while (queue.length) {
        const head = queue[0]
        let receipt: AcceptedMessage
        try {
          receipt = await post(id, head.body)
          if (receipt.request_id !== head.body.request_id || receipt.save_state !== 'saved') {
            throw new Error('未收到匹配的消息保存回执')
          }
        } catch (cause) {
          // 其他窗口可能刚刚封存。明确被拒绝的消息退回草稿，不自动转发到新对话。
          if (onSealed && cause instanceof ApiError && ['conversation_sealed', 'seal_in_progress'].includes(cause.code)) {
            onSealed(conversation, queue.map(item => item.body.content))
            queues.delete(id)
            return
          }
          // 保留原正文和 request_id，超时重试也不能重复落库。
          head.failure = cause instanceof Error ? cause.message : '消息发送失败'
          return
        }
        queue.shift()
        // 通知仅用于刷新显示，不等待 AI 回复，也不把刷新失败当成保存失败。
        onSaved(conversation, receipt)
      }
      queues.delete(id)
    } finally {
      draining.delete(id)
    }
  }

  function retry(characterId: string, conversation?: Conversation) {
    const head = conversation && queues.get(conversation.conversation_id)?.[0]
    if (head?.failure && conversation) {
      delete head.failure
      void drain(conversation)
      return
    }
    const first = waiting.get(characterId)?.[0]
    if (first?.failure) {
      delete first.failure
      void resolveConversation(characterId)
    }
  }

  return { enqueue, pendingFor, retry }
}
