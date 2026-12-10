import assert from "node:assert/strict";
import test from "node:test";
import { marketLabel, marketSelectOptions } from "../src/utils/marketLabels.js";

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
