<script setup>
import { computed, onActivated, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { useRouter } from 'vue-router'
import { useStatsStore } from '@/stores/stats'
import { useRuntimeStore } from '@/stores/runtime'
import { useProxyStore } from '@/stores/proxy'
import { listRuns } from '@/api/register'
import { fmtTime } from '@/api/request'
import StatusDot from '@/components/StatusDot.vue'

const router = useRouter()
const { stats } = storeToRefs(useStatsStore())
const { autoStatus } = storeToRefs(useRuntimeStore())
const { stats: proxyStats } = storeToRefs(useProxyStore())
const recentRuns = ref([])

const cards = computed(() => [
  { label: '号池总计', value: stats.value.total, color: 'var(--brand)', icon: 'Files', to: '/pool' },
  { label: '可用 available', value: stats.value.available, color: '#22c55e', icon: 'CircleCheck', to: '/pool' },
  { label: '进行中 in_use', value: stats.value.in_use, color: '#f59e0b', icon: 'Loading', to: '/pool' },
  { label: '已完成 done', value: stats.value.done, color: '#3b82f6', icon: 'Select', to: '/registered' },
  { label: '失败 failed', value: stats.value.failed, color: '#ef4444', icon: 'CircleClose', to: '/pool' },
  { label: '可用代理', value: `${proxyStats.value.available}/${proxyStats.value.total}`, color: '#8b5cf6', icon: 'Connection', to: '/proxy' },
])

const autoStateLabel = computed(() => ({
  stopped: '未运行', running: '运行中', paused: '已暂停',
}[autoStatus.value.state] || autoStatus.value.state))
const autoStateType = computed(() => ({
  stopped: 'info', running: 'success', paused: 'warning',
}[autoStatus.value.state] || 'info'))

const RUN_STATUS = { done: 'primary', failed: 'danger', running: 'warning' }

async function loadRecent() {
  try {
    const { items } = await listRuns({ limit: 8 })
    recentRuns.value = items || []
  } catch (_) {}
}

onActivated(loadRecent)
</script>

<template>
  <div class="page">
    <el-row :gutter="16">
      <el-col
        v-for="c in cards"
        :key="c.label"
        :xs="12"
        :sm="8"
        :md="4"
        style="margin-bottom: 16px"
      >
        <el-card class="stat-card" shadow="hover" style="cursor: pointer" @click="router.push(c.to)">
          <div style="display: flex; align-items: center; justify-content: space-between">
            <div>
              <div class="stat-value" :style="{ color: c.color }">{{ c.value }}</div>
              <div class="stat-label">{{ c.label }}</div>
            </div>
            <el-icon :size="28" :style="{ color: c.color, opacity: 0.45 }">
              <component :is="c.icon" />
            </el-icon>
          </div>
        </el-card>
      </el-col>
    </el-row>

    <el-row :gutter="16">
      <el-col :md="12" style="margin-bottom: 16px">
        <el-card shadow="never">
          <template #header>
            <div class="page-toolbar">
              <span class="section-title" style="margin: 0">自动跑号状态</span>
              <el-button type="primary" size="small" @click="router.push('/auto')">进入控制台</el-button>
            </div>
          </template>
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="状态">
              <StatusDot :type="autoStateType" :text="autoStateLabel" />
            </el-descriptions-item>
            <el-descriptions-item label="并发">{{ autoStatus.concurrency || 1 }}</el-descriptions-item>
            <el-descriptions-item label="成功">
              <b style="color: var(--el-color-success)">{{ autoStatus.registered_ok || 0 }}</b>
              <span v-if="autoStatus.target_count"> / {{ autoStatus.target_count }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="失败">
              <b style="color: var(--el-color-danger)">{{ autoStatus.registered_fail || 0 }}</b>
            </el-descriptions-item>
          </el-descriptions>
          <p v-if="autoStatus.last_message" class="hint" style="margin: 10px 0 0">
            {{ autoStatus.last_message }}
          </p>
        </el-card>
      </el-col>

      <el-col :md="12" style="margin-bottom: 16px">
        <el-card shadow="never">
          <template #header><span class="section-title" style="margin: 0">快捷操作</span></template>
          <el-space wrap>
            <el-button type="primary" plain @click="router.push('/register')"><el-icon><VideoPlay /></el-icon>单次注册</el-button>
            <el-button @click="router.push('/auto')"><el-icon><MagicStick /></el-icon>全自动批量</el-button>
            <el-button @click="router.push('/import')"><el-icon><Upload /></el-icon>导入邮箱</el-button>
            <el-button @click="router.push('/pool')"><el-icon><Files /></el-icon>邮箱列表</el-button>
            <el-button @click="router.push('/registered')"><el-icon><CircleCheck /></el-icon>注册结果</el-button>
            <el-button @click="router.push('/proxy')"><el-icon><Connection /></el-icon>代理池</el-button>
          </el-space>
        </el-card>
      </el-col>
    </el-row>

    <el-card shadow="never">
      <template #header>
        <div class="page-toolbar">
          <span class="section-title" style="margin: 0">最近运行记录</span>
          <el-button size="small" text type="primary" @click="router.push('/runs')">查看全部</el-button>
        </div>
      </template>
      <el-table :data="recentRuns" size="small" stripe>
        <el-table-column prop="run_id" label="run_id" width="140">
          <template #default="{ row }"><span class="mono">{{ row.run_id }}</span></template>
        </el-table-column>
        <el-table-column prop="email" label="邮箱" min-width="200" show-overflow-tooltip />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <StatusDot :type="RUN_STATUS[row.status] || 'info'" :text="row.status" />
          </template>
        </el-table-column>
        <el-table-column label="开始时间" width="170">
          <template #default="{ row }">{{ fmtTime(row.started_at) }}</template>
        </el-table-column>
        <el-table-column prop="error" label="错误" min-width="200" show-overflow-tooltip />
        <template #empty>
          <el-empty description="暂无运行记录" :image-size="60" />
        </template>
      </el-table>
    </el-card>
  </div>
</template>
