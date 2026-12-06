#!/usr/bin/env bash
# 边的 HTTPS 建议入口（8443）：只服务端侧 L1-out 建议代理。
#
# 方案 §4.3-3/§4.5/§4.7：端经 34007 代理发到这里；§5.7 要求 mTLS，
# 客户端证书由 edge-ca 签发，CN 即 deviceId（-–ssl-cert-reqs 2 = CERT_REQUIRED）。
set -euo pipefail
cd "$(dirname "$0")/.."

: "${MODEL_PORT:=8443}"

exec .venv/bin/python -m uvicorn edge.model_main:app \
  --host 0.0.0.0 --port "${MODEL_PORT}" \
  --ssl-keyfile data/https/server.key \
  --ssl-certfile data/https/server.crt \
  --ssl-ca-certs data/ca/edge-ca.crt \
  --ssl-cert-reqs 2 \
  --env-file .env
