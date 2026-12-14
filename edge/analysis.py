"""分析层：趋势、热力、词云、异常、上云报表。

所有数字都从 aggregates 表重算，没有任何写死的 KPI。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import threading
from collections import defaultdict
from typing import Any

from . import catalog, config, privacy, store


def day_of(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


def daily_aggregates(since_ms: int) -> list[dict[str, Any]]:
    """把 5 min 聚合按 (device, metric, day) 折叠成日聚合。"""
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT device_id, metric, ts_from, n_subjects, n_samples, mean, slope, z, k
               FROM aggregates WHERE ts_from>=? ORDER BY ts_from""",
            (since_ms,),
        ).fetchall()
    buckets: dict[tuple[str, str, str], list] = defaultdict(list)
    for r in rows:
        buckets[(r["device_id"], r["metric"], day_of(r["ts_from"]))].append(r)
    out = []
    for (dev, met, day), xs in sorted(buckets.items()):
        m = catalog.get(dev, met) or {}
        out.append({
            "device_id": dev, "day": day, "metric": met,
            "module_id": m.get("module_id", 0),
            "label": m.get("label") or met,
            "unit": m.get("unit") or "",
            "table": m.get("table_name") or "samples",
            "n_subjects": max(x["n_subjects"] for x in xs),
            "n_samples": sum(x["n_samples"] for x in xs),
            "mean": round(sum(x["mean"] for x in xs) / len(xs), 3),
            "slope": round(sum(x["slope"] for x in xs) / len(xs), 4),
            "z": round(sum(x["z"] for x in xs) / len(xs), 3),
            "k": min(x["k"] for x in xs),
        })
    return out


def tokenize(text: str) -> list[str]:
    """jieba 分词 + 停用词；没装 jieba 时退回词典精确匹配。"""
    try:
        import jieba
        words = [w.strip() for w in jieba.lcut(text)]
    except ImportError:  # pragma: no cover - 只在精简部署里走到
        words = [w for w in _LEXICON if w in text.lower()]
    return [w for w in words if len(w) >= 2 and w not in _STOP]


_STOP = {
    "建议", "关注", "需要", "可以", "已经", "当前", "这个", "那个", "一个", "我们",
    "你们", "他们", "以及", "或者", "因为", "所以", "如果", "并且", "同一", "时段",
    "出现", "进行", "确认", "观察", "检查", "与", "并", "的", "了", "在", "有",
}

_LEXICON = ["收缩压", "舒张压", "血压", "脉搏", "温度", "湿度", "光照", "计数",
            "基线", "晨间", "夜间", "午后", "温室", "盆栽", "通风", "补光", "尖峰"]


def rebuild_words() -> None:
    """词频按天累积：今天已经算过就不再全量重扫 advice。

    全量重建要读整张 advice 表，定时上云每小时跑一次等于每小时重算全历史。
    """
    today = day_of(store.now_ms())
    with store.connect() as conn:
        last = conn.execute("SELECT MAX(day) AS d FROM word_freq").fetchone()["d"]
    if last == today:
        return
    per_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    with store.connect() as conn:
        rows = conn.execute("SELECT text, created_at FROM advice").fetchall()
    for r in rows:
        day = day_of(r["created_at"])
        for w in tokenize(r["text"]):
            per_day[day][w] += 1
    store.rebuild_word_freq(per_day)


def _resample(rows: list[dict[str, Any]], step_ms: int) -> list[dict[str, Any]]:
    """把 5 分钟聚合点按 step 重采样（均值），与 store.series 的落桶规则一致。"""
    if step_ms <= config.WINDOW_MS:
        return [{"ts": r["ts_from"], "mean": r["mean"], "z": r["z"],
                 "k": r["k"], "n_subjects": r["n_subjects"]} for r in rows]
    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        buckets[r["ts_from"] // step_ms * step_ms].append(r)
    return [
        {"ts": b, "mean": sum(x["mean"] for x in xs) / len(xs),
         "z": sum(x["z"] for x in xs) / len(xs),
         "k": min(x["k"] for x in xs),
         "n_subjects": max(x["n_subjects"] for x in xs)}
        for b, xs in sorted(buckets.items())
    ]


def _trend_from_points(metric: str, pts: list[dict[str, Any]],
                       hist: list[dict[str, Any]],
                       info: dict[str, Any]) -> dict[str, Any]:
    baseline = sum(p["mean"] for p in hist) / len(hist) if hist else 0.0
    if not pts:
        return {"metric": metric, "points": [], "baseline": baseline, "delta": 0.0,
                "slope": 0.0, "current": 0.0, "k": 0,
                "unit": info.get("unit", ""), "label": info.get("label") or metric,
                "decimals": info.get("decimals", 1),
                "module_id": info.get("module_id", 0)}

    # 结论里的"平均"必须是窗口平均，不能拿最后一个瞬时点去比 7 天均值
    current = sum(p["mean"] for p in pts) / len(pts)
    n = len(pts)
    xs = list(range(n))
    mx = sum(xs) / n
    my = sum(p["mean"] for p in pts) / n
    denom = sum((x - mx) ** 2 for x in xs) or 1
    slope = sum((x - mx) * (p["mean"] - my) for x, p in zip(xs, pts)) / denom
    return {
        "metric": metric,
        "unit": info.get("unit", ""),
        "label": info.get("label") or metric,
        "decimals": info.get("decimals", 1),
        "module_id": info.get("module_id", 0),
        "table": info.get("table_name") or "samples",
        "points": pts,
        "current": round(current, 3),
        "baseline": round(baseline, 3),
        "delta": round(current - baseline, 3),
        "slope": round(slope * n, 4),
        "k": min(p["k"] for p in pts),
        "anomalies": [p for p in pts if abs(p["z"]) >= 2.5],
    }


def trend(device_id: str, metric: str, hours: int = 24) -> dict[str, Any]:
    now = store.now_ms()
    span = hours * 3_600_000
    # 24 小时视图按 15 分钟聚合：5 分钟点的窗口噪声太大，折线读不出趋势
    step = 3 * config.WINDOW_MS if hours <= 24 else 3_600_000
    pts = store.series(device_id, metric, now - span, now, step)
    hist = store.series(device_id, metric, now - 7 * 24 * 3_600_000, now - span, 3_600_000)
    info = catalog.get(device_id, metric) or {}
    return _trend_from_points(metric, pts, hist, info)


def empty_trend(device_id: str, metric: str) -> dict[str, Any]:
    """群体分析关闭时给前端一个空趋势，形状和 trend() 一致。"""
    info = catalog.get(device_id, metric) or {}
    return {"metric": metric, "points": [], "baseline": 0.0, "delta": 0.0,
            "slope": 0.0, "current": 0.0, "k": 0,
            "unit": info.get("unit", ""), "label": info.get("label") or metric,
            "decimals": info.get("decimals", 1),
            "module_id": info.get("module_id", 0),
            "anomalies": [], "insufficient": True,
            "reason": "群体分析已关闭，只保留在线与健康计数"}


def trend_range(device_id: str, metric: str, start_ms: int, end_ms: int) -> dict[str, Any]:
    """文档 §5.5 的 from/to 形式：按跨度自动选步长。"""
    span = max(1, end_ms - start_ms)
    step = 3 * config.WINDOW_MS if span <= 86_400_000 else 3_600_000
    pts = store.series(device_id, metric, start_ms, end_ms, step)
    info = catalog.get(device_id, metric) or {}
    return {"metric": metric, "label": info.get("label", metric),
            "unit": info.get("unit", ""), "table": info.get("table_name", ""),
            "decimals": info.get("decimals", 1), "module_id": info.get("module_id", 0),
            "points": pts}


_FINDING_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
_FINDING_TTL_MS = 60_000
_FINDING_LOCK = threading.RLock()


_FINDING_WINDOW_MS = 24 * 3_600_000
_FINDING_HISTORY_MS = 7 * 24 * 3_600_000


def _finding_sentence(best: dict[str, Any]) -> dict[str, Any]:
    d = best["delta"]
    direction = "高于" if d >= 0 else "低于"
    dec = best["decimals"]
    ddec = max(dec, 1)   # 变化量至少保留一位，别把 -0.4 显示成 0
    head = f"{best['label']}近 24 h 平均 {best['current']:.{dec}f}{best['unit']}"
    if abs(best["pct"]) >= 1:
        body = f"，{direction} 7 天同段基线 {abs(d):.{ddec}f}（{best['pct']:+.1f}%）"
    else:
        body = "，与 7 天同段基线基本持平"
    text = f"{head}{body}，峰值偏离 {best['z_max']:.1f}σ"
    return {"text": text, "metric": best["metric"], "delta": d,
            "label": best["label"], "unit": best["unit"], "pct": best["pct"]}


def findings_for(device_ids: list[str]) -> dict[str, dict[str, Any] | None]:
    """批量算多台设备的 finding：一次连接取 7 天聚合、一次取目录。

    逐台 finding 要「指标数 × 2 次 series + 指标数 × catalog.get」次连接，
    每次 SQLCipher 连接都重跑 KDF（~80 ms），overview 冷启动因此 7 s。这里
    合并成两次连接，其余在内存分桶，结果与逐台 finding() 完全一致。
    持锁计算兼作 single-flight：并发未命中不会重复扫 7 天聚合。
    """
    with _FINDING_LOCK:
        now = store.now_ms()
        out: dict[str, dict[str, Any] | None] = {}
        todo: list[str] = []
        for did in device_ids:
            hit = _FINDING_CACHE.get(did)
            if hit and now - hit[0] < _FINDING_TTL_MS:
                out[did] = hit[1]
            else:
                todo.append(did)
        if not todo:
            return out
        cats = catalog.for_devices(todo)
        rows = store.aggregates_span(todo, now - _FINDING_HISTORY_MS, now)
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            grouped[(r["device_id"], r["metric"])].append(r)
        since = now - _FINDING_WINDOW_MS
        for did in todo:
            best = None
            for info in cats.get(did, []):
                metric = info["metric"]
                span_rows = grouped.get((did, metric), [])
                pts = _resample([r for r in span_rows if r["ts_from"] >= since],
                                3 * config.WINDOW_MS)
                hist = _resample([r for r in span_rows if r["ts_from"] <= since], 3_600_000)
                t = _trend_from_points(metric, pts, hist, info)
                if not t["points"]:
                    continue
                pct = (t["delta"] / t["baseline"] * 100) if t["baseline"] else 0.0
                z_max = max((abs(p["z"]) for p in t["points"]), default=0.0)
                # 相对变化与统计显著性取大的那个：绝对值大小不该决定谁上榜
                score = max(abs(pct), z_max * 5)
                if best is None or score > best["score"]:
                    best = {"score": score, "pct": pct, "z_max": z_max, **t}
            # 都在基线附近就直说，不硬凑一条
            result = _finding_sentence(best) if best and best["score"] >= 2 else None
            _FINDING_CACHE[did] = (now, result)
            out[did] = result
        return out


def finding(device_id: str) -> dict[str, Any] | None:
    """该设备最近 24h 最值得说的一句话。"""
    return findings_for([device_id]).get(device_id)


def build_report() -> dict[str, Any]:
    """组装 orpi.edge.report.v1。report_id 由内容决定，重复生成保持幂等。"""
    now = store.now_ms()
    since = now - 24 * 3_600_000
    devices = store.devices()
    settings = store.get_settings()
    # 设置被写坏（直接改库）也不能让 k<5 的聚合出端：这里再按有效门槛过滤一遍
    k_min = max(5, int(settings.get("k_min", config.K_MIN)))
    daily = [r for r in daily_aggregates(since) if r["k"] >= k_min]
    adv = store.advice(limit=200, since_ms=since)
    rebuild_words()

    with store.connect() as conn:
        rows = conn.execute(
            "SELECT day, word, count FROM word_freq WHERE day>=? ORDER BY day, count DESC",
            (day_of(since),),
        ).fetchall()
    words = [dict(r) for r in rows][:512]

    c = store.counters()
    payload = {
        "schema": "orpi.edge.report.v1",
        "report_id": "",
        "edge_id": config.EDGE_ID,
        "edge_name": config.EDGE_NAME,
        "sent_at": now,
        "period": {"from": since, "to": now},
        "devices": [{
            "device_id": d["device_id"], "scene": d["scene"], "modules": d["modules"],
            "last_seen": d["last_seen"], "online": d["online"],
        } for d in devices],
        # 出端前二次脱敏：mean 只保留 1 位小数，min/max 本来就不在契约里
        "telemetry_daily": [{**r, "mean": round(r["mean"], 1)} for r in daily],
        "advice": [{
            "device_id": a["device_id"], "text": privacy.scrub(a["text"])[0],
            "risk": a["risk"],
            "confidence": a["confidence"], "source": a["source"],
            "created_at": a["created_at"],
        } for a in adv],
        "word_freq": words,
        "privacy": {
            "k_min": k_min,
            "suppressed_buckets": c.get("suppressed_buckets", 0),
            "raw_rejected": c.get("raw_rejected", 0),
            "subjects_total": sum(max([a["n_subjects"] for a in daily if a["device_id"] == d["device_id"]] or [0])
                                  for d in devices),
            "personalization": bool(settings.get("personalization", True)),
            "group_analysis": bool(settings.get("group_analysis", False)),
        },
    }
    seed = f"{config.EDGE_ID}|{payload['period']['from']}|{payload['period']['to']}"
    payload["report_id"] = hashlib.sha256(seed.encode()).hexdigest()[:16]
    if not settings.get("personalization", True):
        # 文档 §8.5：关掉个性化后建议只留本地，不上云
        payload["advice"] = []
        payload["word_freq"] = []
    if not settings.get("group_analysis", False):
        # 文档 §8.5：群体分析关掉后只上报在线/健康计数，分析数据不出端
        payload["telemetry_daily"] = []
        payload["advice"] = []
        payload["word_freq"] = []
    assert payload["report_id"], "report_id 不能为空"
    return payload


def insufficient() -> dict[str, Any]:
    """文档 §8.5：关掉群体分析后边只留在线/健康/匿名计数，分析页显示「样本不足」。"""
    devs = store.devices()
    return {
        "insufficient": True,
        "reason": "群体分析已关闭，只保留在线与健康计数",
        "devices_total": len(devs),
        "devices_online": sum(1 for d in devs if d["online"]),
        "devices_connected": sum(1 for d in devs if d.get("link_state") == "connected"),
        "lanes": [],
        "findings": [],
        "k_min": 0,
    }


def overview() -> dict[str, Any]:
    now = store.now_ms()
    devs = store.devices()
    # 在线 = 有数据（online）或有心跳（connected）；「有数据」单独用 devices_with_data 暴露。
    connected = sum(1 for d in devs if d.get("link_state") == "connected")
    online = sum(1 for d in devs if d.get("link_state") in ("online", "connected"))
    with_data = sum(1 for d in devs if d["online"])
    day_ago = now - 24 * 3_600_000
    with store.connect() as conn:
        batches_24h = conn.execute(
            "SELECT COUNT(*) FROM telemetry WHERE ts_from>=?", (day_ago,)).fetchone()[0]
        advice_24h = conn.execute(
            "SELECT COUNT(*) FROM advice WHERE created_at>=?", (day_ago,)).fetchone()[0]
        alerts = conn.execute(
            "SELECT COUNT(*) FROM advice WHERE created_at>=? AND risk='alert'", (day_ago,)).fetchone()[0]
        prev = day_ago - 24 * 3_600_000
        batches_prev = conn.execute(
            "SELECT COUNT(*) FROM telemetry WHERE ts_from>=? AND ts_from<?", (prev, day_ago)).fetchone()[0]
        advice_prev = conn.execute(
            "SELECT COUNT(*) FROM advice WHERE created_at>=? AND created_at<?", (prev, day_ago)).fetchone()[0]
        alerts_by_dev = {r[0]: r[1] for r in conn.execute(
            "SELECT device_id, COUNT(*) FROM advice WHERE created_at>=? AND risk='alert'"
            " GROUP BY device_id", (day_ago,))}
        marks = conn.execute(
            "SELECT DISTINCT device_id, ts_from FROM telemetry WHERE ts_from>=?",
            (now - 24 * config.WINDOW_MS,)).fetchall()
    got_by_dev: dict[str, set[int]] = defaultdict(set)
    for r in marks:
        got_by_dev[r["device_id"]].add(r["ts_from"])
    # 一次取全部设备的最新聚合，别在设备循环里逐台 GROUP BY 全表（N+1）
    latest_by_dev: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in store.latest_aggregates():
        latest_by_dev[a["device_id"]].append(a)
    c = store.counters()
    settings = store.get_settings()
    pending = [o for o in store.outbox(100, include_payload=False) if not o["sent_at"]]

    lanes = []
    for d in devs:
        latest = latest_by_dev.get(d["device_id"], [])
        got = got_by_dev.get(d["device_id"], set())
        ticks = []
        for i in range(23, -1, -1):
            t = (now // config.WINDOW_MS - i) * config.WINDOW_MS
            ticks.append(1 if t in got else 0)
        metric_rows = []
        for a in latest:
            info = catalog.get(d["device_id"], a["metric"]) or {}
            metric_rows.append({
                "metric": a["metric"],
                "label": info.get("label") or a["metric"],
                "mean": a["mean"],
                "unit": info.get("unit") or "",
                "decimals": int(info["decimals"]) if info.get("decimals") is not None else 1,
                "z": a["z"], "k": a["k"], "module_id": a["module_id"],
            })
        lanes.append({
            "device_id": d["device_id"], "name": d["name"], "scene": d["scene"],
            "online": d["online"], "last_seen": d["last_seen"],
            "alerts_24h": alerts_by_dev.get(d["device_id"], 0),
            "modules": d["modules"],
            "ticks": ticks, "fill": round(sum(ticks) / len(ticks) * 100),
            "k": min([a["k"] for a in latest] or [0]),
            "metrics": metric_rows,
        })

    feed = store.alert_feed(now - 7 * 86_400_000, stale_ms=3 * config.WINDOW_MS)
    open_alerts = [a for a in feed if a["state"] in ("pending", "acked", "muted")]
    # 别叫 pending：上面那份是发件箱待发，两回事，混用会把 pending_reports 算成告警数
    pending_alerts = [a for a in open_alerts if a["state"] == "pending"]
    critical = sum(1 for a in pending_alerts if a["severity"] == "critical")
    notice = sum(1 for a in pending_alerts if a["severity"] == "notice")
    status = "critical" if critical else "notice" if notice else "ok"

    # 一台设备一条，带上设备名：前端按设备分行，否则三行看起来是同一句话
    finding_map = findings_for([lane["device_id"] for lane in lanes])
    findings = []
    for lane in lanes:
        f = finding_map.get(lane["device_id"])
        if f:
            # 拷贝一份再补设备名：_FINDING_CACHE 里存的是纯结论，不能被就地改写
            f = {**f, "device_id": lane["device_id"], "device_name": lane["name"]}
            findings.append(f)
    out = {
        "status": {
            "level": status,
            "critical": critical,
            "notice": notice,
            "acked": sum(1 for a in open_alerts if a["state"] == "acked"),
            "muted": sum(1 for a in open_alerts if a["state"] == "muted"),
            "stale_devices": sum(1 for a in pending_alerts if a["kind"] == "stale"),
            "top": pending_alerts[:3],
        },
        "k_min": min([lane["k"] for lane in lanes if lane["k"]] or [0]),
        "edge_id": config.EDGE_ID, "edge_name": config.EDGE_NAME,
        "demo": config.DEMO, "generated_at": now,
        "devices_total": len(devs), "devices_online": online,
        "devices_with_data": with_data,
        "devices_connected": connected,
        "batches_24h": batches_24h, "advice_24h": advice_24h, "alerts_24h": alerts,
        "batches_prev_24h": batches_prev, "advice_prev_24h": advice_prev,
        "suppressed_buckets": c.get("suppressed_buckets", 0),
        "raw_rejected": c.get("raw_rejected", 0),
        "pending_reports": len(pending),
        "cloud_enabled": settings.get("cloud_enabled", True),
        "cloud_url": config.CLOUD_URL,
        "cloud_ok": bool(config.CLOUD_URL) and settings.get("cloud_enabled", True),
        "lanes": lanes,
        "findings": findings[:3],
    }
    if not settings.get("group_analysis", False):
        out.update(insufficient())
    return out
