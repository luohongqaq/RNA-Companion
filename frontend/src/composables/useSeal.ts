import { computed, ref, watch, type Ref } from 'vue'
import { cancelSeal, getSeal, requestSeal } from '../api/conversation'
import { ApiError } from '../api/http'
import type { Conversation, Seal } from '../contracts/conversation'

// 封存是异步操作。POST 返回 pending 后，即使关闭应用，下一次也能从 GET 恢复等待。
export function useSeal(
  selected: Ref<Conversation | undefined>,
  reload: () => Promise<void>,
  notify: (conversation: Conversation) => void,
) {
  const pendingSeal = ref<Seal>()
  const submitting = ref(false)
  const uncertain = ref(false)
  const notice = ref('')
  const unavailable = ref(false)
  const blocked = computed(() => submitting.value || !!pendingSeal.value || uncertain.value)
  let revision = 0
  let timer: ReturnType<typeof setTimeout> | undefined

  function schedule() {
    clearTimeout(timer)
    timer = setTimeout(() => void syncSeal(), 2000)
  }

  async function reconcile(seal: Seal | null, version: number) {
    if (version !== revision) return
    unavailable.value = false
    if (seal?.state === 'done' && seal.target === 'conversation') {
      // 取消和完成可能同时发生，只有列表确认已切换后才允许向新对话发送。
      uncertain.value = true
      await reload()
      if (version === revision) schedule()
      return
    }
    if (seal?.state === 'done' && seal.target === 'window' && (pendingSeal.value || submitting.value || uncertain.value)) {
      // 只轮换窗口，保持同一条对话及其发送队列。
      uncertain.value = true
      await reload()
      if (version !== revision) return
      notice.value = '已开启新窗口，仍在当前对话中。'
    } else if (pendingSeal.value && seal?.state === 'cancelled') {
      notice.value = '封存已取消，原对话可以继续聊天。'
    } else {
      notice.value = ''
    }
    uncertain.value = false
    pendingSeal.value = seal?.state === 'pending' ? seal : undefined
    if (pendingSeal.value) schedule()
  }

  async function syncSeal() {
    const current = selected.value
    if (!current || submitting.value) return
    const version = ++revision
    clearTimeout(timer)
    try {
      const { seal } = await getSeal(current.conversation_id)
      await reconcile(seal, version)
    } catch (cause) {
      if (version !== revision) return
      // 未装配摘要服务时仍可正常聊天。写入结果未知时则保留保护，直到查明结果。
      if (cause instanceof ApiError && cause.status === 503 && !blocked.value) {
        unavailable.value = true
        notice.value = '摘要服务未启用，暂时无法封存窗口或对话。'
        return
      }
      notice.value = '暂时无法确认归档状态，正在重试。'
      schedule()
    }
  }

  async function changeSeal(action: 'start' | 'cancel', target: Seal['target'] = 'conversation') {
    const current = selected.value
    const pending = pendingSeal.value
    if (!current || submitting.value || (action === 'start' ? blocked.value : !pending)) return
    const version = ++revision
    clearTimeout(timer)
    submitting.value = true
    notice.value = ''
    try {
      const id = current.conversation_id
      if (action === 'start') {
        const seal = await requestSeal(id, { request_id: crypto.randomUUID(), target })
        await reconcile(seal, version)
      } else if (pending) {
        await cancelSeal(id, pending.request_id)
        const result = await getSeal(id)
        await reconcile(result.seal, version)
      }
      notify(current)
    } catch (cause) {
      if (version !== revision) return
      notice.value = cause instanceof Error ? cause.message : '归档操作失败'
      if (cause instanceof ApiError && ['nothing_to_seal', 'turn_in_progress'].includes(cause.code)) return
      uncertain.value = !(cause instanceof ApiError && cause.status === 503 && !pending)
      schedule()
    } finally {
      if (version === revision) submitting.value = false
    }
  }

  watch(() => selected.value?.conversation_id, (_, __, cleanup) => {
    pendingSeal.value = undefined
    unavailable.value = false
    submitting.value = false
    uncertain.value = false
    notice.value = ''
    void syncSeal()
    cleanup(() => {
      revision++
      clearTimeout(timer)
    })
  }, { immediate: true, flush: 'sync' })

  return { pendingSeal, submitting, blocked, notice, unavailable, syncSeal, changeSeal }
}
