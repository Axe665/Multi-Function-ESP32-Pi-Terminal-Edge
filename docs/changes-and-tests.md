# 本次改动与测试记录（边仓合并）

日期：2026-12-06
范围：把远端 main 的 UI / 鉴权 / 安全修复，与本机部署副本里长期未入库的修复合到一起。

合并前的状态是两份代码各自漂着：远端 main 有 21 个提交的网页重排与安全加固，
本机 `edge-repo/` 停在第 13 号提交上，压着一批从来没进过 git 的修复
（4 个未跟踪文件 + 7 个文件的改动）。这次以远端 main 为基座把本地那批重贴回来。

## 一、改动清单

### 1. L1-out 建议代理（新增）

| 文件 | 改动 |
|---|---|
| `edge/advice.py` | 新增。边 → 云：`POST {cloud}/api/v1/ai/advice`，25 s 超时；云地址优先 mDNS 发现的，静态地址兜底；mTLS 材料取 `EDGE_CLOUD_CA/CERT/KEY`；失败一律返回 `ok=False` 由端回退规则模板 |
| `edge/model_main.py` | 新增。8443 的入口，`create_app("model")` |
| `edge/pair_main.py` | 新增。8444 的入口，`create_app("pair")` |
| `scripts/run_model_https.sh` | 新增。8443 启动脚本：`--ssl-cert-reqs 2` 强制验客户端证书 |
| `edge/models.py` | 新增 `ModelMetric` / `ModelRequest`：白名单只到 `n/mean/slope/z`，没有 `min/max/subject/values` |
| `edge/roles.py` | 新增 `MODEL_PATHS` / `PAIR_PATHS` 与 `model`、`pair` 两个角色分支；`model` 与 `all` 额外挂 `api.legacy_router` |
| `edge/api.py` | 新增 `POST /api/v1/model/advice`（契约内）与 `POST /v1/model/trend`（`legacy_router`，端侧写死的路径）；`_client_identity()` 只认 `https`，明文入口回 401 `MTLS_REQUIRED` |

为什么两套路径：端侧 `pi_terminal/src/core/EdgePairing.cpp:80` 拼的是
`https://<edge>:8443/v1/model/trend`，没有 `/api` 前缀。改端要动另一个仓库的
PR，所以两边都挂、指向同一个实现。

### 2. 配对与证书

| 文件 | 改动 |
|---|---|
| `edge/security.py` | `issue()` 签发成功时写 `paired_at=COALESCE(paired_at, now)`。此前只写 `cert_fp`，界面判的是 `paired_at`，于是「终端已经换好证书、边永远显示待配对」 |
| `edge/store.py` | `ensure_device(device_id, paired=False)`：登记但不标已配对，用于「先发配对码、还没换证」 |
| `edge/api.py` | `POST /devices/{id}/pair` 与 `POST /devices/{id}/wifi-config` 不再要求设备先存在，改用 `ensure_device(paired=False)`；否则清库后从 mDNS 发现列表里选新设备会被 404 挡住 |

### 3. mDNS 广播地址

| 文件 | 改动 |
|---|---|
| `edge/mdns.py` | `_lan_ip()` 重写：`EDGE_LAN_IP` 优先 → 自动挑私有地址（排除 Clash/VPN 的 `198.18.0.0/15` TUN 网段与 `docker0`/`br-*`/`veth*` 虚拟网桥、优先 `192.168.x`）→ 默认路由兜底 → 回环。旧实现只取默认路由出口，TUN 模式下广播 `198.18.0.1`，设备照着连必然失败（Pi 上 `avahi-browse` 实测过）；10.x / 172.16.x 的网里则会把 docker0 的 `172.17.0.1` 广播出去 |
| `deploy/edge.env.example` | 去掉写死的 `EDGE_LAN_IP=192.168.31.71`，改成注释 + 说明 |

### 4. 网页

| 文件 | 改动 |
|---|---|
| `web/src/App.vue` | 挂上 `<Snackbar />`。`#33` 重排时把 `Snackbar.vue` 与 `useSnack.js` 都写好了，`Access.vue` / `Settings.vue` 也在调 `toast()`，但没有任何地方挂载组件 —— 所有提示都是空操作 |

### 5. 部署

| 文件 | 改动 |
|---|---|
| `deploy/systemd/edge-api.service.in` | 新增。8001，绑 `0.0.0.0`（Pi 要连），`--env-file .env` |
| `deploy/systemd/edge-model-https.service.in` | 新增。8443，走 `scripts/run_model_https.sh` |
| `deploy/systemd/edge-pair-https.service.in` | 新增。8444，仅服务端 TLS |
| `scripts/install_systemd.sh` | 改为只装上述三件套；配置只认仓库根目录的 `.env`（不再生成 `deploy/edge.env`）；`enable` 之后加 `restart`，否则旧单元换不上新 `ExecStart`。上游的 `edge-node/edge-web/edge-mqtt` 模板保留在 `deploy/systemd/` 但不安装（`edge-node` 绑 127.0.0.1、`edge-web` 跑 vite dev，与端侧链路不兼容） |

### 6. 设备状态三态（在线 / 已连接 / 离线）

配对成功不等于有数据：端配好证书、MQTT 连上、心跳在发，但模块还没产出测量值时，
页面原来只有「在线/离线」两种说法，看起来像「端根本没连上」。现在分开说：

| 文件 | 改动 |
|---|---|
| `edge/store.py` | devices 增加 `last_status_at`；`touch_status()` 记服务端收到 status 的时刻；`devices()` 多返回一个 `link_state` |
| `edge/mqtt.py` | `_status` 里调用 `store.touch_status()` |
| `edge/analysis.py` | overview / insufficient 增加 `devices_connected` 计数 |
| `web/src/views/Devices.vue` | 状态列三态：「在线 / 已连接 · 暂无数据 / 离线」，汇总带上已连接台数 |
| `web/src/views/Overview.vue` | 「x/y 台在线」后面补「（n 台已连接 · 暂无数据）」 |

**语义没有放宽**：`online` 仍然只按数据上报（`last_ingest_at`）判定。心跳只用于
`link_state = connected` 这一档提示——因为 status 是 retained 的，设备断电后
broker 还会补发最后一条，拿它算在线就是让死设备永远在线。

### 7. 契约与测试

| 文件 | 改动 |
|---|---|
| `contracts/openapi/edge.yaml` | 由 `scripts/export_openapi.py` 重新导出，新增 `/api/v1/model/advice`（42 条路径） |
| `tests/test_model_advice.py` | 新增 10 条：明文入口必须 401、原始字段必须 `RAW_PAYLOAD_REJECTED`、schema 违规必须 `SCHEMA_INVALID`、两套路径返回同构、7 种上游状态码映射、`model` / `pair` 角色不暴露管理路由 |

## 二、测试结果

| 项 | 结果 |
|---|---|
| `pytest tests/ -q` | **164 passed**（145.75 s），含新增 10 条建议代理用例、6 条在线判定、3 条遗留令牌会话与 4 条 mDNS 地址选择用例 |
| `python scripts/check_openapi.py` | `OpenAPI 覆盖全部 42 条路由` |
| `cd web && npm run build` | 成功，4.82 s；`ChartBox` 分块 1.04 MB（echarts，历史体量，本次未动） |
| 部署态验收 | 见下节 |

## 三、部署态验收（本机 + 树莓派）

把合并结果同步到部署目录（保留 `.env`、`data/`、`.venv`）后重装并重启三服务，
逐项实测：

| 项 | 结果 |
|---|---|
| `GET :8001/api/v1/health` | 200，`auth_required=false`、`admin_token=open` |
| `GET :8001/` 新 UI | 200，导航 rail + 顶栏 + 12 列栅格渲染正常；`总览/设备/分析/接入/设置` 逐页截图无破版 |
| `GET :8444/api/v1/health` | 200 |
| `POST :8444/api/v1/model/advice` | 404（pair 角色只开换证与探活，模型端点不可达） |
| `GET :8443/api/v1/health` 无客户端证书 | 000（TLS 握手即拒，`--ssl-cert-reqs 2` 生效） |
| `GET :8443/api/v1/health` 带 edge-ca 签的客户端证书 | 200 |
| `POST :8443/v1/model/trend` 合法载荷 | 503 `UNREACHABLE`（部署机的 `EDGE_CLOUD_URL` 域名当前解析不了）—— 正是端侧该回退规则模板的路径 |
| `POST :8443/v1/model/trend` 带 `min` 字段 | 422 `RAW_PAYLOAD_REJECTED`，`fields=["min"]` |
| 树莓派 → 边 `:8001` / `:8444` | 200 / 200；Pi 上的终端未重启（按只读口径验收） |

## 四、端不在线 + 重新配对失败：三层原因（2026-12-06 实机定位）

现象：网页显示端离线；在端上断开边再重新配对，提示「配对失败」。三层叠在一起：

1. **Pi 的出网白名单缺 8444 / 18883**（主因）
   `orpi-egress.service` 用 `/usr/local/sbin/orpi-net-egress.sh` 给终端所在 cgroup
   装 nft 规则。Pi 上这份是旧版，只放行 `{443, 8443, 4580}`，其余
   `reject with tcp reset`（现场 `counter packets 62`）。于是端连 8444（配对）
   和 18883（MQTT）都在内核里被 RST，Qt 侧只看到 `Connection refused`。
   终端仓库 `pi_terminal/packaging/net-egress.sh` 已经改成
   `443, 8443, 8444, 4580, 18883`，但 Pi 上没重装 deb，脚本还是旧的。
   现场补端口并重启 `orpi-egress` 后，从终端 cgroup 实测：
   8444 health=200、18883 TCP 通、`redeem` 返回 400（不再是 refused）。

2. **端时钟慢 18 小时 45 分**
   Pi 没有 RTC，两个校时源都被代理拒绝（日志 `Proxy denied connection`），
   `date` 停在关机那一刻（Pi 22:29 vs 真实 17:14）。即使 MQTT 连上，上报的
   `window.to` 也带着同样偏差，而 `devices.online` 原来只看 `last_seen` →
   一台正在上报的设备会被一直显示成离线。本分支改为记录
   `last_ingest_at`（服务端收到消息的时刻）并优先用它判定在线。

3. **配对证书被「断开边」删掉了**
   端上执行断开时删除了 `edge-device.crt` / `edge-device.key`。hypervisor
   重启后读不到证书，broker 侧报
   `tlsv13 alert certificate required`（TLS 握手成功，但客户端没发证书）。
   这一条只能重新配对拿回证书。

## 五、已知注意

- `cryptography` / `FastAPI` 版本不变；没有新增 Python 依赖（`httpx` 本来就有）。
- `data/`、`.env`、`.venv/`、`web/dist/` 都不入库；换机会丢的只有这些，代码不再丢。
- `admin_guard()` 改成会话优先：老 `.env` 里遗留的 `EDGE_ADMIN_TOKEN` 不再让网页
  整页 401；令牌仍可当 Bearer 旁路，只配令牌时会话签名改用令牌做密钥。
- 8001 绑 `0.0.0.0` 是为了让 Pi 连得上，代价是首次部署后必须在设置页设一次
  管理员口令，否则同网段任何人都能配对取码、换证书、改设置。没设时顶栏有
  「未设口令」胶囊，`/health` 也会报 `auth_required=false`。
- 数据兼容：远端只新增 `auth_config` 表（`CREATE TABLE IF NOT EXISTS`），
  `store._migrate()` 会补列，旧库直接能开。
