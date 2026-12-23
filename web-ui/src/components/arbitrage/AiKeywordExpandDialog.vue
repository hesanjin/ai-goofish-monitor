<script setup lang="ts">
import { computed, ref } from 'vue'
import { Sparkles } from 'lucide-vue-next'
import {
  expandArbitrageKeywords,
  seedArbitrageKeywords,
  type ExpandedKeywordItem,
} from '@/api/arbitrage'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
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
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toast'

const open = defineModel<boolean>('open', { default: false })
const emit = defineEmits<{
  (e: 'imported'): void
}>()

const PRESETS = [
  {
    label: '吃灰数码标品',
    direction: '容易三分钟热度吃灰、个人闲置急出多、好验货的数码或电子标品',
    exclude: '避开二手手机、避开高仿重灾区',
    minPrice: 500,
    maxPrice: 2500,
  },
  {
    label: '桌面 / 摄影外设',
    direction: '摄影副厂定焦镜头、麦克风、客制化机械键盘、苹果官方配件等高标准化外设',
    exclude: '避开无明确型号的杂牌配件',
    minPrice: 400,
    maxPrice: 3000,
  },
  {
    label: '运动 / 户外穿戴',
    direction: '运动手表、码表、运动相机等玩家换代升级抛售多的硬核标品',
    exclude: '避开需要看尺码的鞋服类非标品',
    minPrice: 600,
    maxPrice: 3500,
  },
] as const

const direction = ref<string>(PRESETS[0].direction)
const excludeHints = ref<string>(PRESETS[0].exclude)
const minPrice = ref<number | string>(PRESETS[0].minPrice)
const maxPrice = ref<number | string>(PRESETS[0].maxPrice)
const count = ref<number | string>(12)

const isGenerating = ref(false)
const isImporting = ref(false)
const candidates = ref<ExpandedKeywordItem[]>([])
const selectedKeywords = ref<string[]>([])

const selectedCount = computed(() => selectedKeywords.value.length)

function applyPreset(preset: (typeof PRESETS)[number]) {
  direction.value = preset.direction
  excludeHints.value = preset.exclude
  minPrice.value = preset.minPrice
  maxPrice.value = preset.maxPrice
}

function toggleKeyword(kw: string, checked: boolean) {
  if (checked) {
    if (!selectedKeywords.value.includes(kw)) {
      selectedKeywords.value = [...selectedKeywords.value, kw]
    }
  } else {
    selectedKeywords.value = selectedKeywords.value.filter((item) => item !== kw)
  }
}

async function handleGenerate() {
  const cleanDir = direction.value.trim()
  if (!cleanDir) {
    toast({ title: '请输入选品探索方向', variant: 'destructive' })
    return
  }
  const minP = Math.round(Number(minPrice.value))
  const maxP = Math.round(Number(maxPrice.value))
  const cnt = Math.round(Number(count.value))
  if (!Number.isFinite(minP) || !Number.isFinite(maxP) || minP < 0 || minP >= maxP) {
    toast({ title: '价位带无效', description: '请确保 0 ≤ 最低价 < 最高价。', variant: 'destructive' })
    return
  }
  if (!Number.isFinite(cnt) || cnt < 3 || cnt > 20) {
    toast({ title: '生成数量须在 3~20 之间', variant: 'destructive' })
    return
  }

  isGenerating.value = true
  try {
    const res = await expandArbitrageKeywords({
      direction: cleanDir,
      min_price: minP,
      max_price: maxP,
      exclude_hints: excludeHints.value.trim(),
      count: cnt,
    })
    candidates.value = res.items
    selectedKeywords.value = res.items
      .filter((item) => !item.already_exists)
      .map((item) => item.keyword)
    toast({
      title: `AI 已生成 ${res.total} 个候选词`,
      description: '已自动勾选尚未入池的词，核对后可一键加入每日随机采样池。',
    })
  } catch (e) {
    toast({
      title: 'AI 拓词失败',
      description: (e as Error).message,
      variant: 'destructive',
    })
  } finally {
    isGenerating.value = false
  }
}

async function handleImportSelected() {
  if (selectedKeywords.value.length === 0) return
  isImporting.value = true
  try {
    const res = await seedArbitrageKeywords({
      keywords: selectedKeywords.value,
      disable_cron: true,
    })
    toast({
      title: '已加入每日随机采样池',
      description: res.message,
    })
    open.value = false
    emit('imported')
  } catch (e) {
    toast({
      title: '导入选品池失败',
      description: (e as Error).message,
      variant: 'destructive',
    })
  } finally {
    isImporting.value = false
  }
}
</script>

<template>
  <Dialog v-model:open="open">
    <DialogContent class="max-h-[88vh] overflow-y-auto sm:max-w-[780px]">
      <DialogHeader>
        <DialogTitle class="flex items-center gap-2">
          <Sparkles class="h-5 w-5 text-amber-500" />
          <span>AI 选品拓词助手</span>
        </DialogTitle>
        <DialogDescription>
          按次红海、高吃灰、易验货原则生成精确单规格词；导入后默认进入每日随机采样池（无固定 Cron，0 立即抓取）。
        </DialogDescription>
      </DialogHeader>

      <div class="space-y-4 py-2">
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-xs text-slate-500">快捷场景：</span>
          <Button
            v-for="preset in PRESETS"
            :key="preset.label"
            type="button"
            size="sm"
            variant="outline"
            :disabled="isGenerating"
            @click="applyPreset(preset)"
          >
            {{ preset.label }}
          </Button>
        </div>

        <div class="space-y-1.5">
          <Label for="expand-direction">探索方向</Label>
          <Textarea
            id="expand-direction"
            v-model="direction"
            class="min-h-[72px]"
            placeholder="例如：容易吃灰、好验货、散户多的 500~2500 元数码或生活标品"
          />
        </div>

        <div class="grid grid-cols-1 gap-3 sm:grid-cols-4">
          <div class="space-y-1.5">
            <Label for="expand-min">最低价 (¥)</Label>
            <Input id="expand-min" v-model="minPrice" type="number" min="0" step="100" />
          </div>
          <div class="space-y-1.5">
            <Label for="expand-max">最高价 (¥)</Label>
            <Input id="expand-max" v-model="maxPrice" type="number" min="100" step="100" />
          </div>
          <div class="space-y-1.5">
            <Label for="expand-count">生成数量 (3~20)</Label>
            <Input id="expand-count" v-model="count" type="number" min="3" max="20" />
          </div>
          <div class="flex items-end">
            <Button class="w-full" :disabled="isGenerating" @click="handleGenerate">
              <Sparkles class="mr-1.5 h-4 w-4" />
              {{ isGenerating ? 'AI 生成中...' : '生成候选词' }}
            </Button>
          </div>
        </div>

        <div class="space-y-1.5">
          <Label for="expand-exclude">避开方向（可选）</Label>
          <Input
            id="expand-exclude"
            v-model="excludeHints"
            placeholder="例如：避开二手手机、避开高仿重灾区"
          />
        </div>

        <div v-if="candidates.length > 0" class="max-h-[340px] overflow-auto rounded-lg border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead class="w-[44px]" />
                <TableHead class="min-w-[170px]">候选关键词</TableHead>
                <TableHead class="w-[100px]">分类</TableHead>
                <TableHead class="w-[110px]">预估价位</TableHead>
                <TableHead>推荐理由</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <TableRow v-for="item in candidates" :key="item.keyword">
                <TableCell>
                  <Checkbox
                    :model-value="selectedKeywords.includes(item.keyword)"
                    :disabled="item.already_exists"
                    @update:model-value="(val) => toggleKeyword(item.keyword, val === true)"
                  />
                </TableCell>
                <TableCell class="font-medium text-slate-900">
                  <div class="flex items-center gap-1.5">
                    <span>{{ item.keyword }}</span>
                    <Badge
                      v-if="item.already_exists"
                      variant="secondary"
                      class="px-1.5 py-0 text-[10px]"
                    >
                      已在池中
                    </Badge>
                  </div>
                </TableCell>
                <TableCell class="text-xs text-slate-600">{{ item.category }}</TableCell>
                <TableCell class="whitespace-nowrap font-mono text-xs text-slate-700">
                  {{ item.estimated_price_range || '—' }}
                </TableCell>
                <TableCell class="text-xs text-slate-600">{{ item.reason }}</TableCell>
              </TableRow>
            </TableBody>
          </Table>
        </div>
      </div>

      <DialogFooter>
        <Button variant="outline" :disabled="isImporting" @click="open = false">
          关闭
        </Button>
        <Button
          :disabled="isImporting || selectedCount === 0"
          @click="handleImportSelected"
        >
          {{ isImporting ? '导入中...' : `导入每日随机采样池 (${selectedCount} 词)` }}
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
</template>
