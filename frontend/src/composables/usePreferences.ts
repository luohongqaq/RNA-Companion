import { computed, onMounted, onScopeDispose, ref } from 'vue'
import { getPreferences, savePreferences, testConnection } from '../api/settings'
import { askConfirm } from '../composables/confirmDialog'
import type { Preferences, SettingValue } from '../contracts/settings'

export function usePreferences() {
  const data = ref<Preferences>()
  const dirty = ref(false)
  const loading = ref(false)
  const status = ref('')
  const selected = ref('')
  const locked = computed(() => loading.value || !!data.value?.applying)
  const provider = computed(() => data.value?.providers[selected.value])
  const values = computed(() => ({ ...data.value?.defaults, ...data.value?.values }))
  let timer: ReturnType<typeof setTimeout> | undefined
  let disposed = false

  async function run(work: () => Promise<void>) {
    if (loading.value) return
    loading.value = true
    status.value = ''
    try { await work() }
    catch (e) {
      status.value = e instanceof Error ? e.message : String(e)
      if (data.value?.applying) scheduleRefresh()
    } finally { loading.value = false }
  }
  function scheduleRefresh() {
    if (!disposed) timer = setTimeout(() => void load(), 1500)
  }
  function accept(result: Preferences, saved: boolean) {
    data.value = result
    dirty.value = false
    if (!provider.value) selected.value = Object.keys(result.providers)[0] ?? ''
    const pending = result.restart_fields?.includes('memory.pool_size')
    status.value = result.error || (pending ? '后台并发数已保存，重启后端后生效' : saved ? '设置已生效' : '')
    if (result.applying) {
      status.value = '已保存，正在应用设置'
      scheduleRefresh()
    }
  }
  async function load() {
    if (dirty.value && !await askConfirm('放弃当前修改并重新读取设置？', {
      title: '重新读取设置',
      confirmText: '放弃并读取',
      cancelText: '取消',
      danger: true,
    })) return
    return run(async () => {
      const saved = !!data.value?.applying
      accept(await getPreferences(), saved)
    })
  }
  function save() {
    return run(async () => { accept(await savePreferences(data.value!), true) })
  }
  function test(model: string) {
    return run(async () => {
      const result = await testConnection(selected.value, provider.value!, model)
      status.value = '连接成功，耗时 ' + result.seconds + ' 秒'
      data.value!.statistics = (await getPreferences()).statistics
    })
  }
  function add() {
    const id = 'p_' + crypto.randomUUID()
    data.value!.providers[id] = { name: '新厂商', base_url: '', configured: false }
    selected.value = id
    dirty.value = true
  }
  async function remove() {
    if (!await askConfirm('删除此厂商？使用它的功能将恢复原配置，保存后生效。', {
      title: '删除厂商',
      confirmText: '删除',
      cancelText: '取消',
      danger: true,
    })) return
    const item = data.value!
    for (const [role, binding] of Object.entries(item.assignments)) {
      if (binding.provider_id === selected.value) delete item.assignments[role]
    }
    delete item.providers[selected.value]
    selected.value = Object.keys(item.providers)[0] ?? ''
    dirty.value = true
  }
  function assign(role: string, providerId: string, model?: string) {
    const item = data.value!
    if (!providerId) {
      delete item.assignments[role]
    } else {
      const currentModel = model !== undefined
        ? model
        : (item.assignments[role]?.model || '')
      item.assignments[role] = { provider_id: providerId, model: currentModel }
    }
    dirty.value = true
  }
  function setBindingModel(role: string, model: string) {
    const existing = data.value!.assignments[role]
    if (!existing) return
    data.value!.assignments[role] = { ...existing, model }
    dirty.value = true
  }
  function change(key: string, value?: SettingValue) {
    if (value === undefined) delete data.value!.values[key]
    else data.value!.values[key] = value
    dirty.value = true
  }
  onMounted(load)
  onScopeDispose(() => { disposed = true; clearTimeout(timer) })
  return {
    data, dirty, loading, locked, status, selected, provider, values,
    load, save, test, add, remove, assign, setBindingModel, change,
  }
}
