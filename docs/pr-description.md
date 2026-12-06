# PR：把「边」的两份修复合到一起

## 一句话

远端 main 已经把网页重排过了、把鉴权和安全补过了，但**端侧要用到的那条建议链路、
配对状态、mDNS 地址三块是缺的**；这些修复一直只存在于某台机器的部署目录里，
从没进过 git。本分支把它们落到 main 上，顺手把「边」的 systemd 部署变成可复现的。

## 背景：两个副本各自修了什么

合并前有两份「边」：

| | 远端 main（本 PR 的基座） | 部署目录里的那份 |
|---|---|---|
| 网页 | `#17`–`#24` 按 Material 3 重排：导航 rail、顶栏、12 列栅格、暗色改中性黑、主题按钮换了四版、热力图不再挤字 | 只加了一行 `<Snackbar />` |
| 鉴权 | `edge/auth.py`：登录、会话 cookie、TOTP、失败锁定（`#33`/`#34`） | 无 |
| 安全 | `#29`–`#32`：摄取认身份、配对码不可枚举、载荷不能替别人提交、`k<5` 整批丢弃、明文快照 | 无 |
| 工具 | `tools/service-launch/`：启停、健康、日志一个页面（`#25`） | `tools/edge-launch/` 弹窗（已被 `#25` 删除） |
| 端侧建议 | **没有 `/v1/model/trend`** | 有，且只认 mTLS |
| 配对 | `/pair/redeem` 有，但签发证书不写 `paired_at`，界面永远显示「待配对」 | 写了 |
| mDNS | 只认 `EDGE_LAN_IP` 环境变量 | 自动避开 Clash 的 `198.18.x` TUN 网段 |

前四行是上游已经做好的，本分支**一行不改**；后三行是本分支要补的。

## 本分支做了什么

1. **L1-out 建议代理**（方案 §4.3-3 / §4.5）——端经 34007 发脱敏趋势到 8443，
   边再转给云的模型。新增 `edge/advice.py`、`edge/model_main.py`、`edge/pair_main.py`、
   `scripts/run_model_https.sh`，以及 `roles.py` 里的 `model` / `pair` 两个角色：
   8443 只挂建议与探活，8444 只挂换证与探活。**设备证书不能变成内网万能钥匙。**
2. **两套路径并存**：端侧 `EdgePairing::pairedEndpoint()` 拼的是 `/v1/model/trend`
   （没有 `/api` 前缀），仓库规范是 `/api/v1/...`。两个都挂，语义同一个实现，
   端侧不用跟着边的版本改。
3. **配对状态**：签发证书时写 `paired_at`（`COALESCE` 保留首次时间，续期不刷新）；
   `POST /devices/{id}/pair` 与 `wifi-config` 不再要求设备先上报过数据 ——
   否则「先配对再配网」的顺序会被 404 挡住。
4. **mDNS 地址**：`EDGE_LAN_IP` 优先；没配就自动挑私有地址，显式排除
   `198.18.0.0/15`（Clash/VPN 的 TUN 段），优先 `192.168.x`，最后才退回默认路由。
5. **`App.vue` 重新挂上 `<Snackbar />`**：`#33` 重排时把组件写好了、也 `import` 了
   `useSnack`，但没有任何地方挂载它，所有 `toast()` 都是空操作。
6. **部署可复现**：`deploy/systemd/` 新增 `edge-api` / `edge-model-https` /
   `edge-pair-https` 三个模板（8001 摄取 + 8443 mTLS + 8444 配对），
   `scripts/install_systemd.sh` 只认仓库根目录的 `.env` 这一份配置，
   不再另外生成 `deploy/edge.env`。

## 怎么验证

```sh
# 1. 单元测试（含新增的 10 条建议代理用例）
.venv/bin/python -m pytest tests/ -q

# 2. 路由与契约对齐（加了路由不导出就会被 CI 拦）
.venv/bin/python scripts/check_openapi.py

# 3. 前端重排后能构建
cd web && npm run build

# 4. 非容器部署
./scripts/install_systemd.sh
systemctl --user status edge-api edge-model-https edge-pair-https
```

真机验证（树莓派 → 边）：

```sh
# 8001 摄取：200
curl -s -o /dev/null -w '%{http_code}\n' http://<edge>:8001/api/v1/health
# 8444 配对：200
curl -sk -o /dev/null -w '%{http_code}\n' https://<edge>:8444/api/v1/health
# 8443 建议：没证书必须失败（000），带设备证书必须 200
curl -sk -o /dev/null -w '%{http_code}\n' https://<edge>:8443/api/v1/health
```

## 需要知道的

- `.env` 里的 `EDGE_ADMIN_TOKEN` 要删掉：`#34` 之后的管理口是「会话 + 口令」，
  前端不发 Bearer，留着这个变量会让网页每条请求 401。
- 8001 绑 `0.0.0.0`（端要连），所以**首次部署后要在设置页设一次管理员口令**，
  否则同网段任何人都能配对取码、换证书、改设置。
- 新增 `/api/v1/model/advice` 已写进 `contracts/openapi/edge.yaml`；
  `/v1/model/trend` 走 `legacy_router`，不进契约（`check_openapi.py` 只认 `@router.*`）。
- 数据：远端只新增了 `auth_config` 表（`CREATE TABLE IF NOT EXISTS`），
  旧库能直接打开，不需要重建。
