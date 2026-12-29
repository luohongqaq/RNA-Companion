<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { assetUrl } from '../api/http'
import { analyzeSpriteBox, getCachedSpriteBox, type SpriteBox } from './spriteBox'
import { deleteAvatar, getCharacterConfig, getCharacterUsage, getRenderedCard, saveCharacterConfig, uploadAvatar } from '../api/character'
import { trackEdits } from '../composables/unsaved'
import type { Character, CharacterAssets, CharacterConfig } from '../contracts/character'
import CharacterWizard from './CharacterWizard.vue'
import SpriteAvatar from './SpriteAvatar.vue'
import AvatarCropDialog from './AvatarCropDialog.vue'
import './character.css'

const props = defineProps<{ character: Character; assets?: CharacterAssets; outfit?: string; backgroundId?: string }>()
const emit = defineEmits<{
  outfit: [id: string]
  background: [id: string]
  changed: [character: Character, created: boolean]
}>()
const creating = ref(false)
const editing = ref(false)
const zoom = ref(false)
const pose = ref('')
const face = ref('')
const outfit = computed(() => props.assets?.outfits.find(item => item.outfit_id === props.outfit)
  ?? props.assets?.outfits.find(item => item.outfit_id === props.assets?.default_outfit_id))
const sprites = computed(() => props.assets?.assets.filter(item => item.outfit_id === outfit.value?.outfit_id) ?? [])
const poses = computed(() => props.assets?.poses.filter(item => sprites.value.some(s => s.pose_id === item.option_id)) ?? [])
const faces = computed(() => sprites.value.filter(s => s.pose_id === pose.value).map(s => ({
  ...s, label: props.assets?.expressions.find(item => item.option_id === s.expression_id)?.name ?? s.expression_id,
})))
const shown = computed(() => faces.value.find(s => s.expression_id === face.value) ?? faces.value[0])
const background = computed(() => props.assets?.backgrounds.find(item => item.background_id === props.backgroundId)
  ?? props.assets?.backgrounds[0])

watch(outfit, item => {
  pose.value = item?.default_pose_id ?? ''
  face.value = item?.default_expression_id ?? ''
}, { immediate: true })

// 不同画布的透明留白不同，按可见区域而非整张图片的高度摆放。
const box = ref<SpriteBox>()
watch(() => shown.value?.url, async (path, _, cleanup) => {
  let stale = false
  cleanup(() => { stale = true })
  box.value = undefined
  if (!path) return
  const url = assetUrl(path)
  const bounds = getCachedSpriteBox(url) ?? await analyzeSpriteBox(url).catch(() => undefined)
  if (!stale) box.value = bounds
}, { immediate: true })
// 显示标定：不同画师立绘构图不同时，在自动可见框对齐的基础上做微调。
const displayScale = ref(1)
const displayOffsetY = ref(0)
const displayMessage = ref('')
const displaySaving = ref(false)
const displayDirty = computed(() => {
  const saved = props.assets?.display
  return Math.abs(displayScale.value - (saved?.scale ?? 1)) > 0.001
    || Math.abs(displayOffsetY.value - (saved?.offset_y ?? 0)) > 0.001
})
watch(() => props.assets?.display, saved => {
  displayScale.value = saved?.scale ?? 1
  displayOffsetY.value = saved?.offset_y ?? 0
  displayMessage.value = ''
}, { immediate: true })

function resetDisplay() {
  displayScale.value = 1
  displayOffsetY.value = 0
  displayMessage.value = ''
}

async function saveDisplay() {
  if (displaySaving.value) return
  const owner = version
  const id = props.character.character_id
  displaySaving.value = true
  displayMessage.value = ''
  try {
    const loaded = config.value ?? (await getCharacterConfig(id)).config
    if (owner !== version) return
    config.value = loaded
    const manifest = {
      ...loaded.manifest,
      display: {
        scale: Number(displayScale.value.toFixed(2)),
        offset_y: Number(displayOffsetY.value.toFixed(1)),
      },
    }
    await saveCharacterConfig(id, { ...loaded, manifest })
    if (owner !== version) return
    config.value = { ...loaded, manifest }
    displayMessage.value = '显示标定已保存'
    emit('changed', props.character, false)
  } catch (cause) {
    if (owner === version) displayMessage.value = String(cause)
  } finally {
    if (owner === version) displaySaving.value = false
  }
}

const alignment = computed(() => {
  if (!box.value) return
  const baseHeight = (zoom.value ? 155 : 96) / (box.value.bottom - box.value.top)
  const height = baseHeight * displayScale.value
  return {
    height: height + '%',
    top: (2 - box.value.top * height + displayOffsetY.value) + '%',
  }
})

const config = ref<CharacterConfig>()
const name = ref('')
const appellation = ref('')
const busy = ref(false)
const message = ref('')
let version = 0
const rendered = ref('')
const modifying = ref(false)
const savedForm = ref('')
const form = computed(() => JSON.stringify([name.value, appellation.value, config.value?.card, config.value?.system_prompt]))
const modified = computed(() => !!config.value && savedForm.value !== form.value)
trackEdits('角色设定', () => modified.value)
let savedSnapshot: { name: string; appellation: string; card: string; system_prompt: string } | null = null
function startModify() {
  if (!config.value) return
  savedSnapshot = {
    name: name.value,
    appellation: appellation.value,
    card: config.value.card,
    system_prompt: config.value.system_prompt,
  }
  modifying.value = true
  message.value = ''
}
function cancelModify() {
  if (config.value && savedSnapshot) {
    name.value = savedSnapshot.name
    appellation.value = savedSnapshot.appellation
    config.value.card = savedSnapshot.card
    config.value.system_prompt = savedSnapshot.system_prompt
  }
  savedSnapshot = null
  modifying.value = false
  message.value = ''
}
watch(() => props.character.character_id, () => {
  version++
  rendered.value = ''
  modifying.value = false
  savedSnapshot = null
  editing.value = busy.value = zoom.value = false
  config.value = undefined
  message.value = ''
})

async function edit() {
  editing.value = true
  modifying.value = false
  if (config.value && rendered.value) return
  if (busy.value) return
  const owner = version
  const id = props.character.character_id
  busy.value = true
  message.value = ''
  try {
    const [result, preview] = await Promise.all([
      config.value ? Promise.resolve({ config: config.value }) : getCharacterConfig(id),
      getRenderedCard(id),
    ])
    if (owner !== version) return
    config.value = result.config
    rendered.value = preview.content
    name.value = props.character.name
    appellation.value = props.character.user_appellation
    savedForm.value = form.value
  } catch (cause) {
    if (owner === version) message.value = String(cause)
  } finally {
    if (owner === version) busy.value = false
  }
}

async function save() {
  if (!config.value || busy.value) return
  const owner = version
  const id = props.character.character_id
  busy.value = true
  message.value = ''
  try {
    // 完整保留资源清单中的姿势、服装和文件引用，只覆盖表单允许编辑的字段。
    const manifest = { ...config.value.manifest, name: name.value.trim(), user_appellation: appellation.value.trim() }
    const result = await saveCharacterConfig(id, { ...config.value, manifest })
    emit('changed', { character_id: id, name: manifest.name, user_appellation: manifest.user_appellation }, false)
    if (owner !== version) return
    config.value = result.config
    name.value = manifest.name
    appellation.value = manifest.user_appellation
    savedForm.value = form.value
    const preview = await getRenderedCard(id)
    if (owner !== version) return
    rendered.value = preview.content
    savedSnapshot = null
    modifying.value = false
    message.value = '角色设定已保存'
  } catch (cause) {
    if (owner === version) message.value = String(cause)
  } finally {
    if (owner === version) busy.value = false
  }
}

// 自定义头像上传：先在裁剪框内拖动/缩放，导出为 256×256 PNG 保存为角色目录下的 avatar.png。
const avatarInput = ref<HTMLInputElement>()
const pendingAvatarFile = ref<File | null>(null)
const avatarBusy = ref(false)
const avatarMessage = ref('')
const avatarPreview = computed(() => {
  if (props.assets?.avatar_url) return { url: assetUrl(props.assets.avatar_url), custom: true }
  const fallback = shown.value ?? props.assets?.assets[0]
  return fallback ? { url: assetUrl(fallback.url), custom: false } : undefined
})

/** 去掉清单调试后缀（如“（原代码 la）”），保持界面名称清爽。 */
function cleanOutfitName(raw: string): string {
  return raw.replace(/\s*[（(]原代码[^）)]*[）)]\s*$/, '').trim() || raw
}

function onPickAvatar(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || avatarBusy.value) return
  avatarMessage.value = ''
  pendingAvatarFile.value = file
}

async function onConfirmAvatar(cropped: File) {
  if (avatarBusy.value) return
  avatarBusy.value = true
  avatarMessage.value = ''
  try {
    await uploadAvatar(props.character.character_id, cropped)
    pendingAvatarFile.value = null
    avatarMessage.value = '头像已更新'
    emit('changed', props.character, false)
  } catch (cause) {
    avatarMessage.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    avatarBusy.value = false
  }
}

async function resetAvatar() {
  if (avatarBusy.value || !props.assets?.avatar_url) return
  avatarBusy.value = true
  avatarMessage.value = ''
  try {
    await deleteAvatar(props.character.character_id)
    avatarMessage.value = '已恢复默认头像'
    emit('changed', props.character, false)
  } catch (cause) {
    avatarMessage.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    avatarBusy.value = false
  }
}

// 该角色专属的模型用量统计（记忆生产等已按角色记账）。
const usageRows = ref<{ model: string; count: number; total_tokens: number; cache_hit_tokens: number }[]>([])
const usageSummary = computed(() => {
  let calls = 0
  let totalTokens = 0
  let cacheHitTokens = 0
  for (const row of usageRows.value) {
    calls += row.count
    totalTokens += row.total_tokens
    cacheHitTokens += row.cache_hit_tokens
  }
  return { calls, totalTokens, cacheHitTokens }
})
watch(() => props.character.character_id, async id => {
  usageRows.value = []
  if (!id) return
  try {
    const result = await getCharacterUsage(id)
    if (props.character.character_id === id) usageRows.value = result.items
  } catch { /* 用量读取失败不阻塞编辑 */ }
}, { immediate: true })

function created(item: Character) {
  creating.value = false
  emit('changed', item, true)
}

defineExpose({
  startWizard: () => {
    creating.value = true
  },
})
</script>

<template>
  <div class="studio-host">
    <CharacterWizard v-if="creating" @back="creating=false" @created="created" />
    <section v-else class="companion-panel-frame journal-page character-studio" aria-label="角色形象">
      <aside class="character-index journal-scroll">
        <div>
          <span class="journal-kicker">角色形象</span>
          <h1>{{ character.name }}</h1>
        </div>
        <nav class="modes"><button :aria-pressed="!editing" @click="editing=false">形象与场景</button><button :aria-pressed="editing" @click="edit">角色设定</button></nav>
        <template v-if="!editing && assets">
          <div class="block avatar-setting">
            <h3>角色头像</h3>
            <div class="avatar-row">
              <span class="avatar-thumb">
                <SpriteAvatar v-if="avatarPreview" :src="avatarPreview.url" :alt="character.name" :custom="avatarPreview.custom" />
              </span>
              <div class="row">
                <button type="button" :disabled="avatarBusy" @click="avatarInput?.click()">
                  {{ avatarBusy ? '处理中…' : '上传头像' }}
                </button>
                <button v-if="assets.avatar_url" class="link" type="button" :disabled="avatarBusy" @click="resetAvatar">
                  恢复默认
                </button>
                <input ref="avatarInput" class="avatar-file" type="file" accept="image/png" @change="onPickAvatar">
              </div>
            </div>
            <small v-if="avatarMessage" role="status">{{ avatarMessage }}</small>
          </div>
          <div class="block">
            <h3>服装</h3>
            <div class="row outfit-pills"><button v-for="item in assets.outfits" :key="item.outfit_id" :title="item.name" :aria-pressed="outfit?.outfit_id===item.outfit_id" @click="emit('outfit',item.outfit_id)">{{ cleanOutfitName(item.name) }}</button></div>
            <h3>姿势</h3>
            <div class="row"><button v-for="item in poses" :key="item.option_id" :aria-pressed="pose===item.option_id" @click="pose=item.option_id">{{ item.name }}</button></div>
          </div>
          <div class="block">
            <div class="bar"><h3>表情</h3><small>{{ shown?.label }}</small></div>
            <div class="row expression-pills">
              <button v-for="item in faces" :key="item.asset_id" :title="item.label" :aria-pressed="shown?.asset_id===item.asset_id" @click="face=item.expression_id">
                {{ item.label.split('·')[0] }}
              </button>
            </div>
          </div>
          <div class="block">
            <h3>背景</h3>
            <div class="tiles rooms">
              <button v-for="item in assets.backgrounds" :key="item.background_id" :aria-pressed="background?.background_id===item.background_id" @click="emit('background',item.background_id)">
                <div><img loading="lazy" :src="assetUrl(item.url)" alt=""></div>{{ item.name }}
              </button>
            </div>
          </div>
          <div class="block display-calibration">
            <div class="bar">
              <h3>显示标定</h3>
              <button class="link" type="button" :disabled="displaySaving" @click="resetDisplay">重置</button>
            </div>
            <label class="slider-row">
              <span>缩放大小 <small>{{ Math.round(displayScale * 100) }}%</small></span>
              <input v-model.number="displayScale" type="range" min="0.5" max="1.8" step="0.02">
            </label>
            <label class="slider-row">
              <span>上下位置 <small>{{ displayOffsetY > 0 ? '+' : '' }}{{ displayOffsetY }}%</small></span>
              <input v-model.number="displayOffsetY" type="range" min="-30" max="30" step="1">
            </label>
            <div class="row">
              <button class="action" type="button" :disabled="displaySaving || !displayDirty" @click="saveDisplay">
                {{ displaySaving ? '保存中…' : '保存标定' }}
              </button>
              <small v-if="displayMessage" role="status">{{ displayMessage }}</small>
            </div>
          </div>
          <small class="footnote">服装、背景和显示标定同步到聊天。姿势与表情仅在这里预览。</small>
        </template>
        <template v-else-if="editing">
          <template v-if="config">
            <label>角色名<input v-model="name" :disabled="busy || !modifying"></label>
            <label>角色怎么称呼你<input v-model="appellation" :disabled="busy || !modifying"></label>
            <div class="row">
              <button v-if="!modifying" class="action" type="button" :disabled="busy" @click="startModify">修改设定</button>
              <template v-else>
                <button class="action" type="button" :disabled="busy || !name.trim() || !appellation.trim()" @click="save">保存设定</button>
                <button type="button" :disabled="busy" @click="cancelModify">取消</button>
              </template>
            </div>
            <small v-if="modifying && modified">有未保存的修改。</small>
          </template>
          <p v-if="message || busy" role="status">{{ busy ? '处理中…' : message }}</p>
          <button v-if="!config && !busy" @click="edit">重新加载</button>
          <div v-if="usageSummary.calls > 0" class="char-usage-card">
            <span class="journal-kicker">角色用量</span>
            <div class="char-usage-grid">
              <div><small>调用</small><strong>{{ usageSummary.calls.toLocaleString() }}</strong></div>
              <div><small>总 Token</small><strong>{{ usageSummary.totalTokens.toLocaleString() }}</strong></div>
              <div><small>缓存命中</small><strong>{{ usageSummary.cacheHitTokens.toLocaleString() }}</strong></div>
            </div>
          </div>
        </template>
      </aside>
      <div v-if="editing" class="editor-pane journal-scroll">
        <template v-if="config">
          <template v-if="modifying">
            <label class="editor-field">
              <span>角色卡</span>
              <textarea v-model="config.card" :disabled="busy" rows="16"></textarea>
            </label>
            <label class="editor-field">
              <span>系统提示词</span>
              <textarea v-model="config.system_prompt" :disabled="busy" rows="12"></textarea>
            </label>
          </template>
          <section v-else class="card-preview">
            <h3>角色卡 · 已替换称呼</h3>
            <p>{{ rendered || '暂无预览内容。' }}</p>
          </section>
        </template>
        <p v-else class="note">{{ busy ? '正在读取设定…' : message || '暂无设定内容。' }}</p>
      </div>
      <div v-else class="stage polaroid-stage" :class="{near:zoom}">
        <div class="zoom"><button :aria-pressed="!zoom" @click="zoom=false">全身</button><button :aria-pressed="zoom" @click="zoom=true">近景</button></div>
        <figure class="polaroid-card">
          <div class="polaroid-photo">
            <img v-if="background" class="wall" :src="assetUrl(background.url)" alt="">
            <img v-if="shown" class="doll" :style="alignment" :src="assetUrl(shown.url)" :alt="character.name">
          </div>
          <figcaption class="polaroid-caption">
            <strong>{{ character.name }}</strong>
            <span>{{ background?.name }} · {{ shown?.label }}</span>
          </figcaption>
        </figure>
      </div>
    </section>
    <AvatarCropDialog
      :file="pendingAvatarFile"
      :saving="avatarBusy"
      @cancel="pendingAvatarFile = null"
      @confirm="onConfirmAvatar"
    />
  </div>
</template>
