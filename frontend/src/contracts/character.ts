export interface Character {
  character_id: string
  name: string
  user_appellation: string
}
export interface CharacterDetail extends Character { resource_path: string }
export interface CharacterConfig {
  manifest: Record<string, unknown>
  card: string
  system_prompt: string
}
export interface ConfigResponse { character_id: string; config: CharacterConfig }
export interface CharacterCard { character_id: string; content: string }
export type AssetKind = 'background' | 'expression'
export interface VisualOption { option_id: string; name: string; description: string }
export interface Outfit {
  outfit_id: string
  name: string
  default_pose_id: string
  default_expression_id: string
}
export interface Sprite {
  asset_id: string
  outfit_id: string
  pose_id: string
  expression_id: string
  url: string
}
export interface SpriteDisplay {
  scale: number
  offset_y: number
}
export interface CharacterAssets {
  default_background_id: string
  default_pose_id: string
  default_expression_id: string
  default_outfit_id: string
  backgrounds: { background_id: string; name: string; url: string }[]
  outfits: Outfit[]
  poses: VisualOption[]
  expressions: VisualOption[]
  assets: Sprite[]
  display?: SpriteDisplay
  avatar_url?: string | null
}
