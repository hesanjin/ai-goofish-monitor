import { http } from '@/lib/http'

export type ArbitrageVerdict = 'GO' | 'WATCH' | 'MIXED_SKU' | 'SKIP'

export interface ValidMarketItem {
  item_id: string
  title: string
  price: number
  seller: string
  publish_time: string
  region: string
  link: string
}

export interface RejectedMarketItem {
  item_id: string
  title: string
  price: number
  seller: string
  reason: string
  link: string
}

export interface UrgentPriceDrop {
  keyword?: string
  item_id: string
  title: string
  seller: string
  initial_price: number
  peak_price: number
  current_price: number
  drop_amount: number
  drop_pct: number
  drop_steps: number
  observation_count: number
  first_seen_at: string
  last_seen_at: string
  link: string
}

export interface ArbitrageLeaderboardRow {
  keyword: string
  snapshot_source: string
  run_count: number
  latest_snapshot_at: string | null
  raw_item_count: number
  valid_item_count: number
  rejected_count: number
  p10: number | null
  p25: number | null
  p40: number | null
  p50: number | null
  p75: number | null
  dispersion_ratio: number | null
  unique_sellers: number
  retail_seller_ratio: number | null
  dealer_seller_count: number
  fresh_24h_ratio: number | null
  fresh_72h_ratio: number | null
  recommended_min_price: number | null
  recommended_max_price: number | null
  estimated_net_profit: number | null
  verdict: ArbitrageVerdict | string
  verdict_reason: string
  urgent_drop_count: number
  sampling_task_id: number | null
  sampling_task_enabled: boolean
  sampling_cron: string | null
  sampling_max_pages: number | null
  sampling_account_state_file: string | null
  is_sampling_running: boolean
  cooldown_remaining_minutes: number
  snipe_task_id: number | null
  snipe_enabled: boolean
  snipe_max_price: string | null
  snipe_cron: string | null
  snipe_account_state_file: string | null
  any_task_running: boolean
}

export interface ArbitrageDetail extends ArbitrageLeaderboardRow {
  valid_items: ValidMarketItem[]
  rejected_items: RejectedMarketItem[]
  urgent_drops: UrgentPriceDrop[]
}

export interface ArbitrageQueryParams {
  window_days?: number
  min_samples?: number
  margin?: number
  fee?: number
  cooldown_minutes?: number
}

export interface ArbitrageLeaderboardResponse {
  generated_at: string
  any_task_running: boolean
  running_task_names: string[]
  cli_lock_active: boolean
  cooldown_minutes: number
  config: {
    window_days: number
    min_samples: number
    margin: number
    fee: number
  }
  items: ArbitrageLeaderboardRow[]
  urgent_drops: UrgentPriceDrop[]
}

export interface SeedArbitragePayload {
  keywords: string[]
  max_pages?: number
  account_state_file?: string | null
  cron?: string | null
  update?: boolean
}

export interface SeedArbitrageResponse {
  message: string
  created: Array<Record<string, unknown>>
  updated: Array<Record<string, unknown>>
  skipped: string[]
}

export interface SampleOnceResponse {
  message: string
  task_id: number
  task_name: string
  keyword: string
}

export interface PromoteArbitragePayload {
  keyword: string
  interval_minutes?: number
  account_state_file?: string | null
  cron?: string | null
  force?: boolean
  window_days?: number
  min_samples?: number
  margin?: number
  fee?: number
}

export interface PromoteArbitrageResponse {
  message: string
  action: 'created' | 'updated'
  criteria_file: string
  task: Record<string, unknown>
}

export interface DeleteKeywordResponse {
  message: string
  keyword: string
  deleted_sampling_task: boolean
  deleted_snapshots: number
  snapshots_preserved_for_snipe: boolean
}

export async function getArbitrageLeaderboard(
  params: ArbitrageQueryParams = {},
): Promise<ArbitrageLeaderboardResponse> {
  return await http('/api/arbitrage/leaderboard', {
    params: {
      window_days: params.window_days,
      min_samples: params.min_samples,
      margin: params.margin,
      fee: params.fee,
      cooldown_minutes: params.cooldown_minutes,
    },
  })
}

export async function getArbitrageDetail(
  keyword: string,
  params: ArbitrageQueryParams = {},
): Promise<ArbitrageDetail> {
  return await http('/api/arbitrage/detail', {
    params: {
      keyword,
      window_days: params.window_days,
      min_samples: params.min_samples,
      margin: params.margin,
      fee: params.fee,
      cooldown_minutes: params.cooldown_minutes,
    },
  })
}

export async function seedArbitrageKeywords(
  payload: SeedArbitragePayload,
): Promise<SeedArbitrageResponse> {
  return await http('/api/arbitrage/seed', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function triggerArbitrageSampleOnce(
  keyword: string,
  cooldownMinutes = 30,
): Promise<SampleOnceResponse> {
  return await http('/api/arbitrage/sample-once', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      keyword,
      cooldown_minutes: cooldownMinutes,
    }),
  })
}

export async function promoteArbitrageKeyword(
  payload: PromoteArbitragePayload,
): Promise<PromoteArbitrageResponse> {
  return await http('/api/arbitrage/promote', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function deleteArbitrageKeyword(
  keyword: string,
): Promise<DeleteKeywordResponse> {
  return await http('/api/arbitrage/keyword', {
    method: 'DELETE',
    params: { keyword },
  })
}
