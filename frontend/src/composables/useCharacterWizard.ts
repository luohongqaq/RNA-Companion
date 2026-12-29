import { computed, ref } from 'vue'
import * as api from '../api/characterWizard'
import type { AssetKind, Character } from '../contracts/character'
import type { Draft, DraftCheck, DraftPreview, WizardSchema } from '../contracts/characterWizard'

export function useCharacterWizard(created: (item: Character) => void) {
  const steps = ref<WizardSchema['steps']>([])
  const drafts = ref<Draft[]>([])
  const draft = ref<Draft>()
  const current = ref(0)
  const busy = ref(false)
  const message = ref('')
  const error = ref('')
  const review = ref<DraftCheck>()
  const preview = ref<DraftPreview>()
  const step = computed(() => steps.value[current.value])

  // 所有写操作排他执行。上传多张图片时，以每次服务器返回的草稿为下一次操作的起点。
  async function run(work: () => Promise<void>) {
    if (busy.value) return
    busy.value = true
    message.value = error.value = ''
    try {
      await work()
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    } finally {
      busy.value = false
    }
  }

  function load() {
    return run(async () => {
      const [schema, items] = await Promise.all([api.getWizardSchema(), api.listDrafts()])
      steps.value = schema.steps
      drafts.value = items
    })
  }

  function open(id?: string) {
    return run(async () => {
      draft.value = id ? await api.getDraft(id) : await api.createDraft()
      current.value = 0
      review.value = preview.value = undefined
    })
  }

  function discard(id: string) {
    return run(async () => {
      await api.deleteDraft(id)
      drafts.value = drafts.value.filter(item => item.draft_id !== id)
    })
  }

  async function persist() {
    const item = draft.value!
    const names = [...item.backgrounds, ...item.expressions].map(asset => [asset.asset_id, asset.name])
    draft.value = await api.updateDraft(item.draft_id, {
      name: item.name, user_appellation: item.user_appellation, sections: item.sections,
      extra: item.extra, system_prompt: item.system_prompt, poses: item.poses,
      outfits: item.outfits, pose_outfits: item.pose_outfits,
      asset_names: Object.fromEntries(names),
    })
  }

  function save(after?: () => void) {
    return run(async () => {
      await persist()
      message.value = '草稿已保存'
      after?.()
    })
  }

  function go(index: number) {
    return run(async () => {
      await persist()
      current.value = index
      review.value = preview.value = undefined
      if (step.value.id === 'review') {
        const id = draft.value!.draft_id
        review.value = await api.checkDraft(id)
        if (review.value.ok) preview.value = await api.previewDraft(id)
      }
    })
  }

  function upload(kind: AssetKind, files: File[], poseId?: string) {
    return run(async () => {
      const valid = files.filter(file => file.type === 'image/png' && file.size <= 20 * 1024 * 1024)
      if (valid.length !== files.length) error.value = '已跳过非 PNG 或大于 20 MB 的图片。'
      if (!valid.length) return
      await persist()
      for (const file of valid) {
        draft.value = await api.uploadDraftAsset(draft.value!.draft_id, kind, file, undefined, { poseId })
      }
      message.value = '已添加 ' + valid.length + ' 张图片'
    })
  }

  function remove(assetId: string) {
    return run(async () => {
      await persist()
      draft.value = await api.deleteDraftAsset(draft.value!.draft_id, assetId)
    })
  }

  function commit() {
    if (!draft.value || !review.value?.ok || !preview.value) return
    return run(async () => {
      const character = await api.commitDraft(draft.value!.draft_id)
      draft.value = undefined
      created(character)
    })
  }

  return { steps, step, drafts, draft, current, busy, message, error, review, preview,
    load, open, discard, save, go, upload, remove, commit }
}
