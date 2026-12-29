import { computed, ref, type Ref } from 'vue'
import { getConversation, listConversations, openConversation } from '../api/conversation'
import type { Character } from '../contracts/character'
import type { Conversation } from '../contracts/conversation'

export function useConversations(character: Ref<Character>) {
  const list = ref<Conversation[]>([])
  const selected = ref<Conversation>()
  const filter = ref<'active' | 'archived'>('active')
  const search = ref('')
  const opening = new Map<string, Promise<Conversation>>()
  let revision = 0

  const visible = computed(() => list.value.filter(item => {
    const active = item.sealed_at === null
    return active === (filter.value === 'active') && conversationTitle(item).includes(search.value.trim())
  }))

  function resetList() {
    revision++
    selected.value = undefined
    list.value = []
    filter.value = 'active'
    search.value = ''
  }

  async function loadList() {
    const version = ++revision
    const id = character.value.character_id
    const result = await listConversations(id)
    if (version !== revision || id !== character.value.character_id) return
    list.value = result.items
    selected.value = result.items.find(item => item.sealed_at === null)
  }

  async function createActive(id: string) {
    const opened = await openConversation(id)
    const summary = await getConversation(opened.conversation_id)
    if (summary.character_id !== id || summary.sealed_at !== null) throw new Error('对话已变更，请重新加载。')
    // 请求完成前可能已切换角色。旧角色的队列仍可继续，不能抢走当前界面。
    if (character.value.character_id === id) {
      revision++
      list.value = [summary, ...list.value.filter(item => item.sealed_at !== null)]
      selected.value = summary
    }
    return summary
  }

  function ensureActive(id: string) {
    if (selected.value?.character_id === id) return Promise.resolve(selected.value)
    let task = opening.get(id)
    if (!task) {
      task = createActive(id).finally(() => opening.delete(id))
      opening.set(id, task)
    }
    return task
  }

  return { list, selected, filter, search, visible, resetList, loadList, ensureActive }
}

export function conversationTitle(item: Conversation) {
  const date = new Date(item.created_at).toLocaleString('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  })
  return (item.sealed_at ? '历史对话 · ' : '当前对话 · ') + date
}
