<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { endpoint } from '../api/http'
import { assetPath } from '../api/characterWizard'
import type { Character } from '../contracts/character'
import { useCharacterWizard } from '../composables/useCharacterWizard'
import { trackEdits } from '../composables/unsaved'
import { askConfirm } from '../composables/confirmDialog'
import DraftShelf from './DraftShelf.vue'

const emit = defineEmits<{ back: []; created: [item: Character] }>()
const { steps, step, drafts, draft, current, busy, message, error, review, preview,
  load, open, discard, save, go, upload, remove, commit } = useCharacterWizard(item => emit('created', item))
const lastSaved = ref('')
// 服务器每次保存都返回新的完整草稿，编辑只会修改对象内的字段。
watch(draft, item => { lastSaved.value = JSON.stringify(item) ?? '' }, { flush:'sync' })
trackEdits('角色草稿', () => !!draft.value && JSON.stringify(draft.value) !== lastSaved.value)
const paper = ref<HTMLElement>()
const outfit = ref('')
const pose = ref('')
const selectedFace = ref('')
const scene = ref(0)
const outfitIds = computed(() => Object.keys(draft.value?.outfits ?? {}))
const poseIds = computed(() => {
  const item = draft.value
  return item ? Object.keys(item.poses).filter(id => item.pose_outfits[id] === outfit.value) : []
})
const hasImages = computed(() => draft.value?.expressions.some(item =>
  item.pose_id && poseIds.value.includes(item.pose_id)))
const faces = computed(() => draft.value?.expressions.filter(item => item.pose_id === pose.value) ?? [])
const shown = computed(() => faces.value.find(item => item.asset_id === selectedFace.value) ?? faces.value[0])
const sections = computed(() => step.value?.fields.map(field => field.key.slice('sections.'.length)) ?? [])

onMounted(load)
watch(outfitIds, ids => {
  if (!ids.includes(outfit.value)) outfit.value = ids[0] ?? ''
}, { flush: 'sync' })
watch(poseIds, ids => {
  if (!ids.includes(pose.value)) pose.value = ids[0] ?? ''
}, { flush: 'sync' })
watch([current, error], () => {
  if (paper.value) paper.value.scrollTop = 0
  scene.value = 0
}, { flush: 'post' })

function addOutfit() {
  const id = 'outfit_' + crypto.randomUUID()
  draft.value!.outfits[id] = '新服装 ' + (outfitIds.value.length + 1)
  outfit.value = id
  addPose()
}
async function removeOutfit() {
  const item = draft.value
  if (!item || outfitIds.value.length < 2 || hasImages.value) return
  if (!await askConfirm('移除这套服装及其所有空姿势？', { title: '移除服装', confirmText: '移除', danger: true })) return
  for (const id of poseIds.value) {
    delete item.pose_outfits[id]
    delete item.poses[id]
  }
  delete item.outfits[outfit.value]
}
function addPose() {
  const id = 'pose_' + crypto.randomUUID()
  const name = poseIds.value.length ? '新姿势 ' + (poseIds.value.length + 1) : '正面自然站姿'
  draft.value!.pose_outfits[id] = outfit.value
  draft.value!.poses[id] = name
  pose.value = id
}
function removePose() {
  if (!draft.value || poseIds.value.length < 2 || faces.value.length) return
  const id = pose.value
  delete draft.value.pose_outfits[id]
  delete draft.value.poses[id]
}
async function removeImage(id: string) {
  if (await askConfirm('从草稿中删除这张图片？', { title: '删除图片', confirmText: '删除', danger: true })) void remove(id)
}
async function discardDraft(id: string) {
  if (await askConfirm('删除这份草稿和已上传的图片？', { title: '删除草稿', confirmText: '删除', danger: true })) void discard(id)
}
function locate(id: string) {
  const index = steps.value.findIndex(item => item.id === id)
  if (index >= 0) void go(index)
}
</script>

<template>
  <section class="companion-panel-frame journal-page character-studio" aria-label="创建角色">
    <aside class="character-index journal-scroll">
      <div>
        <button class="link" :disabled="busy" @click="draft ? save(() => emit('back')) : emit('back')">
          ← {{ draft ? '保存并返回角色形象' : '返回角色形象' }}
        </button>
        <h1>创建角色</h1>
      </div>
      <nav class="steps">
        <button v-for="(item,i) in steps" :key="item.id" :disabled="busy || !draft" :aria-pressed="current===i && !!draft" @click="go(i)">
          <span>0{{i+1}}</span>{{ item.title }}
        </button>
      </nav>
      <small class="footnote">切换步骤时自动保存。退出应用前请保存草稿。</small>
    </aside>
    <section class="paper" ref="paper" :aria-busy="busy">
      <p v-if="error" class="warning" role="alert">{{ error }}</p>
      <template v-if="!draft">
        <div class="bar">
          <h1>角色草稿</h1>
          <button v-if="steps.length" class="action" :disabled="busy" @click="open()">＋ 新建草稿</button>
          <button v-else-if="error" @click="load">重试</button>
        </div>
        <p v-if="!drafts.length && !busy" class="note">还没有草稿。从角色名和称呼开始，随时可以回来继续。</p>
        <div class="bar" v-for="item in drafts" :key="item.draft_id">
          <div><h3>{{ item.name || '未命名角色' }}</h3><small>{{ new Date(item.updated_at).toLocaleString() }}</small></div>
          <div class="row"><button :disabled="busy" @click="discardDraft(item.draft_id)">删除草稿</button>
            <button class="action" :disabled="busy" @click="open(item.draft_id)">继续编辑</button></div>
        </div>
      </template>
      <template v-else-if="step">
        <div class="bar">
          <div><span class="journal-kicker">{{ draft.name || '未命名角色' }}　/　{{ current+1 }} · {{ steps.length }}</span><h1>{{ step.title }}</h1></div>
          <div class="row"><small role="status">{{ busy ? '处理中…' : message }}</small>
            <button v-if="step.id!=='review'" :disabled="busy" class="link" @click="save()">保存草稿</button></div>
        </div>
        <fieldset :disabled="busy">
          <template v-if="step.id==='basic'">
            <label>角色名<input v-model="draft.name" maxlength="40" placeholder="给角色起个名字"></label>
            <label>角色怎么称呼你<input v-model="draft.user_appellation" maxlength="20" placeholder="例如，学长"></label>
            <p class="note">称呼预览　{{ draft.user_appellation || '学长' }}，今天也辛苦啦。</p>
          </template>
          <template v-else-if="step.id==='card'">
            <small>{{ step.fields[0]?.hint }}</small>
            <details v-for="(section,i) in sections" :key="section" :open="i===0">
              <summary>{{ section }}　{{ draft.sections[section]?.trim() ? '✓' : '' }}</summary>
              <textarea v-model="draft.sections[section]" :aria-label="section"></textarea>
            </details>
          </template>
          <label v-else-if="step.id==='extra'">{{ step.fields[0].label }}<textarea v-model="draft.extra" rows="10"></textarea><small>{{ step.fields[0].hint }}</small></label>
          <label v-else-if="step.id==='prompt'">说话方式与行为约束<textarea v-model="draft.system_prompt" rows="10"></textarea><small>{{ step.fields[0].hint }}</small></label>
          <template v-else-if="step.id==='images'">
            <div class="block">
              <div class="bar"><h2>背景</h2><small>所有服装共用 · {{ draft.backgrounds.length }} 张</small></div>
              <DraftShelf :draft-id="draft.draft_id" :items="draft.backgrounds" label="背景" :busy="busy"
                @add="files => upload('background',files)" @remove="removeImage" />
            </div>
            <div class="line"></div>
            <div class="block">
              <div class="bar"><h2>服装</h2><button class="link add-outfit" @click="addOutfit">＋ 添加服装</button></div>
              <div class="row" aria-label="选择服装">
                <button v-for="id in outfitIds" :key="id" :aria-pressed="outfit===id" @click="outfit=id">{{ draft.outfits[id] || '未命名服装' }}</button>
              </div>
              <div class="bar">
                <input v-if="outfit" class="poseName outfitName" aria-label="服装名称" v-model="draft.outfits[outfit]" placeholder="服装名称">
                <button v-if="outfitIds.length>1" :disabled="hasImages" @click="removeOutfit">{{ hasImages ? '移除服装前请先删除立绘' : '移除此服装' }}</button>
              </div>
              <small>首套服装为默认服装。每套服装使用第一个姿势的首张立绘作为默认形象。</small>
            </div>
            <div class="line"></div>
            <div class="block">
              <div class="bar"><h2>姿势与表情</h2><button class="link" @click="addPose">＋ 添加姿势</button></div>
              <div class="row">
                <button v-for="id in poseIds" :key="id" :aria-pressed="pose===id" @click="pose=id">{{ draft.poses[id] || '未命名姿势' }}</button>
              </div>
              <div class="bar">
                <input v-if="pose" class="poseName" aria-label="姿势名称" v-model="draft.poses[pose]" placeholder="姿势名称">
                <button v-if="poseIds.length>1" :disabled="!!faces.length" @click="removePose">{{ faces.length ? '移除姿势前请先删除立绘' : '移除此姿势' }}</button>
              </div>
              <small>{{ step.fields[1].hint }} 每张 PNG 最大 20 MB。</small>
              <DraftShelf :key="pose" :draft-id="draft.draft_id" :items="faces" label="表情" :busy="busy"
                @add="files => upload('expression',files,pose)" @remove="removeImage" />
            </div>
          </template>
          <template v-else-if="step.id==='review'">
            <section v-if="review?.issues.length" class="review-checklist" aria-label="待完善项">
              <header class="review-checklist-head">
                <i class="review-dot" aria-hidden="true"></i>
                <strong>还差 {{ review.issues.length }} 项即可创建</strong>
              </header>
              <div v-for="(issue,i) in review.issues" :key="i" class="review-issue-row">
                <div class="review-issue-copy">
                  <p>{{ issue.message }}</p>
                  <small v-if="issue.hint">{{ issue.hint }}</small>
                </div>
                <button class="review-fix-btn" type="button" @click="locate(issue.step)">去修改 →</button>
              </div>
            </section>
            <template v-if="preview">
              <div class="row" aria-label="预览服装"><button v-for="id in outfitIds" :key="id" :aria-pressed="outfit===id" @click="outfit=id">{{ draft.outfits[id] }}</button></div>
              <div class="row"><button v-for="id in poseIds" :key="id" :aria-pressed="pose===id" @click="pose=id">{{ draft.poses[id] }}</button></div>
              <div class="row"><button v-for="item in faces" :key="item.asset_id" :aria-pressed="shown===item" @click="selectedFace=item.asset_id">{{ item.name }}</button></div>
              <div class="row"><button v-for="(item,i) in draft.backgrounds" :key="item.asset_id" :aria-pressed="scene===i" @click="scene=i">{{ item.name }}</button></div>
              <div class="stage review-scene">
                <img v-if="draft.backgrounds[scene]" class="wall" :src="endpoint(assetPath(draft.draft_id,draft.backgrounds[scene].asset_id))" alt="背景">
                <img v-if="shown" class="doll" :src="endpoint(assetPath(draft.draft_id,shown.asset_id))" alt="立绘">
              </div>
              <details><summary>角色卡</summary><pre>{{ preview.card }}</pre></details>
              <details><summary>系统提示词与输出格式</summary><pre>{{ preview.system_prompt }}</pre></details>
            </template>
          </template>
        </fieldset>
        <footer>
          <button :disabled="busy" @click="current ? go(current-1) : save(() => emit('back'))">{{ current ? '上一步' : '保存并返回' }}</button>
          <button v-if="current<steps.length-1" class="action" :disabled="busy" @click="go(current+1)">下一步　→</button>
          <button v-else class="action" :disabled="busy || !preview || !review?.ok" @click="commit">创建角色</button>
        </footer>
      </template>
    </section>
  </section>
</template>
