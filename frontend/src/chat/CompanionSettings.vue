<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { usePreferences } from '../composables/usePreferences'
import { trackEdits } from '../composables/unsaved'
import './preferences.css'

import VoiceSettings from './VoiceSettings.vue'
import VectorSettings from './VectorSettings.vue'
import { automaticModes, loadThemeMode, palettes, saveThemeMode, type ThemeMode } from './useSceneTheme'
import { broadcast } from '../shared/broadcast'
import type { VectorDraft } from '../contracts/settings'
const emit = defineEmits<{ 'cycle-background': []; chatEnabled: [enabled: boolean]; back: [] }>()
const props = defineProps<{
  online: boolean
  characterId: string
  characterName: string
  backgroundUrl?: string
  backgroundName?: string
  canCycle?: boolean
}>()
const {
  data, dirty, loading, locked, status, selected, provider, values,
  load, save, test, add, remove, assign, setBindingModel, change,
} = usePreferences()
trackEdits('全局设置', () => dirty.value)
const pages = {
  models: '厂商与密钥',
  roles: '用途总览',
  reply: '聊天回复',
  memory: '记忆生产',
  recall: '在线召回',
  compaction: '上下文',
  vector: '向量与重排',
  voice: '语音与音色',
  appearance: '外观与皮肤',
  availability: '功能状态',
  stats: '调用统计',
}
const navGroups: { label: string; items: (keyof typeof pages)[] }[] = [
  { label: '模型', items: ['models', 'roles'] },
  { label: '功能配置', items: ['reply', 'memory', 'recall', 'compaction', 'vector', 'voice'] },
  { label: '系统', items: ['appearance', 'availability', 'stats'] },
]
const themeMode = ref<ThemeMode>(loadThemeMode())
function selectTheme(next: ThemeMode) {
  themeMode.value = next
  saveThemeMode(next)
  broadcast('companion:theme-changed', { mode: next })
}
const capabilities = { chat: '聊天回复', compaction: '上下文压缩', memory: '记忆生产', recall: '在线召回', vector: '向量索引', rerank: '重排', tts: '语音合成' }
watch(data, value => {
  if (value && !value.applying) emit('chatEnabled', value.chat_enabled)
})
function editVector(draft: VectorDraft | null | undefined) {
  if (!data.value) return
  data.value.vectorDraft = draft
  dirty.value = true
}
const page = ref<keyof typeof pages>('models')
const voiceVisited = ref(false)
const scroll = ref<HTMLElement>()
const probeModel = ref('')
function switchPage(id: keyof typeof pages) {
  if (id === 'voice') voiceVisited.value = true
  page.value = id
  if (scroll.value) scroll.value.scrollTop = 0
}
const roles = { chat_only: '聊天回复', reply: '默认连接', compaction: '上下文压缩', generation: '记忆生产', daily: '日记生产', review: '记忆审核', search: '召回搜索', summary: '召回总结' }
const featureRoles: Partial<Record<keyof typeof pages, (keyof typeof roles)[]>> = {
  reply: ['chat_only'],
  memory: ['generation', 'daily', 'review'],
  recall: ['search', 'summary'],
  compaction: ['compaction'],
}
const roleTargetPage: Partial<Record<keyof typeof roles, keyof typeof pages>> = {
  chat_only: 'reply',
  generation: 'memory',
  daily: 'memory',
  review: 'memory',
  search: 'recall',
  summary: 'recall',
  compaction: 'compaction',
}
defineExpose({ openModels: () => switchPage('models') })
const gemma = { model: 'google/gemma-4-26B-A4B-it', base_url: 'https://api.siliconflow.com/v1' }
const settingsScope = computed(() => {
  if (page.value === 'voice') return props.characterName ? `全局 + ${props.characterName} 音色` : '全局 + 角色音色'
  return '全局共用'
})
const statsSummary = computed(() => {
  const rows = data.value?.statistics ?? []
  let calls = 0
  let totalTokens = 0
  let cacheHitTokens = 0
  let issues = 0
  for (const row of rows) {
    calls += row.count ?? 0
    totalTokens += row.total_tokens ?? 0
    cacheHitTokens += row.cache_hit_tokens ?? 0
    issues += row.failed ?? 0
  }
  return { calls, totalTokens, cacheHitTokens, issues }
})
const gemmaReply = computed(() => {
  const binding = data.value?.assignments.chat_only
  const target = binding && data.value?.providers[binding.provider_id]
  return binding && target
    && binding.model.trim().toLowerCase() === gemma.model.toLowerCase()
    && /^https?:\/\/api\.siliconflow\.com(?=[:/]|$)/i.test(target.base_url.trim())
})
function runTest() {
  const targetModel = probeModel.value.trim()
  if (!targetModel) {
    status.value = '请先填写用于测试的模型 ID'
    return
  }
  void test(targetModel)
}
const sections: Record<string, Record<string, string>> = {
  reply: { 'reply.temperature': '温度', 'reply.max_output_tokens': '最大输出 Token', 'reply.reasoning_effort': '思考强度' },
  memory: {
    'memory.event_generation_count': '事件与画像候选份数', 'memory.pool_size': '后台并发数（重启生效）',
    'memory.generation_temperature': '生成温度', 'memory.generation_max_output_tokens': '最大输出 Token',
    'memory.generation_reasoning_effort': '生成思考强度', 'memory.review_reasoning_effort': '审核思考强度',
    'memory.online_rerank_limit': '重排序候选数',
  },
  recall: {
    'recall.enabled': '启用在线召回', 'recall.total_timeout_seconds': '召回总时限（秒）',
    'recall.query_generation_timeout_seconds': '初始查询生成（秒）', 'recall.search_timeout_seconds': '搜索探索（秒）',
    'recall.forced_submission_timeout_seconds': '强制交卷（秒）', 'recall.summary_timeout_seconds': '召回总结（秒）',
    'recall.max_selection_steps': '最大搜索步数', 'recall.finish_selection_max_items': '最多选取记忆（条）',
    'recall.user_profile_selection_max_items': '最多选取画像（条）',
  },
  compaction: {
    'compaction.window_tokens': '窗口容量（Token）', 'conversation.turn_input_limit': '单回合输入（Token）',
    'compaction.prepare_ratio': '准备压缩比例', 'compaction.hard_ratio': '强制压缩比例',
    'compaction.retain_turns': '保留最近回合数', 'compaction.summary_ratio': '摘要占比',
  },
}
const hints: Record<string, string> = {
  vector: '向量化和重排共用千问网关与密钥，和语音密钥分开保存。更换地址时请重新输入密钥。',
  appearance: '选择主界面的整体皮肤配色。默认「跟随角色」会根据当前立绘自动取色。',
  availability: '显示后端当前启用的功能。云端授权和网络连通性请在对应页面测试。',
  voice: '全局语音设置随底部按钮保存。角色音色单独保存，播放偏好立即生效。',
  models: '先添加厂商名称、API 地址与密钥；之后在「用途总览」或各功能页里直接选择厂商并填写模型 ID。',
  roles: '总览所有功能使用的厂商与模型，可在此直接修改，或点击「配置参数」进入对应功能细调。',
  reply: '先在上方选择聊天回复的厂商和模型，再在下方调整温度与思考强度。',
  memory: '事件与用户画像共用候选份数。份数越多，模型调用成本越高。',
  recall: '关闭后仍会生产记忆。各阶段共用总时限，超时后继续回复。',
  compaction: '比例用小数填写。准备压缩比例应低于强制压缩比例。',
  stats: '按模型累计已保存的调用次数与 Token 用量（重启保留），含连接测试，不含主动取消。',
}
function input(event: Event) { return (event.target as HTMLInputElement).value }
function numeric(key: string, event: Event) {
  const raw = input(event)
  change(key, raw === '' ? undefined : Number(raw))
}
const directory = window.electron?.backend?.openDirectory
async function openDirectory() {
  try { status.value = await directory?.() || '' }
  catch { status.value = '无法打开后端目录' }
}
function onSettingsKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    if (!locked.value && data.value && (dirty.value || data.value.error)) {
      event.preventDefault()
      void save()
    }
  }
}
onMounted(() => window.addEventListener('keydown', onSettingsKeydown))
onUnmounted(() => window.removeEventListener('keydown', onSettingsKeydown))
</script>

<template>
  <section class="companion-panel-frame journal-page preferences" aria-label="设置">
    <aside class="journal-scroll">
      <h1>设置</h1>
      <nav aria-label="设置分类">
        <div v-for="group in navGroups" :key="group.label" class="pref-nav-group">
          <small class="pref-nav-label">{{ group.label }}</small>
          <button v-for="id in group.items" :key="id" :aria-pressed="page===id" @click="switchPage(id)">{{ pages[id] }}</button>
        </div>
      </nav>
      <button v-if="directory" class="directory" @click="openDirectory">打开后端目录 ↗</button>
      <button type="button" class="pref-back-chat" @click="emit('back')"><span>← 返回聊天</span><kbd>Esc</kbd></button>
    </aside>
    <div class="pref-body">
      <header class="settings-scene">
        <img v-if="backgroundUrl" :src="backgroundUrl" alt="">
        <div>
          <button v-if="canCycle" class="cycle-scene" title="切换背景" @click="$emit('cycle-background')">{{ backgroundName }} ⇄</button>
          <h2>{{ pages[page] }}</h2>
          <small class="settings-scope-pill" :class="{ character: page === 'voice' }">{{ settingsScope }}</small>
        </div>
        <small class="connection-state" :class="{online}">{{ online ? '本地服务在线' : '本地服务离线' }}</small>
      </header>
      <div ref="scroll" class="pref-scroll journal-scroll">
        <p class="page-hint">{{ hints[page] }}</p>
        <fieldset v-if="data" :disabled="locked">
          <div v-if="voiceVisited" v-show="page==='voice'">
            <VoiceSettings :key="characterId" :id="characterId" :name="characterName"
              :data="data" :values="values" @change="change" @key-change="value=>{data!.voice_key=value;dirty=true}" />
          </div>
          <template v-if="page==='models'">
            <p v-if="!data.chat_enabled">先添加厂商并填写地址和密钥，再到「用途总览」或「聊天回复」里选择模型后保存即可聊天。</p>
            <div class="pref-tabs">
              <button v-for="(item,id) in data.providers" :key="id" :aria-pressed="selected===id" @click="selected=String(id)">{{ item.name || '未命名厂商' }}</button>
              <button class="pref-add" @click="add">＋ 添加厂商</button>
            </div>
            <div v-if="provider" :key="selected" @input="dirty=true">
              <label>厂商名称<input v-model="provider.name" maxlength="80" placeholder="例如，硅基流动 / DeepSeek"></label>
              <label>API 地址<input v-model="provider.base_url" type="url" placeholder="https://…/v1"></label>
              <label>API 密钥<input type="password" autocomplete="new-password" :value="provider.api_key ?? ''" :disabled="provider.api_key===null"
                :placeholder="provider.configured ? '已保存，留空保留' : '填写密钥'" @input="provider.api_key=input($event)"></label>
              <label v-if="provider.configured">清除已保存的密钥<input type="checkbox" :checked="provider.api_key===null" @change="provider.api_key=provider.api_key===null ? undefined : null; dirty=true"></label>
              <label @input.stop>测试模型 ID<input v-model="probeModel" placeholder="仅用于下方测试，不写入厂商配置"></label>
              <p>测试会向所填地址发送一条固定短句，可能产生少量费用。</p>
              <div class="pref-tabs">
                <button @click="runTest">测试连接</button>
                <button @click="switchPage('roles')">去用途总览分配模型 →</button>
                <button @click="remove">删除厂商</button>
              </div>
            </div>
            <template v-else>
              <h3>当前生效模型</h3>
              <div v-for="(name,id) in roles" :key="id" class="pref-line">{{ name }}<span>{{ data.models[id] }}</span></div>
            </template>
          </template>
          <template v-else-if="page==='roles'">
            <p>聊天回复可单独指定。默认连接供未独立配置的记忆、压缩和召回使用。</p>
            <div class="role-overview-list">
              <div v-for="(name,id) in roles" :key="id" class="role-overview-row">
                <div class="role-overview-meta">
                  <strong>{{ name }}</strong>
                  <small>当前生效：{{ data.models[id] }}</small>
                </div>
                <select :value="data.assignments[id]?.provider_id || ''" @change="assign(id,input($event))">
                  <option value="">{{ id === 'chat_only' ? '沿用默认连接' : '沿用后端配置' }}</option>
                  <option v-for="(item,key) in data.providers" :key="key" :value="key">{{ item.name }}</option>
                </select>
                <input
                  :value="data.assignments[id]?.model || ''"
                  :disabled="!data.assignments[id]"
                  placeholder="模型 ID"
                  @input="setBindingModel(id, input($event))"
                >
                <button v-if="roleTargetPage[id]" type="button" class="role-jump-btn" @click="switchPage(roleTargetPage[id]!)">参数 →</button>
                <span v-else class="role-jump-spacer" aria-hidden="true"></span>
              </div>
            </div>
          </template>
          <VectorSettings v-else-if="page==='vector'" :key="data.version" :data="data" @change="editVector" />
          <template v-else-if="page==='appearance'">
            <h3>自动取色</h3>
            <div class="skin-grid">
              <button
                v-for="mode in automaticModes"
                :key="mode"
                type="button"
                class="skin-card"
                :aria-pressed="themeMode === mode"
                @click="selectTheme(mode)"
              >
                <span class="skin-swatch auto" aria-hidden="true"></span>
                <strong>{{ mode }}</strong>
                <small>{{ mode === '跟随角色' ? '根据当前立绘配色' : mode === '跟随场景' ? '根据当前背景配色' : '综合场景与角色配色' }}</small>
              </button>
            </div>
            <h3>固定皮肤</h3>
            <div class="skin-grid">
              <button
                v-for="(colors, name) in palettes"
                :key="name"
                type="button"
                class="skin-card"
                :aria-pressed="themeMode === name"
                @click="selectTheme(name)"
              >
                <span class="skin-swatch" :style="{ background: `linear-gradient(135deg, ${colors[0]} 0%, ${colors[1]} 58%, ${colors[2]} 100%)` }" aria-hidden="true"></span>
                <strong>{{ name }}</strong>
              </button>
            </div>
          </template>
          <template v-else-if="page==='availability'">
            <button :disabled="dirty" @click="load">刷新状态</button>
            <div v-for="(label,id) in capabilities" :key="id" class="pref-line">
              {{ label }}<span>{{ data.capabilities[id] }}</span>
            </div>
            <div class="pref-tabs">
              <button @click="switchPage('roles')">用途总览</button>
              <button @click="switchPage('vector')">向量与重排</button>
              <button @click="switchPage('voice')">语音与音色</button>
            </div>
          </template>
          <template v-else-if="page==='stats'">
            <div class="stats-toolbar">
              <button @click="load">刷新统计</button>
            </div>
            <p v-if="!data.statistics.length">还没有模型调用记录。</p>
            <template v-else>
              <div class="stats-cards">
                <div class="stats-card">
                  <span>总调用</span>
                  <strong>{{ statsSummary.calls.toLocaleString() }}</strong>
                </div>
                <div class="stats-card">
                  <span>总 Token</span>
                  <strong>{{ statsSummary.totalTokens.toLocaleString() }}</strong>
                </div>
                <div class="stats-card">
                  <span>缓存命中</span>
                  <strong>{{ statsSummary.cacheHitTokens.toLocaleString() }}</strong>
                </div>
                <div class="stats-card" :class="{ warn: statsSummary.issues > 0 }">
                  <span>异常次数</span>
                  <strong>{{ statsSummary.issues.toLocaleString() }}</strong>
                </div>
              </div>
              <div class="stats-table-wrap">
                <table class="stats-table">
                  <thead>
                    <tr>
                      <th>模型</th>
                      <th>次数</th>
                      <th>输入 Token</th>
                      <th>输出 Token</th>
                      <th>缓存命中</th>
                      <th>总 Token</th>
                      <th>平均秒数</th>
                      <th>失败</th>
                      <th>超时</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in data.statistics" :key="row.model">
                      <td>{{ row.model }}</td>
                      <td>{{ (row.count ?? 0).toLocaleString() }}</td>
                      <td>{{ (row.input_tokens ?? 0).toLocaleString() }}</td>
                      <td>{{ (row.output_tokens ?? 0).toLocaleString() }}</td>
                      <td>{{ (row.cache_hit_tokens ?? 0).toLocaleString() }}</td>
                      <td class="stats-strong">{{ (row.total_tokens ?? 0).toLocaleString() }}</td>
                      <td>{{ row.average }}</td>
                      <td>{{ row.failed }}</td>
                      <td>{{ row.timeouts }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
          </template>
          <template v-else-if="page!=='voice'">
            <section v-if="featureRoles[page]?.length" class="feature-model-card" aria-label="功能模型选择">
              <div class="feature-model-head">
                <strong>模型配置</strong>
                <button type="button" class="link-btn" @click="switchPage('models')">管理厂商与密钥 →</button>
              </div>
              <div v-for="roleId in featureRoles[page]" :key="roleId" class="feature-model-row">
                <div class="feature-model-meta">
                  <strong>{{ roles[roleId] }}</strong>
                  <small>当前生效：{{ data.models[roleId] }}</small>
                </div>
                <select :value="data.assignments[roleId]?.provider_id || ''" @change="assign(roleId,input($event))">
                  <option value="">{{ roleId === 'chat_only' ? '沿用默认连接' : '沿用后端配置' }}</option>
                  <option v-for="(item,key) in data.providers" :key="key" :value="key">{{ item.name }}</option>
                </select>
                <input
                  :value="data.assignments[roleId]?.model || ''"
                  :disabled="!data.assignments[roleId]"
                  placeholder="填写模型 ID"
                  @input="setBindingModel(roleId, input($event))"
                >
              </div>
            </section>
            <p v-if="page==='memory'">{{ data.memory_status }}</p>
            <div v-for="(name,key) in sections[page]" :key="key" class="pref-field">
              <label>{{ name }}
                <input v-if="key==='recall.enabled'" type="checkbox" :checked="!!values[key]" @change="change(key,!values[key])">
                <span v-else-if="key==='reply.reasoning_effort' && gemmaReply">Gemma 回复固定关闭思考</span>
                <select v-else-if="key.endsWith('effort')" :value="values[key] ?? ''" @change="change(key,input($event) || undefined)">
                  <option value="">原配置</option><option value="disabled">关闭</option><option value="low">低</option>
                  <option value="medium">中</option><option value="high">高</option><option value="max">最高</option>
                </select>
                <input v-else type="number" step="any" :value="values[key] ?? ''" placeholder="模型默认" @input="numeric(key,$event)">
              </label>
              <button v-if="key!=='reply.reasoning_effort' || !gemmaReply" :disabled="!(key in data.values)" :aria-label="'恢复'+name" title="恢复后端配置" @click="change(key)">↺</button>
            </div>
            <p v-if="page==='recall' && Number(values['recall.search_timeout_seconds']) >= Number(values['recall.total_timeout_seconds'])">搜索可能用尽总时限，建议给交卷和总结留出时间。</p>
          </template>
        </fieldset>
      </div>
      <footer>
        <small role="status">{{ loading ? '处理中…' : dirty ? (status && status!=='设置已生效' ? status+' · ' : '')+'有未保存的修改' : status }}</small>
        <button :disabled="locked" @click="load">重新读取</button>
        <button class="pref-save" :disabled="locked || !data || (!dirty && !data.error)" @click="save">保存设置</button>
      </footer>
    </div>
  </section>
</template>
