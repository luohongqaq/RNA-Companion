<script setup lang="ts">
import { ref } from 'vue'
import { testVector } from '../api/settings'
import type { Preferences, VectorTest } from '../contracts/settings'

const props = defineProps<{ data: Preferences }>()
const emit = defineEmits<{ change: [draft: Preferences['vectorDraft']] }>()
const results = ref<Partial<Record<VectorTest, string>>>({})
const testing = ref(false)
function edit(field: 'base_url' | 'api_key', event: Event) {
  const value = (event.target as HTMLInputElement).value
  const draft = { base_url: props.data.vector.base_url, ...props.data.vectorDraft, [field]: value }
  results.value = {}
  emit('change', !draft.api_key && draft.base_url === props.data.vector.base_url ? undefined : draft)
}
async function check(kind: VectorTest) {
  results.value[kind] = '测试中…'
  try {
    const { seconds } = await testVector(props.data, kind)
    results.value[kind] = '通过 · ' + seconds.toFixed(2) + ' 秒'
  } catch (error) {
    results.value[kind] = error instanceof Error ? error.message : '测试失败'
  }
}
async function checkBoth() {
  testing.value = true
  try {
    await Promise.all([check('embedding'), props.data.vector.rerank_model && check('rerank')])
  } finally { testing.value = false }
}
</script>

<template>
  <fieldset :disabled="testing">
    <div class="pref-line">密钥来源<span>{{ data.vectorDraft?.api_key ? '已填写，待保存' : data.vector.overridden ? '已单独保存' : data.vector.configured ? '沿用环境配置' : '未配置' }}</span></div>
    <template v-if="data.vectorDraft !== null">
      <label>Qwen API 地址<input type="url" :value="data.vectorDraft?.base_url ?? data.vector.base_url" @input="edit('base_url',$event)"></label>
      <label>Qwen API Key<input type="password" autocomplete="new-password" :value="data.vectorDraft?.api_key ?? ''"
        :placeholder="data.vector.configured ? '留空沿用，修改地址需重填' : '填写向量与重排密钥'" @input="edit('api_key',$event)"></label>
    </template>
    <p v-else>保存后清除单独配置的地址和密钥，恢复启动时的环境配置。</p>
    <div v-if="data.vector.overridden" class="pref-tabs">
      <button @click="results = {}; emit('change', data.vectorDraft === null ? undefined : null)">
        {{ data.vectorDraft === null ? '撤销恢复' : '恢复环境配置' }}
      </button>
    </div>
    <div class="pref-line">向量模型<span>{{ data.vector.embedding_model }} · {{ data.vector.dimension }} 维</span></div>
    <div class="pref-line">重排模型<span>{{ data.vector.rerank_model || '已关闭' }}</span></div>
    <div class="pref-tabs"><button :disabled="testing || data.vectorDraft === null" @click="checkBoth">{{ data.vector.rerank_model ? '测试向量化和重排' : '测试向量化' }}</button></div>
    <p>测试只发送固定样例，可能产生少量费用。模型和维度保持只读，测试不会写入索引。</p>
    <div aria-live="polite">
      <div v-if="results.embedding" class="pref-line">向量化<span>{{ results.embedding }}</span></div>
      <div v-if="results.rerank" class="pref-line">重排<span>{{ results.rerank }}</span></div>
    </div>
  </fieldset>
</template>
