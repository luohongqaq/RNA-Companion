export type Provider = 'gpt_sovits' | 'style_bert_vits2' | 'qwen_cloud' | 'stub'
export interface ProviderInfo {
  provider: Provider
  display_name: string
  is_local: boolean
  available: boolean
  detail: string
}
export interface VoiceInput {
  provider: Provider
  enabled?: boolean
  speed?: number
  provider_config?: Record<string, unknown>
}
export interface VoiceProfile extends Required<VoiceInput> {
  character_id: string
  config_fingerprint: string
  created_at: string
  updated_at: string
}
export interface Preview {
  character_id: string
  text: string
  emotion?: string | null
  speed?: number | null
}
