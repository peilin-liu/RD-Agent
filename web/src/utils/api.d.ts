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
  export function getScenarioInfo(): Promise<{ factor: ScenarioDataSplit; model: ScenarioDataSplit; quant: ScenarioDataSplit }>;
  export function getDataRange(): Promise<{ regions: Record<string, { start: string; end: string; price_adjustment?: PriceAdjustment; error?: string }> }>;
  export function getCustomFactors(): Promise<Record<string, string> | { error: string }>;
  export function reloadQlib(region: string): Promise<{
    status: string;
    region: string;
    data_range: { start: string; end: string };
    symbols_count: number;
    error?: string;
    trace?: string;
  }>;
}
