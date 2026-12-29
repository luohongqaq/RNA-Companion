<script setup lang="ts">
import { ref } from 'vue'
import { assetPath } from '../api/characterWizard'
import { endpoint } from '../api/http'
import type { DraftAsset } from '../contracts/characterWizard'

defineProps<{ draftId: string; items: DraftAsset[]; label: string; busy: boolean }>()
const emit = defineEmits<{ add: [files: File[]]; remove: [id: string] }>()
const picker = ref<HTMLInputElement>()
const over = ref(false)
function choose() {
  const input = picker.value!
  if (input.files?.length) emit('add', Array.from(input.files))
  input.value = ''
}
function drop(event: DragEvent) {
  over.value = false
  if (event.dataTransfer?.files.length) emit('add', Array.from(event.dataTransfer.files))
}
</script>

<template>
  <div class="shelf">
    <div class="thumb" v-for="item in items" :key="item.asset_id">
      <img :src="endpoint(assetPath(draftId,item.asset_id))" :alt="item.name">
      <button class="remove" :disabled="busy" :aria-label="'移除'+item.name" @click="emit('remove',item.asset_id)">×</button>
      <input v-model="item.name" :disabled="busy" :aria-label="label+'名称'" :placeholder="label+'名称'">
    </div>
    <button class="drop" :disabled="busy" :class="{over}" @click="picker?.click()"
      @dragover.prevent="over=true" @dragleave="over=false" @drop.prevent="drop">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 12V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h7M3 17l6-6 4 4 3-3 3 3M19 15v7m-3.5-3.5h7"/><circle cx="14" cy="8" r="1.5"/></svg>
      添加{{ label }}<small>点击或拖入 PNG</small>
    </button>
    <input ref="picker" hidden type="file" multiple accept="image/png" @change="choose">
  </div>
</template>
