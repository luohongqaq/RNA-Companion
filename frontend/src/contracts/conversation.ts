// POST 仅返回基础字段。列表与详情还包含活动窗口和封存时间。
export interface OpenConversation {
  conversation_id: string
  character_id: string
  created_at: string
}
export interface Conversation extends OpenConversation {
  sealed_at: string | null
  current_window_id: string | null
  last_message_at: string | null
}
export interface SealRequest { request_id: string; target?: 'window' | 'conversation' }
export interface Seal extends Required<SealRequest> {
  conversation_id: string
  window_id: string
  state: 'pending' | 'done' | 'cancelled'
  through_turn_seq: number
  result_window_id: string | null
  result_conversation_id: string | null
  created_at: string
  finished_at: string | null
}
