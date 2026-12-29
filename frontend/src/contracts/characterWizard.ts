interface Field {
  key: string
  label: string
  type: string
  required: boolean
  max_length?: number
  hint?: string
  default?: string
}
export interface WizardSchema { steps: { id: string; title: string; fields: Field[] }[] }
export interface DraftAsset { asset_id: string; name: string; file: string; pose_id: string | null }
interface Fields {
  name: string
  user_appellation: string
  sections: Record<string, string>
  outfits: Record<string, string>
  pose_outfits: Record<string, string>
  poses: Record<string, string>
  extra: string
  system_prompt: string
}
export type DraftPatch = Partial<Fields> & { asset_names?: Record<string, string> }
export interface Draft extends Fields {
  draft_id: string
  backgrounds: DraftAsset[]
  expressions: DraftAsset[]
  created_at: string
  updated_at: string
}
export interface DraftCheck {
  ok: boolean
  issues: { step: string; code: string; level: string; target: string; message: string; hint: string }[]
}
export interface DraftPreview {
  card: string
  system_prompt: string
  poses: string[]
  expressions: string[]
  backgrounds: string[]
}
