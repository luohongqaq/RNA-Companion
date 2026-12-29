<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, reactive, ref } from 'vue'
import TitleBar from '../components/TitleBar.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { askConfirm } from '../composables/confirmDialog'
import CompanionCharacter from './CompanionCharacter.vue'
import CompanionSettings from './CompanionSettings.vue'
import SpriteAvatar from './SpriteAvatar.vue'
import { assetUrl } from '../api/http'
import type { Character } from '../contracts/character'
import { useCharacters } from '../composables/useCharacters'
import { broadcast, WINDOW_ID } from '../shared/broadcast'
import './companion.css'
import './journal.css'
import './interface.css'

type ConsoleSection = 'settings' | 'character'

const params = new URLSearchParams(window.location.search)
const initialRaw = params.get('section')
const activeSection = ref<ConsoleSection>(
  initialRaw === 'character' || initialRaw === 'character-new' ? 'character' : 'settings',
)
const visited = reactive(new Set<ConsoleSection>([activeSection.value]))
const settingsPanel = ref<InstanceType<typeof CompanionSettings>>()
const characterPanel = ref<InstanceType<typeof CompanionCharacter>>()
const online = ref(false)
const error = ref('')
const report = (cause: unknown) => {
  error.value = cause instanceof Error ? cause.message : String(cause)
}

const {
  character,
  characters,
  characterAssets,
  assets,
  outfit,
  loadCharacters,
  ensureAssets,
  chooseOutfit,
  avatarFor,
} = useCharacters()

async function applyNavigation(rawSection: string, targetCharacterId?: string) {
  if (targetCharacterId && targetCharacterId !== character.value.character_id) {
    const target = characters.value.find(item => item.character_id === targetCharacterId)
    if (target) {
      character.value = target
      await ensureAssets(target).catch(report)
    }
  }
  const next: ConsoleSection =
    rawSection === 'character' || rawSection === 'character-new' ? 'character' : 'settings'
  visited.add(next)
  activeSection.value = next
  if (rawSection === 'models') {
    await nextTick()
    settingsPanel.value?.openModels()
  } else if (rawSection === 'character-new') {
    await nextTick()
    characterPanel.value?.startWizard()
  }
}

const activeAvatar = (item: Character) => {
  const custom = characterAssets.get(item.character_id)?.avatar_url
  if (custom) return { url: assetUrl(custom), custom: true }
  const sprite = avatarFor(item.character_id)
  return sprite ? { url: assetUrl(sprite.url), custom: false } : undefined
}

async function selectCharacter(item: Character) {
  if (item.character_id === character.value.character_id) return
  character.value = item
  await ensureAssets(item).catch(report)
}

function startNewCharacter() {
  activeSection.value = 'character'
  visited.add('character')
  void nextTick(() => characterPanel.value?.startWizard())
}

async function characterChanged(item: Character, created: boolean) {
  const index = characters.value.findIndex(entry => entry.character_id === item.character_id)
  if (index < 0) characters.value.push(item)
  else characters.value[index] = item
  characterAssets.delete(item.character_id)
  if (created || item.character_id === character.value.character_id) {
    character.value = item
  }
  await ensureAssets(item).catch(report)
  broadcast('companion:character-updated', { characterId: item.character_id })
}

function backToChat() {
  void window.electron?.console?.focusChat?.()
}

function handleChatEnabled(enabled: boolean) {
  broadcast('companion:preferences-updated', { chatEnabled: enabled })
}

async function initialize() {
  try {
    await loadCharacters()
    const targetId = params.get('characterId')
    if (targetId) {
      const target = characters.value.find(item => item.character_id === targetId)
      if (target) character.value = target
    }
    online.value = true
    if (character.value.character_id) {
      await ensureAssets(character.value).catch(report)
    }
    // 预加载其余角色资源，让角色管理侧栏立即显示所有头像。
    void (async () => {
      for (const item of characters.value) {
        if (item.character_id !== character.value.character_id) {
          await ensureAssets(item).catch(() => undefined)
        }
      }
    })()
    if (initialRaw === 'models') {
      await nextTick()
      settingsPanel.value?.openModels()
    } else if (initialRaw === 'character-new') {
      await nextTick()
      characterPanel.value?.startWizard()
    }
  } catch (cause) {
    online.value = false
    report(cause)
  }
}

let stopNavigate: (() => void) | undefined
let stopBroadcast: (() => void) | undefined
let stopConfirmClose: (() => void) | undefined
let stopConfirmQuit: (() => void) | undefined
const confirmingClose = ref(false)

function confirmDiscardClose() {
  confirmingClose.value = false
  void window.electron?.console?.forceClose?.()
}

function onConfirmKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && confirmingClose.value) confirmingClose.value = false
}

onMounted(() => {
  window.addEventListener('keydown', onConfirmKeydown)
  stopConfirmClose = window.electron?.console?.onConfirmClose?.(() => {
    confirmingClose.value = true
  })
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
  stopNavigate = window.electron?.console?.onNavigate((section, characterId) => {
    void applyNavigation(section, characterId)
  })
  stopBroadcast = window.electron?.chat.onBroadcast((type, raw) => {
    const data = (raw ?? {}) as Record<string, unknown>
    if (data._source === WINDOW_ID) return
    if (type === 'companion:character-updated' && typeof data.characterId === 'string') {
      void loadCharacters().then(async () => {
        const updated = characters.value.find(item => item.character_id === data.characterId)
        if (updated) {
          characterAssets.delete(updated.character_id)
          await ensureAssets(updated)
        }
      }).catch(report)
    } else if (type === 'companion:conversation-selected' && typeof data.characterId === 'string') {
      // 跟随聊天主窗口当前选中的角色，保持上下文一致。
      const target = characters.value.find(item => item.character_id === data.characterId)
      if (target && target.character_id !== character.value.character_id) {
        character.value = target
        void ensureAssets(target).catch(report)
      }
    }
  })
  void initialize()
})

onUnmounted(() => {
  window.removeEventListener('keydown', onConfirmKeydown)
  stopConfirmClose?.()
  stopConfirmQuit?.()
  stopNavigate?.()
  stopBroadcast?.()
})
</script>

<template>
  <div class="companion console-root">
    <ConfirmDialog />
    <TitleBar class="companion-titlebar console-titlebar">
      <template #context>
        <div class="console-titlebar-brand">
          <span class="console-titlebar-dot" aria-hidden="true"></span>
          <strong>RNA Companion</strong>
          <span class="console-titlebar-sep">·</span>
          <span>{{ activeSection === 'character' ? '角色管理' : '设置' }}</span>
        </div>
      </template>
    </TitleBar>
    <div class="console-shell">
      <aside v-if="activeSection === 'character'" class="console-sidebar">
        <div class="console-brand">
          <div class="console-brand-row">
            <strong>角色管理</strong>
            <span v-if="online" class="console-status-dot online" title="本地服务在线" aria-label="本地服务在线"></span>
          </div>
          <small v-if="!online" class="console-status-offline">
            <i class="console-status-dot offline" aria-hidden="true"></i>
            {{ error ? '服务连接异常' : '连接中…' }}
          </small>
        </div>

        <nav class="console-nav console-character-list" aria-label="角色列表">
          <button
            v-for="item in characters"
            :key="item.character_id"
            class="console-char-item"
            :class="{ active: item.character_id === character.character_id }"
            :aria-current="item.character_id === character.character_id ? 'page' : undefined"
            @click="selectCharacter(item)"
          >
            <span class="console-char-avatar">
              <SpriteAvatar
                v-if="activeAvatar(item)"
                :src="activeAvatar(item)!.url"
                :alt="item.name"
                :custom="activeAvatar(item)!.custom"
              />
            </span>
            <span class="console-char-name">{{ item.name }}</span>
          </button>
          <button class="console-add-char" type="button" @click="startNewCharacter">
            ＋ 添加角色
          </button>
        </nav>

        <button class="console-back-chat" type="button" @click="backToChat">
          ← 返回聊天
        </button>
      </aside>

      <main class="console-main">
        <div v-if="error" class="companion-error" role="alert">
          {{ error }}
          <button @click="error = ''">关闭</button>
        </div>
        <CompanionSettings
          v-if="visited.has('settings')"
          v-show="activeSection === 'settings'"
          ref="settingsPanel"
          :character-id="character.character_id"
          :character-name="character.name"
          :online="online"
          @chat-enabled="handleChatEnabled"
          @back="backToChat"
        />
        <CompanionCharacter
          v-if="visited.has('character')"
          v-show="activeSection === 'character'"
          ref="characterPanel"
          :character="character"
          :assets="assets"
          :outfit="outfit"
          @outfit="chooseOutfit"
          @changed="characterChanged"
        />
      </main>
    </div>
    <div v-if="confirmingClose" class="console-confirm-backdrop" role="dialog" aria-modal="true" aria-label="关闭确认" @click.self="confirmingClose = false">
      <div class="console-confirm-dialog">
        <h3>还有未保存的修改</h3>
        <p>直接关闭将丢失当前未保存的内容，确定要退出编辑吗？</p>
        <div class="console-confirm-actions">
          <button type="button" @click="confirmingClose = false">继续编辑</button>
          <button type="button" class="danger" @click="confirmDiscardClose">放弃并关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.companion.console-root .console-titlebar {
  height: 38px;
  padding: 0 6px 0 14px;
  background: #fafbfe;
  border-bottom: 1px solid rgba(72, 95, 150, 0.1);
}
.console-titlebar-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: #5b6782;
}
.console-titlebar-brand strong {
  font-weight: 600;
  color: #2f3a56;
  letter-spacing: 0.02em;
}
.console-titlebar-sep {
  opacity: 0.5;
}
.console-titlebar-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: linear-gradient(135deg, #7f95c9, #d89eb9);
}
.console-root {
  display: flex;
  flex-direction: column;
  width: 100vw;
  height: 100vh;
  background: var(--bg-page, #f6f9fc);
  color: var(--text-primary, #1f2937);
  overflow: hidden;
}

.console-titlebar {
  flex: 0 0 auto;
}

.console-shell {
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
}

.console-sidebar {
  display: flex;
  flex-direction: column;
  gap: 16px;
  flex: 0 0 210px;
  padding: 18px 14px;
  border-right: 1px solid rgba(15, 23, 42, 0.08);
  background: rgba(255, 255, 255, 0.82);
}

.console-brand {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 0 6px;
}

.console-brand-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.console-brand strong {
  font-size: 16px;
  font-weight: 600;
}

.console-status-dot {
  display: inline-block;
  flex: none;
  width: 8px;
  height: 8px;
  border-radius: 50%;
}

.console-status-dot.online {
  background: #34b388;
  box-shadow: 0 0 0 3px rgba(52, 179, 136, 0.16);
}

.console-status-dot.offline {
  background: #dc5b66;
}

.console-status-offline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #b43c48;
}

.console-character-list {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  scrollbar-width: thin;
}

.console-char-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: 12px;
  background: transparent;
  color: #334155;
  text-align: left;
  cursor: pointer;
}

.console-char-item:hover {
  background: rgba(15, 23, 42, 0.04);
}

.console-char-item.active {
  border-color: #d5dff2;
  background: #edf2fc;
  color: #2f4b91;
  font-weight: 600;
}

.console-char-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13.5px;
}

.console-add-char {
  margin-top: 6px;
  padding: 9px 10px;
  border: 1px dashed #cfd6ea;
  border-radius: 12px;
  background: rgba(248, 250, 255, 0.6);
  color: #566898;
  font-size: 13px;
  text-align: center;
  cursor: pointer;
}

.console-add-char:hover {
  border-color: #93a6d6;
  background: #f2f5ff;
}

.console-char-avatar {
  position: relative;
  flex: 0 0 36px;
  width: 36px;
  height: 36px;
  overflow: hidden;
  border: 1px solid #d5dff2;
  border-radius: 10px;
  background: #fff;
}

.console-nav {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.console-nav button {
  padding: 10px 12px;
  border: none;
  border-radius: 10px;
  background: transparent;
  color: #334155;
  font-size: 14px;
  text-align: left;
  cursor: pointer;
}

.console-nav button:hover {
  background: rgba(15, 23, 42, 0.05);
}

.console-nav button.active {
  background: rgba(59, 130, 246, 0.12);
  color: #1d4ed8;
  font-weight: 600;
}

.console-back-chat {
  margin-top: auto;
  padding: 9px 12px;
  border: 1px solid #d5dff2;
  border-radius: 10px;
  background: #f6f8fd;
  color: #485f96;
  font-size: 13px;
  font-weight: 500;
  text-align: center;
  cursor: pointer;
}

.console-back-chat:hover {
  background: #ebf0fb;
  border-color: #b7c5f3;
}

.console-main {
  position: relative;
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.console-main > :deep(.companion-panel-frame) {
  flex: 1 1 auto;
  width: 100%;
  height: 100%;
  margin: 0;
  border: 0;
  border-radius: 0;
  box-shadow: none;
}

.console-confirm-backdrop {
  position: fixed;
  inset: 0;
  z-index: 130;
  display: grid;
  place-items: center;
  padding: 20px;
  background: rgba(38, 44, 66, 0.28);
  backdrop-filter: blur(5px);
}

.console-confirm-dialog {
  width: min(360px, calc(100vw - 40px));
  padding: 24px 26px 22px;
  border: 1px solid #dfe5f1;
  border-radius: 18px;
  background: #fff;
  box-shadow: 0 22px 54px rgba(48, 60, 96, 0.2);
}

.console-confirm-dialog h3 {
  margin: 0 0 8px;
  font: 650 17px/1.4 var(--serif);
  color: #343d56;
}

.console-confirm-dialog p {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.7;
  color: #64728e;
}

.console-confirm-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 20px;
}

.console-confirm-actions button {
  padding: 7px 14px;
  border: 1px solid #d8e0f0;
  border-radius: 9px;
  background: #fff;
  color: #4a5775;
  font-size: 13px;
  cursor: pointer;
}

.console-confirm-actions .danger {
  border-color: #c95b65;
  background: #c95b65;
  color: #fff;
  font-weight: 600;
}

.console-confirm-actions .danger:hover {
  background: #b54b55;
}
</style>
