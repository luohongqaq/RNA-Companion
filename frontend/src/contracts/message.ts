export interface ReplyStatus {
  state: 'idle' | 'ready' | 'running' | 'retrying' | 'failed' | 'cancelled'
  job_id: string | null
  turn_id: string | null
  input_version: number | null
  dispatcher_enabled: boolean
  can_cancel: boolean
  can_retry: boolean
  error: { code: string; detail: string } | null
}

export interface SendMessage {
  request_id: string
  content: string
  character_id?: string | null
  client_created_at?: string | null
}
export interface AcceptedMessage {
  request_id: string
  message_id: string
  turn_id: string
  input_version: number
  job_id: string
  save_state: string
  generation_state: string
}
export interface Message {
  message_id: string
  turn_id: string
  role: 'user' | 'character'
  content: string
  created_at: string
  client_created_at: string | null
  pose_name: string | null
  expression_name: string | null
}
export interface MessagePage {
  items: Message[]
  next_cursor: string | null
  window_id: string | null
  older_window_id: string | null
  newer_window_id: string | null
}
