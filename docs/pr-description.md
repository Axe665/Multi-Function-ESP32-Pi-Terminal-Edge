## 这个 PR 在做什么

main 上的网页 M3 重排、管理员会话、`#29`–`#32` 那批安全修复**一行不动**。
补的是端侧真正在用的几块——它们之前只存在一台机器的部署目录里，从来没进过 git。

## 之前端连不上，是三个独立的坑

### 1. 端拿不到建议：`/v1/model/trend` 这个端点根本不存在

端侧 `EdgePairing::pairedEndpoint()` 拼的是 `https://<edge>:8443/v1/model/trend`。
main 上没有这个路由，也没有 8443 的服务。表现是配对成功之后建议永远是规则模板，
日志里只有一句 `NO_ADVICE`——不报错、不超时，就是没有。

补法：新增 `edge/advice.py`（边 → 云）、`edge/model_main.py`（8443）、
`edge/pair_main.py`（8444）、`scripts/run_model_https.sh`；`roles.py` 加 `model` / `pair`
两个角色——8443 只挂建议与探活，8444 只挂换证与探活，设备证书不会变成内网万能钥匙。
`/v1/model/trend`（端写死的）和 `/api/v1/model/advice`（规范路径，进契约）两个都挂，
指向同一个实现。

### 2. 配对了，界面永远显示「待配对」

`security.issue()` 签发证书时只写了 `cert_fp`，而界面判的是 `paired_at`。
终端证书已经换好了，边这边还是「待配对 / 0 接入」。

补法：签发时写 `paired_at=COALESCE(paired_at, now)`（保留首次配对时间，续期不刷新）；
`ensure_device(device_id, paired=False)` 让「先发码、后换证」的设备能登记但不标已配对；
`/devices/{id}/pair` 和 `wifi-config` 不再要求设备先上报过数据。

### 3. mDNS 广播了一个设备连不上的地址

`_lan_ip()` 原来只取默认路由出口。开着 Clash/VPN 时那是 `198.18.0.1`，
mDNS 把它广播出去，设备照着连必然失败（在树莓派上用 `avahi-browse` 实测过）。

补法：`EDGE_LAN_IP` 仍然优先；没配就自动挑私有地址，显式排除 `198.18.0.0/15`、
优先 `192.168.x`，最后才退回默认路由。样例里写死的 `EDGE_LAN_IP=192.168.31.71` 改成注释。

## 另外两处

- **`App.vue` 重新挂上 `<Snackbar />`**：`#33` 重排时 `Snackbar.vue` 和 `useSnack` 都写好了，
  `Access.vue` / `Settings.vue` 也在调 `toast()`，但没有任何地方挂载组件——所有提示都是空操作。
- **在线判定不再被端时钟带偏**：树莓派没有 RTC、NTP 又不通时，时间会停在关机那一刻
  （现场实测慢 18 小时 45 分），它上报的 `window.to` 跟着旧，而 `devices.online` 原来只看
  `last_seen`，于是一台正在上报的设备会一直显示离线。现在另记 `last_ingest_at`
  （服务端收到消息的时刻）并优先用它判定，`last_seen` 保留端视角。
  另外新增 `link_state` 三态：配对成功、心跳在发、但模块还没产出测量值时，
  页面写「已连接 · 暂无数据」，而不是笼统的「离线」——`online` 的语义没有放宽，
  仍然只按数据上报判。

## 部署

`deploy/systemd/` 新增 `edge-api` / `edge-model-https` / `edge-pair-https` 三个模板；
`scripts/install_systemd.sh` 只认仓库根目录的 `.env` 这一份配置（不再另外生成
`deploy/edge.env`），`enable` 之后补一次 `restart`，否则旧单元换不上新的 `ExecStart`。
上游的 `edge-node` / `edge-web` / `edge-mqtt` 模板保留但不安装——`edge-node` 只绑
127.0.0.1、`edge-web` 跑 vite dev，和端侧链路不兼容。

## 验证

- `pytest tests/`：**164 passed**（新增 10 条建议代理用例 + 6 条在线判定 + 7 条令牌/mDNS 用例）
- `python scripts/check_openapi.py`：42 条路由全覆盖
- `cd web && npm run build`：通过
- 真机：树莓派 → 边 `8001` 200、`8444` 200；`8443` 无证书握手即拒（000）、
  带 edge-ca 签的客户端证书 200；`POST /v1/model/trend` 带 `min` 字段返回
  `422 RAW_PAYLOAD_REJECTED`；从端上用设备证书真发两批遥测：`received=2`、
  `batches` 2→4、4 个指标全部入库、`k=5` 全部通过、`suppressed` 没增加

## 需要注意

- `admin_guard()` 改成「会话优先」：`#34` 之后管理口是「会话 + 口令」，前端不发
  Bearer；老 `.env` 里遗留的 `EDGE_ADMIN_TOKEN` 不会再让网页每条请求 401。
  令牌仍可当 API 客户端的 Bearer 旁路，只配令牌时会话签名改用令牌做密钥，
  空密钥伪造 cookie 走不通。
- 8001 绑 `0.0.0.0` 是为了让端连得上，首次部署后建议在设置页设一次管理员口令；
  没设时顶栏会有「未设口令」胶囊，`/health` 也会报 `auth_required=false`。
- `_lan_ip()` 还跳过了 `docker0` / `br-*` / `veth*` 这些虚拟网桥：10.x / 172.16.x
  的网里 docker0 是 `172.17.0.1`，先扫到它就会广播错地址，和 TUN 是同一类坑。
- 数据兼容：只新增一张 `auth_config` 表和 `last_ingest_at` / `last_status_at` 两列，
  都是 `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ADD COLUMN`，旧库直接能开。
