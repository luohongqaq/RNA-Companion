import { request, segment, type RequestOptions } from './http'
import type { CharacterDetail, AssetKind } from '../contracts/character'
import type { WizardSchema, Draft, DraftPatch, DraftCheck, DraftPreview } from '../contracts/characterWizard'

const drafts = '/character-wizard/drafts'
const draftPath = (id: string) => drafts + '/' + segment(id)
export const assetPath = (id: string, assetId: string) => draftPath(id) + '/assets/' + segment(assetId)

export function getWizardSchema(options?: RequestOptions) {
  return request<WizardSchema>('/character-wizard/schema', options)
}
export function listDrafts(options?: RequestOptions) {
  return request<Draft[]>(drafts, options)
}
export function createDraft(options?: RequestOptions) {
  return request<Draft>(drafts, { ...options, method: 'POST' })
}
export function getDraft(id: string, options?: RequestOptions) {
  return request<Draft>(draftPath(id), options)
}
export function updateDraft(id: string, body: DraftPatch, options?: RequestOptions) {
  return request<Draft>(draftPath(id), { ...options, method: 'PATCH', body })
}
export function deleteDraft(id: string, options?: RequestOptions) {
  return request<void>(draftPath(id), { ...options, method: 'DELETE' })
}
export function uploadDraftAsset(id: string, kind: AssetKind, file: File, name?: string, options?: RequestOptions & { poseId?: string }) {
  const body = new FormData()
  body.set('kind', kind)
  body.set('file', file)
  if (options?.poseId) body.set('pose_id', options.poseId)
  if (name !== undefined) body.set('name', name)
  return request<Draft>(draftPath(id) + '/assets', { ...options, method: 'POST', body })
}
export function deleteDraftAsset(id: string, assetId: string, options?: RequestOptions) {
  return request<Draft>(assetPath(id, assetId), { ...options, method: 'DELETE' })
}
export function checkDraft(id: string, options?: RequestOptions) {
  return request<DraftCheck>(draftPath(id) + '/check', { ...options, method: 'POST' })
}
export function previewDraft(id: string, options?: RequestOptions) {
  return request<DraftPreview>(draftPath(id) + '/preview', options)
}
export function commitDraft(id: string, options?: RequestOptions) {
  return request<CharacterDetail>(draftPath(id) + '/commit', { ...options, method: 'POST' })
}
