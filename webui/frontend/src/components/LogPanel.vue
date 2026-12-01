<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useRuntimeStore } from '@/stores/runtime'

const runtime = useRuntimeStore()
const { logs, logSeq } = storeToRefs(runtime)

const boxRef = ref(null)
const keyword = ref('')
const levelFilter = ref('all')
const autoFollow = ref(true)

const filteredLogs = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  const lv = levelFilter.value
  return logs.value.filter((l) => {
    if (lv !== 'all' && l.kind !== lv) return false
    if (kw && !l.text.toLowerCase().includes(kw)) return false
    return true
  })
})

function onScroll() {
  const el = boxRef.value
  if (!el) return
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 36
  autoFollow.value = nearBottom
}

async function scrollToBottom() {
  autoFollow.value = true
  await nextTick()
  const el = boxRef.value
  if (el) el.scrollTop = el.scrollHeight
}

watch(logSeq, async () => {
  if (!autoFollow.value) return
  await nextTick()
  const el = boxRef.value
  if (el) el.scrollTop = el.scrollHeight
})
</script>

<template>
  <div class="log-wrap">
    <div class="log-head">
      <div class="log-head-left">
        <span class="section-title" style="margin: 0">实时日志</span>
        <span class="hint">({{ filteredLogs.length }} / {{ logs.length }})</span>
      </div>
      <div class="log-head-right">
        <el-input
          v-model="keyword"
          size="small"
          clearable
          placeholder="过滤日志…"
          style="width: 150px"
        />
        <el-select v-model="levelFilter" size="small" style="width: 96px">
          <el-option label="全部级别" value="all" />
          <el-option label="成功" value="ok" />
          <el-option label="事件" value="evt" />
          <el-option label="警告" value="warn" />
          <el-option label="错误" value="err" />
        </el-select>
        <el-button v-if="!autoFollow" size="small" type="primary" text @click="scrollToBottom">
          回到底部
        </el-button>
        <el-button size="small" text @click="runtime.clearLogs">清空</el-button>
      </div>
    </div>
    <div ref="boxRef" class="log-box" @scroll.passive="onScroll">
      <div v-for="l in filteredLogs" :key="l.id" class="line" :class="l.kind">{{ l.text }}</div>
      <div v-if="!filteredLogs.length" class="line" style="color: #8a94a6">
        {{ logs.length ? '没有匹配过滤条件的日志' : '等待日志输出…' }}
      </div>
    </div>
  </div>
</template>

<style scoped>
.log-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.log-head-left,
.log-head-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
</style>
