"""边 → 云：L1-out 单条建议代理（方案 §4.3-3 / §4.5）。

端把脱敏趋势（orpi.model.request.v1）经 34007 通道发到边的 HTTPS 入口，
这里校验后再转给云的本地模型（Qwen3.5-9B）。云不可达、模型超时或输出
没通过校验，一律返回 ok=False，由端回退到自己的规则模板 —— 边不做文案生成。

传输复用 cloudpush 的两条约定：mDNS 发现的云地址优先、静态地址兜底；
mTLS 材料来自 EDGE_CLOUD_CA/CERT/KEY（cloud-ca 签发的边证书）。
"""
from __future__ import annotations

import ssl

import httpx

from . import cloudpush, config, models

# 云端 §4.3-3 给的口径是 p95 ≤30 s，这里留 25 s 让云的 25 s 先超时，
# 边好把「模型没答」和「边等不到」区分成一个状态码。
TIMEOUT = 25.0


def _client_kwargs() -> dict:
    kwargs: dict = {"timeout": TIMEOUT, "trust_env": False}
    if config.CLOUD_CA and config.CLOUD_CERT and config.CLOUD_KEY:
        ctx = ssl.create_default_context(cafile=config.CLOUD_CA)
        ctx.load_cert_chain(config.CLOUD_CERT, config.CLOUD_KEY)
        kwargs["verify"] = ctx
    return kwargs


def generate(payload: dict) -> dict:
    """返回 {ok, status, detail, items, model}；失败不抛异常。"""
    candidates = cloudpush._candidates()
    if not candidates:
        return {"ok": False, "status": "not_configured",
                "detail": "没有配置 EDGE_CLOUD_URL，mDNS 也没发现 _orpi-cloud._tcp"}

    # 出站前用同一份契约再验一次：边是可信的，但载荷来自端进程。
    try:
        models.ModelRequest.model_validate(payload)
    except Exception as e:  # noqa: BLE001 — 坏报文只影响这一条建议
        return {"ok": False, "status": "invalid_payload", "detail": str(e)[:200]}

    # 云端 9B 在「未知/零值电量」指标排在变化次数前面时，会把数值写到错误
    # 指标上（实测 battery_percent=0 在 changes=6 前面 → 文本把 6.0 说成电量，
    # 云端数字校验拒绝 → 整批 503 → 端回退本地）。转发前按 |mean| 降序，
    # 让信息量大的指标排在前面；只影响云端提示中的顺序，不改任何字段。
    metrics = payload.get("metrics")
    if isinstance(metrics, list) and len(metrics) > 1:
        payload = {**payload, "metrics": sorted(
            metrics,
            key=lambda m: abs(float(m.get("mean") or 0.0))
            if isinstance(m, dict) and isinstance(m.get("mean"), (int, float)) else 0.0,
            reverse=True)}
    headers = {"Authorization": f"Bearer {config.CLOUD_TOKEN}"} if config.CLOUD_TOKEN else {}
    kwargs = _client_kwargs()
    last: dict = {"ok": False, "status": "unreachable", "detail": "没有可用的云地址"}
    for url in candidates:
        try:
            with httpx.Client(**kwargs) as c:
                r = c.post(f"{url}/api/v1/ai/advice", json=payload, headers=headers)
        except (httpx.HTTPError, ValueError) as e:
            last = {"ok": False, "status": "unreachable", "detail": str(e)[:200]}
            continue
        if r.status_code == 409:
            # 云端是模式 A（公有 API），按 §6.3 拒绝处理 L1；这不是故障，别重试
            return {"ok": False, "status": "l1_refused",
                    "detail": "云端处于公有 API 模式，L1 不出内网"}
        if r.status_code == 503:
            return {"ok": False, "status": "model_fallback",
                    "detail": "云端模型不可用或输出未通过校验"}
        if r.status_code == 422:
            return {"ok": False, "status": "rejected",
                    "detail": str(r.text)[:200]}
        if r.status_code >= 400:
            last = {"ok": False, "status": "rejected",
                    "detail": f"HTTP {r.status_code}: {r.text[:160]}"}
            continue
        try:
            data = r.json()
        except ValueError as e:
            last = {"ok": False, "status": "bad_response", "detail": str(e)[:160]}
            continue
        items = data.get("items")
        if not isinstance(items, list) or not items:
            return {"ok": False, "status": "model_fallback", "detail": "云端返回空建议"}
        return {"ok": True, "status": "ok", "detail": "", "items": items,
                "model": data.get("model") or "", "cloud": url}
    return last
