import assert from "node:assert/strict";
import test from "node:test";
import { isPredictionMarket, marketLabel, marketSelectOptions, predictionPoolName } from "../src/utils/marketLabels.js";

test("index names come from the catalog while selection values remain the pool stems", () => {
  const labels = {
    csi_state_owned: "中证国企", csi_state_owned_dividend: "国企红利", sse_composite: "上证综指",
    csi800_healthcare: "中证800医疗卫生", chinext: "创业板指",
  };
  for (const [pool, name] of Object.entries(labels)) {
    assert.equal(marketLabel(pool, labels), name);
    assert.deepEqual(marketSelectOptions([pool], labels), [{ value: pool, label: `${name} · ${pool}` }]);
  }
  assert.equal(marketLabel("csi_soe", labels), "中证央企");
  assert.equal(marketLabel("csi_soe_dividend", labels), "央企红利");
  assert.equal(marketLabel("chinext_board", labels), "创业板");
});

test("older catalogs preserve known labels and new custom pools stay selectable", () => {
  assert.deepEqual(marketSelectOptions(["indices", "main_board", "custom_pool"]), [
    { value: "indices", label: "指数 · indices" },
    { value: "main_board", label: "主板 · main_board" },
    { value: "custom_pool", label: "custom_pool" },
  ]);
});

test("prediction pools are grouped separately with clean labels", () => {
  assert.equal(isPredictionMarket("pred:all_valueback"), true);
  assert.equal(isPredictionMarket("all"), false);
  assert.equal(predictionPoolName("pred:csi300_valueback"), "csi300_valueback");
  assert.equal(marketLabel("pred:all_valueback"), "预测 · all_valueback");
  assert.deepEqual(
    marketSelectOptions(["all", "csi300", "pred:all_valueback", "pred:csi300_valueback"], {
      "pred:all_valueback": "预测 · all_valueback",
    }),
    [
      {
        label: "预测股票池",
        options: [
          { value: "pred:all_valueback", label: "预测 · all_valueback" },
          { value: "pred:csi300_valueback", label: "预测 · csi300_valueback" },
        ],
      },
      {
        label: "指数 / 股票池",
        options: [
          { value: "all", label: "全部股票 · all" },
          { value: "csi300", label: "沪深300 · csi300" },
        ],
      },
    ],
  );
});
