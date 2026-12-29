<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { listWindows, renameWindow, getWindowMemory, retryWindowMemory } from '../api/window'
import type { ChatWindow, WindowMemoryState } from '../contracts/window'
const props = defineProps<{ id: string; active?: string; expanded: boolean }>()
const emit = defineEmits<{read:[id:string]}>()
const date = new Intl.DateTimeFormat('zh-CN',{year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false})
function period(item:ChatWindow) {
  return date.format(new Date(item.created_at)) + ' — ' + (item.sealed_at ? date.format(new Date(item.sealed_at)) : '使用中')
}
const items = ref<ChatWindow[]>([])
const cursor = ref<number|null>(null)
const statuses = ref<Record<string,WindowMemoryState>>({})
const labels = { none: '暂无记忆任务', done: '记忆已整理', failed: '未完成 · 可重试', processing: '记忆整理中' }
const busy = ref(false)
const error = ref('')
const editing = ref('')
const title = ref('')
async function run(action:()=>Promise<void>) {
  if (busy.value) return
  busy.value=true
  error.value=''
  try { await action() } catch(e) { error.value=e instanceof Error ? e.message : String(e) }
  finally { busy.value=false }
}
async function loadStatuses(windows: ChatWindow[]) {
  const sealed = windows.filter(item => item.sealed_at && !statuses.value[item.window_id])
  await Promise.all(sealed.map(async item => {
    try {
      statuses.value[item.window_id] = (await getWindowMemory(props.id, item.window_id)).state
    } catch { /* 单个窗口查询失败不阻塞列表展示 */ }
  }))
}
function load() {
  return run(async () => {
    const result = await listWindows(props.id,{cursor:cursor.value ?? undefined})
    items.value.push(...result.items)
    cursor.value=result.next_cursor
    void loadStatuses(result.items)
  })
}
const current = computed(() => items.value.find(item => item.window_id===props.active))
async function locate() {
  // 前后翻窗时跨过目录分页边界，补取下一页以显示对应标题。
  while (props.active && !current.value && cursor.value && !busy.value && !error.value) await load()
}
onMounted(async () => { await load(); await locate() })
watch(() => props.active, locate)
function update(item: ChatWindow) {
  return run(async () => {
    Object.assign(item,await renameWindow(props.id,item.window_id,title.value.trim() || null))
    editing.value=''
  })
}
function check(id:string,retry=false) {
  return run(async () => {
    if (retry) await retryWindowMemory(props.id,id)
    statuses.value[id]=(await getWindowMemory(props.id,id)).state
  })
}
</script>
<template>
  <div v-if="expanded" class="journal-scroll window-directory">
    <p v-if="!busy && !error && !items.length">这条对话暂无分段。</p>
    <div v-for="item in items" :key="item.window_id" class="journal-tools">
      <button class="window-link" :aria-current="active===item.window_id ? 'page' : undefined" :disabled="busy" @click="emit('read',item.window_id)">
        <strong>第 {{ item.window_seq }} 段{{ item.title ? ' · '+item.title : '' }}</strong>
        <small>{{ period(item) }}</small>
      </button>
      <template v-if="editing===item.window_id">
        <input v-model="title" placeholder="留空恢复日期标题" aria-label="窗口名称" @keydown.enter="update(item)">
        <button :disabled="busy" @click="update(item)">保存</button><button @click="editing=''">取消</button>
      </template>
      <template v-else>
        <button @click="editing=item.window_id; title=item.title ?? ''">重命名</button>
        <span v-if="item.sealed_at && statuses[item.window_id]" class="memory-pill" :class="statuses[item.window_id]">{{ labels[statuses[item.window_id]] }}</span>
        <button v-if="item.sealed_at && !statuses[item.window_id]" :disabled="busy" @click="check(item.window_id)">查看记忆状态</button>
        <button v-if="statuses[item.window_id]==='failed'" class="retry-pill" :disabled="busy" @click="check(item.window_id,true)">重新生成</button>
      </template>
    </div>
    <small v-if="busy || error" class="window-feedback" role="status">{{ busy ? '处理中…' : error }}</small>
    <button v-if="cursor" :disabled="busy" @click="load">更多分段</button>
    <button v-if="error && !items.length" @click="load">重新加载</button>
  </div>
  <div v-else class="window-caption" role="status">
    <template v-if="current"><strong>第 {{ current.window_seq }} 段 · {{ current.title || '对话片段' }}</strong>　{{ period(current) }}</template>
    <template v-else>{{ error || '正在读取分段…' }}</template>
  </div>
</template>
<style scoped>
.window-directory,.window-caption{color:#52617d;padding:0 var(--inset) 14px;font-size:14px;overflow-wrap:anywhere}
.window-directory{display:block}
.window-feedback{display:block;position:sticky;bottom:0;padding:8px 12px;background:#eff3fc;border-radius:9px}
.window-caption{font-variant-numeric:tabular-nums}
.history-book .window-directory .journal-tools{padding:12px 0;border-top:1px solid #dce3ef;gap:8px}
.companion .journal-page .window-link{flex:1 1 220px;display:grid;gap:6px;text-align:left;background:transparent;border-color:transparent;white-space:normal}
.companion .journal-page .window-link strong{font-size:14.5px;color:#2f3a56}
.companion .journal-page .window-link[aria-current=page]{background:#e1eaf9}
.window-link small{color:#62728e;font-size:12.5px;font-weight:400}
.memory-pill{display:inline-flex;align-items:center;padding:4px 11px;border-radius:999px;font-size:12.5px;font-weight:500;white-space:nowrap}
.memory-pill.none{background:#f1f4f9;color:#68748b}
.memory-pill.done{background:#eaf7f0;color:#2e7d57}
.memory-pill.processing{background:#edf2fd;color:#485f96}
.memory-pill.failed{background:#fff1f2;color:#b4494e}
.companion .journal-page .retry-pill{background:#fff;border-color:#e8b4b8;color:#b4494e;border-radius:999px;padding:4px 12px;font-size:12.5px}
.companion .journal-page .retry-pill:hover{background:#fff1f2;border-color:#d88a90}
</style>
