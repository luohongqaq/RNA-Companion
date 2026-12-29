import { reactive } from 'vue'

export interface ConfirmOptions {
  title?: string
  confirmText?: string
  cancelText?: string
  danger?: boolean
}

export const confirmState = reactive({
  open: false,
  title: '确认操作',
  message: '',
  confirmText: '确定',
  cancelText: '取消',
  danger: false,
})

let resolver: ((accepted: boolean) => void) | undefined

/** 打开应用内确认弹窗，替代原生 window.confirm。 */
export function askConfirm(message: string, options: ConfirmOptions = {}): Promise<boolean> {
  if (resolver) resolver(false)
  confirmState.title = options.title ?? '确认操作'
  confirmState.message = message
  confirmState.confirmText = options.confirmText ?? '确定'
  confirmState.cancelText = options.cancelText ?? '取消'
  confirmState.danger = options.danger ?? false
  confirmState.open = true
  return new Promise(resolve => {
    resolver = resolve
  })
}

export function resolveConfirm(accepted: boolean): void {
  confirmState.open = false
  const finish = resolver
  resolver = undefined
  finish?.(accepted)
}
