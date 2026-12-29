<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { trackEdits } from '../composables/unsaved'
import { askConfirm } from '../composables/confirmDialog'
import { advanced, readEmotions, voiceOptions, type Emotion } from './voiceOptions'
import { ApiError } from '../api/http'
import { listProviders, getVoice, saveVoice, deleteVoice } from '../api/tts'
import { speech } from '../composables/speech'
import type { Preferences, SettingValue } from '../contracts/settings'
import type { Provider, ProviderInfo, VoiceInput } from '../contracts/tts'

const props = defineProps<{ id: string; name: string; data: Preferences; values: Record<string, SettingValue> }>()
defineEmits<{ change: [key:string, value:SettingValue]; keyChange:[value:string|null] }>()
const { volume, auto, interrupt, current, stop, play, notice } = speech
const providers = ref<ProviderInfo[]>([])
const saved = ref(false)
const busy = ref(true)
const currentProviderInfo = computed(() => providers.value.find(item => item.provider === vendor.value))
const status = ref('')
const DEFAULT_SAMPLE_ZH = '你好，今天过得怎么样？'
const DEFAULT_SAMPLE_JA = 'こんにちは、今日はいい天気ですね。'
const text = ref(DEFAULT_SAMPLE_ZH)
const vendor = ref<Provider>('gpt_sovits')
const speed = ref(1)
const enabled = ref(true)
const engines = {
  gpt_sovits: { 'default_reference.ref_audio_path':'参考音频路径', 'default_reference.prompt_text':'参考音频文本',
    'default_reference.prompt_lang':'参考语言', text_lang:'合成语言', gpt_weights_path:'GPT 权重路径', sovits_weights_path:'SoVITS 权重路径' },
  style_bert_vits2: { model_name:'模型名称', speaker_name:'说话人', language:'语言', default_style:'默认风格' },
  qwen_cloud: { model:'模型', voice:'音色 ID', language_type:'语言', default_instructions:'朗读指令' },
  stub: { voice_label:'测试音色' },
}
const placeholders: Record<string, string> = {
  'default_reference.ref_audio_path': '例如 D:\\voices\\sample.wav（必填）',
  'default_reference.prompt_text': '参考音频里说的话（必填）',
  'default_reference.prompt_lang': 'zh 或 ja（默认 zh）',
  text_lang: 'zh 或 ja（默认 zh）',
  gpt_weights_path: '可选，留空使用引擎当前权重',
  sovits_weights_path: '可选，留空使用引擎当前权重',
  model_name: '例如 amitaro',
  speaker_name: '可选，留空使用模型默认说话人',
  language: 'JP / ZH / EN',
  default_style: '例如 Neutral',
  model: '例如 qwen3-tts-flash',
  voice: '例如 Cherry / Serena / Ethan',
  language_type: 'Chinese / Japanese / Auto',
  default_instructions: '可选，例如：语气温柔轻快',
  voice_label: '例如 demo',
}
const qwenVoices = ['Cherry', 'Serena', 'Ethan', 'Chelsie']
const config = ref<Record<string,unknown>>({})
const fields = ref<Record<string,string>>({})
const emotions = ref<Emotion[]>([])
const emotion = ref('')
const snapshot = ref('')
const form = computed(() => JSON.stringify([vendor.value,config.value,fields.value,emotions.value,enabled.value,speed.value]))
const dirty = computed(() => !!snapshot.value && form.value !== snapshot.value)
trackEdits('角色音色', () => dirty.value)
const savedVoice = ref<VoiceInput>()
async function changeProvider(event:Event) {
  const element = event.target as HTMLSelectElement
  const next = element.value as Provider
  if (dirty.value && !await askConfirm('放弃当前音色修改并切换引擎？', {
    title: '切换语音引擎',
    confirmText: '放弃并切换',
    cancelText: '继续编辑',
    danger: true,
  })) {
    element.value = vendor.value
    return
  }
  stop()
  status.value = ''
  const original = savedVoice.value
  if (original?.provider === next) select(next,original.provider_config)
  else select(next)
  enabled.value = original?.enabled ?? true
  speed.value = original?.speed ?? 1
}
const addresses = { 'tts.gpt_sovits_base_url':'GPT-SoVITS 地址', 'tts.sbv2_base_url':'Style-Bert-VITS2 地址' }
function input(e:Event) { return (e.target as HTMLInputElement).value }
function select(provider:Provider, source:Record<string,unknown>={}) {
  vendor.value = provider
  config.value = { ...source }
  emotions.value = readEmotions(provider,source)
  emotion.value = ''
  for (const option of advanced[provider]) {
    config.value[option.name] ??= option.initial
  }
  fields.value = {}
  for (const key of Object.keys(engines[provider])) {
    const [first,second] = key.split('.')
    const value = second ? (source[first] as Record<string,string>)?.[second] : source[first]
    fields.value[key] = String(value ?? '')
  }
}
function payload(): VoiceInput {
  const result = voiceOptions(vendor.value,config.value,emotions.value)
  for (const [path, value] of Object.entries(fields.value)) {
    const [first, second] = path.split('.')
    const target = second ? (result[first] = { ...(result[first] as Record<string,unknown>) }) : result
    if (value.trim()) target[second || first] = value.trim()
    else delete target[second || first]
  }
  return { provider:vendor.value, provider_config:result, enabled:enabled.value, speed:speed.value }
}
async function run(action:()=>Promise<void>) {
  busy.value = true
  status.value = ''
  try { await action() }
  catch (e) { status.value = e instanceof Error ? e.message : String(e) }
  finally { busy.value = false }
}
async function refreshProviders() {
  try { providers.value = (await listProviders()).items }
  catch { status.value = '无法检查引擎状态' }
}
watch(() => props.data.applying, (applying, previous) => { if (previous && !applying) void refreshProviders() })
watch(() => [vendor.value, fields.value.text_lang, fields.value.language, fields.value.language_type], () => {
  const isDefault = text.value === DEFAULT_SAMPLE_ZH || text.value === DEFAULT_SAMPLE_JA
  if (!isDefault) return
  const rawLang = (fields.value.text_lang || fields.value.language || fields.value.language_type || '').toLowerCase()
  text.value = rawLang.startsWith('ja') || rawLang.startsWith('jp') || rawLang.includes('japan')
    ? DEFAULT_SAMPLE_JA
    : DEFAULT_SAMPLE_ZH
})
const localTtsApi = window.electron?.localTts
const localTts = ref({ enabled: false, cwd: '', command: '' })
const localTtsState = ref({ running: false, pid: null as number | null, lastError: '' })
const localTtsNote = ref('')
async function loadLocalTts() {
  if (!localTtsApi) return
  try {
    const res = await localTtsApi.get()
    localTts.value = res.config
    localTtsState.value = res.status
  } catch { /* 读取失败忽略 */ }
}
async function saveLocalTts() {
  if (!localTtsApi) return
  const res = await localTtsApi.save({ ...localTts.value })
  localTts.value = res.config
  localTtsState.value = res.status
  localTtsNote.value = '已保存本地语音启动配置'
}
async function startLocalTts() {
  if (!localTtsApi) return
  await localTtsApi.save({ ...localTts.value })
  localTtsState.value = await localTtsApi.start()
  localTtsNote.value = localTtsState.value.running ? '已启动本地语音服务' : localTtsState.value.lastError
}
async function previewVoice() {
  await play('preview', { character_id: props.id, text: text.value, speed: speed.value, emotion: emotion.value.trim() || null })
  // 试听结束后立即重新检测一次引擎连通状态，避免服务已退出却仍显示“已连接”。
  void refreshProviders()
}
async function stopLocalTts() {
  if (!localTtsApi) return
  localTtsState.value = await localTtsApi.stop()
  localTtsNote.value = '已停止本地语音服务'
  void refreshProviders()
}
onMounted(() => {
  void refreshProviders()
  void loadVoice()
  void loadLocalTts()
})
function loadVoice() {
  return run(async () => {
    try {
      const item = await getVoice(props.id)
      savedVoice.value = item
      select(item.provider,item.provider_config)
      speed.value=item.speed
      enabled.value=item.enabled
      saved.value=true
    } catch(e) {
      if (!(e instanceof ApiError && e.status===404)) throw e
      select('gpt_sovits')
    }
    snapshot.value=form.value
  })
}
function save() {
  return run(async () => {
    stop()
    const item = await saveVoice(props.id,payload())
    savedVoice.value = item
    saved.value=true
    select(item.provider,item.provider_config)
    snapshot.value=form.value
    status.value='音色已保存'
  })
}
async function remove() {
  if (!await askConfirm('删除当前角色的音色档案？', { title: '删除音色', confirmText: '删除', danger: true })) return
  return run(async () => {
    stop()
    await deleteVoice(props.id)
    savedVoice.value = undefined
    enabled.value=true
    speed.value=1
    saved.value=false
    select('gpt_sovits')
    snapshot.value=form.value
    status.value='已删除音色'
  })
}
</script>
<template>
  <h3>语音合成</h3>
  <label>开启语音合成<input type="checkbox" :checked="!!values['tts.enabled']" @change="$emit('change','tts.enabled',!values['tts.enabled'])"></label>
  <label>忽略括号旁白<input type="checkbox" :checked="!!values['tts.strip_parenthetical']" @change="$emit('change','tts.strip_parenthetical',!values['tts.strip_parenthetical'])"></label>
  <label>最长朗读字数<input type="number" min="1" :value="values['tts.max_text_length']" @input="$emit('change','tts.max_text_length',Number(input($event)))"></label>
  <details><summary>引擎连接</summary>
    <label v-for="(label,key) in addresses" :key="key">{{ label }}<input :value="values[key]" @input="$emit('change',key,input($event))"></label>
    <label>千问语音密钥<input type="password" autocomplete="new-password" :value="data.voice_key ?? ''" :placeholder="data.voice_key_configured?'已配置，留空保留':'可沿用 QWEN_API_KEY'" @input="$emit('keyChange',input($event))"></label>
    <button v-if="data.voice_key_override" @click="$emit('keyChange',null)">{{ data.voice_key===null?'保存后恢复环境配置':'恢复环境密钥' }}</button>
    <p v-for="item in providers" :key="item.provider">{{ item.display_name }} · {{ item.available?'可用':'未就绪' }} {{ item.detail }}</p>
    <template v-if="localTtsApi">
      <h3>随应用启动本地语音服务（可选）</h3>
      <p>默认关闭。开启后启动 RNA Companion 时自动拉起本地 TTS 命令，退出时按进程树自动关闭。</p>
      <label>启用自动启动<input v-model="localTts.enabled" type="checkbox"></label>
      <label>工作目录<input v-model="localTts.cwd" placeholder="例如 D:\TTS\GPT-SoVITS-v5-20261006"></label>
      <label>启动命令<input v-model="localTts.command" placeholder="例如 runtime\python.exe api_v2.py -a 127.0.0.1 -p 9881 -c tts_infer_misuzu.yaml"></label>
      <div class="pref-tabs">
        <button type="button" @click="saveLocalTts">保存启动配置</button>
        <button v-if="!localTtsState.running" type="button" @click="startLocalTts">立即启动</button>
        <button v-else type="button" @click="stopLocalTts">停止服务</button>
      </div>
      <p role="status">
        {{ localTtsState.running ? `运行中（PID ${localTtsState.pid}）` : '未运行' }}
        <template v-if="localTtsState.lastError"> · {{ localTtsState.lastError }}</template>
        <template v-else-if="localTtsNote"> · {{ localTtsNote }}</template>
      </p>
    </template>
  </details>
  <h3>本机播放</h3>
  <label>自动朗读新回复<input v-model="auto" type="checkbox"></label>
  <label>新回复打断上一条<input v-model="interrupt" type="checkbox"></label>
  <label>音量 {{ Math.round(volume*100) }}%<input v-model.number="volume" type="range" min="0" max="1" step="0.01"></label>
  <h3>{{ name }} · 角色音色</h3>
  <div v-if="!snapshot" role="status">
    {{ busy ? '正在读取音色…' : status }}
    <button v-if="!busy" @click="loadVoice">重新读取音色</button>
  </div>
  <fieldset v-else :disabled="busy">
    <label>启用角色语音<input v-model="enabled" type="checkbox"></label>
    <label>语音引擎<select :value="vendor" @change="changeProvider">
      <option value="gpt_sovits">GPT-SoVITS</option><option value="style_bert_vits2">Style-Bert-VITS2</option>
      <option value="qwen_cloud">千问云端</option><option value="stub">测试音（本地）</option>
    </select></label>
    <p v-if="vendor==='qwen_cloud'">密钥在上方「引擎连接 → 千问语音密钥」里填写；启用后合成文本将发送给千问服务。</p>
    <p v-if="vendor==='gpt_sovits'">使用 GPT-SoVITS 所在电脑的本地音频绝对路径（3–10 秒清晰人声）。请填参考音频里说的话，语言填 zh 或 ja。</p>
    <p v-if="vendor==='stub'">无需任何配置，点「保存角色音色」即可试听本地测试音。</p>
    <label v-for="(label,key) in engines[vendor]" :key="key">{{ label }}<input v-model="fields[key]" :placeholder="placeholders[key] || '可选'"></label>
    <div v-if="vendor==='qwen_cloud'" class="pref-tabs" aria-label="千问常用音色">
      <button v-for="v in qwenVoices" :key="v" type="button" :aria-pressed="fields.voice===v" @click="fields.voice=v">{{ v }}</button>
    </div>
    <details v-if="vendor!=='stub'" class="voice-options" :key="vendor">
      <summary>高级参数与情绪映射</summary>
      <label v-for="option in advanced[vendor]" :key="option.name">{{ option.label }}
        <input v-if="typeof option.initial==='boolean'" type="checkbox" v-model="config[option.name]">
        <select v-else-if="option.name==='audio_format'" v-model="config[option.name]">
          <option>wav</option><option>ogg</option><option>aac</option>
        </select>
        <input v-else-if="typeof option.initial==='number'" type="number" step="any" v-model.number="config[option.name]" :placeholder="String(option.initial)">
        <input v-else v-model="config[option.name]" :placeholder="String(option.initial || '可选')">
      </label>
      <h3>跟随角色表情</h3>
      <p>填入角色立绘的表情名。没有匹配项时使用默认音色。{{ vendor==='qwen_cloud' ? '仅支持指令的千问模型会使用情绪指令。' : '' }}</p>
      <div v-for="(row,index) in emotions" :key="index" class="emotion-row">
        <label>表情名称<input v-model="row.name" placeholder="例如 开心"></label>
        <template v-if="vendor==='gpt_sovits'">
          <label>音频路径<input v-model="row.path"></label>
          <label>参考语言<input v-model="row.language" placeholder="zh"></label>
        </template>
        <label>{{ vendor==='gpt_sovits' ? '参考文本' : vendor==='qwen_cloud' ? '朗读指令' : '风格名称' }}<input v-model="row.value"></label>
        <button @click="emotions.splice(index,1)">移除此映射</button>
      </div>
      <button @click="emotions.push({name:'',path:'',value:'',language:'zh'})">＋ 添加表情映射</button>
    </details>
    <label>语速 {{ speed }}×<input type="range" min="0.5" max="2" step="0.05" v-model.number="speed"></label>
    <div class="pref-tabs"><button @click="save">保存角色音色</button><button v-if="saved" @click="remove">删除音色</button></div>
    <p>角色音色单独保存，保存后与本页底部的「保存设置」互不影响。</p>
    <p v-if="dirty">音色有修改，请先保存再试听。</p>
    <label v-if="vendor!=='stub'">试听情绪<input v-model="emotion" list="voice-emotions" placeholder="留空使用默认音色"></label>
    <datalist id="voice-emotions"><option v-for="(row,i) in emotions" :key="i" :value="row.name"></option></datalist>
    <label>试听文本<input v-model="text"></label>
    <div class="pref-tabs voice-preview-row">
      <button :disabled="dirty || !saved || !text.trim()" @click="previewVoice">试听已保存音色</button>
      <button v-if="current" @click="stop">停止</button>
      <span
        v-if="currentProviderInfo"
        class="voice-conn-pill"
        :class="{ online: currentProviderInfo.available }"
        :title="currentProviderInfo.detail || ''"
      >
        <i class="voice-conn-dot" aria-hidden="true"></i>
        {{ currentProviderInfo.available ? '已连接' : '未连接' }}
      </span>
      <button type="button" class="link-btn" :disabled="busy" @click="refreshProviders">刷新状态</button>
    </div>
    <p role="status">{{ notice || (current==='preview' ? (speech.state.value==='loading' ? '正在合成…' : '正在试听') : dirty && status==='音色已保存' ? '' : status) }}</p>
  </fieldset>
</template>
<style scoped>
summary{cursor:pointer;padding:12px 0;color:#475d94}h3{font-size:15px;margin:20px 0 6px}
</style>
