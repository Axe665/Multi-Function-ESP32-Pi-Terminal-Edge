"""配对口专用 HTTPS 入口（8444）。

配对时设备**还没有证书**，不能走 8443 那套 mTLS（全局 CERT_REQUIRED 会死锁）。
这里只做服务端 TLS：设备用它换证，换完就走 8443。

只挂两个路由：
    POST /api/v1/pair/redeem   拿配对码 + CSR 换证书
    GET  /api/v1/health        连通性探测（设备侧点「扫描」后先探活）
其余一律 404 —— 这个口子不对外提供管理能力。
"""
from __future__ import annotations

import os

from .roles import create_app

app = create_app("pair")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("edge.pair_main:app", host="0.0.0.0",
                port=int(os.environ.get("PAIR_PORT", "8444")), reload=False)
