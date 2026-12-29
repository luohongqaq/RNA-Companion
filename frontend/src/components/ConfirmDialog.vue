<script setup lang="ts">
import { onMounted, onUnmounted } from 'vue'
import { confirmState, resolveConfirm } from '../composables/confirmDialog'

function onKeydown(event: KeyboardEvent) {
  if (!confirmState.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    resolveConfirm(false)
  } else if (event.key === 'Enter') {
    event.preventDefault()
    resolveConfirm(true)
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <Teleport to="body">
    <div v-if="confirmState.open" class="rna-confirm-backdrop" role="presentation" @click.self="resolveConfirm(false)">
      <div class="rna-confirm-dialog" role="alertdialog" aria-modal="true" :aria-label="confirmState.title">
        <h2>{{ confirmState.title }}</h2>
        <p>{{ confirmState.message }}</p>
        <div class="rna-confirm-actions">
          <button type="button" class="rna-confirm-cancel" @click="resolveConfirm(false)">
            {{ confirmState.cancelText }}
          </button>
          <button
            type="button"
            class="rna-confirm-ok"
            :class="{ danger: confirmState.danger }"
            @click="resolveConfirm(true)"
          >
            {{ confirmState.confirmText }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.rna-confirm-backdrop {
  position: fixed;
  inset: 0;
  z-index: 300;
  display: grid;
  place-items: center;
  padding: 20px;
  background: rgba(24, 28, 46, 0.34);
  backdrop-filter: blur(5px);
  -webkit-backdrop-filter: blur(5px);
}
.rna-confirm-dialog {
  width: min(380px, calc(100vw - 40px));
  padding: 24px 26px 22px;
  border: 1px solid rgba(255, 255, 255, 0.92);
  border-radius: 16px;
  color: #303952;
  background:
    radial-gradient(ellipse at 92% 0%, rgba(249, 212, 230, 0.32), transparent 55%),
    rgba(255, 255, 255, 0.97);
  box-shadow: 0 20px 52px rgba(32, 38, 66, 0.2);
  font-family: "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif;
}
.rna-confirm-dialog h2 {
  margin: 0 0 8px;
  font-size: 16.5px;
  font-weight: 600;
  color: #26304a;
}
.rna-confirm-dialog p {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: #5e6a84;
}
.rna-confirm-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 22px;
}
.rna-confirm-actions button {
  height: 36px;
  padding: 0 16px;
  border-radius: 9px;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  transition: background 0.16s ease, border-color 0.16s ease;
}
.rna-confirm-cancel {
  border: 1px solid #d6dfef;
  background: #f6f8fd;
  color: #465371;
}
.rna-confirm-cancel:hover {
  background: #ebeff9;
  border-color: #c2cee6;
}
.rna-confirm-ok {
  border: 0;
  background: #4f67a3;
  color: #fff;
  font-weight: 500;
}
.rna-confirm-ok:hover {
  background: #415892;
}
.rna-confirm-ok.danger {
  background: #b94a53;
}
.rna-confirm-ok.danger:hover {
  background: #a33d46;
}
</style>
