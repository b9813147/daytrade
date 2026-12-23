<template>
  <div v-if="open" class="mask" @click.self="$emit('cancel')">
    <div class="dialog" role="dialog" aria-modal="true">
      <h3>{{ title }}</h3>
      <p class="muted">{{ message }}</p>
      <slot />
      <input v-if="needTotp" v-model="code" inputmode="numeric" maxlength="6" placeholder="6 位數二次驗證碼"
             autocomplete="one-time-code" />
      <p v-if="error" class="error">{{ error }}</p>
      <div class="actions">
        <button class="btn" @click="$emit('cancel')">取消</button>
        <button class="btn" :class="danger ? 'danger' : 'primary'" :disabled="busy || (needTotp && code.length < 6)"
                @click="$emit('confirm', code)">
          {{ busy ? '處理中…' : confirmText }}
        </button>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, watch } from 'vue'

const props = defineProps({
  open: Boolean, title: String, message: String, confirmText: { type: String, default: '確認' },
  danger: Boolean, needTotp: Boolean, busy: Boolean, error: String,
})
defineEmits(['confirm', 'cancel'])
const code = ref('')
watch(() => props.open, () => { code.value = '' })
</script>

<style scoped>
.mask { position: fixed; inset: 0; z-index: 100; background: rgba(0,0,0,.7); display: flex; align-items: flex-end;
  justify-content: center; padding: 16px; }
.dialog { width: 100%; max-width: 420px; background: var(--panel); border: 1px solid var(--line);
  border-radius: 18px; padding: 18px; margin-bottom: env(safe-area-inset-bottom); }
h3 { margin: 0 0 6px; }
p { margin: 0 0 12px; line-height: 1.5; }
.dialog :deep(input) { margin-bottom: 10px; }
.actions { display: flex; gap: 10px; justify-content: flex-end; margin-top: 12px; }
</style>
