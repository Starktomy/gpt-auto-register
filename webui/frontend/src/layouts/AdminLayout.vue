<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { storeToRefs } from 'pinia'
import { useThemeStore } from '@/stores/theme'
import { useStatsStore } from '@/stores/stats'
import { useRuntimeStore } from '@/stores/runtime'
import { useFormStore } from '@/stores/form'
import { useProxyStore } from '@/stores/proxy'
import StatusDot from '@/components/StatusDot.vue'

const route = useRoute()
const router = useRouter()
const theme = useThemeStore()
const statsStore = useStatsStore()
const runtime = useRuntimeStore()
const formStore = useFormStore()
const proxyStore = useProxyStore()
const { stats } = storeToRefs(statsStore)
const { banner, sseState } = storeToRefs(runtime)

const collapse = ref(false)
const mobileDrawer = ref(false)
const isMobile = ref(false)

const GROUP_ORDER = ['概览', '注册', '数据', '配置']
const groups = computed(() => {
  const map = {}
  for (const r of router.getRoutes()) {
    if (!r.meta?.title) continue
    const g = r.meta.group || '其他'
    ;(map[g] ||= []).push(r)
  }
  return GROUP_ORDER.filter((g) => map[g]).map((g) => ({ name: g, items: map[g] }))
})

const activeMenu = computed(() => route.path)
const crumb = computed(() => [route.meta.group, route.meta.title].filter(Boolean))

const menuOptions = computed(() =>
  router.getRoutes()
    .filter((r) => r.meta?.title)
    .map((r) => ({ value: r.path, label: `${r.meta.group} / ${r.meta.title}` })),
)
const search = ref('')
function onSearch(path) {
  if (path) router.push(path)
  search.value = ''
}

const statPills = computed(() => [
  { label: '总计', value: stats.value.total, type: 'info' },
  { label: '可用', value: stats.value.available, type: 'success' },
  { label: '进行中', value: stats.value.in_use, type: 'warning' },
  { label: '完成', value: stats.value.done, type: 'primary' },
  { label: '失败', value: stats.value.failed, type: 'danger' },
])

const sseMeta = computed(() => {
  if (sseState.value === 'connected') return { type: 'success', text: '实时已连' }
  if (sseState.value === 'reconnecting') return { type: 'danger', text: '断线重连中' }
  return { type: 'warning', text: '连接中' }
})

function updateViewport() {
  isMobile.value = window.innerWidth < 768
  if (!isMobile.value) mobileDrawer.value = false
}

function toggleNav() {
  if (isMobile.value) mobileDrawer.value = !mobileDrawer.value
  else collapse.value = !collapse.value
}

function onMenuSelect() {
  if (isMobile.value) mobileDrawer.value = false
}

onMounted(async () => {
  updateViewport()
  window.addEventListener('resize', updateViewport)
  // theme.load() 内部会拉取一次 prefs，后续 formStore.load() 自动复用同一份缓存
  await Promise.allSettled([
    theme.load(),
    formStore.load(),
    proxyStore.load(),
  ])
  statsStore.startPolling()
  runtime.connectAutoStream()
})

onUnmounted(() => {
  window.removeEventListener('resize', updateViewport)
  statsStore.stopPolling()
  runtime.disconnectAll()
})
</script>

<template>
  <el-container class="admin">
    <el-aside v-if="!isMobile" :width="collapse ? '64px' : '220px'" class="sidebar">
      <div class="brand" :class="{ mini: collapse }">
        <span class="logo"><el-icon :size="18"><Platform /></el-icon></span>
        <span v-if="!collapse" class="brand-name">Regix</span>
      </div>
      <el-scrollbar>
        <el-menu :default-active="activeMenu" router :collapse="collapse" class="side-menu">
          <el-menu-item-group v-for="grp in groups" :key="grp.name" :title="collapse ? '' : grp.name">
            <el-menu-item v-for="r in grp.items" :key="r.path" :index="r.path">
              <el-icon><component :is="r.meta.icon" /></el-icon>
              <template #title>{{ r.meta.title }}</template>
            </el-menu-item>
          </el-menu-item-group>
        </el-menu>
      </el-scrollbar>
    </el-aside>

    <el-drawer
      v-model="mobileDrawer"
      direction="ltr"
      size="230px"
      :with-header="false"
      class="mobile-nav-drawer"
    >
      <div class="brand">
        <span class="logo"><el-icon :size="18"><Platform /></el-icon></span>
        <span class="brand-name">Regix</span>
      </div>
      <el-scrollbar style="height: calc(100vh - 56px)">
        <el-menu :default-active="activeMenu" router class="side-menu" @select="onMenuSelect">
          <el-menu-item-group v-for="grp in groups" :key="grp.name" :title="grp.name">
            <el-menu-item v-for="r in grp.items" :key="r.path" :index="r.path">
              <el-icon><component :is="r.meta.icon" /></el-icon>
              <template #title>{{ r.meta.title }}</template>
            </el-menu-item>
          </el-menu-item-group>
        </el-menu>
      </el-scrollbar>
    </el-drawer>

    <el-container class="main-shell">
      <el-header class="topbar" height="56px">
        <div class="left">
          <el-button text @click="toggleNav" aria-label="切换导航栏">
            <el-icon :size="18">
              <Menu v-if="isMobile" />
              <Fold v-else-if="!collapse" />
              <Expand v-else />
            </el-icon>
          </el-button>
          <el-breadcrumb separator="/">
            <el-breadcrumb-item v-for="c in crumb" :key="c">{{ c }}</el-breadcrumb-item>
          </el-breadcrumb>
        </div>

        <div class="right">
          <el-select
            v-model="search" filterable clearable placeholder="快速跳转…"
            size="small" class="search-box" @change="onSearch"
          >
            <el-option v-for="o in menuOptions" :key="o.value" :label="o.label" :value="o.value" />
          </el-select>

          <div class="pills">
            <el-tag v-for="p in statPills" :key="p.label" :type="p.type" size="small" effect="plain">
              {{ p.label }} <b>{{ p.value }}</b>
            </el-tag>
          </div>

          <StatusDot :type="sseMeta.type" :text="sseMeta.text" class="sse-pill" />

          <el-tooltip :content="theme.dark ? '切换到浅色模式' : '切换到深色模式'">
            <el-button circle text @click="theme.toggle">
              <el-icon :size="18"><Moon v-if="!theme.dark" /><Sunny v-else /></el-icon>
            </el-button>
          </el-tooltip>
        </div>
      </el-header>

      <el-main class="content">
        <el-alert
          v-if="banner"
          :title="banner"
          type="error"
          show-icon
          class="circuit-banner"
          @close="runtime.dismissBanner"
        />
        <router-view v-slot="{ Component }">
          <keep-alive :max="8">
            <component :is="Component" />
          </keep-alive>
        </router-view>
      </el-main>
    </el-container>
  </el-container>
</template>

<style scoped>
.admin {
  height: 100vh;
  overflow: hidden;
}
.main-shell {
  min-width: 0;
  height: 100vh;
  overflow: hidden;
}
.sidebar {
  background: var(--app-sidebar-bg);
  border-right: 1px solid var(--app-border);
  display: flex;
  flex-direction: column;
  transition: width 0.2s ease;
}
.brand {
  height: 56px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 18px;
  font-size: 16px;
  font-weight: 700;
  letter-spacing: 0.2px;
  color: var(--app-title);
  border-bottom: 1px solid var(--app-border);
  white-space: nowrap;
  overflow: hidden;
}
.brand .logo {
  width: 30px;
  height: 30px;
  border-radius: 7px;
  background: var(--brand);
  color: #fff;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.brand.mini {
  justify-content: center;
  padding: 0;
}
.side-menu {
  border-right: none;
  background: transparent;
}
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: var(--app-header-bg);
  border-bottom: 1px solid var(--app-border);
  padding: 0 16px;
  gap: 12px;
}
.topbar .left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.topbar .right {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-shrink: 0;
}
.search-box {
  width: 170px;
}
.pills {
  display: flex;
  gap: 6px;
}
.pills b {
  color: inherit;
}
.content {
  background: var(--app-content-bg);
  padding: 16px;
  overflow-y: auto;
}
.circuit-banner {
  margin-bottom: 14px;
}

@media (max-width: 1100px) {
  .pills { display: none; }
}
@media (max-width: 768px) {
  .search-box, .sse-pill { display: none; }
  .content { padding: 10px; }
}
</style>

<style>
.mobile-nav-drawer .el-drawer__body {
  padding: 0;
  background: var(--app-sidebar-bg);
}
</style>
