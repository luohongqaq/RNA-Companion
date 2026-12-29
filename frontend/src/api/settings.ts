import { request, segment } from './http'
import type { ModelBinding, Preferences, Provider, VectorTest } from '../contracts/settings'

export function getPreferences() {
  return request<Preferences>('/preferences')
}

function providerBody(provider: Provider) {
  const { name, base_url, api_key } = provider
  return { name: name.trim(), base_url: base_url.trim(), api_key: api_key === '' ? undefined : api_key }
}

function bindingBody(binding: ModelBinding) {
  return { provider_id: binding.provider_id.trim(), model: binding.model.trim() }
}

export function savePreferences(data: Preferences) {
  const providers = Object.fromEntries(
    Object.entries(data.providers).map(([id, provider]) => [id, providerBody(provider)]),
  )
  const assignments = Object.fromEntries(
    Object.entries(data.assignments).map(([role, binding]) => [role, bindingBody(binding)]),
  )
  return request<Preferences>('/preferences', {
    method: 'PUT',
    body: {
      version: data.version,
      providers,
      vector: data.vectorDraft,
      voice_key: data.voice_key === '' ? undefined : data.voice_key,
      assignments,
      values: data.values,
    },
  })
}

export function testVector(data: Preferences, kind: VectorTest) {
  return request<{ seconds: number }>('/preferences/vector/test/' + kind, {
    method: 'POST', timeoutMs: null, body: { version: data.version, vector: data.vectorDraft },
  })
}

export function testConnection(id: string, provider: Provider, model: string) {
  return request<{ seconds: number }>('/preferences/test/' + segment(id), {
    method: 'POST',
    body: { ...providerBody(provider), model: model.trim() },
    timeoutMs: null,
  })
}
