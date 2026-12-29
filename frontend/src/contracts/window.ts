export interface ChatWindow {
  window_id: string
  window_seq: number
  status: string
  title: string | null
  created_at: string
  sealed_at: string | null
}
export type WindowMemoryState = 'none' | 'processing' | 'failed' | 'done'
