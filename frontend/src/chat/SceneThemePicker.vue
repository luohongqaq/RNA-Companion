<script setup lang="ts">
import { automaticModes, palettes, type ThemeMode } from './useSceneTheme'

const mode = defineModel<ThemeMode>({ required: true })
</script>

<template>
  <label class="scene-theme-picker">
    <select v-model="mode" aria-label="界面配色">
      <option v-for="name in automaticModes" :key="name">{{ name }}</option>
      <optgroup label="固定皮肤">
        <option v-for="(_, name) in palettes" :key="name">{{ name }}</option>
      </optgroup>
    </select>
  </label>
</template>
