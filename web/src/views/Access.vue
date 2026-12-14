<script setup>
import { computed, onMounted, ref } from 'vue'
import { api, fmtTime } from '../api'
import PageLead from '../components/PageLead.vue'
import KpiRow from '../components/KpiRow.vue'
import ChartBox from '../components/ChartBox.vue'
import EmptyState from '../components/EmptyState.vue'
import MdDialog from '../components/md/MdDialog.vue'
import MdSelect from '../components/md/MdSelect.vue'
import MdTextField from '../components/md/MdTextField.vue'
import { chartTokens, useTheme } from '../lib/theme'
import { useSnack } from '../components/useSnack'

const disc = ref(null)
const certs = ref([])
const codes = ref([])
const error = ref('')
const picked = ref('')
const wifi = ref({ ssid: '', psk: '', country: 'CN' })
const wifiOut = ref(null)
const unbindOpen = ref(false)
const unbindTarget = ref(null)
const unbindBusy = ref(false)
const unbindError = ref('')
const { toast } = useSnack()
const { theme } = useTheme()
const tk = computed(() => chartTokens(theme.value))

const linkLabel = { wifi: 'Wi-Fi', ethernet: '有线', offline: '离线', unknown: '未知' }
// 端 status 里的 agg.reason：连上了但没数据时，把原因直接写在状态行里，
// 否则「已连接 · 暂无数据」分不清是 k 不足、样本不足还是还没模块数据。
const AGG_REASON = {
  k_too_small: '人数不足',
  samples_too_small: '样本不足',
  pending_too_small: '新增样本不足',
  no_samples: '暂无样本',
}
function stateLine(d) {
  if (!d.paired) return '未接入'
  if (d.link_state === 'online') return '在线'
  if (d.link_state === 'awaiting') return '等待心跳'
  if (d.link_state === 'offline') return '离线'
  if (d.agg && d.agg.enabled === false) return '已连接 · 暂无数据（聚合已关闭）'
  const reason = AGG_REASON[d.agg?.reason]
  return reason ? `已连接 · 暂无数据（${reason}）` : '已连接 · 暂无数据'
}
const stateClass = (d) => {
  if (!d.paired) return 'md-status--idle'
  if (d.link_state === 'online') return 'md-status--ok'
  if (d.link_state === 'offline') return 'md-status--critical'
  return 'md-status--notice'
}
const devices = computed(() => disc.value?.devices || [])
const deviceOptions = computed(() =>
  devices.value.map((d) => ({
    value: d.device_id,
    label: `${d.device_id}${d.paired ? '（已配对，将签发新码）' : ''}`,
  })))
const paired = computed(() => devices.value.filter((d) => d.paired).length)
const expiring = computed(() => certs.value.filter((c) => c.expiring).length)
const kpis = computed(() => [
  { label: '已接入', value: paired.value, note: `${devices.value.length - paired.value} 台待配对` },
  { label: '证书', value: certs.value.length, note: '365 天有效期' },
  { label: '30 天内到期', value: expiring.value, note: '到期前 30 天续期' },
  { label: '吊销', value: certs.value.filter((c) => c.revoked).length, note: 'CRL 可下载' },
])

// 证书到期分布：30 天内、31–90、91–180、更远
const certOption = computed(() => {
  const t = tk.value
  const n = [0, 0, 0, 0]
  for (const c of certs.value) {
    const d = c.days_left ?? 999
    n[d <= 30 ? 0 : d <= 90 ? 1 : d <= 180 ? 2 : 3] += 1
  }
  return {
    grid: { left: 4, right: 8, top: 18, bottom: 4, containLabel: true },
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    xAxis: { type: 'category', data: ['≤30 天', '31–90', '91–180', '>180'], axisLabel: { fontSize: 12, color: t.axis },
             axisLine: { lineStyle: { color: t.split } }, axisTick: { show: false } },
    yAxis: { type: 'value', minInterval: 1, splitNumber: 3, splitLine: { lineStyle: { color: t.split } },
             axisLabel: { fontSize: 11, color: t.axis } },
    series: [{
      type: 'bar', data: n, barMaxWidth: 30,
      itemStyle: { color: (p) => (p.dataIndex === 0 && p.value ? t.critical : t.line), borderRadius: [4, 4, 0, 0] },
      label: { show: true, position: 'top', fontSize: 12, color: t.axis },
    }],
  }
})

const linkOption = computed(() => {
  const t = tk.value
  const labels = ['有线', 'Wi-Fi', '未知']
  const n = [0, 0, 0]
  for (const d of devices.value) {
    n[d.link === 'ethernet' ? 0 : d.link === 'wifi' ? 1 : 2] += 1
  }
  return {
    grid: { left: 4, right: 8, top: 18, bottom: 4, containLabel: true },
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    xAxis: { type: 'category', data: labels, axisLabel: { fontSize: 12, color: t.axis },
             axisLine: { lineStyle: { color: t.split } }, axisTick: { show: false } },
    yAxis: { type: 'value', minInterval: 1, splitNumber: 3, splitLine: { lineStyle: { color: t.split } },
             axisLabel: { fontSize: 11, color: t.axis } },
    series: [{
      type: 'bar', data: n, barMaxWidth: 30,
      itemStyle: { color: t.palette[1], borderRadius: [3, 3, 0, 0] },
      label: { show: true, position: 'top', fontSize: 12, color: t.axis },
    }],
  }
})

async function load() {
  try {
    ;[disc.value, certs.value, codes.value] = await Promise.all([
      api('/discovery').catch(() => null),
      api('/certs').catch(() => []),
      api('/pair-codes').catch(() => []),
    ])
    if (!picked.value || !deviceOptions.value.some((o) => o.value === picked.value)) {
      picked.value = devices.value[0]?.device_id || ''
    }
  } catch (e) {
    error.value = e.message
  }
}

async function pair() {
  try {
    const r = await api(`/devices/${encodeURIComponent(picked.value)}/pair`, { method: 'POST' })
    toast(`配对码 ${r.code}，${Math.round(r.ttl_s / 60)} 分钟内有效`)
    await load()
  } catch (e) {
    toast(`生成失败：${e.message}`)
  }
}

async function makeWifi() {
  try {
    wifiOut.value = await api(`/devices/${encodeURIComponent(picked.value)}/wifi-config`,
      { method: 'POST', body: wifi.value })
    toast('已生成配置，复制到 U 盘根目录')
  } catch (e) {
    toast(`生成失败：${e.message}`)
  }
}

function startUnbind(d) {
  unbindTarget.value = d
  unbindError.value = ''
  unbindOpen.value = true
}

async function confirmUnbind() {
  const d = unbindTarget.value
  if (!d) return
  unbindBusy.value = true
  unbindError.value = ''
  try {
    await api(`/devices/${encodeURIComponent(d.device_id)}`, { method: 'DELETE' })
    toast(`已解绑 ${d.device_id}`)
    unbindOpen.value = false
    unbindTarget.value = null
    await load()
  } catch (e) {
    unbindError.value = e.message
  } finally {
    unbindBusy.value = false
  }
}

function download(path) {
  window.open(path, '_blank', 'noopener')
}

onMounted(load)
</script>

<template>
  <p v-if="error" class="error">{{ error }}</p>

  <PageLead sub="mDNS 发现、一次性配对码、证书与吊销；组播不可用时退化为登记清单。" />

  <div class="md-grid">
    <KpiRow :items="kpis" />

    <section class="md-card span-6">
      <div class="md-card-head">
        <h2>证书到期分布</h2>
        <span class="meta">按剩余天数分桶</span>
      </div>
      <ChartBox :option="certOption" height="150px" label="证书按剩余天数分桶"
                :empty="!certs.length" empty-text="还没有证书" />
    </section>

    <section class="md-card span-6">
      <div class="md-card-head">
        <h2>链路类型</h2>
        <span class="meta">已登记设备</span>
      </div>
      <ChartBox :option="linkOption" height="150px" label="设备按链路类型统计"
                :empty="!devices.length" empty-text="还没有登记的设备" />
    </section>

    <section class="md-card span-8">
      <div class="md-card-head">
        <h2>发现的设备与配对</h2>
        <span class="meta">{{ devices.length }} 台</span>
      </div>

      <div v-if="devices.length" class="md-table-wrap dev-table">
        <table class="md-table md-table--sticky">
          <thead>
            <tr><th>设备</th><th>型号 / 版本</th><th>链路</th><th>配对</th><th>连接状态</th><th>操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="d in devices" :key="d.device_id">
              <td>
                <strong>{{ d.device_id }}</strong>
                <div class="md-muted small">{{ d.scene || '—' }}，{{ d.source === 'mdns' ? 'mDNS' : '已登记' }}</div>
              </td>
              <td>
                {{ d.model || '—' }}
                <div class="md-mono small md-muted">{{ d.fw || '—' }}</div>
              </td>
              <td>{{ linkLabel[d.link] || '未知' }}</td>
              <td>
                <span class="md-status" :class="d.paired ? 'md-status--ok' : 'md-status--notice'">
                  {{ d.paired ? '已配对' : '待配对' }}
                </span>
              </td>
              <td>
                <span class="md-status" :class="stateClass(d)">{{ stateLine(d) }}</span>
              </td>
              <td>
                <md-text-button
                  v-if="d.paired"
                  class="danger"
                  type="button"
                  @click="startUnbind(d)"
                >解绑</md-text-button>
                <span v-else class="md-muted">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else compact title="没有发现任何终端"
                  hint="终端广播 _orpi-device._tcp，组播不可用时退回已登记清单。" />

      <hr class="md-divider pair-divider" />

      <div class="pair">
        <MdSelect v-model="picked" class="pair-select" label="要配对的设备" :options="deviceOptions" />
        <md-filled-button type="button" :disabled="!picked" @click="pair">生成配对码</md-filled-button>
      </div>
      <p class="md-muted small hint">
        配对码 6 位、10 分钟有效，绑定设备公钥指纹，一次性使用；同一设备 5 次失败锁 10 分钟。
      </p>

      <ol class="steps md-muted small">
        <li><b>发现</b>终端广播 _orpi-device._tcp，组播被挡时退回已登记清单</li>
        <li><b>配对</b>生成配对码，终端带自己的公钥指纹兑换一次</li>
        <li><b>签发</b>终端提交 CSR，边签 365 天证书，私钥不出终端</li>
        <li><b>续期</b>到期前 30 天提醒，终端带新 CSR 调 /devices/{id}/renew，边不代签</li>
      </ol>
    </section>

    <section class="md-card span-4">
      <div class="md-card-head">
        <h2>证书</h2>
        <span class="meta">{{ certs.length }} 张</span>
      </div>

      <div class="ca-fp">
        <span class="md-muted small">CA 指纹</span>
        <span class="md-mono fp">{{ disc?.edge?.ca_fp || '—' }}</span>
      </div>

      <div v-if="certs.length" class="md-table-wrap cert-table">
        <table class="md-table md-table--sticky">
          <thead><tr><th>设备</th><th class="num">剩余</th><th class="num">序列号</th></tr></thead>
          <tbody>
            <tr v-for="c in certs" :key="c.serial">
              <td>
                {{ c.device_id }}
                <div class="md-muted small">{{ fmtTime(c.issued_at) }} 签发</div>
              </td>
              <td class="num">
                <span v-if="c.expiring" class="md-status md-status--notice">{{ c.days_left }} 天</span>
                <span v-else>{{ c.days_left }} 天</span>
              </td>
              <td class="num md-mono">{{ String(c.serial).slice(0, 10) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else compact title="还没有签发过证书" />

      <div class="links">
        <md-filled-tonal-button type="button" @click="download('/api/v1/ca.crt')">下载 CA</md-filled-tonal-button>
        <md-text-button type="button" @click="download('/api/v1/crl.pem')">下载 CRL</md-text-button>
      </div>
    </section>

    <section class="md-card span-6">
      <div class="md-card-head">
        <h2>WiFi 配置</h2>
        <span class="meta">给无头终端</span>
      </div>
      <div class="wifi-grid">
        <MdTextField v-model="wifi.ssid" label="SSID" />
        <MdTextField v-model="wifi.psk" type="password" label="WPA2 口令（8–63）" />
        <MdTextField v-model="wifi.country" class="country" label="国家码" maxlength="2" />
      </div>
      <div class="wifi-actions">
        <md-filled-button type="button" :disabled="!wifi.ssid || !wifi.psk" @click="makeWifi">
          生成配置
        </md-filled-button>
      </div>
      <p class="md-muted small hint">
        口令只在本次请求中使用，不落库，不写审计。生成后复制到 U 盘根目录。
      </p>
      <pre v-if="wifiOut" class="conf">{{ wifiOut.content }}</pre>
    </section>

    <section class="md-card span-6">
      <div class="md-card-head">
        <h2>最近的配对码</h2>
        <span class="meta">{{ codes.length }} 个</span>
      </div>
      <div v-if="codes.length" class="md-list">
        <div v-for="c in codes.slice(0, 5)" :key="c.code" class="md-list-item">
          <div class="md-grow">
            <div class="md-mono code">{{ c.code }}</div>
            <div class="md-muted small">{{ c.device_id || '—' }}，{{ c.attempts }} 次尝试</div>
          </div>
          <span class="md-status"
                :class="c.used_at ? 'md-status--ok' : c.locked_until ? 'md-status--critical' : 'md-status--notice'">
            {{ c.used_at ? '已使用' : c.locked_until ? '已锁定' : '待使用' }}
          </span>
        </div>
      </div>
      <EmptyState v-else compact title="还没有生成过配对码" />
    </section>
  </div>

  <MdDialog v-model="unbindOpen" :title="unbindTarget ? `解绑 ${unbindTarget.device_id}？` : '解绑设备？'">
    <p v-if="unbindTarget" class="dialog-text">
      解绑 {{ unbindTarget.device_id }} 会吊销证书并删除登记，端需要重新配对。
    </p>
    <p v-if="unbindError" class="dialog-error" role="alert">{{ unbindError }}</p>
    <template #actions>
      <md-text-button type="button" :disabled="unbindBusy" @click="unbindOpen = false">取消</md-text-button>
      <md-filled-button class="danger-filled" type="button" :disabled="unbindBusy" @click="confirmUnbind">
        确定解绑
      </md-filled-button>
    </template>
  </MdDialog>
</template>

<style scoped>
.error { color: var(--md-error); max-width: var(--content-max); margin: 0 auto var(--space-3); }
.small { font: var(--md-body-small); }
.hint { margin-top: var(--space-3); }

.dev-table { max-height: 360px; }
.cert-table { max-height: 320px; margin-top: var(--space-3); }
.pair-divider { margin: var(--space-4) 0; }
.pair {
  display: flex;
  align-items: flex-end;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.pair-select { flex: 1 1 260px; max-width: 480px; width: auto; }
.steps {
  margin: var(--space-3) 0 0;
  padding-left: 18px;
  display: grid;
  gap: var(--space-2);
}
.steps b { color: var(--md-on-surface); font-weight: 500; }

.ca-fp {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-3);
  border-radius: var(--md-shape-sm);
  background: var(--md-surface-container-high);
}
.fp {
  font-size: 12px;
  overflow-wrap: anywhere;
  word-break: break-all;
  user-select: all;
}

.links { display: flex; gap: var(--space-2); margin-top: var(--space-4); flex-wrap: wrap; align-items: center; }
.code { font-size: 15px; letter-spacing: 0.08em; }

.wifi-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.2fr) minmax(0, 1.2fr) 110px;
  gap: var(--space-3);
  align-items: start;
}
.wifi-actions { margin-top: var(--space-3); display: flex; gap: var(--space-2); flex-wrap: wrap; }
.conf {
  margin-top: var(--space-3);
  padding: var(--space-3);
  background: var(--md-surface-container-high);
  border-radius: var(--md-shape-sm);
  font: var(--md-body-small);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 240px;
  overflow: auto;
}

.dialog-text { font: var(--md-body-medium); color: var(--md-on-surface); }
.dialog-error { margin: 0; font: var(--md-body-small); color: var(--md-error); }

.danger {
  --md-text-button-label-text-color: var(--md-error);
  --md-text-button-hover-label-text-color: var(--md-error);
  --md-text-button-focus-label-text-color: var(--md-error);
  --md-text-button-hover-state-layer-color: var(--md-error);
  --md-text-button-pressed-state-layer-color: var(--md-error);
}
.danger-filled {
  --md-filled-button-container-color: var(--md-error);
  --md-filled-button-label-text-color: var(--md-on-error);
  --md-filled-button-hover-label-text-color: var(--md-on-error);
  --md-filled-button-focus-label-text-color: var(--md-on-error);
}

@media (max-width: 1099px) {
  .wifi-grid { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
  .wifi-grid .country { grid-column: span 1; }
}
</style>
