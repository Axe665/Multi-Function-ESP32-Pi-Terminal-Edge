#!/usr/bin/env bash
# 非容器部署：把边节点装成 systemd user 服务并开机自启。
#
# 装的是本项目实际在用的三件套（端侧链路依赖它们，缺一条就断）：
#   edge-api            8001  摄取 + 管理 API（Pi 要连，所以绑 0.0.0.0）
#   edge-model-https    8443  L1-out 建议代理（mTLS 客户端证书）
#   edge-pair-https     8444  配对换证（设备还没证书，只做服务端 TLS）
#
# 仓库里另有 edge-node / edge-web / edge-mqtt 三个模板，那是上游「从零搭开发栈」
# 的组合：edge-node 只绑 127.0.0.1（Pi 连不上），edge-web 跑 vite dev。两者都与
# 端侧链路不兼容，所以默认不装；要那套就自己 sed 渲染。
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
UNITS=(edge-api edge-model-https edge-pair-https)

if [ ! -x "$ROOT/.venv/bin/python" ]; then
  echo "缺 $ROOT/.venv/bin/python" >&2
  echo "先建环境：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

mkdir -p "$UNIT_DIR"

# 配置只有一份：仓库根目录的 .env（三个单元都 --env-file .env）。
# 上游脚本生成的是 deploy/edge.env，两套路径并存会让「谁生效」说不清。
if [ ! -f "$ROOT/.env" ]; then
  sed "s|@ROOT@|$ROOT|g" "$ROOT/deploy/edge.env.example" > "$ROOT/.env"
  chmod 600 "$ROOT/.env"
  echo "已从 deploy/edge.env.example 生成 $ROOT/.env"
  echo "启动前至少确认：EDGE_LAN_IP（mDNS 广播地址）、EDGE_MQTT_HOST、云地址"
fi

# broker 的 ACL 与证书是绝对路径，只能生成一份到 deploy/（仓库里的 .in 不带路径）
sed "s|@ROOT@|$ROOT|g" "$ROOT/docker/mosquitto/edge-local.conf.in" > "$ROOT/deploy/edge-mqtt.conf"
echo "已生成 $ROOT/deploy/edge-mqtt.conf"

for unit in "${UNITS[@]}"; do
  sed "s|@ROOT@|$ROOT|g" "$ROOT/deploy/systemd/$unit.service.in" > "$UNIT_DIR/$unit.service"
done
systemctl --user daemon-reload
# 旧安装可能已经跑着同名单元：enable 对运行中的服务是空操作，必须 restart
# 才会换上新渲染的 ExecStart。
systemctl --user enable "${UNITS[@]/%/.service}"
systemctl --user restart "${UNITS[@]/%/.service}"
systemctl --user --no-pager status "${UNITS[@]/%/.service}" 2>/dev/null \
  | grep -E "^●|Active:" || true

# 应用菜单图标：名字就叫「边」，点开是服务控制台（启停/健康/日志）
APP_DIR=${XDG_DATA_HOME:-$HOME/.local/share}/applications
ICON_DIR=${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps
mkdir -p "$APP_DIR" "$ICON_DIR"
cp "$ROOT/deploy/icons/edge.svg" "$ICON_DIR/edge.svg"
sed "s|@ROOT@|$ROOT|g" "$ROOT/deploy/edge.desktop.in" > "$APP_DIR/edge.desktop"
chmod 644 "$APP_DIR/edge.desktop"
# 桌面快捷方式（存在桌面目录时也放一份，方便直接双击）
for desk in "$HOME/Desktop" "$HOME/桌面"; do
  if [ -d "$desk" ]; then
    cp "$APP_DIR/edge.desktop" "$desk/edge.desktop"
    chmod +x "$desk/edge.desktop"
    echo "桌面快捷方式：$desk/edge.desktop"
  fi
done
echo "应用菜单图标：$APP_DIR/edge.desktop（名称为「边」）"
echo "已安装：$UNIT_DIR/{edge-api,edge-model-https,edge-pair-https}.service"
