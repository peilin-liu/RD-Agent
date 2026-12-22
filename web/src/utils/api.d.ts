// Type declarations for API utilities
declare module '@/utils/api' {
  export function uploadFile(data: any, config?: any): Promise<any>;
  export function trace(data: any): Promise<any>;
  export function getHistoryTraceIds(): Promise<any>;
  export function control(data: any): Promise<any>;
  export function submitUserInteraction(data: any): Promise<any>;
  export function getStdoutDownloadUrl(traceId: string): string;
  export function getRegions(): Promise<{ regions: string[]; default_region: string }>;
  export function getMarkets(region: string, options?: { includeIndices?: boolean }): Promise<{
    region: string;
    markets: string[];
    labels?: Record<string, string>;
  }>;
  export function getInstruments(region: string, market?: string, predDate?: string): Promise<{
    region: string;
    market: string;
    constituents_date?: string;
    instruments: Array<{
      symbol: string;
      name: string;
      listing_date: string;
      industry_code: string;
      industry_name: string;
      pred_order?: number | null;
      pred_rank?: number | null;
      pred_score?: number | null;
      pred_action?: string;
    }>;
    prediction_pool?: {
      name: string;
      date: string;
      available_dates: string[];
    } | null;
    error?: string;
  }>;
  export function getMarketSnapshot(region: string, market?: string, date?: string, adjustment?: PriceAdjustment, refresh?: boolean, predDate?: string): Promise<{
    region: string;
    market: string;
    date: string;
    symbols_count: number;
    data: Array<{
      symbol: string;
      name: string;
      industry_code: string;
      industry_name: string;
      open: number | null;
      close: number | null;
      high: number | null;
      low: number | null;
      pct_chg: number | null;
      turnover: number | null;
      volume: number | null;
      amount: number | null;
      pe: number | null;
      pb: number | null;
      dv_ratio: number | null;
      dv_ttm: number | null;
      pred_order?: number | null;
      pred_rank?: number | null;
      pred_score?: number | null;
      pred_action?: string;
      winner_rate?: number | null;
      winner_rate_position_250d?: number | null;
      ma5_slope?: number | null;
      ma10_slope?: number | null;
      ma20_slope?: number | null;
      ma30_slope?: number | null;
      ma60_slope?: number | null;
      ma250_slope?: number | null;
      ma500_slope?: number | null;
      [field: string]: unknown;
    }>;
    predictions?: {
      market: string;
      date: string;
      total: number;
      joined: number;
      available_dates?: string[];
    } | null;
    error?: string;
    screening?: boolean;
    indicator_fields?: string[];
    chip_fields?: string[];
  }>;
  export function setRegion(region: string): Promise<any>;
  export function getSymbols(region: string): Promise<Array<{ symbol: string; name: string; listing_date?: string }>>;
  export type PriceAdjustment = 'none' | 'qfq' | 'hfq';
  export function getOHLCV(
    region: string,
    instruments: string[],
    fields: string[],
    start: string,
    end: string,
    adjustment?: PriceAdjustment,
    pitFields?: string[]
  ): Promise<{
    columns: string[];
    data: any[][];
    ohlcv_fields?: string[];
    tech_fields?: string[];
    pit_factors?: string[];
    pit_overlay_fields?: string[];
    adjustment?: PriceAdjustment | 'stored';
    adjustment_anchors?: Record<string, { date: string; factor: number }>;
    chips?: {
      price_fields: string[];
      rate_fields: string[];
      default_layers: string[];
      source_adjustment: string | null;
      adjustment: PriceAdjustment;
      anchors: Record<string, { date: string; factor: number }>;
    };
    error?: string;
  }>;
  export interface ScenarioDataSplit {
    train_start: string;
    train_end: string;
    valid_start: string;
    valid_end: string;
    test_start: string;
    test_end: string | null;
  }
  export interface RealtimeStatusMeta {
    active: boolean;
    trade_date?: string;
    quote_time?: string;
    updated_at?: string;
    revision?: number;
    stocks_count?: number;
    indices_count?: number;
    cyq_stocks_count?: number;
    cyq_indices_count?: number;
    servers_used_count?: number;
    healthy_servers_total?: number;
    elapsed_sec?: number;
  }
  export function getScenarioInfo(): Promise<{ factor: ScenarioDataSplit; model: ScenarioDataSplit; quant: ScenarioDataSplit }>;
  export function getDataRange(): Promise<{
    regions: Record<string, { start: string; end: string; price_adjustment?: PriceAdjustment; realtime?: RealtimeStatusMeta; error?: string }>;
  }>;
  export function getCustomFactors(): Promise<Record<string, string> | { error: string }>;
  export function reloadQlib(region: string): Promise<{
    status: string;
    region: string;
    data_range: { start: string; end: string };
    symbols_count: number;
    realtime?: RealtimeStatusMeta;
    error?: string;
    trace?: string;
  }>;
  export function fetchRealtimeQlib(region: string): Promise<{
    status: string;
    region: string;
    realtime_active?: boolean;
    disk_last_date?: string;
    tdx_trade_date?: string;
    trade_date?: string;
    quote_time?: string;
    updated_at?: string;
    stocks_count?: number;
    indices_count?: number;
    cyq_stocks_count?: number;
    cyq_indices_count?: number;
    servers_used_count?: number;
    healthy_servers_total?: number;
    elapsed_sec?: number;
    data_range?: { start: string; end: string };
    realtime?: RealtimeStatusMeta;
    message?: string;
    error?: string;
    trace?: string;
  }>;
  export interface TdxServerRecord {
    rank: number;
    host: string;
    name: string;
    source: string;
    latency_ms: number | null;
    in_cooldown: boolean;
    cooldown_remaining_sec: number;
  }
  export interface TdxPoolStatus {
    status?: string;
    source_mode: string;
    cache_path: string;
    cache_exists: boolean;
    probed_at: string | null;
    total_candidates: number;
    healthy_count: number;
    unreachable_count: number;
    window_size: number;
    cursor: number;
    elapsed_sec?: number;
    servers: TdxServerRecord[];
    error?: string;
  }
  export function getSystemSettings(): Promise<{
    config_path: string;
    config_exists: boolean;
    default_region: string;
    available_regions: string[];
    raw_config: Record<string, any>;
    regions: Record<string, any>;
    scenarios: Record<string, ScenarioDataSplit>;
    ui_setting: {
      port: number;
      log_trace_path: string;
      static_path: string;
      prediction_root: string;
    };
    tdx: TdxPoolStatus;
    error?: string;
  }>;
  export function getTdxSettings(): Promise<TdxPoolStatus>;
  export function probeTdxServers(): Promise<TdxPoolStatus>;
}
