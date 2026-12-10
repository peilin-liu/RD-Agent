// Board and training pool names, also used when an older catalog omits labels.
/** @type {Record<string, string>} */
const defaultLabels = {
  all: "全部股票", indices: "指数", csi300: "沪深300", csi500: "中证500", csi1000: "中证1000",
  csi2000: "中证2000", sse50: "上证50", csi_dividend: "中证红利", csi_soe: "中证央企",
  csi_soe_dividend: "央企红利", csi800_consumer: "中证800消费", csi800_healthcare: "中证800医药",
  main_board: "主板", bj_board: "北交所", chinext: "创业板", chinext_board: "创业板",
  star_board: "科创板", custom_6in1: "自定义 6 合 1",
};

/** @param {string} market @param {Record<string, string>} [labels] */
export function marketLabel(market, labels = {}) {
  const label = labels[market] || defaultLabels[market];
  return typeof label === "string" ? label : market;
}

/** @param {string[]} markets @param {Record<string, string>} [labels] */
export function marketSelectOptions(markets, labels) {
  return markets.map(value => {
    const name = marketLabel(value, labels);
    return { value, label: name === value ? value : `${name} · ${value}` };
  });
}
