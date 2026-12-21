export type ChipLayer = {
  key: string;
  label: string;
  color: string;
  fields: string[];
  band?: [string, string];
  bandOpacity?: number;
  rate?: boolean;
  lineWidth?: number;
  lineType?: "solid" | "dashed" | "dotted";
};

export const chipLayers: ChipLayer[] = [
  // 主尺度（k=1.0）
  { key: "weight_avg", label: "筹码平均成本", color: "#00897b", fields: ["weight_avg"], lineWidth: 2.2, lineType: "solid" },
  { key: "band_70", label: "70% 成本带", color: "#00897b", fields: ["cost_15pct", "cost_85pct"], band: ["cost_15pct", "cost_85pct"], bandOpacity: 0.13 },
  { key: "winner_rate", label: "获利筹码比例", color: "#2a9d8f", fields: ["winner_rate"], rate: true, lineWidth: 1.5, lineType: "solid" },
  { key: "cost_50pct", label: "成本中位数", color: "#8d6e63", fields: ["cost_50pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "band_90", label: "90% 成本带", color: "#5470c6", fields: ["cost_5pct", "cost_95pct"], band: ["cost_5pct", "cost_95pct"], bandOpacity: 0.06 },
  { key: "cost_5pct", label: "5% 成本", color: "#64b5f6", fields: ["cost_5pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "cost_15pct", label: "15% 成本", color: "#4db6ac", fields: ["cost_15pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "cost_85pct", label: "85% 成本", color: "#26a69a", fields: ["cost_85pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "cost_95pct", label: "95% 成本", color: "#7986cb", fields: ["cost_95pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "his_low", label: "历史最低", color: "#90a4ae", fields: ["his_low"], lineWidth: 1.2, lineType: "dashed" },
  { key: "his_high", label: "历史最高", color: "#607d8b", fields: ["his_high"], lineWidth: 1.2, lineType: "dashed" },
  // 慢衰减（k=0.5，长线筹码）
  { key: "cyq_s_weight_avg", label: "慢衰减平均成本", color: "#e67e22", fields: ["cyq_s_weight_avg"], lineWidth: 1.8, lineType: "solid" },
  { key: "cyq_s_band_70", label: "慢衰减 70% 成本带", color: "#e67e22", fields: ["cyq_s_cost_15pct", "cyq_s_cost_85pct"], band: ["cyq_s_cost_15pct", "cyq_s_cost_85pct"], bandOpacity: 0.1 },
  { key: "cyq_s_winner_rate", label: "慢衰减获利比例", color: "#e67e22", fields: ["cyq_s_winner_rate"], rate: true, lineWidth: 1.5, lineType: "dashed" },
  { key: "cyq_s_cost_50pct", label: "慢衰减中位成本", color: "#d35400", fields: ["cyq_s_cost_50pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "cyq_s_cost_15pct", label: "慢衰减 15% 成本", color: "#f39c12", fields: ["cyq_s_cost_15pct"], lineWidth: 1.1, lineType: "dashed" },
  { key: "cyq_s_cost_85pct", label: "慢衰减 85% 成本", color: "#ca6f1e", fields: ["cyq_s_cost_85pct"], lineWidth: 1.1, lineType: "dashed" },
  // 快衰减（k=1.5，短线筹码）
  { key: "cyq_f_weight_avg", label: "快衰减平均成本", color: "#8e44ad", fields: ["cyq_f_weight_avg"], lineWidth: 1.8, lineType: "solid" },
  { key: "cyq_f_band_70", label: "快衰减 70% 成本带", color: "#8e44ad", fields: ["cyq_f_cost_15pct", "cyq_f_cost_85pct"], band: ["cyq_f_cost_15pct", "cyq_f_cost_85pct"], bandOpacity: 0.1 },
  { key: "cyq_f_winner_rate", label: "快衰减获利比例", color: "#9b59b6", fields: ["cyq_f_winner_rate"], rate: true, lineWidth: 1.5, lineType: "dotted" },
  { key: "cyq_f_cost_50pct", label: "快衰减中位成本", color: "#6c3483", fields: ["cyq_f_cost_50pct"], lineWidth: 1.2, lineType: "dashed" },
  { key: "cyq_f_cost_15pct", label: "快衰减 15% 成本", color: "#bb8fce", fields: ["cyq_f_cost_15pct"], lineWidth: 1.1, lineType: "dashed" },
  { key: "cyq_f_cost_85pct", label: "快衰减 85% 成本", color: "#7d3c98", fields: ["cyq_f_cost_85pct"], lineWidth: 1.1, lineType: "dashed" },
];

const FALLBACK_COLORS = ["#16a085", "#2980b9", "#d35400", "#8e44ad", "#c0392b", "#27ae60"];

export function resolveChipLayers(priceFields: string[], rateFields: string[]): ChipLayer[] {
  const all = new Set([...priceFields, ...rateFields]);
  const resolved = chipLayers.filter(layer => layer.fields.every(field => all.has(field)));
  const knownKeys = new Set(resolved.map(layer => layer.key));
  let fallbackIdx = 0;
  for (const field of priceFields) {
    if (!knownKeys.has(field)) {
      resolved.push({
        key: field,
        label: field,
        color: FALLBACK_COLORS[fallbackIdx++ % FALLBACK_COLORS.length],
        fields: [field],
        lineWidth: 1.2,
        lineType: "dashed",
      });
      knownKeys.add(field);
    }
  }
  for (const field of rateFields) {
    if (!knownKeys.has(field)) {
      resolved.push({
        key: field,
        label: field,
        color: FALLBACK_COLORS[fallbackIdx++ % FALLBACK_COLORS.length],
        fields: [field],
        rate: true,
        lineWidth: 1.5,
        lineType: "dashed",
      });
      knownKeys.add(field);
    }
  }
  return resolved;
}

export function chipNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
