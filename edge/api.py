"""边节点 HTTP API。设备侧走 /ingest，管理侧给前端用。"""
from __future__ import annotations

import json
import os

import re
import secrets
import threading
import time
from typing import Any


import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from . import (advice as advice_proxy, analysis, auth, catalog, cloudpush,
               config, ingest, mdns, models, mqtt, scheduler, security, sim,
               store)

router = APIRouter(prefix="/api/v1")

# 由 roles.create_app 写入：ingest / api / all。health 用它解释自己管不管 MQTT
ROLE = "all"


def _group_on() -> bool:
    """文档 §8.5：群体分析关闭时只留在线/健康计数。"""
    return bool(store.get_settings().get("group_analysis", False))


# ---------------------------------------------------------------- 鉴权

def _model_name(name: str) -> str:
    m = re.search(r"[A-Za-z0-9][A-Za-z0-9 ._-]*$", name or "")
    return (m.group(0).strip() if m else name) or ""


def admin_guard(request: Request, authorization: str | None = Header(default=None)) -> None:
    """放行顺序：登录会话 → Bearer 令牌 → 未配置任何凭据（本机默认开放）。

    和云不同：云端什么都没配时默认 403；边是单机设备，保持改造前的开放语义，
    配了口令或令牌才开始拦。

    会话先判：#34 之后网页只带会话 cookie，不再发 Bearer。老 .env 里遗留的
    EDGE_ADMIN_TOKEN 若先落到「需要管理员令牌」分支，会把整页管理请求 401，
    连登录后也一样 —— 令牌现在只是 API 客户端的旁路，不再决定网页能不能进。
    """
    cookie = request.cookies.get(auth.COOKIE)
    creds: Any = None
    have_creds = False
    if cookie:
        # 一次请求只读一次 auth_config：验签和判断「是否需要登录」共用这份凭据
        creds = auth._creds()
        have_creds = True
        if auth.check_session(cookie, creds=creds):
            return
    if config.ADMIN_TOKEN and authorization and secrets.compare_digest(
            authorization, f"Bearer {config.ADMIN_TOKEN}"):
        return
    need_login = auth.required(creds) if have_creds else auth.required()
    if need_login:
        raise HTTPException(401, "需要登录")
    if config.ADMIN_TOKEN:
        raise HTTPException(401, "需要管理员令牌")
    return


@router.get("/auth/state")
def auth_state(request: Request) -> dict[str, Any]:
    return auth.state(request.cookies.get(auth.COOKIE))


def _set_session_cookie(request: Request, response: Response, token: str) -> None:
    secure = (request.url.scheme == "https"
              or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https")
    response.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax",
                        secure=secure, max_age=auth.SESSION_TTL, path="/")


@router.post("/auth/login")
def auth_login(body: dict[str, Any], request: Request, response: Response) -> dict[str, Any]:
    # 失败计数按来源 IP 记；经反代时 X-Forwarded-For 由代理写入
    xff = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    ip = xff or (request.client.host if request.client else "")
    result = auth.login(str(body.get("password", "")), str(body.get("code", "")), ip)
    if not result["ok"]:
        raise HTTPException(429 if result.get("wait") else 401, result["error"])
    _set_session_cookie(request, response, result["token"])
    return {"ok": True}


@router.post("/auth/logout")
def auth_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


def ingest_guard(authorization: str | None = Header(default=None)) -> str:
    """校验共享摄取令牌，返回令牌本身（HTTP 入口没有更强的身份）。"""
    if not config.INGEST_TOKEN:
        raise HTTPException(503, "边未生成摄取令牌，HTTP 通道不可用")
    if not authorization or not secrets.compare_digest(
            authorization, f"Bearer {config.INGEST_TOKEN}"):
        raise HTTPException(401, "设备令牌无效")
    return config.INGEST_TOKEN


admin = [Depends(admin_guard)]
device = [Depends(ingest_guard)]


@router.get("/auth/config", dependencies=admin)
def auth_config() -> dict[str, Any]:
    return auth.config_state()


@router.get("/auth/totp", dependencies=admin)
def auth_new_totp() -> dict[str, str]:
    return auth.new_totp()


@router.put("/auth/config", dependencies=admin)
def auth_config_put(body: dict[str, Any], request: Request,
                    response: Response) -> dict[str, Any]:
    # 已经启用时必须报出当前口令：拿到一个会话不等于能换掉口令
    if auth.required() and not auth.check_password(str(body.get("current") or "")):
        raise HTTPException(401, "当前口令不正确")
    try:
        # totp 缺省 = 沿用现有密钥；显式传空串才是清除
        totp = body.get("totp")
        auth.set_credentials(str(body.get("password") or ""),
                             None if totp is None else str(totp))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if auth.required():
        # 口令变了，旧 cookie 的签名已经不匹配；给当前浏览器换一张新的
        _set_session_cookie(request, response, auth.issue_session())
    else:
        response.delete_cookie(auth.COOKIE, path="/")
    return auth.config_state()


def _module_list(device_id: str, module_ids: list[int]) -> list[dict[str, Any]]:
    """设备装了哪些模块：module_id 来自 status，名字取 catalog 里的 package_id。"""
    seen: dict[int, dict[str, Any]] = {}
    for mid in module_ids or []:
        seen[mid] = {"module_id": mid, "package_id": "", "name": ""}
    for row in catalog.for_device(device_id):
        mid = row["module_id"]
        entry = seen.setdefault(mid, {"module_id": mid, "package_id": "", "name": ""})
        entry["package_id"] = entry["package_id"] or (row.get("package_id") or "")
    return list(seen.values())


def _raw_hits(node: Any, path: str = "") -> list[str]:
    """递归找出载荷里的原始数据字段。privacy.raw 是合法的降级标记。"""
    hits: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            p = f"{path}.{k}" if path else k
            if k in models.RAW_KEYS and p != "privacy.raw":
                hits.append(p)
            hits += _raw_hits(v, p)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            hits += _raw_hits(v, f"{path}[{i}]")
    return hits


# ---------------------------------------------------------------- 设备接入

@router.post("/ingest/telemetry", dependencies=device)
def ingest_telemetry(body: dict[str, Any],
                     x_device_id: str | None = Header(default=None)) -> dict[str, Any]:
    """HTTP 通道的身份来自 X-Device-Id（前置反代按证书 CN 填）。

    没有这个头时仍然走共享令牌，但吊销检查照样对 body 里的 device_id 生效
    ——以前吊销只拦 MQTT，设备被吊销后换 HTTP 端口接着写。
    """
    try:
        return ingest.process(body, transport_device=x_device_id)
    except ingest.IngestError as e:
        detail: dict[str, Any] = {"code": e.code, "message": e.message}
        if e.fields:
            detail["fields" if e.code == "RAW_PAYLOAD_REJECTED" else "errors"] = e.fields
        raise HTTPException(507 if e.code == "DISK_LOW" else 422, detail)
    except Exception as e:  # noqa: BLE001 —— 库锁/连接池超时给可重试结构化响应
        if store.is_busy_error(e):
            raise HTTPException(
                503, {"code": "DB_BUSY", "message": "数据库繁忙，请稍后重试"},
                headers={"Retry-After": "1"}) from None
        raise


@router.get("/discovery", dependencies=admin)
def discovery() -> dict[str, Any]:
    """mDNS 广播 + 已登记设备合并。找不到组播时只返回已登记的。"""
    seen = {d["device_id"]: d for d in store.devices()}
    out = []
    for dev in mdns.mdns.browse(0.6):
        base = seen.pop(dev["device_id"], None)
        out.append({**dev, "scene": base["scene"] if base else None,
                    "paired": bool(base and base["paired_at"]),
                    "link": base["link"] if base else "unknown",
                    "online": bool(base and base["online"]),
                    # 没登记过的 mDNS 设备还没心跳，是 awaiting 不是离线
                    "link_state": base["link_state"] if base else "awaiting",
                    "agg": base["agg"] if base else None,
                    "last_seen": base["last_seen"] if base else None})
    for d in seen.values():
        out.append({
            # 名字是「诊室屏 Pi 3B」，型号取末尾那串拉丁字母/数字
            "device_id": d["device_id"], "model": _model_name(d["name"]),
            "fw": d["fw"], "port": 4580, "address": None, "scene": d["scene"],
            "link": d["link"], "paired": bool(d["paired_at"]),
            "online": d["online"], "link_state": d["link_state"],
            "agg": d.get("agg"),
            "last_seen": d["last_seen"], "source": "registry",
        })
    return {"service": mdns.DEVICE_TYPE, "edge": mdns.mdns.status(), "devices": out}


@router.post("/devices/{device_id}/pair", dependencies=admin)
def pair(device_id: str) -> dict[str, Any]:
    # 配对码是发给「还没注册」的设备的：第一次见到就登记，不要求它先出现在
    # devices 表里。清库后从 mDNS 发现列表里选一台新设备，也能直接生成码。
    # paired=False：还没换证，界面上应显示「待配对」。
    store.ensure_device(device_id, paired=False)
    code = security.new_pair_code(device_id)
    return {"device_id": device_id, "code": code, "ttl_s": 600}


@router.post("/pair/redeem")
def pair_redeem(body: dict[str, Any]) -> dict[str, Any]:
    """终端拿配对码 + CSR 换证书。失败次数与锁定在这里生效。"""
    code = str(body.get("code", ""))
    csr = str(body.get("csr", ""))
    if not code or not csr:
        raise HTTPException(400, "需要 code 与 csr")
    try:
        return security.redeem(code, csr)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/ca.crt", dependencies=admin)
def ca_crt() -> dict[str, Any]:
    security.ensure_ca()
    return {"pem": security.CA_CRT.read_text(), "fingerprint": security.ca_fingerprint()}


@router.get("/crl.pem", dependencies=admin)
def crl() -> dict[str, Any]:
    return {"pem": security.crl_pem().decode(), "revoked": len(store.revoked())}


@router.get("/certs", dependencies=admin)
def certs() -> list[dict[str, Any]]:
    return security.device_certs()


@router.post("/devices/{device_id}/renew", dependencies=admin)
def renew_cert(device_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """设备到期前拿新证书；旧证书保留到自然过期，避免交接期断链。

    必须管理员调用：历史实现只校验共享摄取令牌，而 device_id 由调用方指定，
    等于拿到令牌就能给任意设备签一张 CN 对得上的证书（§8.4 Spoofing）。
    """
    try:
        return security.renew(device_id, str(body.get("csr", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/devices/{device_id}/wifi-config", dependencies=admin)
def wifi_config(device_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """给无头终端生成 wpa_supplicant.conf（文档 §5.7.5）。

    PSK 只在这次请求里出现：不落库、不进日志、审计只记设备与 SSID 长度。
    """
    # 无头设备配网时可能还没上报过任何数据：第一次见到就登记，
    # 否则「先配对、再配 WiFi」的顺序也被 404 挡住。
    store.ensure_device(device_id, paired=False)
    ssid = str(body.get("ssid") or "")
    psk = str(body.get("psk") or "")
    country = str(body.get("country") or "CN").upper()[:2]
    if not 1 <= len(ssid) <= 32:
        raise HTTPException(400, "SSID 长度必须是 1–32")
    if not 8 <= len(psk) <= 63:
        raise HTTPException(400, "WPA2 口令长度必须是 8–63")
    if not country.isalpha():
        raise HTTPException(400, "country 必须是两位字母国家码")
    content = (
        f"country={country}\n"
        "ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\n"
        "update_config=1\n\n"
        "network={\n"
        f'    ssid="{ssid}"\n'
        f'    psk="{psk}"\n'
        "    key_mgmt=WPA-PSK\n"
        "}\n"
    )
    store.audit_action("admin", "device.wifi_config", device_id,
                       {"ssid_len": len(ssid), "country": country})
    return {"filename": f"wpa_supplicant-{device_id}.conf", "content": content,
            "note": "复制到 U 盘根目录，终端启动时读取；口令不做服务端保存"}


@router.delete("/devices/{device_id}", dependencies=admin)
def unbind_device(device_id: str) -> dict[str, Any]:
    """解绑：吊销证书（写 CRL）+ 删除设备登记。端下一次握手失败，需重新配对。"""
    n = security.revoke(device_id, "admin")
    store.delete_device(device_id)
    store.audit_action("admin", "device.unbind", device_id, {"certs": n})
    return {"device_id": device_id, "revoked": n, "unbound": True}


@router.post("/devices/{device_id}/revoke", dependencies=admin)
def revoke(device_id: str) -> dict[str, Any]:
    n = security.revoke(device_id, "admin")
    store.audit_action("admin", "device.revoke", device_id, {"certs": n})
    return {"device_id": device_id, "revoked": n, "crl_size": len(store.revoked())}


@router.post("/certs/verify", dependencies=admin)
def verify_cert(body: dict[str, Any]) -> dict[str, Any]:
    try:
        return security.verify(str(body.get("pem", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/pair-codes", dependencies=admin)
def pair_codes() -> list[dict[str, Any]]:
    return store.pair_codes()


# ---------------------------------------------------------------- 查询

_OVERVIEW_CACHE: dict[str, Any] = {"ts": 0, "data": None}
_OVERVIEW_LOCK = threading.RLock()


@router.get("/overview", dependencies=admin)
def overview() -> dict[str, Any]:
    # overview 里 findings 是 4 台设备 × 每指标 7 天 trend（几十次 SQLCipher 查询）。
    # 页面 20 秒轮询一次，短缓存 15 秒，切换页面不再每次等 10 秒。
    # 持锁计算兼作 single-flight：并发未命中只算一次，其余等缓存。
    with _OVERVIEW_LOCK:
        now = time.time() * 1000
        if _OVERVIEW_CACHE["data"] is not None and now - _OVERVIEW_CACHE["ts"] < 15_000:
            return _OVERVIEW_CACHE["data"]
        data = analysis.overview()
        _OVERVIEW_CACHE.update(ts=now, data=data)
        return data


@router.get("/metrics", dependencies=admin)
def metric_catalog() -> list[dict[str, Any]]:
    """端上报过的所有指标 —— 前端下拉框的数据源，没有写死的列表。"""
    return catalog.all_labels()


_DEVICES_CACHE: dict[str, Any] = {"ts": 0, "data": None}
_DEVICES_LOCK = threading.RLock()


@router.get("/devices", dependencies=admin)
def devices() -> list[dict[str, Any]]:
    # 列表页轮询频繁；缓存 10 秒，持锁计算避免并发未命中重复查库。
    with _DEVICES_LOCK:
        now = time.time() * 1000
        if _DEVICES_CACHE["data"] is not None and now - _DEVICES_CACHE["ts"] < 10_000:
            return _DEVICES_CACHE["data"]
        group_on = _group_on()
        latest_by_dev: dict[str, list[dict[str, Any]]] = {}
        if group_on:
            for a in store.latest_aggregates():
                latest_by_dev.setdefault(a["device_id"], []).append(a)
        out = []
        for d in store.devices():
            latest = latest_by_dev.get(d["device_id"], []) if group_on else []
            metric_rows = []
            for a in latest:
                info = catalog.get(d["device_id"], a["metric"]) or {}
                metric_rows.append({
                    "metric": a["metric"],
                    "label": info.get("label") or a["metric"],
                    "unit": info.get("unit") or "",
                    "decimals": int(info["decimals"]) if info.get("decimals") is not None else 1,
                    "module_id": a["module_id"], "mean": a["mean"], "z": a["z"],
                    "k": a["k"], "ts": a["ts_from"],
                })
            out.append({**d,
                        "module_list": _module_list(d["device_id"], d["modules"]),
                        "metrics": metric_rows})
        _DEVICES_CACHE.update(ts=now, data=out)
        return out


@router.get("/devices/{device_id}", dependencies=admin)
def device_detail(device_id: str) -> dict[str, Any]:
    d = store.device(device_id)
    if not d:
        raise HTTPException(404, "设备不存在")
    if not _group_on():
        return {"device": d, "modules": _module_list(device_id, d["modules"]),
                "metrics": [], "k_min": 0, "finding": None, "batches": [], "advice": [],
                "insufficient": True,
                "reason": "群体分析已关闭，只保留在线与健康计数"}
    latest = {a["metric"]: a for a in store.latest_aggregates(device_id)}
    metrics = []
    for m in catalog.for_device(device_id):
        a = latest.get(m["metric"], {})
        metrics.append({"metric": m["metric"], "key": m["metric"], "label": m["label"],
                        "unit": m["unit"], "decimals": m["decimals"],
                        "module_id": m["module_id"], "table": m["table_name"],
                        "mean": a.get("mean"), "z": a.get("z"), "k": a.get("k")})
    return {
        "device": d,
        "modules": _module_list(device_id, d["modules"]),
        "metrics": metrics,
        "k_min": min([m["k"] for m in metrics if m.get("k")] or [0]),
        "finding": analysis.finding(device_id),
        "batches": store.batches(device_id, 12),
        "advice": store.advice(device_id, limit=8),
    }


@router.get("/devices/{device_id}/series", dependencies=admin)
def device_series(device_id: str, metric: str,
                  hours: int = Query(default=24, ge=1, le=168),
                  from_: int | None = Query(default=None, alias="from"),
                  to: int | None = Query(default=None)) -> dict[str, Any]:
    """文档 §5.5 写的是 from/to；本机页面用 hours 更方便，两种都收。"""
    if not store.device(device_id):
        raise HTTPException(404, "设备不存在")
    if not catalog.get(device_id, metric):
        raise HTTPException(404, "这台设备没有这个指标")
    if not _group_on():
        return analysis.empty_trend(device_id, metric)
    if from_ and to and to > from_:
        return analysis.trend_range(device_id, metric, from_, to)
    return analysis.trend(device_id, metric, hours)


@router.get("/heatmap", dependencies=admin)
def heatmap(device: str, metric: str, days: int = Query(default=7, ge=1, le=30)) -> dict[str, Any]:
    # device/metric 可以是 "all"（前端默认「全部设备 × 全部指标」），此时不查 catalog。
    if device != "all" and metric != "all" and not catalog.get(device, metric):
        raise HTTPException(404, "这台设备没有这个指标")
    if not _group_on():
        return {"metric": metric, "label": catalog.label(device, metric),
                "unit": catalog.unit(device, metric), "days": days,
                "cells": [], "k_min": 0, "insufficient": True,
                "reason": "群体分析已关闭，只保留在线与健康计数"}
    since = store.now_ms() - days * 86_400_000
    cells = store.heatmap(device, metric, since)
    return {
        "metric": metric,
        "label": "全部指标" if metric == "all" else catalog.label(device, metric),
        "unit": "" if metric == "all" else catalog.unit(device, metric),
        "days": days, "cells": cells,
        "k_min": min([c["n"] for c in cells] or [0]),
    }


@router.get("/wordcloud", dependencies=admin)
def wordcloud(days: int = Query(default=7, ge=1, le=30)) -> dict[str, Any]:
    if not store.get_settings().get("group_analysis", False):
        # 词云是全体建议文本的聚合，属于群体分析（文档 §8.5）
        return {"words": [], "insufficient": True, "reason": "群体分析已关闭"}
    today = analysis.day_of(store.now_ms())
    return {"words": store.wordcloud(days, today)}


@router.get("/advice", dependencies=admin)
def advice(device: str | None = None, risk: str | None = None,
           limit: int = Query(default=30, ge=1, le=100)) -> list[dict[str, Any]]:
    if not _group_on():
        return []
    return store.advice(device, risk, limit)


@router.get("/batches", dependencies=admin)
def batches(device: str | None = None,
            limit: int = Query(default=20, ge=1, le=100)) -> list[dict[str, Any]]:
    if not _group_on():
        return []
    return store.batches(device, limit)


@router.get("/alerts", dependencies=admin)
def alerts(days: int = Query(default=7, ge=1, le=30),
           state: str = Query(default="open")) -> list[dict[str, Any]]:
    rows = store.alert_feed(store.now_ms() - days * 86_400_000,
                            stale_ms=3 * config.WINDOW_MS)
    # 设备名一次取全：逐条 store.device() 是每条一次 SQLCipher 连接，800 多条要一分钟
    names = {d["device_id"]: d["name"] for d in store.devices()}
    for r in rows:
        r["label"] = "数据过期" if r["kind"] == "stale" \
            else catalog.label(r["device_id"], r["metric"])
        r["unit"] = "" if r["kind"] == "stale" \
            else catalog.unit(r["device_id"], r["metric"])
        r["device_name"] = names.get(r["device_id"], r["device_id"])
    if state == "open":
        rows = [r for r in rows if r["state"] in ("pending", "acked", "muted")]
    return rows


def _alert_target(body: dict[str, Any]) -> tuple[str, str, int]:
    try:
        return (str(body["device_id"]), str(body["metric"]), int(body["ts_from"]))
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "需要 device_id、metric、ts_from") from None


@router.post("/alerts/ack", dependencies=admin)
def ack(body: dict[str, Any]) -> dict[str, Any]:
    device_id, metric, ts_from = _alert_target(body)
    actor = "admin"
    store.ack_alert(device_id, metric, ts_from, actor)
    return {"ok": True}


@router.post("/alerts/mute", dependencies=admin)
def mute(body: dict[str, Any]) -> dict[str, Any]:
    device_id, metric, ts_from = _alert_target(body)
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise HTTPException(422, "静音需要填写理由")
    hours = int(body.get("hours") or 0)
    if hours <= 0:
        raise HTTPException(422, "静音需要有效期")
    actor = "admin"
    until = store.now_ms() + hours * 3_600_000
    store.mute_alert(device_id, metric, ts_from, until, reason, actor)
    return {"ok": True, "muted_until": until}


@router.post("/alerts/unmute", dependencies=admin)
def unmute(body: dict[str, Any]) -> dict[str, Any]:
    device_id, metric, ts_from = _alert_target(body)
    store.unmute_alert(device_id, metric, ts_from)
    return {"ok": True}


@router.get("/anomalies", dependencies=admin)
def anomalies(days: int = Query(default=7, ge=1, le=30)) -> list[dict[str, Any]]:
    if not _group_on():
        return []
    rows = store.anomalies(store.now_ms() - days * 86_400_000, 60)
    return [{**r, "label": catalog.label(r["device_id"], r["metric"])} for r in rows]


# ---------------------------------------------------------------- 命令与上云

@router.post("/devices/{device_id}/cmd", dependencies=admin)
def command(device_id: str, body: dict[str, Any]) -> dict[str, Any]:
    if not store.device(device_id):
        raise HTTPException(404, "设备不存在")
    cmd = body.get("cmd")
    if cmd not in ("report_now", "ping", "set_cadence"):
        raise HTTPException(400, f"不支持的指令: {cmd}")

    payload: dict[str, Any] = {"cmd": cmd}
    if cmd == "set_cadence":
        seconds = max(60, int(body.get("seconds", 300)))
        payload["seconds"] = seconds
        store.set_settings({"report_cadence_min": max(1, seconds // 60)})

    # 真设备走 MQTT；演示里没有终端在听，本地补一个窗口让界面有反应
    sent = mqtt.mqtt_ingest.publish_cmd(device_id, payload)
    if cmd == "report_now" and config.DEMO:
        sim.append_window()
    store.audit_action("admin", "device.cmd", device_id, {"cmd": cmd, "mqtt": sent})
    return {"ok": bool(sent) or config.DEMO, "cmd": cmd,
            "via": "mqtt" if sent else "sim" if config.DEMO else "none",
            **({"seconds": payload["seconds"]} if cmd == "set_cadence" else {})}


@router.get("/outbox", dependencies=admin)
def outbox() -> list[dict[str, Any]]:
    return store.outbox(50, include_payload=False)


@router.get("/report/preview", dependencies=admin)
def report_preview() -> dict[str, Any]:
    """不落发件箱，只给前端看这份报表长什么样。"""
    r = analysis.build_report()
    return {
        "report_id": r["report_id"], "edge_id": r["edge_id"],
        "period": r["period"],
        "counts": {
            "devices": len(r["devices"]),
            "telemetry_daily": len(r["telemetry_daily"]),
            "advice": len(r["advice"]),
            "word_freq": len(r["word_freq"]),
        },
        "privacy": r["privacy"],
        "sample": r["telemetry_daily"][:8],
    }


@router.get("/cloud/discovery", dependencies=admin)
def cloud_discovery() -> dict[str, Any]:
    """搜索局域网里的云节点（mDNS `_orpi-cloud._tcp`），供 UI 一键连接。"""
    from . import mdns as mdns_mod

    found = mdns_mod.browse_cloud(2.5)
    pin = mdns_mod.pinned_cloud_fp()
    for item in found:
        item["trusted"] = bool(pin) and item.get("ca_fp") == pin
    return {"configured": bool(config.CLOUD_URL), "current": config.CLOUD_URL or "",
            "pinned_fp": pin, "found": found}


@router.post("/cloud/config", dependencies=admin)
def set_cloud_config(body: dict[str, Any]) -> dict[str, Any]:
    """运行时配置云地址/令牌（落盘 data/cloud.json，重启仍生效）。

    只收 https：令牌是明文 Bearer，走 http 等于把它发给链路上的任何人。
    内网确实只有 http 的，在前面放一个反代再填反代的 https 地址。
    """
    from . import config as cfg

    url = str(body.get("url", "")).strip()
    token = str(body.get("token", "")).strip()
    if url and not url.startswith("https://"):
        raise HTTPException(400, "云地址必须是 https://（内网 http 请用反代）")
    data = {"url": url, "token": token}
    cfg.CLOUD_OVERRIDE_PATH.write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")
    try:
        # 文件里是云端令牌：老文件的 0644 也要收紧，不只是新建的
        cfg.CLOUD_OVERRIDE_PATH.chmod(0o600)
    except OSError:
        pass
    cfg.CLOUD_URL = url
    cfg.CLOUD_TOKEN = token
    return {"configured": bool(url), "url": url}


@router.post("/report/cloud", dependencies=admin)
def report_cloud() -> dict[str, Any]:
    """手动上报：和定时任务走同一条路径（cloudpush.push_now），别维护两份。"""
    out = cloudpush.push_now()
    body = {"queued": out["queued"], "report_id": out["report_id"],
            "cloud": out["status"], "detail": (out.get("detail") or "")[:200]}
    if out.get("bytes"):
        body["bytes"] = out["bytes"]
    return body


@router.post("/ai/generate", dependencies=admin)
def ai_generate(body: dict[str, Any]) -> Any:
    """端只连边：模型调用由边代理（文档 §0.2 / §4.6.4）。

    云端令牌只落在边上，端不该拿到；这里把请求整体转给云的 /ai/reports。
    """
    url = (config.CLOUD_URL or "").rstrip("/")
    token = config.CLOUD_TOKEN or ""
    if not url or not token:
        raise HTTPException(503, "云未配置：先在 /cloud/config 填 https 地址与令牌")

    started = time.monotonic()
    status = 0
    detail = ""
    try:
        with httpx.Client(timeout=30, trust_env=False) as c:
            r = c.post(f"{url}/api/v1/ai/reports", json=body,
                       headers={"Authorization": f"Bearer {token}"})
        status = r.status_code
    except (httpx.HTTPError, ValueError) as e:
        detail = str(e)[:200]
    store.audit_action("admin", "ai.proxy", "cloud",
                       {"scope": "reports", "status": status,
                        "ms": int((time.monotonic() - started) * 1000),
                        **({"error": detail} if detail else {})})
    if detail:
        raise HTTPException(502, f"云不可达：{detail}") from None
    if status != 200:
        return JSONResponse({"status": status, "body": r.text[:2000]}, status_code=status)
    try:
        return r.json()
    except ValueError:
        return JSONResponse({"status": 200, "body": r.text[:2000]})


def _health_fail(reason: Exception) -> dict[str, Any]:
    """健康检查自身出错时也返回完整字段，不能 500 让监控看不到原因。"""
    return {
        "ok": False,
        "edge_id": config.EDGE_ID,
        "demo": config.DEMO,
        "build": config.BUILD,
        "db": "fail",
        "error": str(reason)[:200],
        "ingest_token": "set" if config.INGEST_TOKEN else "open",
        "admin_token": "set" if config.ADMIN_TOKEN else "open",
        "auth_required": False,
        "cloud_url": config.CLOUD_URL or None,
        "cloud": {"configured": bool(config.CLOUD_URL),
                  "last_sent_at": None, "last_error": None},
        "batches": 0,
        "raw_rejected": 0,
        "suppressed_buckets": 0,
        "role": ROLE,
        "mqtt": mqtt.mqtt_ingest.status() if ROLE in ("ingest", "all")
                else {"enabled": False, "note": "这个角色不订阅 MQTT，看 ingest 的 /health"},
        "mdns": mdns.mdns.status() if ROLE in ("ingest", "all")
                else {"enabled": False, "note": "这个角色不广播 mDNS"},
        "scheduler": {"ticks": scheduler.scheduler.ticks,
                      "last": scheduler.scheduler.last},
        "db_cipher": "sqlcipher" if config.DB_KEY else "plain",
        "db_key": config.DB_KEY_SOURCE or None,
        "db_plaintext_existing": config.DB_PLAINTEXT_EXISTING,
        "disk_free_mb": -1,
        "ca_fp": None,
        "certs_expiring": 0,
        "text_scrubbed": 0,
    }


@router.get("/health")
def health() -> dict[str, Any]:
    try:
        with store.connect() as conn:
            conn.execute("SELECT 1").fetchone()
        c = store.counters()
        last = store.latest_outbox_status()
        ca_fp = security.ca_fingerprint()
        certs_expiring = len(security.expiring())
        auth_required = auth.required()
        disk_free = ingest.disk_free_mb()
        return {
            "ok": True,
            "edge_id": config.EDGE_ID,
            "demo": config.DEMO,
            "build": config.BUILD,
            "db": "ok",
            "ingest_token": "set" if config.INGEST_TOKEN else "open",
            "admin_token": "set" if config.ADMIN_TOKEN else "open",
            "auth_required": auth_required,
            "cloud_url": config.CLOUD_URL or None,
            "cloud": {"configured": bool(config.CLOUD_URL),
                      "last_sent_at": (last or {}).get("sent_at"),
                      "last_error": (last or {}).get("last_error")},
            "batches": c.get("batches", 0),
            "raw_rejected": c.get("raw_rejected", 0),
            "suppressed_buckets": c.get("suppressed_buckets", 0),
            # 只有 ingest 角色跑 MQTT 与 mDNS。api 角色上直接写「这角色不管」，
            # 否则运营看到 connected=false 会以为链路断了
            "role": ROLE,
            "mqtt": mqtt.mqtt_ingest.status() if ROLE in ("ingest", "all")
                    else {"enabled": False, "note": "这个角色不订阅 MQTT，看 ingest 的 /health"},
            "mdns": mdns.mdns.status() if ROLE in ("ingest", "all")
                    else {"enabled": False, "note": "这个角色不广播 mDNS"},
            "scheduler": {"ticks": scheduler.scheduler.ticks,
                          "last": scheduler.scheduler.last},
            "db_cipher": "sqlcipher" if config.DB_KEY else "plain",
            "db_key": config.DB_KEY_SOURCE or None,
            "db_plaintext_existing": config.DB_PLAINTEXT_EXISTING,
            "disk_free_mb": disk_free,
            "ca_fp": ca_fp,
            "certs_expiring": certs_expiring,
            "text_scrubbed": c.get("text_scrubbed", 0),
        }
    except Exception as e:  # noqa: BLE001 —— 自检失败要返回失败形状而不是 500
        return _health_fail(e)


# ---------------------------------------------------------------- 设置与隐私

@router.get("/settings", dependencies=admin)
def get_settings() -> dict[str, Any]:
    return store.get_settings()


@router.put("/settings", dependencies=admin)
def put_settings(patch: dict[str, Any]) -> dict[str, Any]:
    allowed = {"report_cadence_min", "cloud_enabled", "personalization",
               "group_analysis", "k_min", "retention_days"}
    clean = {k: v for k, v in patch.items() if k in allowed}
    if not clean:
        raise HTTPException(400, "没有可更新的字段")
    # 保留期直接喂给 prune 的 cutoff：0 或负数会把全表删光，必须有边界
    # k_min 的 5 是文档 §8.2 的硬门槛，允许写更低等于自己给自己开洞
    bounds = {"retention_days": (1, 3650), "k_min": (5, 100), "report_cadence_min": (1, 1440)}
    for key, (low, high) in bounds.items():
        if key in clean:
            try:
                clean[key] = int(clean[key])
            except (TypeError, ValueError):
                raise HTTPException(422, f"{key} 要是整数") from None
            if not low <= clean[key] <= high:
                raise HTTPException(422, f"{key} 要在 {low} 到 {high} 之间")
    before = store.get_settings()
    after = store.set_settings(clean)
    # 文档 §8.3：授权变更要留审计（时间、操作者、改动前后）
    for k in ("personalization", "group_analysis", "retention_days"):
        if k in clean and clean[k] != before.get(k):
            action = "consent.change" if k != "retention_days" else "retention.change"
            store.audit_action("admin", action, k, {"from": before.get(k), "to": clean[k]})
    return after


@router.get("/privacy", dependencies=admin)
def privacy() -> dict[str, Any]:
    now = store.now_ms()
    settings = store.get_settings()
    cols = analysis.daily_aggregates(now - 7 * 86_400_000)
    ks = [c["k"] for c in cols]
    dist: dict[str, int] = {}
    for k in ks:
        b = "5" if k <= 5 else "6-7" if k <= 7 else "8-9" if k <= 9 else "10+"
        dist[b] = dist.get(b, 0) + 1
    c = store.counters()
    return {
        # 页面上「当前门槛」要跟实际生效的一致：设置里改过 k_min 还显示 config 就是骗人
        "k_min": settings.get("k_min", config.K_MIN),
        "buckets": len(ks),
        "k_distribution": dist,
        "k_min_seen": min(ks) if ks else 0,
        "suppressed_buckets": c.get("suppressed_buckets", 0),
        "raw_rejected": c.get("raw_rejected", 0),
        "pseudonym": "HMAC-SHA256(device_salt, userId)[:8]",
        "retention": settings.get("retention_days", 180),
        "fields_allowed": ["mean", "slope", "z", "n", "k", "window"],
        "fields_stripped": ["min", "max", "subject", "user_id", "values"],
    }


# ---------------------------------------------------------------- L1-out 建议代理
#
# 方案 §4.3-3 / §4.5：端把脱敏趋势经 34007 通道发到边的 HTTPS 入口，边再转给
# 云的本地模型。边自己不做文案生成，只负责鉴权、契约校验和状态码转换 ——
# 端看到非 2xx 就回退到自己的规则模板。
#
# 只认 mTLS：这段代码同时挂在 8001（明文）和 8443（mTLS）上，所以必须靠
# 「有没有客户端证书」区分。否则内网任何人都能借边的嘴把云端模型额度打满。

MODEL_SCHEMA = "orpi.model.request.v1"

# 配对流程拼出来的地址是 https://<edge>/v1/model/trend（EdgePairing.cpp:71），
# 没有 /api 前缀。两套路径都指向同一个实现，省得端侧配置非要改。
legacy_router = APIRouter()


def _walk_keys(node: Any):
    """递归收集 JSON 里出现过的所有键名，用来匹配 RAW_KEYS。"""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _walk_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_keys(item)


def _client_identity(request: Request) -> str:
    """返回 mTLS 客户端身份；拿不到主体时返回 "mtls"。

    两个事实决定了这里的写法：
    1. uvicorn 0.54 不把 ssl_object/peercert 放进 ASGI scope，应用层拿不到
       证书主体；如果前置了 TLS 代理（云侧 Caddy 那样），CN 从
       X-Client-CN 头带进来。
    2. 但 `--ssl-cert-reqs 2` 已让 OpenSSL 强制验过客户端证书 ——
       所以 `scheme == "https"` 就意味着「证书存在且由 edge-ca 签发」。

    顺序不能反：明文入口（8001）一律拒绝，且**不信**任何 X-Client-CN，
    否则内网谁都能加个头冒充设备。
    """
    if request.url.scheme != "https":
        return ""
    cn = request.headers.get("x-client-cn", "").strip()
    if cn:
        match = re.search(r"CN=([^,]+)", cn)
        if match:
            return match.group(1).strip()
        return cn[:64]
    return "mtls"


def _model_advice_impl(body: dict[str, Any], request: Request) -> dict[str, Any]:
    device_id = _client_identity(request)
    if not device_id:
        raise HTTPException(401, {
            "code": "MTLS_REQUIRED",
            "message": "该端点只接受 mTLS 客户端证书（文档 §5.7），明文入口不转发",
        })
    # §4.6-3：原始字段必须显式拦掉并给出专门错误码。只靠 pydantic 的
    # extra=forbid 会退化成笼统的 SCHEMA_INVALID，运维分不清「格式写错」和
    # 「有人在往外发 min/max」——后者是隐私事故，必须一眼能看出来。
    raw_hits = sorted(models.RAW_KEYS & set(_walk_keys(body)))
    if raw_hits:
        raise HTTPException(422, {
            "code": "RAW_PAYLOAD_REJECTED",
            "message": "L1-out 不允许出现原始字段",
            "fields": raw_hits[:5],
        })
    # extra=forbid：其余未知字段仍然按 schema 校验拒绝
    try:
        req = models.ModelRequest.model_validate(body)
    except ValidationError as e:
        raise HTTPException(422, {
            "code": "SCHEMA_INVALID",
            "errors": e.errors(include_url=False, include_context=False)[:5],
        })

    # 测试专用：云不可用时模拟一条 L1-out 云端建议，走完整的
    # mTLS → /v1/model/trend → Pi L1OutClient → adviceReady 路径。
    # 默认不设置 EDGE_MOCK_ADVICE，生产行为不变。
    if os.getenv("EDGE_MOCK_ADVICE") == "1":
        now_ms = int(time.time() * 1000)
        return {
            "schema": "orpi.advice.v1",
            "items": [{
                "text": "（模拟云端）红外对射持续被遮挡，建议先确认现场人员与设备状态，再决定是否复位护栏。",
                "risk": "warning",
                "confidence": 0.92,
                "metric": "sample.ir_fence",
                "rule_id": "mock-cloud-ir-fence",
                "generated_at": now_ms,
            }],
            "source": "api",
            "model": "mock-edge",
            "device_id": device_id,
            "request_id": req.request_id,
        }
    out = advice_proxy.generate(req.model_dump(by_alias=True))
    if not out.get("ok"):
        status = {
            "l1_refused": 409,       # 云端是公有 API 模式，按 §6.3 不接 L1
            "rejected": 422,
            "invalid_payload": 422,
            "model_fallback": 503,   # 模型不可用或文案没过校验
            "unreachable": 503,
            "not_configured": 503,
            "bad_response": 502,
        }.get(out.get("status", ""), 502)
        raise HTTPException(status, {
            "code": str(out.get("status", "error")).upper(),
            "message": str(out.get("detail", ""))[:200],
        })
    return {
        "schema": "orpi.advice.v1",
        "items": out["items"],
        "source": "api",
        "model": out.get("model", ""),
        "device_id": device_id,
        "request_id": req.request_id,
    }


@router.post("/model/advice")
def model_advice(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """端 → 边 → 云 的 L1-out 单条建议（方案 §4.5 model API）。"""
    return _model_advice_impl(body, request)


@legacy_router.post("/v1/model/trend")
def model_trend(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """`EdgePairing::pairedEndpoint()` 拼出来的路径，语义同上。"""
    return _model_advice_impl(body, request)
