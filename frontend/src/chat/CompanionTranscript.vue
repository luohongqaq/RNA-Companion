<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { listMessages } from '../api/message'
import VoiceButton from './VoiceButton.vue'
import { speech } from '../composables/speech'
import WindowList from './WindowList.vue'
import { conversationTitle } from '../composables/useConversations'
import type { Conversation } from '../contracts/conversation'
import type { Message } from '../contracts/message'

const props = defineProps<{ conversation: Conversation; characterName: string; portrait?: string }>()
defineEmits<{ back: []; resume: [] }>()

const messages = ref<Message[]>([])
const windowId = ref<string>()
const previous = ref<string | null>(null)
const following = ref<string | null>(null)
const directory = ref(false)
function jump(id?: string) {
  if (loading.value) return
  speech.stop()
  directory.value = false
  windowId.value = id
  previous.value = following.value = cursor.value = null
  messages.value = []
  void load()
}
const cursor = ref<string | null>(null)
const loading = ref(false)
const viewport = ref<HTMLElement>()
const error = ref('')
const heading = ref<HTMLElement>()
const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'full' })
const timeFormat = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
const days = computed(() => {
  const groups: { date: string; messages: Message[] }[] = []
  for (const message of messages.value) {
    const date = dateFormat.format(new Date(message.created_at))
    const last = groups.at(-1)
    if (last?.date === date) last.messages.push(message)
    else groups.push({ date, messages: [message] })
  }
  return groups
})

async function load(before: string | null = null) {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    const result = await listMessages(props.conversation.conversation_id, { cursor: before, window_id: windowId.value })
    previous.value = result.older_window_id
    following.value = result.newer_window_id
    const container = viewport.value
    const height = container?.scrollHeight ?? 0
    const offset = container?.scrollTop ?? 0
    messages.value = before ? [...result.items, ...messages.value] : result.items
    cursor.value = result.next_cursor
    await nextTick()
    if (container) {
      // 首次阅读落在最新消息，往前翻页时抵消插入内容的高度。
      container.scrollTop = before ? offset + container.scrollHeight - height : container.scrollHeight
    }
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    loading.value = false
  }
}

function onScroll() {
  if (cursor.value && !loading.value && !error.value && viewport.value?.scrollTop === 0) {
    void load(cursor.value)
  }
}

const copiedId = ref<string>()
let copyTimer: number | undefined
async function copyMessage(id: string, text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copiedId.value = id
    clearTimeout(copyTimer)
    copyTimer = window.setTimeout(() => { copiedId.value = undefined }, 1500)
  } catch { /* 剪贴板不可用时静默忽略 */ }
}
onUnmounted(() => clearTimeout(copyTimer))

onMounted(() => {
  heading.value?.focus({ preventScroll: true })
  void load()
})
</script>

<template>
  <article class="transcript-view" aria-labelledby="transcript-title">
    <header class="history-heading">
      <div>
        <span class="journal-kicker">{{ characterName }}的对话</span>
        <h1 id="transcript-title" ref="heading" tabindex="-1">{{ conversationTitle(conversation) }}</h1>
      </div>
      <button class="journal-stamp" @click="$emit('back')">← 返回聊天记录</button>
    </header>
    <div class="journal-tools">
      <span v-if="conversation.sealed_at" class="journal-note">已归档</span>
      <button v-else @click="$emit('resume')">继续聊天 →</button>
      <button :aria-expanded="directory" :disabled="loading" @click="directory=!directory">{{ directory ? '收起分段与记忆' : '分段与记忆' }}</button>
      <template v-if="windowId">
        <button :disabled="loading || !previous" @click="previous && jump(previous)">← 上一段</button>
        <button :disabled="loading || !following" @click="following && jump(following)">下一段 →</button>
        <button :disabled="loading" @click="jump()">连续阅读</button>
      </template>
    </div>
    <WindowList v-if="directory || windowId" :id="conversation.conversation_id" :active="windowId" :expanded="directory" @read="jump" />
    <small role="status">{{ speech.notice.value }}</small>
    <div ref="viewport" v-show="!directory" class="journal-scroll transcript-body" :aria-busy="loading" @scroll.passive="onScroll">
      <button v-if="cursor" :disabled="loading" @click="load(cursor)">加载更早的消息</button>
      <p v-if="error" class="journal-note" role="alert">{{ error }} <button v-if="!messages.length" @click="load()">重试</button></p>
      <p v-else-if="loading && !messages.length" class="journal-note" role="status">正在加载…</p>
      <p v-else-if="!messages.length" class="journal-note">这段对话还没有消息。</p>
      <section v-for="day in days" :key="day.messages[0].message_id" class="transcript-day">
        <h2>{{ day.date }}</h2>
        <article v-for="message in day.messages" :key="message.message_id" class="transcript-message" :class="{ 'from-character': message.role === 'character' }">
          <header>
            <span v-if="message.role === 'character'" class="archive-card-icon" aria-hidden="true">
              <img v-if="portrait" :src="portrait" alt="" @error="($event.currentTarget as HTMLImageElement).hidden = true">
              <svg v-else viewBox="0 0 24 24"><use href="#companion-i-spark"/></svg>
            </span>
            <strong>{{ message.role === 'user' ? '我' : characterName }}</strong>
            <time :datetime="message.created_at">{{ timeFormat.format(new Date(message.created_at)) }}</time>
            <VoiceButton v-if="message.role==='character'" :id="message.message_id" />
            <button type="button" class="transcript-copy" :title="copiedId === message.message_id ? '已复制' : '复制'" :aria-label="copiedId === message.message_id ? '已复制' : '复制'" @click="copyMessage(message.message_id, message.content)">{{ copiedId === message.message_id ? '✓' : '复制' }}</button>
          </header>
          <p>{{ message.content }}</p>
        </article>
      </section>
    </div>
  </article>
</template>
<style scoped>
.transcript-view{display:flex;flex-direction:column;min-height:0;height:100%;overflow:auto}
.transcript-body{display:block;overflow-anchor:none;min-height:100px}
.transcript-body>button{display:block;margin:8px auto}
.transcript-copy{margin-left:auto;padding:1px 7px;border:0;border-radius:6px;background:transparent;color:#7c88a4;font-size:11.5px;opacity:0;transition:opacity .15s ease,background .15s ease;cursor:pointer}
.transcript-message:hover .transcript-copy,.transcript-message:focus-within .transcript-copy,.transcript-copy:focus-visible{opacity:1}
.transcript-copy:hover{background:#eef2fb;color:#485f96}
</style>
