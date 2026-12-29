import { onScopeDispose, watch } from 'vue'
import { askConfirm } from './confirmDialog'

// 页面隐藏时仍保留表单。只在即将丢弃内容的操作前确认。
const pending = new Set<string>()
export function trackEdits(section: string, changed: () => boolean) {
  function update(dirty: boolean) {
    if (dirty) pending.add(section)
    else pending.delete(section)
    window.electron?.window?.setEdited?.(pending.size > 0)
  }
  watch(changed, update, { immediate: true, flush: 'sync' })
  onScopeDispose(() => update(false))
}
export async function confirmCharacterChange() {
  const names = ['角色设定', '角色音色'].filter(name => pending.has(name))
  if (!names.length) return true
  return askConfirm(names.join('、') + '尚未保存，放弃修改并切换角色？', {
    title: '未保存的修改',
    confirmText: '放弃并切换',
    cancelText: '继续编辑',
    danger: true,
  })
}
export function warnBeforeReload(event: BeforeUnloadEvent) {
  if (!pending.size) return
  event.preventDefault()
  event.returnValue = true
}
