import { computed, ref, shallowReactive } from 'vue'
import { getCharacterAssets, listCharacters } from '../api/character'
import type { Character, CharacterAssets } from '../contracts/character'
import type { Message } from '../contracts/message'

// V2 的消息给出名称，资源清单用 ID 标识实际可用的组合。
export function resolveSprite(assets: CharacterAssets | undefined, outfitId?: string, message?: Message) {
  if (!assets) return
  const outfit = assets.outfits.find(item => item.outfit_id === outfitId)
  const id = outfit?.outfit_id ?? assets.default_outfit_id
  const pose = assets.poses.find(item => item.name === message?.pose_name)
  const expression = assets.expressions.find(item => item.name === message?.expression_name)
  const find = (outfit: string, pose: string, expression: string) => assets.assets.find(item =>
    item.outfit_id === outfit && item.pose_id === pose && item.expression_id === expression)
  const defaultPose = outfit?.default_pose_id ?? assets.default_pose_id
  const defaultExpression = outfit?.default_expression_id ?? assets.default_expression_id
  return find(id, pose?.option_id ?? defaultPose, expression?.option_id ?? defaultExpression)
    ?? assets.assets.find(item => item.outfit_id === id && item.pose_id === pose?.option_id)
    ?? find(id, defaultPose, defaultExpression)
    ?? find(assets.default_outfit_id, assets.default_pose_id, assets.default_expression_id)
}

export function useCharacters() {
  const characters = ref<Character[]>([])
  const character = ref<Character>({ character_id: '', name: '', user_appellation: '' })
  const characterAssets = shallowReactive(new Map<string, CharacterAssets>())
  const outfits = shallowReactive(new Map<string, string>())
  const assets = computed(() => characterAssets.get(character.value.character_id))
  const outfit = computed(() => outfits.get(character.value.character_id) ?? assets.value?.default_outfit_id)

  async function loadCharacters() {
    const result = await listCharacters()
    characters.value = result.items
    const active = result.items.find(item => item.character_id === character.value.character_id)
    if (active || result.items.length) character.value = active ?? result.items[0]
  }
  async function ensureAssets(item: Character) {
    if (characterAssets.has(item.character_id)) return
    const result = await getCharacterAssets(item.character_id)
    characterAssets.set(item.character_id, result)
  }
  function chooseOutfit(id: string) {
    outfits.set(character.value.character_id, id)
  }
  function avatarFor(id: string) {
    return resolveSprite(characterAssets.get(id))
  }
  return { character, characters, characterAssets, assets, outfit, loadCharacters, ensureAssets, chooseOutfit, avatarFor }
}
