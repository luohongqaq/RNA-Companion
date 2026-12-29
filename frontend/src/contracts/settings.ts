export interface Provider {
  name: string
  base_url: string
  configured: boolean
  api_key?: string | null
}
export interface ModelBinding {
  provider_id: string
  model: string
}
export type SettingValue = string | number | boolean | null
export interface VectorDraft {
  base_url: string
  api_key?: string
}
export type VectorTest = 'embedding' | 'rerank'
export interface Preferences {
  vector: {
    base_url: string
    configured: boolean
    overridden: boolean
    embedding_model: string
    dimension: number
    rerank_model: string
  }
  vectorDraft?: VectorDraft | null
  chat_enabled: boolean
  capabilities: Record<string, string>
  voice_key?: string | null
  voice_key_configured: boolean
  voice_key_override: boolean
  version: string
  providers: Record<string, Provider>
  assignments: Record<string, ModelBinding>
  models: Record<string, string>
  defaults: Record<string, SettingValue>
  values: Record<string, SettingValue>
  memory_status: string
  restart_fields: string[]
  applying: boolean
  error: string
  statistics: {
    model: string
    count: number
    average: number
    failed: number
    timeouts: number
    input_tokens: number
    output_tokens: number
    cache_hit_tokens: number
    total_tokens: number
  }[]
}
