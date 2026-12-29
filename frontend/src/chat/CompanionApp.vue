<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import TitleBar from '../components/TitleBar.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import CompanionMemory from './CompanionMemory.vue'
import CompanionSettings from './CompanionSettings.vue'
import { getPreferences } from '../api/settings'
import VoiceButton from './VoiceButton.vue'
import { speech } from '../composables/speech'
import CompanionCharacter from './CompanionCharacter.vue'
import CompanionTranscript from './CompanionTranscript.vue'
import { assetUrl } from '../api/http'
import type { Character } from '../contracts/character'
import type { Conversation } from '../contracts/conversation'
import { useCharacters, resolveSprite } from '../composables/useCharacters'
import { useConversations, conversationTitle } from '../composables/useConversations'
import { useMessageQueue } from '../composables/useMessageQueue'
import { useMessages } from '../composables/useMessages'
import { useSeal } from '../composables/useSeal'
import JournalArtwork from './JournalArtwork.vue'
import SpriteAvatar from './SpriteAvatar.vue'
import { confirmCharacterChange, warnBeforeReload } from '../composables/unsaved'
import { askConfirm, confirmState } from '../composables/confirmDialog'
import { broadcast, WINDOW_ID } from '../shared/broadcast'
import { analyzeSpriteBox, FALLBACK_BOX, getCachedSpriteMetrics, prefetchSpriteMetrics, type SpriteBox } from './spriteBox'
import './companion.css'
import './journal.css'
import './interface.css'
import './sceneTheme.css'
import startupDayUrl from './assets/startup-day.jpg'
import startupNightUrl from './assets/startup-night.jpg'
import { dominantColor, useSceneTheme, type ThemeMode } from './useSceneTheme'

const tabs = [
  { id: 'chat', label: '对话', icon: 'home' },
  { id: 'memory', label: '记忆', icon: 'memory' },
  { id: 'history', label: '聊天记录', icon: 'calendar' },
  { id: 'character', label: '角色形象', icon: 'person' },
  { id: 'settings', label: '设置', icon: 'settings' },
] as const
type Screen = typeof tabs[number]['id']
const page = ref<Screen>('chat')
const visited = reactive(new Set<Screen>(['chat']))
const sidebarCollapsed = ref(true)
const immersiveMode = ref(false)
function toggleImmersive() {
  immersiveMode.value = !immersiveMode.value
}
const {
  character, characters, characterAssets, assets, outfit,
  loadCharacters, ensureAssets, chooseOutfit, avatarFor,
} = useCharacters()
const online = ref(false)
const settingsPanel = ref<InstanceType<typeof CompanionSettings>>()
const chatEnabled = ref<boolean>()
const guideDismissed = ref(false)
watch(online, async connected => {
  if (!connected || settingsPanel.value) return
  try {
    const saved = await getPreferences()
    if (!settingsPanel.value && !saved.applying) chatEnabled.value = saved.chat_enabled
  } catch {
    // 引导信息读取失败不阻塞聊天，进入设置时会重新请求并显示错误。
    chatEnabled.value = undefined
  }
})
async function configureChat() {
  navigate('settings')
  await nextTick()
  settingsPanel.value?.openModels()
}
const starting = ref(true)
const startupProgress = ref(8)
const startupStatus = ref('正在准备启动…')
const isNightStartup = new Date().getHours() < 6 || new Date().getHours() >= 18
const startupImage = isNightStartup ? startupNightUrl : startupDayUrl
const startupNote = computed(() => {
  if (isNightStartup) {
    if (startupProgress.value >= 80) return '夜色刚好，随时可以陪你说说话'
    if (startupProgress.value >= 40) return '海浪很安静，聊聊今天过得怎么样'
    return '灯已经亮起来了，稍等我一下'
  }
  if (startupProgress.value >= 80) return '阳光刚刚好，随时可以开始聊天'
  if (startupProgress.value >= 40) return '今天也留一点时间，聊聊想说的事吧'
  return '窗外的海风很轻，马上就好'
})

const error = ref('')
const report = (cause: unknown) => { error.value = cause instanceof Error ? cause.message : String(cause) }
const { list, selected, filter, search, visible, resetList, loadList, ensureActive } = useConversations(character)
const readingId = ref<string>()
const reading = computed(() => list.value.find(item => item.conversation_id === readingId.value))
const confirming = ref<false | 'window' | 'conversation'>(false)
const showSealHelp = ref(false)
const creating = ref(false)
const {
  pendingSeal, submitting, blocked, notice, unavailable, syncSeal, changeSeal,
} = useSeal(selected, loadList, conversation => {
  broadcast('companion:conversation-updated', { characterId: conversation.character_id })
})
watch([page, filter, readingId, () => selected.value?.conversation_id], () => { confirming.value = false })
async function syncConversations() {
  try {
    await loadList()
    await syncSeal()
  } catch (cause) { report(cause) }
}
const {
  messages, messageCursor, refresh, older, loadingOlder, reply, acting, changeReply, disconnected, statusUnavailable,
} = useMessages(selected, report, conversation => {
  broadcast('companion:messages-changed', {
    characterId: conversation.character_id, conversationId: conversation.conversation_id,
  })
}, syncConversations, message => {
  if (page.value === 'chat' && !document.hidden) void speech.play(message.message_id, undefined, true)
})
watch([page, readingId, () => character.value?.character_id, () => selected.value?.conversation_id], speech.stop)
onUnmounted(speech.stop)
const drafts = reactive(new Map<string, string>())
const draft = computed({
  get: () => drafts.get(character.value.character_id) ?? '',
  set: (text: string) => drafts.set(character.value.character_id, text),
})
const backlog = ref(false)
const backgroundIndex = ref(0)
const switching = ref(false)
const { enqueue, pendingFor, retry } = useMessageQueue(ensureActive, conversation => {
  const { character_id: characterId, conversation_id: conversationId } = conversation
  void refresh(conversationId)
  // 跨窗口通知失败时消息已经入库，仍然可以继续发下一条。
  try {
    broadcast('companion:messages-changed', { characterId, conversationId })
  } catch (cause) {
    report(cause)
  }
}, undefined, restoreDraft)
function restoreDraft(conversation: Conversation, contents: string[]) {
  const id = conversation.character_id
  const existing = drafts.get(id)
  if (existing) contents.push(existing)
  drafts.set(id, contents.join('\n'))
  if (character.value.character_id === id) {
    error.value = '对话正在封存或已归档，未保存的内容已退回输入框，请核对后再发送。'
    void syncConversations()
  }
}
const pending = computed(() => pendingFor(character.value.character_id, selected.value?.conversation_id))
const failure = computed(() => pending.value[0]?.failure)
const newChatHint = computed(() => {
  if (pending.value.length) return '消息还在发送中，稍等一下。'
  if (unavailable.value) return notice.value
  if (selected.value && (!reply.value || statusUnavailable.value)) return '正在确认回复状态…'
  if (reply.value?.can_retry) return '还有一条消息没回复完，回到聊天处理一下再继续吧。'
  if (reply.value?.can_cancel || acting.value) return '等我回完这条消息再整理吧。'
  return ''
})
const sealStatus = computed(() => {
  if (submitting.value) return '正在准备整理…'
  if (pendingSeal.value) return '正在整理这段回忆，稍等一下就好…'
  return notice.value || '正在确认整理结果…'
})
function prepareNewWindow() {
  filter.value = 'active'
  readingId.value = undefined
  navigate('history')
  // 等待页面切换清除上一次确认状态。
  void nextTick(() => {
    if (page.value==='history' && selected.value && !blocked.value && !newChatHint.value) confirming.value='window'
  })
}
async function startChat(target: 'window' | 'conversation' = 'conversation') {
  if (blocked.value || creating.value || newChatHint.value) return
  if (selected.value) {
    if (confirming.value !== target) {
      confirming.value = target
      return
    }
    confirming.value = false
    search.value = ''
    await changeSeal('start', target)
    return
  }
  creating.value = true
  try {
    const item = await ensureActive(character.value.character_id)
    broadcast('companion:conversation-created', { characterId: item.character_id })
    open(item)
  } catch (cause) { report(cause) }
  finally { creating.value = false }
}
const replyState = computed(() => {
  if (failure.value) return '发送失败'
  if (pending.value.length) return '发送中…'
  if (statusUnavailable.value) return '回复状态暂不可用，正在重试…'
  const current = reply.value
  if (!current || current.state === 'idle') return ''
  const labels = {
    ready: '等待回复…', running: '正在回复…', retrying: '稍后自动重试…',
    failed: current.error?.detail || '回复失败', cancelled: '已取消回复',
  }
  return current.dispatcher_enabled ? labels[current.state] : '回复服务未启用'
})
const latest = computed(() => [...messages.value].reverse().find(message => message.role === 'character'))
const backlogMessages = computed(() => [...messages.value].reverse())
const backgrounds = computed(() => {
  const entries = assets.value?.backgrounds ?? []
  const defaultId = assets.value?.default_background_id
  return [...entries.filter(entry => entry.background_id === defaultId), ...entries.filter(entry => entry.background_id !== defaultId)]
})
const background = computed(() => backgrounds.value[backgroundIndex.value % Math.max(1, backgrounds.value.length)])
function cycleBackground() {
  if (backgrounds.value.length > 1) backgroundIndex.value = (backgroundIndex.value + 1) % backgrounds.value.length
}
const sprite = computed(() => resolveSprite(assets.value, outfit.value, latest.value))
interface SceneLighting { themeColor: string; lightX: number; lightColor: string; ambientColor: string; brightness: number; intensity: number; shadowX: number }
const neutralLighting = (): SceneLighting => ({ themeColor: '#8593ae', lightX: 36, lightColor: '255, 241, 218', ambientColor: '150, 174, 205', brightness: 1, intensity: .2, shadowX: 9 })
const sceneLighting = ref<SceneLighting>(neutralLighting())
const spriteRatio = ref(2 / 3)
function updateSpriteRatio(event: Event) {
  const image = event.target as HTMLImageElement
  if (image.naturalWidth && image.naturalHeight) spriteRatio.value = image.naturalWidth / image.naturalHeight
}
/** 立绘按"人物可见框"归一摆位，锚点与设计稿一致（桌面/窄屏两套）。 */
const spriteBox = ref<SpriteBox>(FALLBACK_BOX)
const narrowQuery = matchMedia('(max-width:760px)')
const narrowScene = ref(narrowQuery.matches)
const onNarrowChange = (event: MediaQueryListEvent) => { narrowScene.value = event.matches }
let spriteBoxRequest = 0
watch(() => sprite.value?.url, async path => {
  const request = ++spriteBoxRequest
  if (!path) { spriteBox.value = FALLBACK_BOX; return }
  const url = assetUrl(path)
  const cached = getCachedSpriteMetrics(url)
  if (cached) {
    spriteBox.value = cached.box
    spriteRatio.value = cached.ratio
    return
  }
  spriteBox.value = FALLBACK_BOX
  try {
    const box = await analyzeSpriteBox(url)
    if (request !== spriteBoxRequest) return
    spriteBox.value = box
    const metrics = getCachedSpriteMetrics(url)
    if (metrics) spriteRatio.value = metrics.ratio
  } catch { if (request === spriteBoxRequest) spriteBox.value = FALLBACK_BOX }
}, { immediate: true })
const lightingCache = new Map<string, SceneLighting>()
let lightingRequest = 0
const sceneStyle = computed<Record<string, string>>(() => {
  const anchor = narrowScene.value ? { vh: 123.1, vt: 19.4 } : { vh: 186.7, vt: 1.9 }
  const fill = Math.max(.05, spriteBox.value.bottom - spriteBox.value.top)
  const display = assets.value?.display
  const height = (anchor.vh / fill) * (display?.scale ?? 1)
  const offsetY = display?.offset_y ?? 0
  return {
    '--light-x': sceneLighting.value.lightX + '%',
    '--light-color': sceneLighting.value.lightColor,
    '--ambient-color': sceneLighting.value.ambientColor,
    '--sprite-brightness': String(sceneLighting.value.brightness),
    '--light-intensity': String(sceneLighting.value.intensity),
    '--shadow-x': sceneLighting.value.shadowX + 'px',
    '--sprite-mask': sprite.value ? `url("${assetUrl(sprite.value.url)}")` : 'none',
    '--sprite-ratio': String(spriteRatio.value),
    '--sprite-h': height.toFixed(2) + '%',
    '--sprite-top': (anchor.vt - spriteBox.value.top * height + offsetY).toFixed(2) + '%',
    '--sprite-cx': String(spriteBox.value.centerX),
  }
})
const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value))
async function analyzeLighting(url: string): Promise<SceneLighting> {
  const image = new Image()
  image.crossOrigin = 'anonymous'
  image.src = url
  await image.decode()
  const canvas = document.createElement('canvas')
  canvas.width = 64
  canvas.height = 36
  const context = canvas.getContext('2d', { willReadFrequently: true })
  if (!context) throw new Error('无法分析背景光照')
  context.drawImage(image, 0, 0, 64, 36)
  const pixels = context.getImageData(0, 0, 64, 36).data
  let count = 0, luminance = 0, left = 0, right = 0, leftCount = 0, rightCount = 0
  let red = 0, green = 0, blue = 0, lightRed = 0, lightGreen = 0, lightBlue = 0, lightWeight = 0
  for (let index = 0; index < pixels.length; index += 4) {
    const pixel = index / 4
    const x = pixel % 64
    const r = pixels[index], g = pixels[index + 1], b = pixels[index + 2]
    const current = (.2126 * r + .7152 * g + .0722 * b) / 255
    luminance += current
    red += r; green += g; blue += b; count++
    if (x < 32) { left += current; leftCount++ } else { right += current; rightCount++ }
    if (current > .56) {
      const weight = current - .48
      lightRed += r * weight; lightGreen += g * weight; lightBlue += b * weight; lightWeight += weight
    }
  }
  const average = luminance / count
  const leftAverage = left / leftCount
  const rightAverage = right / rightCount
  const sourceRed = lightWeight ? lightRed / lightWeight : red / count
  const sourceGreen = lightWeight ? lightGreen / lightWeight : green / count
  const sourceBlue = lightWeight ? lightBlue / lightWeight : blue / count
  const soften = (value: number) => Math.round(value * .78 + 255 * .22)
  const ambient = (value: number) => Math.round(value * .72 + 102 * .28)
  return {
    lightX: leftAverage > rightAverage * 1.035 ? 28 : rightAverage > leftAverage * 1.035 ? 72 : 50,
    lightColor: [soften(sourceRed), soften(sourceGreen), soften(sourceBlue)].join(', '),
    ambientColor: [ambient(red / count), ambient(green / count), ambient(blue / count)].join(', '),
    brightness: clamp(.96 + (average - .5) * .18, .9, 1.06),
    intensity: clamp(.15 + Math.abs(leftAverage - rightAverage) * .42, .15, .28),
    themeColor: dominantColor(pixels),
    shadowX: leftAverage >= rightAverage ? 10 : -10,
  }
}
watch(() => background.value?.url, async path => {
  const request = ++lightingRequest
  if (!path) { sceneLighting.value = neutralLighting(); return }
  const url = assetUrl(path)
  const cached = lightingCache.get(url)
  if (cached) { sceneLighting.value = cached; return }
  sceneLighting.value = neutralLighting()
  try {
    const result = await analyzeLighting(url)
    lightingCache.set(url, result)
    if (request === lightingRequest) sceneLighting.value = result
  } catch { /* 图片跨域或解码失败时保留中性光照。 */ }
}, { immediate: true })
const portrait = computed(() => {
  const sprite = avatarFor(character.value.character_id)
  return sprite ? assetUrl(sprite.url) : undefined
})
// 背景与光照共用一次像素采样。头像不随每条消息的表情变化。
const sceneColor = computed(() => sceneLighting.value.themeColor)
const backgroundUrl = computed(() => background.value ? assetUrl(background.value.url) : undefined)
const { mode: themeMode, style: themeStyle } = useSceneTheme(sceneColor, portrait)

const listTimeFormat = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
const listTime = (value: string) => listTimeFormat.format(new Date(value)).replace(' ', ' · ')
function open(item: Conversation) {
  if (item.sealed_at || selected.value?.conversation_id !== item.conversation_id) return
  readingId.value = undefined
  page.value = 'chat'
  backlog.value = false
  void refresh(item.conversation_id)
  broadcast('companion:conversation-selected', { characterId: item.character_id, conversationId: item.conversation_id })
}

function resumeReading() {
  if (reading.value) open(reading.value)
}

async function characterChanged(item: Character, created: boolean) {
  const index = characters.value.findIndex(entry => entry.character_id === item.character_id)
  if (index < 0) characters.value.push(item)
  else characters.value[index] = item
  characterAssets.delete(item.character_id)
  if (created && page.value === 'character') await selectCharacter(item)
  else {
    if (item.character_id === character.value.character_id) character.value = item
    await ensureAssets(item).catch(report)
  }
  broadcast('companion:character-updated', { characterId: item.character_id })
}

let characterRequest = 0
async function selectCharacter(item: Character, notify = true) {
  if (character.value.character_id === item.character_id && assets.value) {
    navigate('chat')
    return
  }
  if (character.value.character_id !== item.character_id && !await confirmCharacterChange()) return
  const request = ++characterRequest
  switching.value = true
  character.value = item
  resetList()
  readingId.value = undefined
  backgroundIndex.value = 0
  backlog.value = false
  const keepPage = page.value === 'character' || page.value === 'memory' || page.value === 'history' || page.value === 'settings'
  if (!keepPage) page.value = 'chat'
  error.value = ''
  try {
    await Promise.all([ensureAssets(item), loadList()])
    if (request !== characterRequest) return
    if (notify) broadcast('companion:conversation-selected', {
      characterId: item.character_id, conversationId: selected.value?.conversation_id ?? null,
    })
  } catch (cause) {
    if (request === characterRequest) report(cause)
  } finally {
    if (request === characterRequest) switching.value = false
  }
}

function send() {
  const content = draft.value.trim()
  const id = character.value.character_id
  if (!content || !id || !online.value || switching.value || blocked.value) return
  enqueue(id, content)
  draft.value = ''
}
function onEnter(event: KeyboardEvent) {
  if (event.isComposing || event.shiftKey) return
  event.preventDefault()
  void send()
}
const characterPanel = ref<InstanceType<typeof CompanionCharacter>>()
async function openNewCharacter() {
  if (window.electron?.console) {
    void window.electron.console.open('character-new', character.value.character_id)
    return
  }
  navigate('character')
  await nextTick()
  characterPanel.value?.startWizard()
}
// 左侧联系人栏右键菜单：快捷直达对应角色的形象设定或模型设置。
const contextMenu = ref<{ x: number; y: number; character: Character } | null>(null)
function openFriendMenu(event: MouseEvent, item: Character) {
  event.preventDefault()
  const menuWidth = 168
  const menuHeight = 96
  const x = Math.min(event.clientX, window.innerWidth - menuWidth - 8)
  const y = Math.min(event.clientY, window.innerHeight - menuHeight - 8)
  contextMenu.value = { x: Math.max(8, x), y: Math.max(8, y), character: item }
}
function closeFriendMenu() {
  contextMenu.value = null
}
function openMenuTarget(section: 'character' | 'settings') {
  const target = contextMenu.value?.character
  closeFriendMenu()
  if (!target) return
  if (window.electron?.console) {
    void window.electron.console.open(section, target.character_id)
    return
  }
  void selectCharacter(target)
  navigate(section)
}
function onGlobalKeydown(event: KeyboardEvent) {
  if (confirmState.open) return
  const key = event.key.toLowerCase()
  const mod = event.ctrlKey || event.metaKey
  if (event.key === 'Escape') {
    if (contextMenu.value) { closeFriendMenu(); return }
    if (backlog.value) { backlog.value = false; return }
    if (immersiveMode.value) { immersiveMode.value = false; return }
    if (page.value !== 'chat') { navigate('chat'); return }
  } else if (mod && event.key === ',') {
    event.preventDefault()
    navigate(page.value === 'settings' ? 'chat' : 'settings')
  } else if (mod && !event.shiftKey && !event.altKey) {
    if (key === '1') { event.preventDefault(); navigate('chat') }
    else if (key === '2') { event.preventDefault(); navigate('memory') }
    else if (key === '3') { event.preventDefault(); navigate('history') }
    else if (key === '4') { event.preventDefault(); navigate('character') }
    else if (key === '5') { event.preventDefault(); navigate('settings') }
    else if (key === 'b') { event.preventDefault(); sidebarCollapsed.value = !sidebarCollapsed.value }
  }
}
const copiedId = ref<string>()
let copyTimer: number | undefined
async function copyText(id: string, text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copiedId.value = id
    clearTimeout(copyTimer)
    copyTimer = window.setTimeout(() => { copiedId.value = undefined }, 1500)
  } catch { /* 剪贴板不可用时静默忽略 */ }
}
function navigate(id: typeof page.value) {
  // 右侧导航原位切换；联系人右键仍可打开桌面独立窗口。
  sidebarCollapsed.value = true
  if (page.value === id) return
  visited.add(id)
  page.value = id
  error.value = ''
  if (id === 'history') void syncConversations()
}
let stopBroadcast: (() => void) | undefined
let closed = false
let startupTimer: ReturnType<typeof setTimeout> | undefined
let connecting = false
let cancelBackendWait: (() => void) | undefined
function waitForBackend(): Promise<void> {
  const backend = window.electron?.backend
  if (!backend) return Promise.resolve()
  startupProgress.value = 18
  startupStatus.value = '正在启动本地服务与模型…'
  return new Promise(resolve => {
    let finished = false
    let timeout: ReturnType<typeof setTimeout> | undefined
    const finish = () => {
      if (finished) return
      finished = true
      if (timeout) clearTimeout(timeout)
      unsubscribe()
      cancelBackendWait = undefined
      resolve()
    }
    const unsubscribe = backend.onReady(finish)
    cancelBackendWait = finish
    void backend.isReady().then(ready => { if (ready) finish() }).catch(finish)
    timeout = setTimeout(finish, 65000)
  })
}
/** 首屏显示后再收集素材，空闲时预计算立绘指标与背景光照。 */
function sceneAssetUrls() {
  const sprites: string[] = []
  const backgrounds: string[] = []
  for (const item of characters.value) {
    const current = characterAssets.get(item.character_id)
    if (!current) continue
    for (const entry of current.assets) {
      if (entry.outfit_id === current.default_outfit_id) sprites.push(assetUrl(entry.url))
    }
    for (const entry of current.backgrounds) backgrounds.push(assetUrl(entry.url))
  }
  return { sprites, backgrounds }
}
async function warmSceneAssets() {
  const { sprites, backgrounds } = sceneAssetUrls()
  // 浏览器空闲时分批处理立绘，避免大量素材抢占第一帧。
  await prefetchSpriteMetrics(sprites)
  for (const url of new Set(backgrounds)) {
    if (closed) return
    if (lightingCache.has(url)) continue
    try { lightingCache.set(url, await analyzeLighting(url)) } catch { /* 读取失败沿用默认光照 */ }
  }
}
async function initialize() {
  if (closed || connecting) return
  connecting = true
  clearTimeout(startupTimer)
  error.value = ''
  if (starting.value) {
    startupProgress.value = Math.max(startupProgress.value, 32)
    startupStatus.value = '正在连接本地服务…'
  }
  try {
    // 启动等待超时后也不能绕过主进程的版本检查。
    if (window.electron && !await window.electron.backend.isReady()) throw new Error('V2 后端尚未就绪')
    await loadCharacters()
    if (closed) return
    if (!characters.value.length) {
      startupStatus.value = '暂无角色，请先在 V2 登记角色。'
      startupTimer = setTimeout(() => void initialize(), 5000)
      return
    }
    online.value = true
    if (starting.value) {
      startupProgress.value = 62
      startupStatus.value = '正在加载角色、立绘与场景…'
    }
    // 首屏只等待当前角色，其他头像与立绘在进入聊天后再加载。
    await Promise.all([loadList(), ensureAssets(character.value).catch(report)])
    if (closed) return
    startupProgress.value = 100
    starting.value = false
    void (async () => {
      for (const item of characters.value) {
        if (closed) return
        await ensureAssets(item).catch(report)
      }
      if (!closed) await warmSceneAssets()
    })().catch(report)
  } catch (cause) {
    online.value = false
    if (starting.value) startupStatus.value = cause instanceof Error ? cause.message : '本地服务尚未就绪'
    report(cause)
    if (!closed) startupTimer = setTimeout(() => { void initialize() }, 1500)
  } finally { connecting = false }
}
async function applyRemoteEvent(type: string, raw: unknown) {
  const data = (raw ?? {}) as Record<string, unknown>
  if (data._source === WINDOW_ID) return
  const characterId = typeof data.characterId === 'string' ? data.characterId : ''
  const conversationId = typeof data.conversationId === 'string' ? data.conversationId : null
  try {
    if (type === 'companion:character-updated') {
      await loadCharacters()
      const updated = characters.value.find(item => item.character_id === characterId)
      if (updated) {
        characterAssets.delete(characterId)
        await ensureAssets(updated)
      }
    } else if (type === 'companion:conversation-selected') {
      const target = characters.value.find(item => item.character_id === characterId)
      if (target && target.character_id !== character.value.character_id) return await selectCharacter(target, false)
      if (character.value.character_id === characterId) {
        await loadList()
        if (character.value.character_id === characterId) navigate('chat')
      }
    } else if (type === 'companion:messages-changed') {
      if (selected.value?.conversation_id === conversationId) await refresh(conversationId!)
      if (character.value.character_id === characterId) await loadList()
    } else if (type === 'companion:conversation-created' || type === 'companion:conversation-updated') {
      if (character.value.character_id === characterId) await syncConversations()
    } else if (type === 'companion:preferences-updated' && typeof data.chatEnabled === 'boolean') {
      chatEnabled.value = data.chatEnabled
    } else if (type === 'companion:theme-changed' && typeof data.mode === 'string') {
      themeMode.value = data.mode as ThemeMode
    }
  } catch (cause) { report(cause) }
}
// ===== 应用更新检查：启动 5 秒后一次，之后每 12 小时一次；失败静默 =====
const updateRelease = ref<{ latest: string; url: string } | null>(null)
let updateTimer: number | undefined
let updateInterval: number | undefined

async function runUpdateCheck() {
  try {
    const result = await window.electron?.update?.check()
    if (!result) return
    if (localStorage.getItem('update:dismissed') === result.latest) return
    updateRelease.value = { latest: result.latest, url: result.url }
  } catch { /* 检查失败静默跳过 */ }
}

function dismissUpdate() {
  if (updateRelease.value) localStorage.setItem('update:dismissed', updateRelease.value.latest)
  updateRelease.value = null
}

function openReleasePage() {
  if (updateRelease.value) void window.electron?.update?.openRelease?.(updateRelease.value.url)
}

let stopConfirmQuit: (() => void) | undefined
onMounted(async () => {
  stopConfirmQuit = window.electron?.window?.onConfirmQuit?.(() => {
    void askConfirm('还有未保存的修改，要放弃并退出吗？', {
      title: '退出 RNA Companion',
      confirmText: '放弃并退出',
      cancelText: '继续编辑',
      danger: true,
    }).then(accepted => {
      if (accepted) void window.electron?.window?.forceQuit?.()
    })
  })
  narrowQuery.addEventListener('change', onNarrowChange)
  window.addEventListener('beforeunload', warnBeforeReload)
  window.addEventListener('click', closeFriendMenu)
  window.addEventListener('keydown', onGlobalKeydown)
  stopBroadcast = window.electron?.chat.onBroadcast((type, data) => { void applyRemoteEvent(type, data) })
  await waitForBackend()
  if (!closed) {
    void initialize()
    updateTimer = window.setTimeout(() => void runUpdateCheck(), 5000)
    updateInterval = window.setInterval(() => void runUpdateCheck(), 12 * 60 * 60 * 1000)
  }
})
onUnmounted(() => {
  closed = true
  window.removeEventListener('beforeunload', warnBeforeReload)
  window.removeEventListener('click', closeFriendMenu)
  window.removeEventListener('keydown', onGlobalKeydown)
  narrowQuery.removeEventListener('change', onNarrowChange)
  cancelBackendWait?.()
  stopBroadcast?.()
  stopConfirmQuit?.()
  clearTimeout(startupTimer)
  clearTimeout(updateTimer)
  clearTimeout(copyTimer)
  clearInterval(updateInterval)
})
</script>

<template>
  <div class="companion themed" :style="themeStyle" :class="{ 'friends-collapsed': sidebarCollapsed, 'is-immersive': immersiveMode, 'is-starting': starting, 'startup-night': starting && isNightStartup, 'startup-day': starting && !isNightStartup }">
    <svg class="companion-svg-library" aria-hidden="true">
      <symbol id="companion-i-home" viewBox="0 0 24 24"><path d="m3 11 8.2-7a1.2 1.2 0 0 1 1.6 0L21 11"/><path d="M5.5 9.5V20h13V9.5M9.5 20v-6h5v6"/></symbol>
      <symbol id="companion-i-memory" viewBox="0 0 24 24"><path d="M5 3h12a2 2 0 0 1 2 2v16H7a3 3 0 0 1-3-3V5a2 2 0 0 1 2-2z"/><path d="M8 3v18M11 8h5M11 12h5"/></symbol>
      <symbol id="companion-i-calendar" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="4"/><path d="M8 3v4M16 3v4M3 10h18M8 14h.01M12 14h.01M16 14h.01M8 17h.01M12 17h.01"/></symbol>
      <symbol id="companion-i-person" viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M5 21a7 7 0 0 1 14 0"/></symbol>
      <symbol id="companion-i-settings" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="m12 2 1.2 2.7 2.8.5 2-1.4 2 2-1.4 2 .5 2.8L22 12l-2.9 1.4-.5 2.8 1.4 2-2 2-2-1.4-2.8.5L12 22l-1.2-2.7-2.8-.5-2 1.4-2-2 1.4-2-.5-2.8L2 12l2.9-1.4.5-2.8-1.4-2 2-2 2 1.4 2.8-.5z"/></symbol>
      <symbol id="companion-i-dialogue" viewBox="0 0 24 24"><path d="M5 5h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-8l-5 3v-3H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z"/><path d="M7 9h10M7 13h6"/></symbol>
      <symbol id="companion-i-spark" viewBox="0 0 24 24"><path d="m12 2 1.8 6.2L20 10l-6.2 1.8L12 18l-1.8-6.2L4 10l6.2-1.8z"/></symbol>
    </svg>
    <ConfirmDialog />
    <TitleBar class="companion-titlebar"></TitleBar>
    <div v-if="updateRelease" class="companion-update-bar">
      <span>新版本 {{ updateRelease.latest }} 已发布，功能与修复见发布页</span>
      <button @click="openReleasePage">查看与下载</button>
      <button @click="dismissUpdate">忽略此版本</button>
    </div>
    <section v-if="starting" class="startup-screen" :class="isNightStartup ? 'is-night' : 'is-day'" aria-live="polite" aria-busy="true">
      <img class="startup-bg" :src="startupImage" alt="" aria-hidden="true">
      <div class="startup-scrim" aria-hidden="true"></div>
      <section class="startup-center">
        <span class="startup-eyebrow">{{ isNightStartup ? 'GOOD EVENING · NIGHT DESK' : 'GOOD DAY · SEASIDE DESK' }}</span>
        <h1 class="startup-title">RNA Companion</h1>
        <p class="startup-note">{{ startupNote }}</p>
        <div class="startup-progress" role="progressbar" aria-label="应用加载进度" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="startupProgress">
          <div class="startup-bar"><i :style="{ width: startupProgress + '%' }"></i></div>
          <div class="startup-progress-labels">
            <span class="startup-description">{{ startupStatus }}</span>
            <span class="startup-percent">{{ startupProgress }}%</span>
          </div>
        </div>
      </section>
    </section>
    <div v-else class="companion-shell" :class="{ 'showing-page': page !== 'chat' }">
      <img v-if="page !== 'chat' && backgroundUrl" class="page-backdrop" :src="backgroundUrl" alt="">
      <aside class="companion-friends" aria-label="联系人列表">
        <div class="friends-heading"><span>联系人 <b>{{ characters.length }}</b></span><button class="sidebar-toggle" :aria-expanded="!sidebarCollapsed" :title="sidebarCollapsed ? '展开联系人栏' : '收起联系人栏'" :aria-label="sidebarCollapsed ? '展开联系人栏' : '收起联系人栏'" @click="sidebarCollapsed = !sidebarCollapsed"><svg viewBox="0 0 24 24"><path d="m14 7-5 5 5 5"/></svg></button></div>
        <div class="partner-list">
        <button v-for="item in characters" :key="item.character_id" :title="item.name" :aria-label="item.name" class="friend-item" :class="{ chosen: character.character_id === item.character_id }" @click="selectCharacter(item)" @contextmenu="openFriendMenu($event, item)">
          <span class="friend-avatar"><span class="friend-avatar-clip"><SpriteAvatar v-if="characterAssets.get(item.character_id)?.avatar_url" :src="assetUrl(characterAssets.get(item.character_id)?.avatar_url ?? '')" :alt="item.name" custom /><SpriteAvatar v-else-if="avatarFor(item.character_id)" :src="assetUrl(avatarFor(item.character_id)?.url ?? '')" :alt="item.name" /></span><i></i></span>
          <span class="friend-copy"><strong>{{ item.name }}</strong><em v-if="character.character_id === item.character_id" :class="{ replying: replyState }">{{ replyState || '当前对话' }}</em></span>
        </button>
        </div>
        <button v-if="online" class="friend-add-item" title="添加角色" aria-label="添加角色" @click="openNewCharacter">
          <span class="friend-add-icon" aria-hidden="true">＋</span>
          <span class="friend-copy"><strong>添加角色</strong><em>创建新的伙伴</em></span>
        </button>
      </aside>
      <nav class="utility-rail" aria-label="快捷工具">
        <button class="main-view" :class="{ chosen: page === 'chat' }" title="对话" aria-label="对话" :aria-current="page === 'chat' ? 'page' : undefined" @click="navigate('chat')"><svg><use href="#companion-i-dialogue"/></svg><span>对话</span></button>
        <i class="rail-divider"></i>
        <button v-for="tab in tabs.filter(tab => tab.id !== 'chat')" :key="tab.id" :class="[{ chosen: page === tab.id }, `utility-${tab.id}`]" :title="tab.label" :aria-label="tab.label" :aria-current="page === tab.id ? 'page' : undefined" @click="navigate(tab.id)">
          <svg :class="`icon-${tab.id}`"><use :href="`#companion-i-${tab.icon}`"/></svg><span>{{ tab.label }}</span>
        </button>
      </nav>
      <div class="companion-window">
      <main class="companion-main">
        <div v-if="error" class="companion-error" role="alert">{{ error }} <button @click="error = ''">关闭</button></div>
        <section v-show="page === 'chat'" class="companion-scene companion-panel-frame" :style="sceneStyle">
          <img v-for="entry in assets?.backgrounds" :key="entry.background_id" class="scene-background-layer"
            :class="{ 'scene-background-base': entry.background_id === assets?.default_background_id, 'scene-background-visible': entry.background_id === background?.background_id }"
            :src="assetUrl(entry.url)" alt="" aria-hidden="true">
          <div class="scene-top">
            <div class="scene-brand">RNA Companion<small>{{ background?.name }}</small></div>
            <div class="scene-side">
              <div class="scene-actions">
                <button aria-label="切换背景" title="切换背景" :disabled="backgrounds.length < 2" @click="cycleBackground"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="8.5" cy="10" r="1.6"/><path d="m3 16 4.5-4 3.5 3 3-2.5L21 18"/></svg></button>
                <button v-if="selected" title="整理这段聊天" aria-label="整理这段聊天" @click="prepareNewWindow"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 4h12v12M4 8h12v12H4zM7 14h6m-3-3v6"/></svg></button>
                <button aria-label="聊天记录" title="聊天记录" :aria-expanded="backlog" @click="backlog = !backlog"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="3" width="12" height="18" rx="1"/><path d="M9 8h6m-6 4h6m-6 4h3"/></svg></button>
                <button :aria-label="immersiveMode ? '退出沉浸模式' : '进入沉浸模式'" :title="immersiveMode ? '退出沉浸模式' : '进入沉浸模式'" :aria-pressed="immersiveMode" @click="toggleImmersive"><svg viewBox="0 0 24 24" aria-hidden="true"><path v-if="immersiveMode" d="M4 9h5V4m11 5h-5V4M4 15h5v5m11-5h-5v5"/><path v-else d="M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5"/></svg></button>
              </div>
              <!-- 皮肤选择已移入设置页「外观与皮肤」 -->
            </div>
          </div>
          <div class="scene-light scene-light-back" aria-hidden="true"></div>
          <div class="scene-contact-shadow" aria-hidden="true"></div>
          <div v-if="sprite" class="scene-sprite-frame">
            <img class="scene-sprite" :src="assetUrl(sprite.url)" :alt="character.name" @load="updateSpriteRatio">
            <div class="scene-sprite-light" aria-hidden="true"></div>
          </div>
          <aside v-if="backlog" class="scene-log">
            <h2>聊天记录</h2>
            <p v-if="!messages.length && !pending.length">还没有消息</p>
            <p v-for="item in pending" :key="item.body.request_id" class="log-message">
              <strong>{{ item.failure ? '保存失败' : '待保存' }}</strong>{{ item.body.content }}
            </p>
            <p v-for="message in backlogMessages" :key="message.message_id" class="log-message">
              <strong class="log-message-head">
                <span>{{ message.role === 'user' ? '我' : character.name }}</span>
                <VoiceButton v-if="message.role==='character'" :id="message.message_id" />
                <button type="button" class="copy-btn" :title="copiedId === message.message_id ? '已复制' : '复制'" :aria-label="copiedId === message.message_id ? '已复制' : '复制'" @click="copyText(message.message_id, message.content)">{{ copiedId === message.message_id ? '✓' : '复制' }}</button>
              </strong>
              {{ message.content }}
            </p>
            <button v-if="messageCursor" :disabled="loadingOlder" @click="older().catch(report)">{{ loadingOlder ? '加载中…' : '加载更早消息' }}</button>
          </aside>
          <div class="scene-bottom">
            <div class="speaker">
              <strong>{{ character.name }}</strong>
              <VoiceButton v-if="latest" :id="latest.message_id" />
              <span v-if="reply?.can_cancel && !disconnected" class="speaker-typing" role="status">对方正在输入…</span>
              <small role="status">{{ speech.notice.value }}</small>
            </div>
            <div class="scene-rule" aria-hidden="true"></div>
            <div class="scene-dialogue">
              <div class="scene-dialogue-zh">{{ latest?.content ?? '' }}<span v-if="latest" class="dialogue-next" aria-hidden="true">▼</span></div>
            </div>
            <div v-if="blocked" class="scene-status" role="status">
              <span>{{ sealStatus }}</span>
              <button v-if="pendingSeal" :disabled="submitting" @click="changeSeal('cancel')">取消</button>
            </div>
            <div v-else-if="failure" class="scene-status" aria-live="polite">
              <span>{{ pending.length }} 条待保存 · {{ failure }}</span>
              <button @click="retry(character.character_id, selected)">重试发送</button>
            </div>
            <div v-else-if="(replyState && !reply?.can_cancel) || disconnected" class="scene-status" role="status">
              <span v-if="!reply?.can_cancel">{{ replyState }}</span>
              <button v-if="reply && !reply.dispatcher_enabled" @click="configureChat">配置模型</button>
              <span v-if="disconnected">事件连接中断，定时同步中</span>
              <template v-if="!pending.length && !statusUnavailable && !switching">
                <button v-if="reply?.can_retry && reply.dispatcher_enabled" :disabled="acting" @click="changeReply('retry')">
                  {{ reply.state === 'cancelled' ? '重新生成' : '重试回复' }}
                </button>
              </template>
            </div>
            <div v-if="online && chatEnabled===false && !guideDismissed && !replyState" class="scene-status" role="status">
              <span>还未配置聊天模型。连接后即可收到回复。</span>
              <button @click="configureChat">配置模型连接</button>
              <button @click="guideDismissed=true">稍后配置</button>
            </div>
            <form class="scene-input" :class="{ 'has-draft': draft.trim() }" @submit.prevent="send">
              <span class="composer-label" aria-hidden="true">你</span>
              <textarea v-model="draft" aria-label="消息" rows="2" maxlength="10000" :disabled="switching" placeholder="输入消息" @keydown.enter="onEnter" />
              <small v-if="draft.length > 500" class="composer-count" aria-live="polite">{{ draft.length }} / 10000</small>
              <small class="composer-hint">Enter 发送 · Shift + Enter 换行</small>
              <button
                v-if="reply?.can_cancel && !draft.trim() && !pending.length && !statusUnavailable && !switching && !blocked"
                type="button"
                class="primary stop-reply-btn"
                :disabled="acting"
                aria-label="停止回复"
                title="停止回复"
                @click="changeReply('cancel')"
              ><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" stroke="none"/></svg><span>停止</span></button>
              <button v-else class="primary" :disabled="!draft.trim() || !online || switching || blocked" aria-label="发送消息"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4l18 8-18 8 4-8-4-8Zm4 8h14"/></svg><span>发送</span></button>
            </form>
          </div>
        </section>
        <section v-if="visited.has('history')" v-show="page === 'history'" class="companion-panel-frame journal-page history-panel" aria-label="聊天记录">
          <div class="history-book">
            <CompanionTranscript v-if="reading" :key="reading.conversation_id" :conversation="reading" :character-name="character.name" :portrait="portrait" @back="readingId = undefined" @resume="resumeReading" />
            <div v-else class="journal-scroll">
              <header class="history-heading">
                <div><span class="journal-kicker">{{ character.name }}的对话</span><h1>聊天记录</h1></div>
                <button class="journal-stamp" @click="navigate('chat')">返回聊天</button>
              </header>
              <div class="journal-tools">
                <button v-for="state in (['active', 'archived'] as const)" :key="state" :aria-pressed="filter === state" @click="filter = state">{{ state === 'active' ? '当前' : '过去' }}</button>
                <button v-if="filter === 'active' && !blocked && !confirming" class="journal-stamp" :disabled="creating || !!newChatHint" @click="startChat()">＋ 新建对话</button>
                <button v-if="selected && filter==='active' && !blocked && !confirming" :disabled="creating || !!newChatHint" @click="startChat('window')">整理这段聊天</button>
                <button type="button" class="help-dot" :aria-expanded="showSealHelp" title="两种整理方式有什么区别？" aria-label="两种整理方式有什么区别？" @click="showSealHelp = !showSealHelp">?</button>
                <input v-model="search" aria-label="搜索对话" placeholder="搜索对话…">
              </div>
              <div v-if="showSealHelp" class="seal-help-card" role="note">
                <div><strong>整理这段聊天</strong>（带原文衔接）：把这段聊天记进摘要和记忆里，继续留在这条对话里往下聊，适合同一段话题的自然延续。</div>
                <div><strong>新建对话</strong>（不带旧原文）：归档当前对话并开启全新的空白对话，不再带上旧原文；觉得话风有变化或想彻底换个开始时选这个，重要回忆仍会被自然想起。</div>
              </div>
              <div v-if="blocked" class="journal-tools" role="status">
                <span>{{ sealStatus }}</span>
                <button v-if="pendingSeal" :disabled="submitting" @click="changeSeal('cancel')">取消</button>
              </div>
              <div v-else-if="confirming" class="journal-tools seal-confirm" role="group" aria-label="确认操作">
                <span>{{ confirming==='window' ? '把这段聊天记进记忆里，整理完后我们继续接着聊。' : '结束这次对话并开启全新的聊天，我会带着重要回忆陪你继续聊。' }}</span>
                <button class="journal-stamp" :disabled="!!newChatHint" @click="startChat(confirming)">{{ confirming==='window' ? '整理并继续' : '结束并新建' }}</button>
                <button @click="confirming = false">先不了</button>
              </div>
              <div v-if="!blocked && filter === 'active' && (notice || newChatHint)" class="journal-tools journal-note" role="status">
                {{ newChatHint || notice }}
              </div>
              <div class="history-entries">
                <div v-if="!visible.length" class="reading-empty">
                  <JournalArtwork :src="portrait" />
                  <strong>{{ search.trim() ? '没有匹配的对话' : filter==='active' ? '还没有当前对话' : '还没有过去记录' }}</strong>
                  <p>{{ search.trim() ? '换个关键词，或清空筛选条件。' : filter==='active' ? '回到聊天，发出第一条消息就会自动开始。' : '以前的聊天会留在这里，随时可以回来翻看。' }}</p>
                  <button v-if="search.trim()" @click="search=''">清空筛选</button>
                  <button v-else-if="filter==='active'" class="journal-stamp" @click="navigate('chat')">去聊天 →</button>
                </div>
                <ol v-else class="history-list">
                  <li v-for="item in visible" :key="item.conversation_id" class="history-entry">
                    <button class="history-title" @click="readingId = item.conversation_id">
                      <span class="archive-card-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><use href="#companion-i-dialogue"/></svg></span>
                      <span class="archive-card-copy">
                        <strong>{{ conversationTitle(item) }}</strong>
                        <time :datetime="item.last_message_at ?? item.created_at">{{ listTime(item.last_message_at ?? item.created_at) }}</time>
                      </span>
                      <span class="archive-card-arrow" aria-hidden="true">›</span>
                    </button>
                    <div class="history-actions">
                      <button v-if="!item.sealed_at" @click="open(item)">继续聊天</button>
                      <button v-else @click="readingId = item.conversation_id">查看历史</button>
                    </div>
                  </li>
                </ol>
              </div>
            </div>
          </div>
        </section>
        <CompanionMemory v-if="visited.has('memory')" v-show="page === 'memory'" :key="character.character_id" :character-id="character.character_id" :portrait="portrait" :user-appellation="character.user_appellation" :active="page === 'memory'" />
        <CompanionCharacter ref="characterPanel" v-if="visited.has('character')" v-show="page === 'character'"
          :character="character" :assets="assets" :outfit="outfit" :background-id="background?.background_id"
          @outfit="chooseOutfit" @changed="characterChanged"
          @background="id => backgroundIndex = Math.max(0, backgrounds.findIndex(item => item.background_id === id))" />
        <CompanionSettings v-if="visited.has('settings')" v-show="page === 'settings'" ref="settingsPanel" :background-url="backgroundUrl" :background-name="background?.name" :can-cycle="backgrounds.length > 1" @cycle-background="cycleBackground"
          :character-id="character.character_id" :character-name="character.name" :online="online" @chat-enabled="chatEnabled=$event" @back="navigate('chat')" />
      </main>
      </div>
    </div>
    <div v-if="contextMenu" class="friend-context-menu" :style="{ left: contextMenu.x + 'px', top: contextMenu.y + 'px' }" role="menu" @click.stop>
      <button type="button" role="menuitem" @click="openMenuTarget('character')">角色形象与设定</button>
      <button type="button" role="menuitem" @click="openMenuTarget('settings')">模型与全局设置</button>
    </div>
  </div>
</template>



