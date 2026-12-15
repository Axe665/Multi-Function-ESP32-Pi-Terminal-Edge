<script setup>
import { computed, onMounted, ref } from 'vue'
import { api, fmtNum, fmtTime } from '../api'
import PageLead from '../components/PageLead.vue'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'

const devs = ref([])
const batches = ref([])
const error = ref('')

onMounted(async () => {
  try {
    ;[devs.value, batches.value] = await Promise.all([
      api('/devices'),
      api('/batches?limit=8').catch(() => []),
    ])
  } catch (e) {
    error.value = e.message
  }
})

const linkLabel = { wifi: 'Wi-Fi', ethernet: '有线', offline: '离线', unknown: '未知' }
const allOnline = computed(() => devs.value.length > 0 && devs.value.every((d) => d.online))
const onlineCount = computed(() => devs.value.filter((d) => d.online).length)
// link_state 是边的四态：online 有数据 / connected 有心跳没数据 /
// awaiting 刚配对还没等到首条心跳 / offline 心跳丢了。
// 单独数一遍是为了在汇总里说清楚「连着但没数据」，而不是笼统算成离线。
const connected = computed(() => devs.value.filter((d) => d.link_state === 'connected').length)
const AGG_REASON = {
  k_too_small: '人数不足', samples_too_small: '样本不足',
  pending_too_small: '新增样本不足', no_samples: '暂无样本',
}
const stateLabel = (d) => {
  if (d.link_state === 'online') return '在线'
  if (d.link_state === 'awaiting') return '等待心跳'
  if (d.link_state === 'offline') return '离线'
  if (d.agg && d.agg.enabled === false) return '已连接 · 暂无数据（聚合已关闭）'
  const reason = AGG_REASON[d.agg?.reason]
  return reason ? `已连接 · 暂无数据（${reason}）` : '已连接 · 暂无数据'
}
const stateClass = (d) => (d.link_state === 'online' ? 'md-status--ok'
  : d.link_state === 'connected' || d.link_state === 'awaiting' ? 'md-status--notice' : 'md-status--critical')
</script>

<template>
  <Teleport to="#appbar-actions">
    <span class="md-status" :class="allOnline ? 'md-status--ok' : 'md-status--notice'">
      {{ onlineCount }}/{{ devs.length }} 在线<template v-if="connected"> · {{ connected }} 台暂无数据</template>
    </span>
  </Teleport>

  <p v-if="error" class="error">{{ error }}</p>

  <PageLead sub="三台终端：一台带屏跑完整 QML，两台无头只上报数据。边只保留聚合，不接收逐条原始记录。" />

  <div class="md-grid">
    <section class="md-card span-12">
      <div class="md-card-head">
        <h2>设备</h2>
        <span class="meta">点一行看趋势与批次</span>
      </div>

      <div v-if="devs.length" class="md-list device-list">
        <RouterLink
          v-for="d in devs"
          :key="d.device_id"
          :to="`/devices/${d.device_id}`"
          class="md-list-item device-row"
        >
          <span class="md-list-icon"><Icon name="devices" /></span>
          <div class="md-grow">
            <div class="device-head">
              <span class="md-list-title">{{ d.name }}</span>
              <span class="md-status" :class="stateClass(d)">{{ stateLabel(d) }}</span>
            </div>
            <div class="md-list-sub">
              <span class="md-mono">{{ d.device_id }}</span> · {{ d.scene }} ·
              {{ linkLabel[d.link] || '未知' }}
            </div>
            <div v-if="d.metrics?.length" class="device-metrics">
              <span v-for="m in d.metrics.slice(0, 3)" :key="m.metric" class="metric">
                <span class="md-muted">{{ m.label }}</span>
                <b class="md-num">{{ fmtNum(m.mean, m.decimals) }}{{ m.unit }}</b>
              </span>
            </div>
          </div>
          <div class="md-list-trail">
            <span class="md-muted last">{{ fmtTime(d.last_seen) }}</span>
            <Icon name="chevron_right" />
          </div>
        </RouterLink>
      </div>
      <EmptyState v-else compact title="还没有设备上报" hint="终端首次上线上报 status 后会自动出现在这里。" />

      <p class="md-muted hint">
        模块清单来自终端的 status 主题，新模块第一次上报时自动登记。
      </p>
    </section>

    <section class="md-card span-12">
      <div class="md-card-head">
        <h2>最近批次</h2>
        <span class="meta">聚合窗口，不含逐条明细</span>
      </div>
      <div v-if="batches.length" class="md-table-wrap batch-table">
        <table class="md-table md-table--sticky">
          <thead>
            <tr><th>设备</th><th>窗口</th><th class="num">指标</th><th class="num">最小 k</th><th class="num">建议</th><th class="num">收到</th></tr>
          </thead>
          <tbody>
            <tr v-for="b in batches" :key="b.batch_id">
              <td class="md-mono">{{ b.device_id }}</td>
              <td>{{ fmtTime(b.ts_from) }} – {{ fmtTime(b.ts_to) }}</td>
              <td class="num">{{ b.metrics }}</td>
              <td class="num">{{ b.k_min }}</td>
              <td class="num">{{ b.advice || '—' }}</td>
              <td class="num">{{ fmtTime(b.received_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else compact title="还没有收到批次" hint="5 分钟聚合窗口入库后会显示在这里。" />
    </section>
  </div>
</template>

<style scoped>
.error { color: var(--md-error); max-width: var(--content-max); margin: 0 auto var(--space-3); }
.device-row {
  align-items: flex-start;
  padding: var(--space-3);
}
.device-head {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.device-metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  margin-top: 6px;
  font: var(--md-body-small);
}
.metric { white-space: nowrap; }
.metric span:first-child { margin-right: 4px; }
.metric b { font: var(--md-label-medium); color: var(--md-on-surface); }
.md-list-trail { align-self: center; }
.last { font: var(--md-label-medium); }
.hint { margin-top: var(--space-3); font: var(--md-body-small); }
.batch-table { max-height: 400px; }
</style>
