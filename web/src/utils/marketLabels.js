// Board and training pool names, also used when an older catalog omits labels.
/** @type {Record<string, string>} */
const defaultLabels = {
  all: "全部股票", indices: "指数", csi300: "沪深300", csi500: "中证500", csi1000: "中证1000",
  csi2000: "中证2000", sse50: "上证50", csi_dividend: "中证红利", csi_soe: "中证央企",
  csi_soe_dividend: "央企红利", csi800_consumer: "中证800消费", csi800_healthcare: "中证800医药",
  main_board: "主板", gem_board: "创业板", bj_board: "北交所", chinext: "创业板", chinext_board: "创业板",
  star_board: "科创板", custom_6in1: "自定义 6 合 1",
};

export const PREDICTION_POOL_PREFIX = "pred:";

/** @param {string | null | undefined} market */
export function isPredictionMarket(market) {
  return typeof market === "string" && market.startsWith(PREDICTION_POOL_PREFIX);
}

/** @param {string | null | undefined} market */
export function predictionPoolName(market) {
  return isPredictionMarket(market) ? market.slice(PREDICTION_POOL_PREFIX.length) : "";
}

/** @param {string} market @param {Record<string, string>} [labels] */
export function marketLabel(market, labels = {}) {
  const label = labels[market] || defaultLabels[market];
  if (typeof label === "string") return label;
  if (isPredictionMarket(market)) return `预测 · ${predictionPoolName(market)}`;
  return market;
}

/** @param {string[]} markets @param {Record<string, string>} [labels] */
export function marketSelectOptions(markets, labels) {
  const predictionOptions = [];
  const standardOptions = [];
  for (const value of markets) {
    const name = marketLabel(value, labels);
    if (isPredictionMarket(value)) {
      predictionOptions.push({ value, label: name });
    } else {
      standardOptions.push({ value, label: name === value ? value : `${name} · ${value}` });
    }
  }
  if (!predictionOptions.length) return standardOptions;
  const groups = [{ label: "预测股票池", options: predictionOptions }];
  if (standardOptions.length) groups.push({ label: "指数 / 股票池", options: standardOptions });
  return groups;
}
