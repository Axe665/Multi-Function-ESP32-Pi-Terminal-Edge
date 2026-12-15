"""按角色组装应用：ingest / api / all。

文档 §5.1 把边拆成四个服务：mosquitto、ingest、api、web。三个 Python
进程共用这份代码，只是挂的路由和启动的后台任务不同：
- ingest：写入口（MQTT 订阅 + HTTP 摄取）+ 演示补数 + 定时上云 + mDNS 广播
- api：查询与管理接口，不碰 MQTT，也不跑定时任务
- all：本机调试用的单进程，等同改造前的 edge.main
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, config, ingest, mdns, mqtt, scheduler, sim, store

DESCRIPTION = """\
边节点管理软件：接收端侧假名聚合、做趋势/热力/词云分析、按小时打包上报云端。

- 只收 L2 聚合（k≥5），原始字段一律 422 并计数
- 管理 API 与设备摄取分开鉴权，见 /api/v1/health
"""

# ingest 只留写入口与健康检查，其余都归 api 服务
INGEST_PATHS = ("/api/v1/ingest", "/api/v1/health")

# model 角色给 8443 HTTPS 入口用：只挂建议代理与健康检查。
# 其余路由（含无鉴权的管理查询）一律不在这里出现，避免 mTLS 证书
# 变成「内网万能钥匙」。
MODEL_PATHS = ("/api/v1/model", "/api/v1/health")

# pair 角色给 8444 用：配对时设备还没证书，所以这个入口不做 mTLS，
# 只开「换证」和「探活」两个路由，别的管理接口一律不挂。
PAIR_PATHS = ("/api/v1/pair", "/api/v1/health")

# 写入口限速：按客户端 IP 每分钟计数（文档 §8.4）。进程内即可，
# 边是单机单副本，不做分布式桶。
_hits: dict[tuple[str, str], list[float]] = {}
_hits_lock = threading.Lock()
_hits_last_prune = 0.0
_HITS_MAX_KEYS = 2048


def _prune_hits(now: float) -> None:
    global _hits_last_prune
    cutoff = now - 60
    for key in list(_hits):
        seen = [t for t in _hits[key] if t >= cutoff]
        if seen:
            _hits[key] = seen
        else:
            _hits.pop(key, None)
    _hits_last_prune = now
    if len(_hits) > _HITS_MAX_KEYS:
        for key in sorted(_hits, key=lambda k: max(_hits[k]))[:-_HITS_MAX_KEYS]:
            _hits.pop(key, None)


def _rate_limited(path: str, ip: str, limit: int | None = None) -> bool:
    limit = config.INGEST_RATE_PER_MIN if limit is None else limit
    if limit <= 0:
        return False
    now = time.time()
    key = (path, ip)
    with _hits_lock:
        if now - _hits_last_prune >= 60 or len(_hits) > _HITS_MAX_KEYS:
            _prune_hits(now)
        seen = [t for t in _hits.get(key, []) if now - t < 60]
        if len(seen) >= limit:
            return True
        seen.append(now)
        _hits[key] = seen
        return False


async def _ticker() -> None:
    """演示用：每 5 分钟补一个窗口，省得界面看起来像断了线。"""
    while True:
        await asyncio.sleep(config.WINDOW_MS / 1000)
        await asyncio.to_thread(sim.backfill, 12)


def _sim_enabled() -> bool:
    """演示补数只在显式 EDGE_SIM=1 时开。写反一次就是生产库被灌 mock。"""
    return os.environ.get("EDGE_SIM", "0") == "1"


def _lifespan_ingest():
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if _sim_enabled() and store.devices():
            try:
                n = await asyncio.to_thread(sim.backfill, 288)
                print(f"sim: 启动补数 {n} 个窗口", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"sim: 启动补数失败 {e}", flush=True)
            task = asyncio.create_task(_ticker())

        await asyncio.to_thread(mqtt.mqtt_ingest.start)
        await asyncio.to_thread(mdns.mdns.start)
        scheduler.scheduler.start()

        yield

        await scheduler.scheduler.stop()
        await asyncio.to_thread(mqtt.mqtt_ingest.stop)
        await asyncio.to_thread(mdns.mdns.stop)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(store.close_pool)
    return lifespan


def _lifespan_plain():
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await asyncio.to_thread(store.close_pool)
    return lifespan


def create_app(role: str = "all") -> FastAPI:
    store.init_db()
    # 生产角色启动时预建几条连接，冷启动并发请求不用一起排队跑 SQLCipher KDF
    if role in ("api", "ingest", "all"):
        try:
            store.warm_pool(min(4, config.DB_POOL_SIZE))
        except Exception as e:  # noqa: BLE001 —— 预热失败不能阻止服务启动
            print(f"db: warm pool failed: {str(e)[:200]}", flush=True)
    if os.environ.get("EDGE_AUTOSEED") == "1" and not store.devices():
        sim.generate(7)
    api.ROLE = role   # health 自报角色，免得 api 角色上 mqtt.connected=false 被误读
    app = FastAPI(title=f"Modular Terminal Edge ({role})", version="1.0.0",
                  description=DESCRIPTION, docs_url="/api/docs", redoc_url=None,
                  lifespan=_lifespan_ingest() if role in ("ingest", "all")
                  else _lifespan_plain())

    @app.middleware("http")
    async def ingest_guard(request: Request, call_next):
        # 请求体上限：内容长度报大就直接回 413，不读进内存
        if request.method in ("POST", "PUT", "PATCH"):
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > config.MAX_BODY_BYTES:
                return JSONResponse({"detail": {
                    "code": "PAYLOAD_TOO_LARGE",
                    "message": f"请求体超过 {config.MAX_BODY_BYTES // (1024 * 1024)} MB",
                }}, status_code=413)
            if not declared:
                # 分块传输没有 Content-Length：自己读到上限为止，超了立刻断
                chunks: list[bytes] = []
                size = 0
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > config.MAX_BODY_BYTES:
                        return JSONResponse({"detail": {
                            "code": "PAYLOAD_TOO_LARGE",
                            "message": f"请求体超过 {config.MAX_BODY_BYTES // (1024 * 1024)} MB",
                        }}, status_code=413)
                    chunks.append(chunk)
                request._body = b"".join(chunks)
        # 配对是猜码入口，单独限速：每分钟 10 次，比写入口更紧
        if request.url.path == "/api/v1/pair/redeem" and request.method == "POST":
            ip = request.client.host if request.client else "-"
            if _rate_limited(request.url.path, ip, limit=10):
                return JSONResponse({"detail": {"code": "RATE_LIMITED",
                                                "message": "配对尝试过于频繁，稍后再试"}},
                                    status_code=429, headers={"Retry-After": "60"})
        if request.url.path.startswith("/api/v1/ingest") and request.method != "OPTIONS":
            if not ingest.storage_ok():
                return JSONResponse({"detail": {
                    "code": "DISK_LOW",
                    "message": f"边节点磁盘余量不足（{ingest.disk_free_mb()} MB），暂时拒收",
                }}, status_code=507)
            ip = request.client.host if request.client else "-"
            if _rate_limited(request.url.path, ip):
                return JSONResponse({"detail": {
                    "code": "RATE_LIMITED",
                    "message": f"写入口超过 {config.INGEST_RATE_PER_MIN} 次/分，稍后再试",
                }}, status_code=429, headers={"Retry-After": "60"})
        return await call_next(request)

    if role == "ingest":
        # 只留写入口：新版本 FastAPI 的 include_router 不再展开路由，先筛再挂
        subset = APIRouter()
        subset.routes = [r for r in api.router.routes
                         if getattr(r, "path", "").startswith(INGEST_PATHS)]
        app.include_router(subset)
    elif role == "pair":
        subset = APIRouter()
        subset.routes = [r for r in api.router.routes
                         if getattr(r, "path", "").startswith(PAIR_PATHS)]
        app.include_router(subset)
    elif role == "model":
        subset = APIRouter()
        subset.routes = [r for r in api.router.routes
                         if getattr(r, "path", "").startswith(MODEL_PATHS)]
        app.include_router(subset)
        app.include_router(api.legacy_router)
    elif role == "api":
        # 写入口不在这里：摄取只由 ingest 服务接，避免两个进程同时写库
        subset = APIRouter()
        subset.routes = [r for r in api.router.routes
                         if not getattr(r, "path", "").startswith("/api/v1/ingest")]
        app.include_router(subset)
    else:
        app.include_router(api.router)
        app.include_router(api.legacy_router)
    if role == "all" and config.STATIC.is_dir():
        app.mount("/", StaticFiles(directory=config.STATIC, html=True), name="static")
    return app
