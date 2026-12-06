"""HTTPS 入口（8443）：只给端侧 L1-out 建议代理用（方案 §4.3-3 / §4.5 / §4.7）。

与 8001 的 `edge.main:app` 是同一份代码的不同角色：
- 只挂 `/api/v1/model/*`、`/v1/model/*` 与 `/api/v1/health`；
- 必须带 TLS：mTLS 客户端证书由 edge-ca 验（§5.7），CN 即 deviceId。

启动见 `scripts/run_model_https.sh`。
"""
from __future__ import annotations

import os

from .roles import create_app

app = create_app("model")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("edge.model_main:app", host="0.0.0.0",
                port=int(os.environ.get("MODEL_PORT", "8443")), reload=False)
