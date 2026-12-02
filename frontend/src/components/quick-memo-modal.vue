<script setup>
import { ref, watch, nextTick } from 'vue'
import { createMemo } from '@/api/content'
import { useToast } from '@/composables/useToast'

const props = defineProps({ visible: Boolean })
const emit = defineEmits(['close', 'created'])
const toast = useToast()

const text = ref('')
const tagsInput = ref('')
const isLead = ref(false)
const saving = ref(false)
const inputRef = ref(null)

watch(() => props.visible, async (v) => {
  if (v) {
    await nextTick()
    inputRef.value?.focus()
  }
})

async function submit() {
  const content = text.value.trim()
  if (!content || saving.value) return
  saving.value = true
  try {
    const tags = tagsInput.value.split(/[,，\s]+/).map(t => t.trim()).filter(Boolean)
    const res = await createMemo({ content, tags, is_lead: isLead.value })
    if (res.code === 0) {
      toast.success('备忘已记录')
      emit('created', res.data)
      text.value = ''
      tagsInput.value = ''
      isLead.value = false
      emit('close')
    } else {
      toast.error(res.message || '记录失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    saving.value = false
  }
}

function onKeydown(e) {
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
    e.preventDefault()
    submit()
  } else if (e.key === 'Escape') {
    emit('close')
  }
}
</script>

<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition-opacity duration-200" enter-from-class="opacity-0"
      leave-active-class="transition-opacity duration-150" leave-to-class="opacity-0"
    >
      <div v-if="visible" class="fixed inset-0 z-50 flex items-start justify-center bg-slate-900/30 backdrop-blur-sm pt-[12vh] px-4" @click.self="emit('close')">
        <div class="w-full max-w-lg bg-white rounded-2xl shadow-xl border border-slate-100 overflow-hidden" @keydown="onKeydown">
          <div class="px-5 pt-4 pb-2 flex items-center justify-between">
            <h3 class="text-sm font-semibold text-slate-800">记一条备忘</h3>
            <span class="text-[11px] text-slate-400">⌘/Ctrl + Enter 保存</span>
          </div>
          <div class="px-5">
            <textarea
              ref="inputRef"
              v-model="text"
              rows="5"
              placeholder="想法、待查的线索、一句话判断……第一行将作为标题"
              class="w-full resize-none rounded-xl border border-slate-200 px-3 py-2.5 text-sm text-slate-700 leading-relaxed focus:outline-none focus:ring-2 focus:ring-indigo-200 focus:border-indigo-300"
            />
            <div class="mt-2 flex items-center gap-3">
              <input
                v-model="tagsInput"
                placeholder="标签（逗号或空格分隔）"
                class="flex-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-indigo-200"
              />
              <label class="flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer select-none">
                <input v-model="isLead" type="checkbox" class="rounded border-slate-300 text-violet-600 focus:ring-violet-300" />
                打线索
              </label>
            </div>
          </div>
          <div class="px-5 py-4 flex justify-end gap-2">
            <button class="px-3 py-1.5 text-xs rounded-lg text-slate-500 hover:bg-slate-100 transition-all duration-200" @click="emit('close')">取消</button>
            <button
              class="px-4 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200 disabled:opacity-40"
              :disabled="!text.trim() || saving"
              @click="submit"
            >{{ saving ? '保存中…' : '保存' }}</button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
