"""高密度摄取/并发请求回归：事务、索引、缓存锁、分批清理与窄查询。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="edge-perf-")
os.environ.setdefault("EDGE_DB", os.path.join(_TMP, "edge.db"))
os.environ.setdefault("EDGE_DATA_DIR", _TMP)

from edge import auth, catalog, config, ingest, mqtt, roles, scheduler, store  # noqa: E402

EXAMPLE = json.loads((ROOT / "contracts/examples/telemetry.v1.json").read_text(encoding="utf-8"))


class PerfRegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_db = config.DB_PATH
        cls._tmp = tempfile.mkdtemp(prefix="edge-perf-db-")
        config.DB_PATH = Path(cls._tmp) / "edge.db"
        store.init_db()

    @classmethod
    def tearDownClass(cls):
        config.DB_PATH = cls._old_db

    def test_indexes_created(self):
        with store.connect() as conn:
            names = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
        for name in ("ix_tel_ts_from", "ix_tel_dev_ts_from", "ix_tel_ts_to",
                     "ix_agg_ts_from", "ix_agg_ts_to", "ix_agg_dev_ts", "ix_agg_hot",
                     "ix_advice_dev_time", "ix_audit_created_at",
                     "ix_outbox_sent_time", "ix_outbox_created_at",
                     "ix_alert_state_updated"):
            self.assertIn(name, names)

    def test_transaction_rolls_back_nested_writes(self):
        with self.assertRaises(RuntimeError):
            with store.transaction():
                store.bump("tx_rollback_counter", 1)
                with store.connect() as conn:
                    conn.execute(
                        "INSERT INTO counters(key, value) VALUES(?,?)",
                        ("tx_rollback_nested", 1))
                store.ensure_device("tx-rollback-dev")
                raise RuntimeError("boom")
        self.assertNotIn("tx_rollback_counter", store.counters())
        self.assertNotIn("tx_rollback_nested", store.counters())
        self.assertIsNone(store.device("tx-rollback-dev"))

        with store.transaction():
            store.bump("tx_commit_counter", 1)
            inner_ok = False
            with store.transaction():
                inner_ok = True
                store.ensure_device("tx-commit-dev")
        self.assertTrue(inner_ok)
        self.assertEqual(store.counters().get("tx_commit_counter"), 1)
        self.assertIsNotNone(store.device("tx-commit-dev"))

    def test_ingest_batch_is_atomic_on_failure(self):
        body = json.loads(json.dumps(EXAMPLE))
        body["device_id"] = "mt-tx-fail"
        body["window"] = {"from": 111, "to": 222, "step_ms": 1000}
        body["aggregates"][0]["k"] = 8
        body["aggregates"][0]["n_subjects"] = 8
        before = store.counters().get("batches", 0)
        with mock.patch.object(store, "insert_batch", side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError):
                ingest.process(body)
        self.assertIsNone(store.device("mt-tx-fail"))
        with store.connect() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM catalog WHERE device_id='mt-tx-fail'").fetchone())
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM telemetry WHERE device_id='mt-tx-fail'").fetchone())
        self.assertEqual(store.counters().get("batches", 0), before)

    def test_device_direct_matches_list(self):
        store.upsert_device("dev-direct", "直查", "lab", "1.0", [83])
        one = store.device("dev-direct")
        listed = next(d for d in store.devices() if d["device_id"] == "dev-direct")
        self.assertEqual(one["name"], listed["name"])
        self.assertEqual(one["modules"], listed["modules"])
        self.assertEqual(one["link_state"], listed["link_state"])
        self.assertIsNone(store.device("no-such-device"))

    def test_latest_aggregates_batch_matches_single(self):
        store.ensure_device("dev-agg-a")
        store.ensure_device("dev-agg-b")
        with store.connect() as conn:
            for dev, metric, ts in (("dev-agg-a", "m1", 100), ("dev-agg-a", "m1", 200),
                                    ("dev-agg-b", "m2", 300)):
                conn.execute(
                    """INSERT OR REPLACE INTO aggregates(device_id, metric, module_id,
                       ts_from, ts_to, n_subjects, n_samples, mean, slope, z, k)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (dev, metric, 1, ts, ts + 1, 8, 100, 1.0, 0.0, 0.0, 8))
        all_rows = [r for r in store.latest_aggregates()
                    if r["device_id"] in ("dev-agg-a", "dev-agg-b")]
        for dev in ("dev-agg-a", "dev-agg-b"):
            self.assertEqual([r for r in all_rows if r["device_id"] == dev],
                             store.latest_aggregates(dev))

    def test_alert_feed_cache_rows_are_independent(self):
        store.ensure_device("dev-feed")
        base = store.now_ms() - 3600_000
        with store.connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO aggregates(device_id, metric, module_id,
                   ts_from, ts_to, n_subjects, n_samples, mean, slope, z, k)
                   VALUES('dev-feed','tx_feed',1,?,?,8,100,1,0,3.0,8)""",
                (base, base + config.WINDOW_MS))
        first = store.alert_feed(base - 1, stale_ms=3 * config.WINDOW_MS)
        mine = next(r for r in first if r["device_id"] == "dev-feed"
                    and r["metric"] == "tx_feed")
        mine["state"] = "tampered"
        second = store.alert_feed(base - 1, stale_ms=3 * config.WINDOW_MS)
        fresh = next(r for r in second if r["device_id"] == "dev-feed"
                     and r["metric"] == "tx_feed")
        self.assertEqual(fresh["state"], "pending")

        errors: list[BaseException] = []
        results: list[int] = []

        def worker():
            try:
                for _ in range(5):
                    results.append(len(store.alert_feed(base - 1,
                                                        stale_ms=3 * config.WINDOW_MS)))
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 20)
        self.assertTrue(all(n >= 1 for n in results))

    def test_catalog_cache_thread_safe_and_invalidated(self):
        catalog.forget("dev-cat")
        with store.connect() as conn:
            conn.execute(
                """INSERT INTO catalog(device_id, metric, module_id, package_id, label,
                   unit, table_name, decimals, first_seen, last_seen)
                   VALUES('dev-cat','temp',1,'','温度','C','samples',1,1,1)""")
        catalog.get("dev-cat", "temp")   # prime cache
        out: list[dict | None] = []
        lock = threading.Lock()

        def worker():
            row = catalog.get("dev-cat", "temp")
            with lock:
                out.append(row)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(out), 8)
        self.assertTrue(all(r and r["label"] == "温度" for r in out))
        catalog.upsert("dev-cat", "temp", 1, label="体温", conn=None)
        self.assertEqual(catalog.label("dev-cat", "temp"), "体温")

    def test_prune_deletes_in_chunks(self):
        now = store.now_ms()
        old = now - 400 * 86_400_000
        with store.connect() as conn:
            conn.execute("DELETE FROM aggregates WHERE device_id='dev-prune'")
            for i in range(5):
                conn.execute(
                    """INSERT INTO aggregates(device_id, metric, module_id, ts_from, ts_to,
                       n_subjects, n_samples, mean, slope, z, k)
                       VALUES('dev-prune','m',1,?,?,8,100,1,0,0,8)""",
                    (old + i, old + i + 1))
        old_chunk = scheduler.PRUNE_CHUNK
        scheduler.PRUNE_CHUNK = 2
        try:
            out = scheduler.prune(180)
        finally:
            scheduler.PRUNE_CHUNK = old_chunk
        self.assertGreaterEqual(out["aggregates"], 5)
        with store.connect() as conn:
            left = conn.execute(
                "SELECT COUNT(*) FROM aggregates WHERE device_id='dev-prune'").fetchone()[0]
        self.assertEqual(left, 0)

    def test_auth_cache_invalidated_by_write_and_env(self):
        old_pw, old_totp = config.ADMIN_PASSWORD, config.ADMIN_TOTP
        config.ADMIN_PASSWORD, config.ADMIN_TOTP = "", ""
        try:
            with store.connect() as conn:
                conn.execute("DELETE FROM auth_config")
            auth.invalidate_cache()
            self.assertFalse(auth.required())
            store.set_auth_config("stored-hash", None)
            self.assertTrue(auth.required())
            with store.connect() as conn:
                conn.execute("DELETE FROM auth_config")
            # 直接删行也走 store.connect 提交，写版本号变化后缓存立刻失效
            self.assertFalse(auth.required())
            config.ADMIN_PASSWORD = "env-pass"
            self.assertTrue(auth.required())
        finally:
            config.ADMIN_PASSWORD, config.ADMIN_TOTP = old_pw, old_totp
            with store.connect() as conn:
                conn.execute("DELETE FROM auth_config")
            auth.invalidate_cache()

    def test_roles_rate_limit_prunes_stale_keys(self):
        old_hits = dict(roles._hits)
        old_prune = roles._hits_last_prune
        try:
            roles._hits.clear()
            roles._hits_last_prune = 0.0
            roles._hits[("/old", "9.9.9.9")] = [time.time() - 120]
            self.assertFalse(roles._rate_limited("/new", "1.2.3.4", limit=10))
            self.assertNotIn(("/old", "9.9.9.9"), roles._hits)
            self.assertIn(("/new", "1.2.3.4"), roles._hits)
        finally:
            roles._hits.clear()
            roles._hits.update(old_hits)
            roles._hits_last_prune = old_prune

    def test_latest_outbox_status_is_narrow(self):
        store.enqueue_report("r-narrow", {"schema": "x", "pad": "y" * 1000})
        status = store.latest_outbox_status()
        self.assertIsNotNone(status)
        self.assertEqual(set(status), {"sent_at", "last_error"})

    def test_duplicate_replay_has_no_side_effects(self):
        body = json.loads(json.dumps(EXAMPLE))
        body["device_id"] = "mt-dup-01"
        body["window"] = {"from": 900001, "to": 900002, "step_ms": 1000}
        body["aggregates"][0]["k"] = 8
        body["aggregates"][0]["n_subjects"] = 8
        first = ingest.process(body)
        self.assertTrue(first["accepted"])
        counters_before = store.counters()
        audit_before = len(store.audit(500))
        with store.connect() as conn:
            counts_before = tuple(conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE device_id='mt-dup-01'").fetchone()[0]
                for table in ("telemetry", "aggregates", "advice"))
            conn.execute("DELETE FROM catalog WHERE device_id='mt-dup-01'")
            conn.execute(
                "UPDATE devices SET last_seen=123, last_ingest_at=456 "
                "WHERE device_id='mt-dup-01'")

        second = ingest.process(body)
        self.assertFalse(second["accepted"])
        self.assertEqual(second["code"], "duplicate")
        self.assertEqual(second["batch_id"], first["batch_id"])
        self.assertEqual(second["suppressed"], first["suppressed"])
        self.assertEqual(store.counters(), counters_before)
        self.assertEqual(len(store.audit(500)), audit_before)
        with store.connect() as conn:
            counts_after = tuple(conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE device_id='mt-dup-01'").fetchone()[0]
                for table in ("telemetry", "aggregates", "advice"))
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM catalog WHERE device_id='mt-dup-01'").fetchone())
            row = conn.execute(
                "SELECT last_seen, last_ingest_at FROM devices WHERE device_id='mt-dup-01'"
            ).fetchone()
            self.assertEqual((row["last_seen"], row["last_ingest_at"]), (123, 456))
        self.assertEqual(counts_after, counts_before)

    def test_hot_and_prune_queries_use_range_indexes(self):
        def plan(sql, args=()):
            with store.connect() as conn:
                return " ".join(str(tuple(r)) for r in
                                conn.execute("EXPLAIN QUERY PLAN " + sql, args))

        now = store.now_ms()
        p = plan("""SELECT device_id, metric, ts_from, mean, z, k
                    FROM aggregates INDEXED BY ix_agg_hot
                    WHERE ts_from>=? ORDER BY device_id, metric, ts_from""",
                 (now - 7 * 86_400_000,))
        self.assertIn("ix_agg_hot", p)
        p = plan("""SELECT device_id, metric, ts_from, z, mean
                    FROM aggregates INDEXED BY ix_agg_hot
                    WHERE ts_from>=? ORDER BY device_id, metric, ts_from""",
                 (now - 8 * 86_400_000,))
        self.assertIn("ix_agg_hot", p)
        p = plan("""SELECT device_id, metric, ts_from, mean, z, k, n_subjects
                    FROM aggregates INDEXED BY ix_agg_dev_ts
                    WHERE device_id IN (?,?) AND ts_from>=? AND ts_from<=?
                    ORDER BY device_id, metric, ts_from""",
                 ("a", "b", now - 7 * 86_400_000, now))
        self.assertIn("ix_agg_dev_ts", p)
        for table, where, index in (
                ("aggregates", "ts_to < ?", "ix_agg_ts_to"),
                ("telemetry", "ts_to < ?", "ix_tel_ts_to"),
                ("alert_state", "updated_at < ?", "ix_alert_state_updated")):
            p = plan(f"DELETE FROM {table} WHERE rowid IN "
                     f"(SELECT rowid FROM {table} WHERE {where} LIMIT 5000)", (0,))
            self.assertIn(index, p, f"{table} prune 没用上 {index}: {p}")

    def test_alert_feed_invalidates_on_device_stale_transition(self):
        store.ensure_device("dev-stale-feed")
        now = store.now_ms()
        with store.connect() as conn:
            conn.execute(
                "UPDATE devices SET last_seen=NULL, last_ingest_at=NULL, "
                "last_status_at=NULL, paired_at=? WHERE device_id='dev-stale-feed'",
                (now,))
        since = now - 7 * 86_400_000
        first = store.alert_feed(since, stale_ms=3 * config.WINDOW_MS)
        self.assertFalse(any(a["device_id"] == "dev-stale-feed" and a["kind"] == "stale"
                             for a in first))
        old = now - 10 * 3_600_000
        with store.connect() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE device_id='dev-stale-feed'",
                         (old,))
        second = store.alert_feed(since, stale_ms=3 * config.WINDOW_MS)
        self.assertTrue(any(a["device_id"] == "dev-stale-feed" and a["kind"] == "stale"
                            for a in second))

    def test_alert_feed_computes_outside_lock_and_drops_stale_compute(self):
        started = threading.Event()
        release = threading.Event()
        results: list[list] = []

        def slow(since_ms, stale_ms, at):
            started.set()
            release.wait(3)
            return []

        store._invalidate_feed_cache()
        with mock.patch.object(store, "_compute_alert_feed", side_effect=slow):
            t = threading.Thread(target=lambda: results.append(store.alert_feed(0, 60_000)))
            t.start()
            self.assertTrue(started.wait(2))
            done = threading.Event()

            def invalidate():
                store._invalidate_feed_cache()
                done.set()

            it = threading.Thread(target=invalidate)
            it.start()
            self.assertTrue(done.wait(0.5), "_FEED_LOCK 在重算期间被占住")
            release.set()
            it.join(2)
            t.join(3)
        self.assertEqual(results, [[]])
        self.assertIsNone(store._FEED_CACHE["key"])
        self.assertIsNone(store._FEED_INFLIGHT)

    def test_mqtt_top_level_dispatch_is_failure_safe(self):
        class Client:
            def __init__(self):
                self.acks = []

            def publish(self, topic, payload, qos=0):
                self.acks.append((topic, payload))

        class Msg:
            def __init__(self, topic, payload):
                self.topic = topic
                self.payload = payload

        client = Client()
        ing = mqtt.MqttIngest()
        ing._on_message(client, None, Msg(
            "orpi/v1/mt-bad-json/telemetry", b"{not-json"))
        self.assertEqual(len(client.acks), 1)
        ack = json.loads(client.acks[0][1])
        self.assertFalse(ack["accepted"])
        self.assertEqual(ack["code"], "SCHEMA_INVALID")

        client2 = Client()
        with mock.patch.object(store, "device_revoked", side_effect=RuntimeError("boom")):
            ing._on_message(client2, None, Msg(
                "orpi/v1/mt-boom-01/telemetry",
                json.dumps({"device_id": "mt-boom-01",
                            "window": {"from": 1, "to": 2}}).encode()))
        self.assertEqual(len(client2.acks), 1)
        ack2 = json.loads(client2.acks[0][1])
        self.assertEqual(ack2["code"], "INTERNAL_ERROR")

        before_rejected = ing.rejected
        with mock.patch.object(store, "transaction", side_effect=RuntimeError("locked")):
            ing._status("mt-status-fail", {"fw": "1.0", "queue_depth": 0})
            ing._advice("mt-advice-fail", {"advice": [{
                "text": "建议测试", "risk": "info", "confidence": 0.5,
                "source": "local"}]})
        self.assertEqual(ing.rejected, before_rejected + 2)

    def test_health_db_failure_returns_fail_shape(self):
        from fastapi.testclient import TestClient

        from edge.main import app

        client = TestClient(app)
        with mock.patch.object(store, "counters", side_effect=RuntimeError("pool exhausted")):
            r = client.get("/api/v1/health")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["db"], "fail")
        self.assertIn("error", body)

    def test_http_ingest_busy_maps_to_503(self):
        from fastapi.testclient import TestClient

        from edge.main import app

        client = TestClient(app)
        with mock.patch.object(config, "INGEST_TOKEN", "test-token"):
            headers = {"Authorization": "Bearer test-token"}
            for exc in (TimeoutError("pool wait"), sqlite3.OperationalError("database is locked")):
                with mock.patch.object(ingest, "process", side_effect=exc):
                    r = client.post("/api/v1/ingest/telemetry",
                                    json={"device_id": "x"}, headers=headers)
                self.assertEqual(r.status_code, 503, r.text)
                self.assertEqual(r.json()["detail"]["code"], "DB_BUSY")
                self.assertEqual(r.headers.get("retry-after"), "1")

    def test_mqtt_error_handler_survives_db_failure(self):
        class Client:
            def __init__(self):
                self.acks = []

            def publish(self, topic, payload, qos=0):
                self.acks.append((topic, payload))

        class Msg:
            topic = "orpi/v1/mt-mqtt-tx/telemetry"
            payload = json.dumps({
                "device_id": "mt-mqtt-tx",
                "window": {"from": 1, "to": 2},
            }).encode()

        client = Client()
        with mock.patch.object(ingest, "process", side_effect=RuntimeError("locked")), \
                mock.patch.object(store, "transaction", side_effect=RuntimeError("still locked")):
            mqtt.MqttIngest()._on_message(client, None, Msg())
        self.assertEqual(len(client.acks), 1)
        ack = json.loads(client.acks[0][1])
        self.assertFalse(ack["accepted"])
        self.assertEqual(ack["code"], "INTERNAL_ERROR")


if __name__ == "__main__":
    unittest.main()
