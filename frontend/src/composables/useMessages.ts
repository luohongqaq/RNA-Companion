import { ref, watch, type Ref } from 'vue'
import { openEventStream } from '../api/event'
import { cancelReply, getReplyStatus, listMessages, retryReply } from '../api/message'
import type { Conversation } from '../contracts/conversation'
import { eventKinds } from '../contracts/event'
import type { Message, ReplyStatus } from '../contracts/message'

export function useMessages(
  selected: Ref<Conversation | undefined>,
  report: (error: unknown) => void,
  onRetried?: (conversation: Conversation) => void,
  onHandoff?: () => void,
  onNewReply?: (message: Message) => void,
) {
  const messages = ref<Message[]>([])
  const messageCursor = ref<string | null>(null)
  const reply = ref<ReplyStatus>()
  const acting = ref(false)
  const loadingOlder = ref(false)
  const disconnected = ref(false)
  const statusUnavailable = ref(false)
  let selection = 0
  let initialized = false
  let lastVoice = ''
  let revision = 0
  let statusRevision = 0

  async function loadStatus(id: string) {
    const version = ++statusRevision
    try {
      const current = await getReplyStatus(id)
      if (version !== statusRevision) return
      reply.value = current
      statusUnavailable.value = false
    } catch {
      // 状态接口暂不可用时仍展示历史，定时补查后再开放操作。
      if (version === statusRevision) statusUnavailable.value = true
    }
  }

  async function refresh(id: string) {
    if (selected.value?.conversation_id !== id) return
    await Promise.all([loadStatus(id), loadHistory(id)])
  }

  async function changeReply(action: 'cancel' | 'retry') {
    const id = selected.value?.conversation_id
    const conversation = selected.value
    const target = reply.value
    if (!conversation || !id || !target?.job_id || acting.value || statusUnavailable.value) return
    if (action === 'cancel' ? !target.can_cancel : !target.can_retry || !target.dispatcher_enabled) return
    const owner = selection
    acting.value = true
    try {
      if (action === 'cancel') {
        await cancelReply(id, target.job_id)
      } else {
        const result = await retryReply(id, target.job_id)
        // 重开任务没有终态事件，主动提醒其他窗口刷新。
        if (result.retried) onRetried?.(conversation)
      }
    } catch (error) {
      if (owner === selection) report(error)
    } finally {
      // 请求超时也可能已经提交。以服务器当前状态为准。
      if (owner === selection) await refresh(id)
      if (owner === selection) acting.value = false
    }
  }

  async function loadHistory(id: string) {
    if (selected.value?.conversation_id !== id) return
    const version = ++revision
    try {
      const history = await listMessages(id)
      if (revision !== version) return
      const newest = [...history.items].reverse().find(item => item.role === 'character')
      if (initialized && newest && newest.message_id !== lastVoice) onNewReply?.(newest)
      initialized = true
      if (newest) lastVoice = newest.message_id
      const first = history.items[0]?.message_id
      const overlap = messages.value.findIndex(message => message.message_id === first)
      if (overlap >= 0) {
        messages.value = [...messages.value.slice(0, overlap), ...history.items]
      } else {
        messages.value = history.items
        messageCursor.value = history.next_cursor
      }
    } catch (error) {
      if (revision === version) report(error)
    }
  }

  async function older() {
    const id = selected.value?.conversation_id
    const cursor = messageCursor.value
    if (!id || !cursor || loadingOlder.value) return
    const owner = selection
    loadingOlder.value = true
    try {
      const result = await listMessages(id, { cursor })
      if (selection !== owner || messageCursor.value !== cursor) return
      messages.value = [...result.items, ...messages.value]
      messageCursor.value = result.next_cursor
    } catch (error) {
      if (selection === owner) throw error
    } finally {
      if (selection === owner) loadingOlder.value = false
    }
  }

  // 只把事件当作刷新提示。清理旧连接和请求，避免切换角色后串消息。
  watch(() => selected.value?.conversation_id, (id, _, cleanup) => {
    selection++
    initialized = false
    lastVoice = ''
    revision++
    statusRevision++
    messages.value = []
    messageCursor.value = null
    loadingOlder.value = false
    reply.value = undefined
    acting.value = false
    disconnected.value = false
    statusUnavailable.value = false
    if (!id) return
    void refresh(id)
    let stream = openEventStream(id)
    let timer: ReturnType<typeof setTimeout> | undefined
    // 换窗可能只更新概览，也可能生成全新的对话。事件重放时合并查询。
    let checkList = false
    function scheduleRefresh(event?: Event) {
      checkList ||= !!event?.type.startsWith('handoff_')
      clearTimeout(timer)
      timer = setTimeout(() => {
        if (checkList) onHandoff?.()
        checkList = false
        void refresh(id!)
      }, 150)
    }
    // 原生重连会带 Last-Event-ID。即使错过终态事件，重连后也补读快照。
    function subscribe() {
      stream.onopen = () => {
        checkList ||= disconnected.value
        disconnected.value = false
        scheduleRefresh()
      }
      stream.onerror = () => { disconnected.value = true }
      for (const kind of eventKinds) stream.addEventListener(kind, scheduleRefresh)
    }
    function closeStream() {
      stream.onopen = stream.onerror = null
      for (const kind of eventKinds) stream.removeEventListener(kind, scheduleRefresh)
      stream.close()
    }
    subscribe()

    const owner = selection
    let polling = false
    const poll = setInterval(async () => {
      if (polling || acting.value) return
      // CONNECTING 交给浏览器续传，只有彻底关闭才需要新建连接。
      if (disconnected.value && stream.readyState === EventSource.CLOSED) {
        closeStream()
        stream = openEventStream(id)
        subscribe()
      }
      const previous = reply.value
      if (!disconnected.value && !statusUnavailable.value && !(previous?.can_cancel && previous.dispatcher_enabled)) return
      polling = true
      try {
        await loadStatus(id)
        if (owner !== selection) return
        if (disconnected.value || previous?.job_id !== reply.value?.job_id) await loadHistory(id)
      } finally {
        polling = false
      }
    }, 2000)
    cleanup(() => {
      selection++
      revision++
      statusRevision++
      clearInterval(poll)
      clearTimeout(timer)
      closeStream()
    })
  }, { flush: 'sync', immediate: true })

  return { messages, messageCursor, refresh, older, loadingOlder, reply, acting, changeReply, disconnected, statusUnavailable }
}
