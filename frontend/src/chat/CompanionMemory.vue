<script setup lang="ts">
import { computed, nextTick, onScopeDispose, ref, watch } from 'vue'
import { listMemories, getMemory, getRevision } from '../api/memory'
import type { MemoryDetail, MemoryKind, MemorySummary } from '../contracts/memory'
import JournalArtwork from './JournalArtwork.vue'
const props = defineProps<{ characterId: string; active: boolean; portrait?: string; userAppellation?: string }>()
const appellation = computed(() => props.userAppellation?.trim() || '你')
const sections = computed(() => [
  ['memorable_moments', '难忘时刻'], ['profile_facts', `关于${appellation.value}的小事`], ['intentions', '愿望与计划'],
  ['commitments', '约定'], ['reflections', '我的想法'],
] as const)
type Summary = MemorySummary<MemoryKind>
type Detail = MemoryDetail<MemoryKind>
const kind = ref<Exclude<MemoryKind, 'event'>>('daily')
const tabs = { daily: '日记', topic: '点滴', profile: '印象' }
const snapshot = ref<number>()
const terms: Record<string,string> = {
  user:'你', assistant:'角色', character:'角色', other:'其他人', both:'双方',
  open:'待跟进', completed:'已完成', done:'已完成', cancelled:'已取消', dropped:'已放弃',
  wish:'愿望', plan:'计划', event:'事件', milestone:'重要时刻', emotional_arc:'情绪变化',
  communication_style:'沟通方式', emotions_boundaries:'情绪与边界', habits_routines:'生活习惯',
  identity_background:'身份与背景', interests_tastes:'兴趣偏好', long_term_aspirations:'长期目标',
  personality_values:'性格与价值观',
  relationship:'关系', boundary:'界限', preference:'偏好', achievement:'成果', background:'背景',
}
function label(value:string) {
  if (value === 'user') return appellation.value
  return Object.hasOwn(terms,value) ? terms[value] : value
}
const list = ref<Summary[]>([])
const cursor = ref<string | null>(null)
const selected = ref<Detail>()
const paperRef = ref<HTMLElement>()
const search = ref('')
const reading = ref(false)
const loading = ref(false)
const status = ref('')
const latestRevision = ref<number>()
const hasUpdate = computed(() => !!selected.value && (latestRevision.value ?? 0) > selected.value.revision)
const visible = computed(() => list.value.filter(item => {
  const date = 'memory_date' in item ? item.memory_date : item.updated_at.slice(0,10)
  return (item.title + ' ' + date).toLowerCase().includes(search.value.toLowerCase().trim())
}))
const daily = computed(() => selected.value && 'memory_date' in selected.value.document ? selected.value.document : undefined)
const topic = computed(() => selected.value && 'topic' in selected.value.document ? selected.value.document : undefined)
const note = computed(() => selected.value && 'name' in selected.value.document ? selected.value.document : undefined)
const pageNumber = ref(1)
const dailyPages = computed(() => sections.value.filter(([key]) => daily.value?.[key].length))
const dailySection = computed(() => dailyPages.value[pageNumber.value - 1])
const timelinePageSize = 4
const topicEntries = computed(() => {
  const start = (pageNumber.value - 2) * timelinePageSize
  return topic.value?.entries.slice(start, start + timelinePageSize) ?? []
})
const pageCount = computed(() => topic.value
  ? 1 + Math.ceil(topic.value.entries.length / timelinePageSize)
  : Math.max(1, dailyPages.value.length))
function turnPage(direction: number) {
  pageNumber.value = Math.min(pageCount.value, Math.max(1, pageNumber.value + direction))
  if (paperRef.value) paperRef.value.scrollTop = 0
}
let sequence = 0
let checkingRevision = false
onScopeDispose(() => { sequence++ })
async function load(more = false) {
  const request = ++sequence
  loading.value = true
  status.value = ''
  try {
    const result = await listMemories(kind.value, props.characterId, more
      ? { cursor: cursor.value ?? undefined, snapshot_version: snapshot.value } : {})
    if (request !== sequence) return
    list.value = more ? [...list.value, ...result.items] : result.items
    cursor.value = result.next_cursor
    snapshot.value = result.snapshot_version
    const first = list.value[0]
    if (!selected.value && first) await open(first.document_id)
  } catch (cause) { if (request === sequence) status.value = String(cause) }
  finally { if (request === sequence) loading.value = false }
}
async function open(id: string, refresh = false) {
  const request = ++sequence
  status.value = refresh ? '正在刷新…' : ''
  loading.value = true
  try {
    const result = await getMemory(kind.value,props.characterId,id)
    if (request === sequence) {
      selected.value = result
      latestRevision.value = undefined
      pageNumber.value = refresh ? Math.min(pageNumber.value, pageCount.value) : 1
      const item = list.value.find(entry => entry.document_id === id)
      if (item) item.title = result.title
      if (refresh) status.value = '已刷新'
      else nextTick(() => { if (paperRef.value) paperRef.value.scrollTop = 0 })
    }
  } catch (cause) { if (request === sequence) status.value = String(cause) }
  finally { if (request === sequence) loading.value = false }
}
async function checkForUpdate() {
  const current = selected.value
  const request = sequence
  if (!props.active || !current || loading.value || checkingRevision || kind.value === 'profile') return
  checkingRevision = true
  try {
    const revision = await getRevision(kind.value,props.characterId,current.document_id)
    if (props.active && request === sequence && selected.value === current) latestRevision.value = revision
  } catch {
    // 查询失败时保留上一次结果，由下次检查恢复。
  } finally { checkingRevision = false }
}
watch([() => props.active, () => selected.value?.document_id], ([active, documentId], _, onCleanup) => {
  if (!active || !documentId) return
  void checkForUpdate()
  const timer = setInterval(() => void checkForUpdate(), 15_000)
  onCleanup(() => clearInterval(timer))
}, { immediate: true })
watch([kind, () => props.characterId], () => {
  reading.value = false
  search.value = ''
  selected.value = undefined
  list.value = []
  cursor.value = null
  void load()
}, { immediate: true })
</script>
<template>
  <section class="companion-panel-frame journal-page memory-panel" aria-label="记忆手记">
    <div class="memory-book" :class="{reading}">
      <aside class="memory-index" aria-label="记忆目录">
        <span class="journal-kicker">记忆目录</span>
        <h1>记忆手记</h1>
        <div class="journal-tools memory-tabs"><button v-for="(name,tab) in tabs" :key="tab" :aria-pressed="kind === tab" @click="kind = tab">{{ name }}</button></div>
        <input v-model="search" aria-label="按标题或日期筛选已加载的回忆" placeholder="标题或日期…">
        <button v-for="item in visible" :key="item.document_id" :title="item.title" :aria-current="selected?.document_id === item.document_id ? 'page' : undefined" class="memory-item" @click="reading=true; open(item.document_id)">
          <span class="archive-card-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><use :href="kind === 'daily' ? '#companion-i-memory' : '#companion-i-spark'"/></svg>
          </span>
          <span class="archive-card-copy">
            <strong>{{ item.title }}</strong><time>{{ 'memory_date' in item ? item.memory_date : item.updated_at.slice(0,10) }}</time>
          </span>
          <span class="archive-card-arrow" aria-hidden="true">›</span>
        </button>
        <p v-if="search && !visible.length" class="journal-note">已加载的记录中没有匹配项。</p>
        <div v-if="!list.length" class="memory-index-state journal-note">
          <span>{{ loading ? '正在翻阅…' : status || '还没有' + tabs[kind] + '。' }}</span>
          <button v-if="!loading" @click="load()">刷新</button>
        </div>
        <button v-if="cursor" class="journal-more" :disabled="loading" @click="load(true)">翻阅更多 ↓</button>
      </aside>
      <article class="memory-document">
        <header class="memory-toolbar">
          <button class="memory-return" @click="reading=false">← 记忆目录</button>
          <span class="journal-note" role="status">{{ status || (loading ? '正在翻页…' : hasUpdate ? '有更新，点刷新' : '') }}</span>
          <button :disabled="loading" @click="selected ? open(selected.document_id,true) : load()">刷新</button>
        </header>
        <div v-if="daily" ref="paperRef" class="journal-scroll">
          <header class="journal-heading">
            <div><span class="journal-kicker">{{ daily.memory_date }}</span><h2>{{ daily.title }}</h2></div>
            <JournalArtwork :src="portrait" />
          </header>
          <div class="memory-copy">
            <section v-if="dailySection" :key="dailySection[0]">
              <h3>{{ dailySection[1] }}</h3>
              <div v-for="(entry, position) in daily[dailySection[0]]" :key="position" class="memory-entry">

                <div v-if="'owner' in entry || 'kind' in entry" class="entry-meta">
                  <span v-if="'kind' in entry">{{ label(entry.kind) }}</span>
                  <template v-if="'owner' in entry">
                    <span>{{ label(entry.owner) }} · {{ 'certainty' in entry ? label(String(entry.certainty)) : '约定' }}</span>
                    <span :data-state="entry.status">{{ label(entry.status) }}</span>
                    <time v-if="entry.target_date">目标 {{ entry.target_date }}</time>
                  </template>
                </div>
                <p>{{ entry.text }}</p>
              </div>
            </section>
            <p v-else class="journal-note">这篇日记还没有正文。</p>
          </div>
        </div>
        <div v-else-if="note" ref="paperRef" class="journal-scroll">
          <header class="journal-heading">
            <div><span class="journal-kicker">{{ 'category' in note ? label(note.category) : '独立事件' }}</span>
              <h2>{{ note.name }}</h2>
            </div>
            <JournalArtwork :src="portrait" />
          </header>
          <div class="memory-copy">
            <section v-if="'statement' in note"><h3>关于{{ appellation }}</h3><p>{{ note.statement }}</p></section>
            <section v-else>
              <h3>事件与计划</h3>
              <div v-for="entry in note.entries" :key="entry.entry_id" class="memory-entry">
                <div class="entry-meta"><span>{{ label(entry.actor) }} · {{ label(entry.kind) }}</span>
                  <time>获知 {{ entry.acquire_time }}</time>
                  <span v-if="entry.resolution">{{ label(entry.resolution) }}</span>
                </div>
                <p>{{ entry.statement }}</p>
              </div>
            </section>
          </div>
        </div>
        <div v-else-if="topic" ref="paperRef" class="journal-scroll">
          <header class="journal-heading">
            <div><span class="journal-kicker">点滴记忆</span>
              <h2>{{ topic.topic }}</h2>
            </div>
            <JournalArtwork :src="portrait" />
          </header>
          <div class="memory-copy">
            <template v-if="pageNumber === 1">
              <section>
                <h3>主题说明</h3>
                <p>{{ topic.topic_identity }}</p>
              </section>
              <section>
                <h3>现在进行到哪里</h3>
                <p>{{ topic.current_state.text }}</p>
              </section>
              <section v-for="(segment,i) in topic.segments" :key="i">
                <h3>{{ segment.segment_title }}</h3>
                <p>{{ segment.topic_identity }}</p>
                <p v-if="segment.current_state">{{ segment.current_state.text }}</p>
                <small v-if="segment.cut_end_date">截至 {{ segment.cut_end_date }}</small>
              </section>
            </template>
            <section v-else class="topic-timeline"><h3>时间线</h3>
              <div v-for="entry in topicEntries" :key="entry.entry_id" class="memory-entry">
                <div class="entry-meta">
                  <span>{{ label(entry.actor) }} · {{ label(entry.kind) }}</span>
                  <span v-if="entry.resolution" :data-state="entry.resolution">{{ label(entry.resolution) }}</span>
                  <time v-if="entry.occurrence_time">发生 {{ entry.occurrence_time }}</time>
                  <time v-if="entry.target_time">目标 {{ entry.target_time }}</time>
                  <time>获知 {{ entry.acquire_time }}</time>
                </div>
                <p>{{ entry.statement }}</p>
              </div>
            </section>
          </div>
        </div>
        <div v-else class="reading-empty">
          <JournalArtwork :src="portrait" />
          <strong>{{ loading ? '正在翻阅记忆…' : status ? '暂时无法打开记忆' : '还没有' + tabs[kind] }}</strong>
          <p v-if="!status && !loading">窗口封存后，生成的{{ tabs[kind] }}会显示在这里。</p>
        </div>
        <nav v-if="selected && pageCount > 1" class="memory-pagination" aria-label="手记翻页">
          <button :disabled="pageNumber === 1 || loading" @click="turnPage(-1)">← 上一页</button>
          <span aria-live="polite">第 {{ pageNumber }} / {{ pageCount }} 页</span>
          <button :disabled="pageNumber === pageCount || loading" @click="turnPage(1)">下一页 →</button>
        </nav>
      </article>
    </div>
  </section>
</template>
<style scoped>
.memory-index .memory-tabs { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:4px }
.memory-index .memory-tabs button { padding-inline:0; min-width:0 }
</style>

