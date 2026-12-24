<script setup lang="ts">
import { computed } from 'vue'
import type { RejectedMarketItem } from '@/api/arbitrage'
import { Badge } from '@/components/ui/badge'

const props = defineProps<{
  items: RejectedMarketItem[]
}>()

function classifyReason(reason: string): string {
  const text = (reason || '').trim()
  if (!text) return '其他'
  if (text.startsWith('疑似商家')) return '疑似商家'
  if (text.startsWith('故障/风险词')) return '故障/风险词'
  if (text.startsWith('异常/非售词')) return '异常/非售词'
  if (text.startsWith('多规格引流')) return '多规格引流'
  if (text.startsWith('规格不符')) return '规格不符'
  if (text.startsWith('配件词')) return '配件词'
  if (text.startsWith('黑名单')) return '自定义黑名单'
  if (text.includes('离群')) return '价格离群'
  return text.split(':')[0] || text
}

const summary = computed(() => {
  const counts = new Map<string, number>()
  for (const item of props.items) {
    const group = classifyReason(item.reason)
    counts.set(group, (counts.get(group) ?? 0) + 1)
  }
  return Array.from(counts.entries())
    .map(([label, count]) => ({ label, count }))
    .sort((a, b) => b.count - a.count)
})
</script>

<template>
  <div
    v-if="summary.length > 0"
    class="mb-2.5 flex flex-wrap items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs"
  >
    <span class="mr-1 font-medium text-slate-500">剔除分布：</span>
    <Badge
      v-for="entry in summary"
      :key="entry.label"
      variant="outline"
      class="border-slate-200 bg-white font-normal text-slate-700"
    >
      {{ entry.label }}
      <span class="ml-1 font-mono font-semibold text-rose-600">{{ entry.count }}</span>
    </Badge>
  </div>
</template>
