<template>
  <div class="settings-viewer" v-loading="loading">
    <div class="settings-header">
      <div class="title-block">
        <h1>系统设置与行情源管理</h1>
        <p class="subtitle">
          配置文件：<code>{{ settings?.config_path || '~/.rd-agent/config.json' }}</code>
          <el-tag
            v-if="settings"
            size="small"
            :type="settings.config_exists ? 'success' : 'warning'"
            effect="light"
            style="margin-left: 8px"
          >
            {{ settings.config_exists ? '已加载自定义配置' : '使用内置默认配置' }}
          </el-tag>
        </p>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="loadSettings" :loading="loading">刷新配置</el-button>
      </div>
    </div>

    <el-alert v-if="errorMsg" :title="errorMsg" type="error" show-icon style="margin-bottom: 16px" />

    <!-- Section 1: Tongdaxin Server Pool & Manual Probe -->
    <section class="settings-card">
      <div class="card-header">
        <div>
          <h2>通达信 (TDX) 国内行情主站池</h2>
          <p class="card-desc">
            盘中点击「获取实时行情」时不会每次重新探测服务器，而是直接按游标轮换此处保存的国内 7709 主站列表（缓存于
            <code>{{ tdx?.cache_path || '~/.rd-agent/tdx_servers.json' }}</code>，绝不写入 Qlib 数据目录）。
          </p>
        </div>
        <el-button
          type="primary"
          :icon="Connection"
          :loading="probing"
          @click="onProbeTdx"
        >
          {{ probing ? '正在探测国内主站…' : '探测 TDX 服务器' }}
        </el-button>
      </div>

      <div class="stats-grid" v-if="tdx">
        <div class="stat-item">
          <span class="stat-label">主站池来源</span>
          <span class="stat-value">
            <el-tag :type="tdx.source_mode === 'persisted_probe' ? 'success' : 'info'" size="small">
              {{ tdx.source_mode === 'persisted_probe' ? '已探测持久化' : '内置默认池（待探测）' }}
            </el-tag>
          </span>
        </div>
        <div class="stat-item">
          <span class="stat-label">可用 / 候选国内主站</span>
          <span class="stat-value highlight">{{ tdx.healthy_count }} <small>/ {{ tdx.total_candidates }} 台</small></span>
        </div>
        <div class="stat-item">
          <span class="stat-label">单次轮换窗口 / 当前游标</span>
          <span class="stat-value">每次 {{ tdx.window_size }} 台 <small>（游标 #{{ tdx.cursor }}）</small></span>
        </div>
        <div class="stat-item">
          <span class="stat-label">上次探测时间</span>
          <span class="stat-value">{{ tdx.probed_at || '尚未手动探测' }}</span>
        </div>
      </div>

      <div class="table-toolbar" v-if="tdx?.servers?.length">
        <el-input
          v-model="serverFilter"
          placeholder="搜索主站名称、IP 或来源…"
          clearable
          size="small"
          style="width: 280px"
        />
        <span class="filter-count">显示 {{ filteredServers.length }} / {{ tdx.servers.length }} 台可用主站</span>
      </div>

      <el-table
        v-if="tdx?.servers?.length"
        :data="filteredServers"
        size="small"
        max-height="360"
        stripe
        border
        style="width: 100%"
      >
        <el-table-column prop="rank" label="#" width="60" align="center" />
        <el-table-column prop="name" label="主站名称" min-width="180" />
        <el-table-column prop="host" label="地址 (IP:Port)" width="180">
          <template #default="{ row }">
            <code>{{ row.host }}</code>
          </template>
        </el-table-column>
        <el-table-column prop="source" label="来源" width="140">
          <template #default="{ row }">
            <el-tag size="small" effect="plain">{{ row.source }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="latency_ms" label="探测延迟" width="120" align="right">
          <template #default="{ row }">
            <span v-if="row.latency_ms != null" :class="latencyClass(row.latency_ms)">
              {{ row.latency_ms.toFixed(1) }} ms
            </span>
            <span v-else class="muted">未测速</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="120" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.in_cooldown" type="warning" size="small">
              冷却 ({{ row.cooldown_remaining_sec }}s)
            </el-tag>
            <el-tag v-else type="success" size="small">可用</el-tag>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- Section 2: Region Configurations -->
    <section class="settings-card" v-if="settings">
      <div class="card-header">
        <div>
          <h2>各市场 Region 配置与实时状态</h2>
          <p class="card-desc">默认 Region：<strong>{{ (settings.default_region || 'cn').toUpperCase() }}</strong></p>
        </div>
      </div>

      <el-tabs v-model="activeRegionTab" class="region-tabs">
        <el-tab-pane
          v-for="reg in settings.available_regions"
          :key="reg"
          :name="reg"
          :label="reg.toUpperCase()"
        >
          <div v-if="settings.regions?.[reg]" class="region-detail">
            <div class="stats-grid">
              <div class="stat-item">
                <span class="stat-label">加载状态</span>
                <span class="stat-value">
                  <el-tag :type="settings.regions[reg].loaded ? 'success' : 'danger'" size="small">
                    {{ settings.regions[reg].loaded ? '已就绪' : '未就绪' }}
                  </el-tag>
                </span>
              </div>
              <div class="stat-item">
                <span class="stat-label">本地落盘数据范围</span>
                <span class="stat-value">
                  {{ settings.regions[reg].disk_data_range?.start || '-' }} ~ {{ settings.regions[reg].disk_data_range?.end || '-' }}
                </span>
              </div>
              <div class="stat-item">
                <span class="stat-label">内存实时叠加</span>
                <span class="stat-value">
                  <el-tag v-if="settings.regions[reg].realtime?.active" type="success" size="small">
                    已激活 ({{ settings.regions[reg].realtime.trade_date }} {{ settings.regions[reg].realtime.quote_time || '' }})
                  </el-tag>
                  <el-tag v-else type="info" size="small">未激活</el-tag>
                </span>
              </div>
              <div class="stat-item">
                <span class="stat-label">标的数 / 股票池数</span>
                <span class="stat-value">
                  {{ settings.regions[reg].symbols_count ?? 0 }} 只 / {{ settings.regions[reg].markets?.length ?? 0 }} 个池
                </span>
              </div>
            </div>

            <el-alert
              v-if="!settings.regions[reg].loaded && settings.regions[reg].error"
              :title="settings.regions[reg].error"
              type="warning"
              :closable="false"
              style="margin-bottom: 12px"
            />

            <div class="kv-list">
              <div class="kv-row">
                <span class="kv-key">Qlib 数据目录 (qlib_data_path)</span>
                <code class="kv-val">{{ settings.regions[reg].config?.qlib_data_path || '-' }}</code>
              </div>
              <div class="kv-row">
                <span class="kv-key">标的目录 (symbols_path)</span>
                <code class="kv-val">{{ settings.regions[reg].config?.symbols_path || '-' }}</code>
              </div>
              <div class="kv-row">
                <span class="kv-key">行业分类 CSV (industry_csv_path)</span>
                <code class="kv-val">{{ settings.regions[reg].config?.industry_csv_path || '-' }}</code>
              </div>
              <div class="kv-row">
                <span class="kv-key">预测股票池目录 (prediction_pools_dir)</span>
                <code class="kv-val">{{ settings.regions[reg].config?.prediction_pools_dir || '-' }}</code>
              </div>
              <div class="kv-row">
                <span class="kv-key">默认股票池 / 基准 / 默认复权</span>
                <span class="kv-val">
                  <code>{{ settings.regions[reg].config?.market || '-' }}</code> ·
                  <code>{{ settings.regions[reg].config?.benchmark || '-' }}</code> ·
                  <code>{{ settings.regions[reg].config?.price_adjustment || 'qfq' }}</code>
                </span>
              </div>
            </div>

            <div class="expr-groups">
              <details class="expr-details" open>
                <summary>K 线与技术指标表达式 (ohlcv_fields & tech_fields)</summary>
                <div class="expr-grid">
                  <div
                    v-for="(expr, alias) in { ...(settings.regions[reg].config?.ohlcv_fields || {}), ...(settings.regions[reg].config?.tech_fields || {}) }"
                    :key="String(alias)"
                    class="expr-chip"
                  >
                    <span class="alias">{{ alias }}</span>
                    <code>{{ expr }}</code>
                  </div>
                </div>
              </details>

              <details class="expr-details" v-if="Object.keys(settings.regions[reg].config?.pit_factors || {}).length">
                <summary>估值与财务因子表达式 (pit_factors)</summary>
                <div class="expr-grid">
                  <div
                    v-for="(expr, alias) in settings.regions[reg].config.pit_factors"
                    :key="String(alias)"
                    class="expr-chip"
                  >
                    <span class="alias">{{ alias }}</span>
                    <code>{{ expr }}</code>
                  </div>
                </div>
              </details>

              <details
                class="expr-details"
                v-if="Object.keys(settings.regions[reg].config?.chips?.price_fields || {}).length || Object.keys(settings.regions[reg].config?.chips?.rate_fields || {}).length"
              >
                <summary>
                  多尺度筹码配置 (chips · source={{ settings.regions[reg].config?.chips?.price_adjustment || 'qfq' }})
                </summary>
                <div class="expr-grid">
                  <div
                    v-for="(expr, alias) in { ...(settings.regions[reg].config?.chips?.price_fields || {}), ...(settings.regions[reg].config?.chips?.rate_fields || {}) }"
                    :key="String(alias)"
                    class="expr-chip"
                  >
                    <span class="alias">{{ alias }}</span>
                    <code>{{ expr }}</code>
                  </div>
                </div>
              </details>
            </div>
          </div>
        </el-tab-pane>
      </el-tabs>
    </section>

    <!-- Section 3: Runtime Paths, Scenario Splits & Raw JSON -->
    <section class="settings-card" v-if="settings">
      <div class="card-header">
        <div>
          <h2>服务环境与训练区间配置</h2>
        </div>
      </div>

      <div class="kv-list" style="margin-bottom: 14px">
        <div class="kv-row">
          <span class="kv-key">UI 服务端口</span>
          <code class="kv-val">{{ settings.ui_setting?.port }}</code>
        </div>
        <div class="kv-row">
          <span class="kv-key">Trace 日志存储路径</span>
          <code class="kv-val">{{ settings.ui_setting?.log_trace_path }}</code>
        </div>
        <div class="kv-row">
          <span class="kv-key">前端静态资源路径</span>
          <code class="kv-val">{{ settings.ui_setting?.static_path }}</code>
        </div>
        <div class="kv-row">
          <span class="kv-key">预测结果根目录 (PREDICTION_ROOT)</span>
          <code class="kv-val">{{ settings.ui_setting?.prediction_root }}</code>
        </div>
      </div>

      <el-table v-if="scenarioRows.length" :data="scenarioRows" size="small" border style="width: 100%; margin-bottom: 14px">
        <el-table-column prop="scenario" label="场景 (Scenario)" width="150" />
        <el-table-column prop="train" label="训练区间 (Train)" />
        <el-table-column prop="valid" label="验证区间 (Valid)" />
        <el-table-column prop="test" label="测试区间 (Test)" />
      </el-table>

      <details class="raw-json-panel">
        <summary>查看原始配置文件 JSON ({{ settings.config_path }})</summary>
        <pre class="json-pre">{{ formattedRawConfig }}</pre>
      </details>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { Connection, Refresh } from "@element-plus/icons-vue";
import { getSystemSettings, probeTdxServers } from "@/utils/api";
import type { TdxPoolStatus } from "@/utils/api";

const loading = ref(false);
const probing = ref(false);
const errorMsg = ref("");
const settings = ref<Awaited<ReturnType<typeof getSystemSettings>> | null>(null);
const tdx = ref<TdxPoolStatus | null>(null);
const activeRegionTab = ref("cn");
const serverFilter = ref("");

const filteredServers = computed(() => {
  const list = tdx.value?.servers || [];
  const kw = serverFilter.value.trim().toLowerCase();
  if (!kw) return list;
  return list.filter(
    (s) =>
      s.host.toLowerCase().includes(kw) ||
      (s.name || "").toLowerCase().includes(kw) ||
      (s.source || "").toLowerCase().includes(kw)
  );
});

const scenarioRows = computed(() => {
  const sc = settings.value?.scenarios || {};
  return Object.entries(sc).map(([k, v]: [string, any]) => ({
    scenario: k.toUpperCase(),
    train: `${v?.train_start || '?'} ~ ${v?.train_end || '?'}`,
    valid: `${v?.valid_start || '?'} ~ ${v?.valid_end || '?'}`,
    test: `${v?.test_start || '?'} ~ ${v?.test_end || '至今'}`,
  }));
});

const formattedRawConfig = computed(() =>
  JSON.stringify(settings.value?.raw_config || {}, null, 2)
);

function latencyClass(ms: number): string {
  if (ms < 30) return "lat-fast";
  if (ms < 80) return "lat-mid";
  return "lat-slow";
}

async function loadSettings() {
  loading.value = true;
  errorMsg.value = "";
  try {
    const res = await getSystemSettings();
    if (!res || (res as any).error) {
      throw new Error((res as any)?.error || "加载系统配置失败");
    }
    settings.value = res;
    tdx.value = res.tdx || null;
    if (res.default_region && res.available_regions?.includes(res.default_region)) {
      activeRegionTab.value = res.default_region;
    } else if (res.available_regions?.length) {
      activeRegionTab.value = res.available_regions[0];
    }
  } catch (e: any) {
    errorMsg.value = e?.message || String(e);
  } finally {
    loading.value = false;
  }
}

async function onProbeTdx() {
  if (probing.value) return;
  probing.value = true;
  try {
    const res = await probeTdxServers();
    const errPayload = (res as any)?.data || res;
    if (!res || res.status === "error" || errPayload?.error) {
      throw new Error(errPayload?.error || "探测 TDX 主站失败");
    }
    tdx.value = res;
    ElMessage.success(
      `探测完成：共发现 ${res.healthy_count}/${res.total_candidates} 台可用国内主站（耗时 ${res.elapsed_sec ?? '?'}s，已保存至 ${res.cache_path}）`
    );
  } catch (e: any) {
    ElMessage.error(`探测 TDX 服务器失败: ${e?.message || e}`);
  } finally {
    probing.value = false;
  }
}

onMounted(() => {
  loadSettings();
});
</script>

<style scoped lang="scss">
.settings-viewer {
  max-width: 1280px;
  margin: 0 auto;
  padding: 2.2rem 1.5rem 3rem;
  color: #1f2937;
}

.settings-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 20px;

  h1 {
    margin: 0 0 6px;
    font-size: 1.5rem;
    font-weight: 700;
    color: #111827;
  }

  .subtitle {
    margin: 0;
    font-size: 0.875rem;
    color: #6b7280;
  }
}

.settings-card {
  background: #ffffff;
  border: 1px solid #e5e7eb;
  border-radius: 12px;
  padding: 20px 22px;
  margin-bottom: 20px;
  box-shadow: 0 4px 14px rgba(17, 24, 39, 0.04);

  .card-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
    margin-bottom: 16px;

    h2 {
      margin: 0 0 4px;
      font-size: 1.125rem;
      font-weight: 700;
      color: #111827;
    }

    .card-desc {
      margin: 0;
      font-size: 0.85rem;
      color: #6b7280;
      line-height: 1.5;
    }
  }
}

.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 12px;
  margin-bottom: 16px;

  .stat-item {
    background: #f9fafb;
    border: 1px solid #f3f4f6;
    border-radius: 8px;
    padding: 10px 14px;
    display: flex;
    flex-direction: column;
    gap: 4px;

    .stat-label {
      font-size: 0.78rem;
      color: #6b7280;
    }

    .stat-value {
      font-size: 0.95rem;
      font-weight: 600;
      color: #111827;

      &.highlight {
        color: #2563eb;
        font-size: 1.1rem;
      }

      small {
        font-weight: 400;
        color: #6b7280;
        font-size: 0.82rem;
      }
    }
  }
}

.table-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;

  .filter-count {
    font-size: 0.82rem;
    color: #6b7280;
  }
}

.kv-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  background: #f9fafb;
  border-radius: 8px;
  padding: 12px 16px;

  .kv-row {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    font-size: 0.86rem;
    border-bottom: 1px dashed #e5e7eb;
    padding-bottom: 6px;

    &:last-child {
      border-bottom: none;
      padding-bottom: 0;
    }

    .kv-key {
      color: #4b5563;
      font-weight: 500;
    }

    .kv-val {
      color: #111827;
      word-break: break-all;
    }
  }
}

.expr-groups {
  margin-top: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.expr-details,
.raw-json-panel {
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 8px 14px;
  background: #fcfcfd;

  summary {
    cursor: pointer;
    font-weight: 600;
    font-size: 0.88rem;
    color: #374151;
    padding: 4px 0;
  }
}

.expr-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
  gap: 8px;
  margin-top: 10px;

  .expr-chip {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    background: #fff;
    border: 1px solid #e5e7eb;
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 0.8rem;

    .alias {
      font-weight: 600;
      color: #374151;
    }

    code {
      color: #2563eb;
      font-size: 0.78rem;
    }
  }
}

.json-pre {
  margin: 10px 0 4px;
  padding: 12px;
  background: #111827;
  color: #e5e7eb;
  border-radius: 6px;
  font-size: 0.8rem;
  line-height: 1.5;
  max-height: 380px;
  overflow: auto;
}

code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  background: rgba(37, 99, 235, 0.06);
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 0.84em;
}

.lat-fast {
  color: #16a34a;
  font-weight: 600;
}
.lat-mid {
  color: #2563eb;
  font-weight: 500;
}
.lat-slow {
  color: #d97706;
}
.muted {
  color: #9ca3af;
}
</style>
