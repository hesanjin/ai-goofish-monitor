<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  AlertTriangle,
  Clock,
  ExternalLink,
  Eye,
  Play,
  Plus,
  RefreshCw,
  ShieldAlert,
  Target,
  Trash2,
  TrendingDown,
  TrendingUp,
} from 'lucide-vue-next'
import {
  deleteArbitrageKeyword,
  getArbitrageDetail,
  getArbitrageLeaderboard,
  promoteArbitrageKeyword,
  seedArbitrageKeywords,
  triggerArbitrageSampleOnce,
  type ArbitrageDetail,
  type ArbitrageLeaderboardResponse,
  type ArbitrageLeaderboardRow,
} from '@/api/arbitrage'
import { listAccounts, type AccountItem } from '@/api/accounts'
import { useWebSocket } from '@/composables/useWebSocket'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toast'

const AUTO_ACCOUNT_VALUE = '__auto__'

const { on } = useWebSocket()

const isLoading = ref(false)
const error = ref<string | null>(null)
const leaderboard = ref<ArbitrageLeaderboardResponse | null>(null)
const accounts = ref<AccountItem[]>([])

// 可动态调整的比价核算参数（shadcn Input 不支持 v-model.number 修饰符，统一按 string | number 绑定并显式解析）
const marginPercent = ref<number | string>(18)
const frictionFee = ref<number | string>(30)
const windowDays = ref<number | string>(3)

// 防并发请求乱序覆盖的递增序号
let leaderboardRequestSeq = 0
let detailRequestSeq = 0

// 行级防重入状态
const samplingKeyword = ref<string | null>(null)
const isSeeding = ref(false)
const isPromoting = ref(false)
const isDeleting = ref(false)

// 添加选品词弹窗
const isSeedDialogOpen = ref(false)
const seedKeywordsText = ref('')
const seedMaxPages = ref<number | string>(2)
const seedAccount = ref<string>(AUTO_ACCOUNT_VALUE)
const seedUpdateExisting = ref(false)

// 诊断明细弹窗（双 Tab）
const isDetailDialogOpen = ref(false)
const isDetailLoading = ref(false)
const detailKeyword = ref('')
const detailData = ref<ArbitrageDetail | null>(null)
const detailTab = ref<'valid' | 'rejected'>('valid')

// 转蹲货弹窗
const isPromoteDialogOpen = ref(false)
const promoteTarget = ref<ArbitrageLeaderboardRow | null>(null)
const promoteIntervalMinutes = ref<number | string>(20)
const promoteAccount = ref<string>(AUTO_ACCOUNT_VALUE)
const promoteForceConfirmed = ref(false)

// 移除确认弹窗
const isDeleteDialogOpen = ref(false)
const deleteTarget = ref<ArbitrageLeaderboardRow | null>(null)

const items = computed(() => leaderboard.value?.items ?? [])
const urgentDrops = computed(() => leaderboard.value?.urgent_drops ?? [])
const anyTaskRunning = computed(() => leaderboard.value?.any_task_running ?? false)
const runningTaskNames = computed(() => leaderboard.value?.running_task_names ?? [])
const cliLockActive = computed(() => leaderboard.value?.cli_lock_active ?? false)

const goCount = computed(() => items.value.filter((item) => item.verdict === 'GO').length)
const snipingCount = computed(() => items.value.filter((item) => item.snipe_task_id !== null).length)

function parseOptionalNumber(raw: number | string): number | null {
  if (typeof raw === 'number') {
    return Number.isFinite(raw) ? raw : null
  }
  const text = String(raw).trim()
  if (!text) return null
  const num = Number(text)
  return Number.isFinite(num) ? num : null
}

const normalizedMargin = computed(() => {
  const num = parseOptionalNumber(marginPercent.value)
  if (num === null) return 0.18
  return Math.max(0, Math.min(0.85, num / 100))
})

const normalizedFee = computed(() => {
  const num = parseOptionalNumber(frictionFee.value)
  if (num === null || num < 0) return 30
  return num
})

const normalizedWindowDays = computed(() => {
  const num = parseOptionalNumber(windowDays.value)
  if (num === null || Math.round(num) < 1) return 3
  return Math.min(90, Math.round(num))
})

function buildQueryParams() {
  return {
    window_days: normalizedWindowDays.value,
    margin: Number(normalizedMargin.value.toFixed(4)),
    fee: normalizedFee.value,
  }
}

function getDefaultAccountSelection(preferred?: string | null): string {
  if (preferred && accounts.value.some((acc) => acc.path === preferred)) {
    return preferred
  }
  if (accounts.value.length === 1 && accounts.value[0]) {
    return accounts.value[0].path
  }
  return AUTO_ACCOUNT_VALUE
}

function inferSnipeIntervalMinutes(cron: string | null | undefined): number {
  if (!cron) return 20
  const minuteField = cron.trim().split(/\s+/)[0] || ''
  if (minuteField.startsWith('*/')) {
    const step = Number(minuteField.slice(2))
    if (Number.isInteger(step) && step >= 15 && step <= 60) return step
  }
  const parts = minuteField
    .split(',')
    .map((part) => Number(part))
    .filter((n) => Number.isInteger(n) && n >= 0 && n < 60)
  if (parts.length >= 2) {
    const step = parts[1]! - parts[0]!
    if (step >= 15 && step <= 60) return step
  }
  if (parts.length === 1) {
    return 60
  }
  return 20
}

function isSafeExternalLink(url: string | null | undefined): boolean {
  return Boolean(url && /^https?:\/\//i.test(url.trim()))
}

async function fetchAccounts() {
  try {
    accounts.value = await listAccounts()
  } catch (e) {
    console.error('加载账号列表失败:', e)
  }
}

async function fetchLeaderboard(options?: { silent?: boolean }) {
  const seq = ++leaderboardRequestSeq
  if (!options?.silent) {
    isLoading.value = true
  }
  error.value = null
  try {
    const data = await getArbitrageLeaderboard(buildQueryParams())
    if (seq !== leaderboardRequestSeq) return
    leaderboard.value = data
  } catch (e) {
    if (seq !== leaderboardRequestSeq) return
    error.value = (e as Error).message || '加载选品比价榜失败'
  } finally {
    if (seq === leaderboardRequestSeq) {
      isLoading.value = false
    }
  }
}

async function openSeedDialog() {
  if (accounts.value.length === 0) {
    await fetchAccounts()
  }
  seedKeywordsText.value = ''
  seedMaxPages.value = 2
  seedUpdateExisting.value = false
  seedAccount.value = getDefaultAccountSelection()
  isSeedDialogOpen.value = true
}

function parseKeywordsInput(raw: string): string[] {
  return raw
    .split(/[\n,，]+/)
    .map((item) => item.trim())
    .filter(Boolean)
}

async function handleSeedSubmit() {
  const keywords = parseKeywordsInput(seedKeywordsText.value)
  if (keywords.length === 0) {
    toast({
      title: '请输入至少一个选品关键词',
      description: '建议使用精确单规格词，例如「iphone se3 128g」。',
      variant: 'destructive',
    })
    return
  }

  const parsedPages = parseOptionalNumber(seedMaxPages.value)
  const pages = parsedPages === null ? NaN : Math.round(parsedPages)
  if (!Number.isFinite(pages) || pages < 1 || pages > 5) {
    toast({
      title: '采样页数超出护号安全范围',
      description: '请控制在 1~5 页之间（默认 2 页）。',
      variant: 'destructive',
    })
    return
  }

  isSeeding.value = true
  try {
    const result = await seedArbitrageKeywords({
      keywords,
      max_pages: pages,
      account_state_file: seedAccount.value === AUTO_ACCOUNT_VALUE ? null : seedAccount.value,
      update: seedUpdateExisting.value,
    })
    toast({ title: result.message })
    isSeedDialogOpen.value = false
    await fetchLeaderboard()
  } catch (e) {
    toast({
      title: '添加选品词失败',
      description: (e as Error).message,
      variant: 'destructive',
    })
  } finally {
    isSeeding.value = false
  }
}

function canSampleRow(row: ArbitrageLeaderboardRow): boolean {
  if (row.sampling_task_id === null || !row.sampling_task_enabled) return false
  if (anyTaskRunning.value || row.is_sampling_running) return false
  if (row.cooldown_remaining_minutes > 0) return false
  if (samplingKeyword.value !== null) return false
  return true
}

function canDeleteRow(row: ArbitrageLeaderboardRow): boolean {
  return !(row.sampling_task_id === null && row.snipe_task_id !== null)
}

function getSampleButtonLabel(row: ArbitrageLeaderboardRow): string {
  if (row.is_sampling_running || samplingKeyword.value === row.keyword) {
    return '采样中...'
  }
  if (row.cooldown_remaining_minutes > 0) {
    return `冷却 ${row.cooldown_remaining_minutes}m`
  }
  if (row.sampling_task_id === null) {
    return '无采样任务'
  }
  if (!row.sampling_task_enabled) {
    return '已停用'
  }
  return '采样一次'
}

async function handleSampleOnce(row: ArbitrageLeaderboardRow) {
  if (!canSampleRow(row)) return
  samplingKeyword.value = row.keyword
  try {
    const res = await triggerArbitrageSampleOnce(row.keyword)
    toast({
      title: '已启动真人节奏行情采样',
      description: res.message,
    })
    await fetchLeaderboard({ silent: true })
  } catch (e) {
    toast({
      title: '无法启动采样',
      description: (e as Error).message,
      variant: 'destructive',
    })
    await fetchLeaderboard({ silent: true })
  } finally {
    samplingKeyword.value = null
  }
}

async function openDetailDialog(row: ArbitrageLeaderboardRow) {
  const seq = ++detailRequestSeq
  detailKeyword.value = row.keyword
  detailData.value = null
  detailTab.value = 'valid'
  isDetailDialogOpen.value = true
  isDetailLoading.value = true
  try {
    const data = await getArbitrageDetail(row.keyword, buildQueryParams())
    if (seq !== detailRequestSeq) return
    detailData.value = data
  } catch (e) {
    if (seq !== detailRequestSeq) return
    toast({
      title: '加载诊断明细失败',
      description: (e as Error).message,
      variant: 'destructive',
    })
    isDetailDialogOpen.value = false
  } finally {
    if (seq === detailRequestSeq) {
      isDetailLoading.value = false
    }
  }
}

function canOpenPromote(row: ArbitrageLeaderboardRow): boolean {
  return row.recommended_max_price !== null && row.recommended_min_price !== null
}

function hasPriceDrift(row: ArbitrageLeaderboardRow): boolean {
  if (row.snipe_task_id === null || row.recommended_max_price === null) return false
  const currentMax = Number(row.snipe_max_price)
  if (!Number.isFinite(currentMax)) return false
  return currentMax !== row.recommended_max_price
}

async function openPromoteDialog(row: ArbitrageLeaderboardRow) {
  if (!canOpenPromote(row)) {
    toast({
      title: '暂无可用价格分位',
      description: '请先执行一次行情采样，获取有效价格样本后再转蹲货。',
      variant: 'destructive',
    })
    return
  }
  if (accounts.value.length === 0) {
    await fetchAccounts()
  }
  promoteTarget.value = row
  promoteIntervalMinutes.value = inferSnipeIntervalMinutes(row.snipe_cron)
  promoteAccount.value = getDefaultAccountSelection(
    row.snipe_account_state_file ?? row.sampling_account_state_file,
  )
  promoteForceConfirmed.value = false
  isPromoteDialogOpen.value = true
}

const promoteNeedsForceConfirm = computed(() => {
  return Boolean(promoteTarget.value && promoteTarget.value.verdict !== 'GO')
})

const canConfirmPromote = computed(() => {
  if (!promoteTarget.value || isPromoting.value) return false
  if (promoteNeedsForceConfirm.value && !promoteForceConfirmed.value) return false
  return true
})

async function handlePromoteSubmit() {
  if (!promoteTarget.value || !canConfirmPromote.value) return
  const parsedInterval = parseOptionalNumber(promoteIntervalMinutes.value)
  const interval = parsedInterval === null ? NaN : Math.round(parsedInterval)
  if (!Number.isFinite(interval) || interval < 15 || interval > 60) {
    toast({
      title: '轮询间隔超出安全范围',
      description: '出于闲鱼护号保护，轮询间隔必须在 15~60 分钟之间。',
      variant: 'destructive',
    })
    return
  }

  isPromoting.value = true
  try {
    const res = await promoteArbitrageKeyword({
      keyword: promoteTarget.value.keyword,
      interval_minutes: interval,
      account_state_file:
        promoteAccount.value === AUTO_ACCOUNT_VALUE ? '' : promoteAccount.value,
      force: promoteNeedsForceConfirm.value ? promoteForceConfirmed.value : false,
      ...buildQueryParams(),
    })
    toast({
      title: res.action === 'created' ? '已建立蹲货狙击任务' : '已更新蹲货狙击基准',
      description: res.message,
    })
    isPromoteDialogOpen.value = false
    await fetchLeaderboard()
  } catch (e) {
    toast({
      title: '转蹲货失败',
      description: (e as Error).message,
      variant: 'destructive',
    })
  } finally {
    isPromoting.value = false
  }
}

function openDeleteDialog(row: ArbitrageLeaderboardRow) {
  if (!canDeleteRow(row)) return
  deleteTarget.value = row
  isDeleteDialogOpen.value = true
}

async function handleConfirmDelete() {
  if (!deleteTarget.value) return
  isDeleting.value = true
  try {
    const res = await deleteArbitrageKeyword(deleteTarget.value.keyword)
    toast({ title: res.message })
    isDeleteDialogOpen.value = false
    deleteTarget.value = null
    await fetchLeaderboard()
  } catch (e) {
    toast({
      title: '移除选品词失败',
      description: (e as Error).message,
      variant: 'destructive',
    })
  } finally {
    isDeleting.value = false
  }
}

function formatPrice(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—'
  return `¥${Math.round(val)}`
}

function formatPercent(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—'
  return `${Math.round(val * 100)}%`
}

function formatSnapshotTime(val: string | null | undefined): string {
  if (!val) return '未采样'
  return val.replace('T', ' ').slice(0, 16)
}

function verdictBadgeClass(verdict: string): string {
  switch (verdict) {
    case 'GO':
      return 'border-emerald-200 bg-emerald-50 text-emerald-700'
    case 'WATCH':
      return 'border-amber-200 bg-amber-50 text-amber-700'
    case 'MIXED_SKU':
      return 'border-orange-200 bg-orange-50 text-orange-700'
    case 'SKIP':
      return 'border-rose-200 bg-rose-50 text-rose-700'
    default:
      return 'border-slate-200 bg-slate-50 text-slate-600'
  }
}

function verdictLabel(verdict: string): string {
  switch (verdict) {
    case 'GO':
      return '🟢 GO 推荐'
    case 'WATCH':
      return '🟡 WATCH 观察'
    case 'MIXED_SKU':
      return '⚠️ MIXED 混杂'
    case 'SKIP':
      return '🔴 SKIP 跳过'
    default:
      return verdict
  }
}

// 实时响应后端任务状态变化与 WebSocket 重连
on('task_status_changed', () => {
  fetchLeaderboard({ silent: true })
})

on('tasks_updated', () => {
  fetchLeaderboard({ silent: true })
})

on('connected', () => {
  fetchLeaderboard({ silent: true })
})

let cooldownTicker: number | null = null

onMounted(async () => {
  await Promise.all([fetchAccounts(), fetchLeaderboard()])
  cooldownTicker = window.setInterval(() => {
    const hasCooldown = items.value.some((item) => item.cooldown_remaining_minutes > 0)
    if (hasCooldown || anyTaskRunning.value) {
      fetchLeaderboard({ silent: true })
    }
  }, 60_000)
})

onUnmounted(() => {
  if (cooldownTicker !== null) {
    window.clearInterval(cooldownTicker)
  }
})
</script>

<template>
  <div class="space-y-6">
    <!-- 顶部标题与主操作 -->
    <div class="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
      <div>
        <h1 class="flex items-center gap-2 text-2xl font-bold text-slate-900">
          <TrendingUp class="h-6 w-6 text-primary" />
          <span>选品比价工作台</span>
        </h1>
        <p class="mt-1 text-sm text-slate-500">
          加选品词 → 真人节奏全市场采样 → 自动去噪算 P40 快出锚点 → 一键转错峰蹲货
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button variant="outline" :disabled="isLoading" @click="fetchLeaderboard()">
          <RefreshCw class="mr-2 h-4 w-4" :class="{ 'animate-spin': isLoading }" />
          刷新比价
        </Button>
        <Button @click="openSeedDialog">
          <Plus class="mr-2 h-4 w-4" />
          添加选品词
        </Button>
      </div>
    </div>

    <!-- 全局护号运行状态提示 -->
    <div
      v-if="anyTaskRunning"
      class="flex items-start gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800"
      role="status"
    >
      <ShieldAlert class="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
      <div>
        <p class="font-semibold">护号并发锁已生效：当前有爬虫任务运行中，已锁定所有「采样一次」按钮</p>
        <p class="mt-0.5 text-xs text-amber-700">
          <span v-if="cliLockActive">检测到终端 CLI 正在采样；</span>
          <span v-if="runningTaskNames.length > 0">运行中任务：{{ runningTaskNames.join('、') }}。</span>
          <span>任务结束后页面将自动解锁并刷新行情。</span>
        </p>
      </div>
    </div>

    <!-- 错误提示 -->
    <div
      v-if="error"
      class="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700"
      role="alert"
    >
      {{ error }}
    </div>

    <!-- 概览统计卡片 -->
    <div class="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
      <Card>
        <CardHeader class="pb-2">
          <CardDescription>监控候选词</CardDescription>
          <CardTitle class="text-2xl">{{ items.length }}</CardTitle>
        </CardHeader>
        <CardContent class="text-xs text-slate-500">
          含已建采样任务与历史快照词
        </CardContent>
      </Card>
      <Card>
        <CardHeader class="pb-2">
          <CardDescription>🟢 GO 达标可蹲</CardDescription>
          <CardTitle class="text-2xl text-emerald-600">{{ goCount }}</CardTitle>
        </CardHeader>
        <CardContent class="text-xs text-slate-500">
          满足样本量、离散度、散户比与净利门槛
        </CardContent>
      </Card>
      <Card>
        <CardHeader class="pb-2">
          <CardDescription>已建立蹲货任务</CardDescription>
          <CardTitle class="text-2xl text-blue-600">{{ snipingCount }}</CardTitle>
        </CardHeader>
        <CardContent class="text-xs text-slate-500">
          可在「任务管理」独立启停与调整
        </CardContent>
      </Card>
      <Card>
        <CardHeader class="pb-2">
          <CardDescription>急出主动降价单</CardDescription>
          <CardTitle class="text-2xl text-amber-600">{{ urgentDrops.length }}</CardTitle>
        </CardHeader>
        <CardContent class="text-xs text-slate-500">
          跨轮采样识别的个人主动降价标的
        </CardContent>
      </Card>
    </div>

    <!-- 动态核算参数栏 -->
    <Card>
      <CardContent class="pt-5">
        <div class="flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
          <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div class="space-y-1.5">
              <Label for="arb-margin">目标毛利率 (%)</Label>
              <Input
                id="arb-margin"
                v-model="marginPercent"
                type="number"
                min="0"
                max="85"
                step="1"
                class="w-full sm:w-36"
                @change="fetchLeaderboard()"
              />
            </div>
            <div class="space-y-1.5">
              <Label for="arb-fee">双向邮费与摩擦 (¥)</Label>
              <Input
                id="arb-fee"
                v-model="frictionFee"
                type="number"
                min="0"
                step="5"
                class="w-full sm:w-36"
                @change="fetchLeaderboard()"
              />
            </div>
            <div class="space-y-1.5">
              <Label for="arb-window">行情窗口 (天)</Label>
              <Input
                id="arb-window"
                v-model="windowDays"
                type="number"
                min="1"
                max="90"
                step="1"
                class="w-full sm:w-32"
                @change="fetchLeaderboard()"
              />
            </div>
          </div>
          <div class="flex items-center gap-2 text-xs text-slate-500">
            <span>纯本地 SQLite 即时重算，0 闲鱼请求</span>
            <Button variant="secondary" size="sm" :disabled="isLoading" @click="fetchLeaderboard()">
              应用重算
            </Button>
          </div>
        </div>
      </CardContent>
    </Card>

    <!-- 选品比价排行榜主表 -->
    <Card>
      <CardHeader>
        <CardTitle class="text-lg">选品比价排行榜</CardTitle>
        <CardDescription>
          按 🟢 GO → 🟡 WATCH → ⚠️ MIXED → 🔴 SKIP 及预估单笔净利排序；同词采样后自动进入 30 分钟护号冷却
        </CardDescription>
      </CardHeader>
      <CardContent class="p-0">
        <div v-if="isLoading && items.length === 0" class="py-12 text-center text-sm text-slate-500">
          正在核算行情快照...
        </div>
        <div v-else-if="items.length === 0" class="px-6 py-12 text-center">
          <p class="text-sm font-medium text-slate-700">还没有选品候选词</p>
          <p class="mt-1 text-xs text-slate-500">
            点击右上角「添加选品词」建立错峰采样任务（如 iphone se3 128g、switch oled），采样后即可自动算价。
          </p>
          <Button class="mt-4" size="sm" @click="openSeedDialog">
            <Plus class="mr-1.5 h-4 w-4" />
            立即添加选品词
          </Button>
        </div>
        <div v-else class="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead class="w-[120px]">评级</TableHead>
                <TableHead class="min-w-[180px]">选品词 / 采样态</TableHead>
                <TableHead class="text-right">有效 / 原始</TableHead>
                <TableHead>P25 / P40锚点 / P50</TableHead>
                <TableHead class="text-right">离散度</TableHead>
                <TableHead class="text-right">散户 / 72h</TableHead>
                <TableHead>建议蹲货区间 / 净利</TableHead>
                <TableHead class="text-right min-w-[300px]">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow v-for="row in items" :key="row.keyword">
                <TableCell>
                  <Badge variant="outline" :class="verdictBadgeClass(row.verdict)">
                    {{ verdictLabel(row.verdict) }}
                  </Badge>
                </TableCell>
                <TableCell>
                  <div class="font-semibold text-slate-900">{{ row.keyword }}</div>
                  <div class="mt-0.5 text-xs text-slate-500">
                    {{ row.run_count }} 轮 · {{ formatSnapshotTime(row.latest_snapshot_at) }}
                  </div>
                  <div class="mt-0.5 max-w-[260px] truncate text-[11px] text-slate-400" :title="row.verdict_reason">
                    {{ row.verdict_reason }}
                  </div>
                </TableCell>
                <TableCell class="text-right font-mono text-sm">
                  <span class="font-semibold text-slate-900">{{ row.valid_item_count }}</span>
                  <span class="text-slate-400"> / {{ row.raw_item_count }}</span>
                </TableCell>
                <TableCell class="whitespace-nowrap font-mono text-sm">
                  <span class="text-slate-500">{{ formatPrice(row.p25) }}</span>
                  <span class="mx-1 text-slate-300">/</span>
                  <span class="font-bold text-slate-900">{{ formatPrice(row.p40) }}</span>
                  <span class="mx-1 text-slate-300">/</span>
                  <span class="text-slate-500">{{ formatPrice(row.p50) }}</span>
                </TableCell>
                <TableCell class="text-right font-mono text-sm">
                  <span
                    :class="
                      row.dispersion_ratio !== null && row.dispersion_ratio > 0.45
                        ? 'font-semibold text-orange-600'
                        : 'text-slate-700'
                    "
                  >
                    {{ row.dispersion_ratio !== null ? row.dispersion_ratio.toFixed(2) : '—' }}
                  </span>
                </TableCell>
                <TableCell class="text-right font-mono text-xs text-slate-600">
                  <div>散户 {{ formatPercent(row.retail_seller_ratio) }}</div>
                  <div class="text-slate-400">72h {{ formatPercent(row.fresh_72h_ratio) }}</div>
                </TableCell>
                <TableCell class="whitespace-nowrap">
                  <div v-if="row.recommended_max_price !== null" class="font-mono text-sm font-semibold text-slate-900">
                    {{ formatPrice(row.recommended_min_price) }} ~ {{ formatPrice(row.recommended_max_price) }}
                  </div>
                  <div v-else class="text-sm text-slate-400">—</div>
                  <div class="mt-0.5 flex items-center gap-1.5 text-xs">
                    <span
                      v-if="row.estimated_net_profit !== null"
                      :class="row.estimated_net_profit >= 80 ? 'text-emerald-600 font-medium' : 'text-slate-500'"
                    >
                      净利约 {{ formatPrice(row.estimated_net_profit) }}
                    </span>
                    <Badge
                      v-if="hasPriceDrift(row)"
                      variant="outline"
                      class="border-amber-200 bg-amber-50 px-1.5 py-0 text-[10px] text-amber-700"
                    >
                      蹲货基准可更新
                    </Badge>
                  </div>
                </TableCell>
                <TableCell class="text-right">
                  <div class="flex flex-wrap items-center justify-end gap-1.5">
                    <Button
                      size="sm"
                      variant="outline"
                      :disabled="!canSampleRow(row)"
                      :title="
                        anyTaskRunning
                          ? '当前有任务运行中，护号锁禁止并发采样'
                          : row.cooldown_remaining_minutes > 0
                            ? `冷却中，还需约 ${row.cooldown_remaining_minutes} 分钟`
                            : '按真人节奏安全采样一次（0 详情页）'
                      "
                      @click="handleSampleOnce(row)"
                    >
                      <Clock v-if="row.cooldown_remaining_minutes > 0" class="mr-1 h-3.5 w-3.5" />
                      <Play v-else class="mr-1 h-3.5 w-3.5" />
                      {{ getSampleButtonLabel(row) }}
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      @click="openDetailDialog(row)"
                    >
                      <Eye class="mr-1 h-3.5 w-3.5" />
                      明细
                    </Button>
                    <Button
                      size="sm"
                      :variant="row.verdict === 'GO' ? 'default' : 'secondary'"
                      :disabled="!canOpenPromote(row)"
                      @click="openPromoteDialog(row)"
                    >
                      <Target class="mr-1 h-3.5 w-3.5" />
                      <span v-if="row.snipe_task_id !== null">
                        更新蹲货{{ row.snipe_max_price ? `(≤¥${row.snipe_max_price})` : '' }}
                      </span>
                      <span v-else>转蹲货</span>
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      class="text-rose-600 hover:bg-rose-50 hover:text-rose-700"
                      :disabled="!canDeleteRow(row)"
                      :title="
                        canDeleteRow(row)
                          ? '移除候选词及无引用快照'
                          : '该词仍有 [蹲货狙击] 任务在用，请先在「任务管理」删除蹲货任务后再清理快照'
                      "
                      @click="openDeleteDialog(row)"
                    >
                      <Trash2 class="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>

    <!-- 个人急出主动降价抄底区 -->
    <Card>
      <CardHeader>
        <CardTitle class="flex items-center gap-2 text-lg">
          <TrendingDown class="h-5 w-5 text-amber-600" />
          <span>个人急出主动降价抄底清单</span>
        </CardTitle>
        <CardDescription>
          同一关键词累计 ≥2 轮跨时段采样后，自动识别个人卖家主动降价 ≥8% 且现价低于 P40 锚点的捡漏标的
        </CardDescription>
      </CardHeader>
      <CardContent class="p-0">
        <div v-if="urgentDrops.length === 0" class="px-6 py-8 text-center text-sm text-slate-500">
          暂无满足条件的个人主动降价标的（需同一词积累至少 2 轮跨时段采样快照）。
        </div>
        <div v-else class="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>关键词</TableHead>
                <TableHead class="text-right">现价</TableHead>
                <TableHead>最高价 → 现价 (跌幅)</TableHead>
                <TableHead>卖家</TableHead>
                <TableHead>标题</TableHead>
                <TableHead class="text-right">直达</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow v-for="drop in urgentDrops" :key="`${drop.keyword}-${drop.item_id}`">
                <TableCell class="font-medium">{{ drop.keyword }}</TableCell>
                <TableCell class="text-right font-mono font-bold text-emerald-700">
                  {{ formatPrice(drop.current_price) }}
                </TableCell>
                <TableCell class="whitespace-nowrap font-mono text-xs">
                  <span class="text-slate-400 line-through">{{ formatPrice(drop.peak_price) }}</span>
                  <span class="mx-1">→</span>
                  <span class="font-semibold text-rose-600">
                    -{{ (drop.drop_pct * 100).toFixed(1) }}%
                  </span>
                </TableCell>
                <TableCell class="text-sm text-slate-600">{{ drop.seller }}</TableCell>
                <TableCell class="max-w-[320px] truncate text-sm text-slate-800" :title="drop.title">
                  {{ drop.title }}
                </TableCell>
                <TableCell class="text-right">
                  <a
                    v-if="isSafeExternalLink(drop.link)"
                    :href="drop.link"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
                  >
                    打开
                    <ExternalLink class="h-3.5 w-3.5" />
                  </a>
                  <span v-else class="text-xs text-slate-400">—</span>
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>

    <!-- 弹窗 1：批量添加选品词 -->
    <Dialog v-model:open="isSeedDialogOpen">
      <DialogContent class="sm:max-w-[500px]">
        <DialogHeader>
          <DialogTitle>添加选品候选词</DialogTitle>
          <DialogDescription>
            系统将按 12 分钟步长自动错峰创建 [行情采样] 任务（无价格截断、0 详情页、0 AI 消耗）。
          </DialogDescription>
        </DialogHeader>
        <div class="space-y-4 py-2">
          <div class="space-y-1.5">
            <Label for="seed-keywords">选品关键词（每行一个或逗号分隔）</Label>
            <Textarea
              id="seed-keywords"
              v-model="seedKeywordsText"
              class="min-h-[120px]"
              placeholder="例如：&#10;iphone se3 128g&#10;switch oled&#10;索尼 24-70 f/2.8"
            />
            <p class="text-xs text-slate-500">
              建议带上明确规格/容量（如 128g / OLED），避免不同配置混杂触发离散度熔断。
            </p>
          </div>
          <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div class="space-y-1.5">
              <Label for="seed-pages">单次采样页数 (1~5)</Label>
              <Input
                id="seed-pages"
                v-model="seedMaxPages"
                type="number"
                min="1"
                max="5"
              />
            </div>
            <div class="space-y-1.5">
              <Label>绑定闲鱼账号</Label>
              <Select v-model="seedAccount">
                <SelectTrigger>
                  <SelectValue placeholder="选择账号" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem :value="AUTO_ACCOUNT_VALUE">系统自动选择</SelectItem>
                  <SelectItem v-for="acc in accounts" :key="acc.path" :value="acc.path">
                    {{ acc.name }}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
          <div class="flex items-center space-x-2">
            <Checkbox
              id="seed-update"
              :model-value="seedUpdateExisting"
              @update:model-value="(val) => (seedUpdateExisting = val === true)"
            />
            <Label for="seed-update" class="cursor-pointer text-xs text-slate-600">
              若同名采样任务已存在，则覆盖更新页数与账号绑定
            </Label>
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" :disabled="isSeeding" @click="isSeedDialogOpen = false">
            取消
          </Button>
          <Button :disabled="isSeeding" @click="handleSeedSubmit">
            {{ isSeeding ? '创建中...' : '确认添加' }}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <!-- 弹窗 2：单品深度诊断明细（双 Tab） -->
    <Dialog v-model:open="isDetailDialogOpen">
      <DialogContent class="max-h-[85vh] overflow-y-auto sm:max-w-[820px]">
        <DialogHeader>
          <DialogTitle class="flex items-center gap-2">
            <span>行情诊断明细：{{ detailKeyword }}</span>
            <Badge
              v-if="detailData"
              variant="outline"
              :class="verdictBadgeClass(detailData.verdict)"
            >
              {{ verdictLabel(detailData.verdict) }}
            </Badge>
          </DialogTitle>
          <DialogDescription v-if="detailData">
            {{ detailData.verdict_reason }}
          </DialogDescription>
        </DialogHeader>

        <div v-if="isDetailLoading" class="py-12 text-center text-sm text-slate-500">
          正在加载样本明细...
        </div>
        <div v-else-if="detailData" class="space-y-4">
          <div class="grid grid-cols-2 gap-3 rounded-xl bg-slate-50 p-3 text-xs sm:grid-cols-4">
            <div>
              <div class="text-slate-400">有效 / 原始样本</div>
              <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900">
                {{ detailData.valid_item_count }} / {{ detailData.raw_item_count }}
              </div>
            </div>
            <div>
              <div class="text-slate-400">P25 / P40锚点 / P50</div>
              <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900">
                {{ formatPrice(detailData.p25) }} / {{ formatPrice(detailData.p40) }} / {{ formatPrice(detailData.p50) }}
              </div>
            </div>
            <div>
              <div class="text-slate-400">散户占比 / 疑似贩子</div>
              <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900">
                {{ formatPercent(detailData.retail_seller_ratio) }} / {{ detailData.dealer_seller_count }}人
              </div>
            </div>
            <div>
              <div class="text-slate-400">建议蹲货 / 预估净利</div>
              <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-700">
                {{ formatPrice(detailData.recommended_min_price) }}~{{ formatPrice(detailData.recommended_max_price) }}
                ({{ formatPrice(detailData.estimated_net_profit) }})
              </div>
            </div>
          </div>

          <Tabs v-model="detailTab">
            <TabsList class="grid w-full grid-cols-2">
              <TabsTrigger value="valid">
                有效低价在售 Top {{ detailData.valid_items.length }}
              </TabsTrigger>
              <TabsTrigger value="rejected">
                已剔除噪音样本 ({{ detailData.rejected_items.length }})
              </TabsTrigger>
            </TabsList>

            <TabsContent value="valid" class="mt-3">
              <div
                v-if="detailData.valid_items.length === 0"
                class="rounded-lg border py-8 text-center text-sm text-slate-500"
              >
                暂无有效在售样本。
              </div>
              <div v-else class="max-h-[420px] overflow-auto rounded-lg border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead class="text-right w-[90px]">标价</TableHead>
                      <TableHead>商品标题</TableHead>
                      <TableHead class="w-[120px]">卖家</TableHead>
                      <TableHead class="w-[120px]">发布时间</TableHead>
                      <TableHead class="text-right w-[70px]">链接</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    <TableRow v-for="item in detailData.valid_items" :key="item.item_id">
                      <TableCell class="text-right font-mono font-semibold text-emerald-700">
                        {{ formatPrice(item.price) }}
                      </TableCell>
                      <TableCell class="max-w-[320px] truncate text-sm" :title="item.title">
                        {{ item.title }}
                      </TableCell>
                      <TableCell class="max-w-[120px] truncate text-xs text-slate-600" :title="item.seller">
                        {{ item.seller || '—' }}
                      </TableCell>
                      <TableCell class="whitespace-nowrap text-xs text-slate-500">
                        {{ item.publish_time || '—' }}
                      </TableCell>
                      <TableCell class="text-right">
                        <a
                          v-if="isSafeExternalLink(item.link)"
                          :href="item.link"
                          target="_blank"
                          rel="noopener noreferrer"
                          class="inline-flex items-center text-xs font-medium text-primary hover:underline"
                        >
                          查看
                          <ExternalLink class="ml-0.5 h-3 w-3" />
                        </a>
                        <span v-else class="text-xs text-slate-400">—</span>
                      </TableCell>
                    </TableRow>
                  </TableBody>
                </Table>
              </div>
            </TabsContent>

            <TabsContent value="rejected" class="mt-3">
              <div
                v-if="detailData.rejected_items.length === 0"
                class="rounded-lg border py-8 text-center text-sm text-slate-500"
              >
                本次快照没有被剔除的噪音样本。
              </div>
              <div v-else class="max-h-[420px] overflow-auto rounded-lg border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead class="w-[170px]">剔除原因</TableHead>
                      <TableHead class="text-right w-[90px]">标价</TableHead>
                      <TableHead>商品标题</TableHead>
                      <TableHead class="w-[110px]">卖家</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    <TableRow v-for="item in detailData.rejected_items" :key="`${item.item_id}-${item.reason}`">
                      <TableCell>
                        <Badge variant="outline" class="border-rose-200 bg-rose-50 text-[11px] text-rose-700">
                          {{ item.reason }}
                        </Badge>
                      </TableCell>
                      <TableCell class="text-right font-mono text-sm text-slate-600">
                        {{ formatPrice(item.price) }}
                      </TableCell>
                      <TableCell class="max-w-[320px] truncate text-sm text-slate-700" :title="item.title">
                        {{ item.title }}
                      </TableCell>
                      <TableCell class="max-w-[110px] truncate text-xs text-slate-500">
                        {{ item.seller || '—' }}
                      </TableCell>
                    </TableRow>
                  </TableBody>
                </Table>
              </div>
            </TabsContent>
          </Tabs>
        </div>

        <DialogFooter>
          <Button variant="outline" @click="isDetailDialogOpen = false">关闭</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <!-- 弹窗 3：转蹲货狙击 -->
    <Dialog v-model:open="isPromoteDialogOpen">
      <DialogContent class="sm:max-w-[500px]">
        <DialogHeader>
          <DialogTitle>
            {{ promoteTarget?.snipe_task_id !== null ? '更新蹲货狙击任务' : '转为错峰蹲货狙击任务' }}
          </DialogTitle>
          <DialogDescription v-if="promoteTarget">
            将根据实测 P40 锚点落盘确定性 AI 标准（纯文本极速模式、单页最新、个人闲置、不限包邮）并热重载调度器。
          </DialogDescription>
        </DialogHeader>
        <div v-if="promoteTarget" class="space-y-4 py-2">
          <div class="rounded-xl bg-slate-50 p-3 text-sm">
            <div class="font-semibold text-slate-900">{{ promoteTarget.keyword }}</div>
            <div class="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600">
              <span>锚点 P40：<strong>{{ formatPrice(promoteTarget.p40) }}</strong></span>
              <span>
                收货区间：<strong>{{ formatPrice(promoteTarget.recommended_min_price) }} ~ {{ formatPrice(promoteTarget.recommended_max_price) }}</strong>
              </span>
              <span>预估净利：<strong>{{ formatPrice(promoteTarget.estimated_net_profit) }}</strong></span>
            </div>
          </div>

          <div
            v-if="promoteNeedsForceConfirm"
            class="space-y-2.5 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900"
          >
            <div class="flex items-start gap-2">
              <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
              <div>
                <p class="font-semibold">风险提示：该词当前评级为 {{ promoteTarget.verdict }}（非 GO）</p>
                <p class="mt-0.5 text-amber-800">{{ promoteTarget.verdict_reason }}</p>
              </div>
            </div>
            <div class="flex items-center space-x-2 pt-1">
              <Checkbox
                id="promote-force-confirm"
                :model-value="promoteForceConfirmed"
                @update:model-value="(val) => (promoteForceConfirmed = val === true)"
              />
              <Label for="promote-force-confirm" class="cursor-pointer text-xs font-medium text-amber-900">
                我已核对「明细」中的低价在售样本，确认强制建立蹲货任务
              </Label>
            </div>
          </div>

          <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div class="space-y-1.5">
              <Label for="promote-interval">轮询间隔分钟 (15~60)</Label>
              <Input
                id="promote-interval"
                v-model="promoteIntervalMinutes"
                type="number"
                min="15"
                max="60"
              />
              <p class="text-[11px] text-slate-500">仅在 08:00~23:59 错峰执行</p>
            </div>
            <div class="space-y-1.5">
              <Label>绑定闲鱼账号</Label>
              <Select v-model="promoteAccount">
                <SelectTrigger>
                  <SelectValue placeholder="选择账号" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem :value="AUTO_ACCOUNT_VALUE">系统自动选择</SelectItem>
                  <SelectItem v-for="acc in accounts" :key="acc.path" :value="acc.path">
                    {{ acc.name }}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" :disabled="isPromoting" @click="isPromoteDialogOpen = false">
            取消
          </Button>
          <Button :disabled="!canConfirmPromote" @click="handlePromoteSubmit">
            {{ isPromoting ? '提交中...' : '确认生成蹲货任务' }}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <!-- 弹窗 4：移除候选词确认 -->
    <Dialog v-model:open="isDeleteDialogOpen">
      <DialogContent class="sm:max-w-[440px]">
        <DialogHeader>
          <DialogTitle>移除选品候选词</DialogTitle>
          <DialogDescription v-if="deleteTarget">
            确定移除「{{ deleteTarget.keyword }}」吗？系统将停止并删除对应的 [行情采样] 任务。
            <span v-if="deleteTarget.snipe_task_id !== null" class="mt-1 block text-amber-700">
              检测到该词存在同名 [蹲货狙击] 任务，本次将保留历史行情快照不被删除。
            </span>
            <span v-else class="mt-1 block">
              由于无同名蹲货任务在用，历史行情快照也将一并清空，不留僵尸记录。
            </span>
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" :disabled="isDeleting" @click="isDeleteDialogOpen = false">
            取消
          </Button>
          <Button variant="destructive" :disabled="isDeleting" @click="handleConfirmDelete">
            {{ isDeleting ? '移除中...' : '确认移除' }}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>
</template>
