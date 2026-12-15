"""连接池回归：复用、上限、换库/换密钥失效、异常归还、嵌套事务与预热。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="edge-pool-")
os.environ.setdefault("EDGE_DB", os.path.join(_TMP, "edge.db"))
os.environ.setdefault("EDGE_DATA_DIR", _TMP)

from edge import auth, catalog, config, store  # noqa: E402


class ConnectionPoolTest(unittest.TestCase):
    def setUp(self):
        self._old = (config.DB_PATH, config.DB_KEY, config.AUTO_ENCRYPT,
                     config.DB_POOL_SIZE)
        self._tmp = tempfile.mkdtemp(prefix="edge-pool-db-")
        config.DB_PATH = Path(self._tmp) / "edge.db"
        config.DB_KEY = ""
        config.AUTO_ENCRYPT = False
        config.DB_POOL_SIZE = 2
        store.close_pool()
        store.init_db()

    def tearDown(self):
        store.close_pool()
        (config.DB_PATH, config.DB_KEY, config.AUTO_ENCRYPT,
         config.DB_POOL_SIZE) = self._old

    def test_connection_is_reused(self):
        with store.connect() as c1:
            c1.execute("SELECT 1").fetchone()
        with store.connect() as c2:
            c2.execute("SELECT 1").fetchone()
        self.assertIs(c1, c2)
        self.assertEqual(store._pool_created, 1)

    def test_pool_size_is_bounded_under_concurrency(self):
        guard = threading.Lock()
        barrier = threading.Barrier(6)
        active = 0
        peak = 0
        ids: set[int] = set()
        errors: list[BaseException] = []

        def worker():
            nonlocal active, peak
            try:
                barrier.wait(timeout=5)
                with store.connect() as conn:
                    conn.execute("SELECT 1").fetchone()
                    with guard:
                        ids.add(id(conn))
                        active += 1
                        peak = max(peak, active)
                    time.sleep(0.04)
                    with guard:
                        active -= 1
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
            self.assertFalse(t.is_alive(), "并发取连接超时/死锁")
        self.assertEqual(errors, [])
        self.assertLessEqual(peak, 2)
        self.assertLessEqual(len(ids), 2)
        self.assertEqual(store._pool_created, 2)

    def test_failed_setup_does_not_leak_connection(self):
        if store._sqlcipher() is None:
            self.skipTest("没有 sqlcipher3 驱动")
        store.close_pool()
        config.DB_KEY = "good-key"
        config.DB_PATH = Path(self._tmp) / "leak.db"
        store.init_db()
        store.close_pool()
        fd_dir = "/proc/self/fd"
        before = len(os.listdir(fd_dir)) if os.path.isdir(fd_dir) else None
        config.DB_KEY = "wrong-key"
        for _ in range(3):
            with self.assertRaises(Exception):
                with store.connect() as conn:
                    conn.execute("SELECT 1").fetchone()
        self.assertEqual(store._pool_created, 0)
        if before is not None:
            after = len(os.listdir(fd_dir))
            self.assertLessEqual(after, before + 1, "失败建连泄漏了文件描述符")

    def test_pool_invalidates_on_db_path_change(self):
        with store.connect() as old_conn:
            old_conn.execute("SELECT 1").fetchone()
        config.DB_PATH = Path(self._tmp) / "other.db"
        store.init_db()
        with store.connect() as new_conn:
            new_conn.execute("SELECT 1").fetchone()
        self.assertIsNot(new_conn, old_conn)
        with self.assertRaises(Exception):
            old_conn.execute("SELECT 1")
        self.assertEqual(store._pool_created, 1)

    def test_pool_invalidates_on_key_change(self):
        if store._sqlcipher() is None:
            self.skipTest("没有 sqlcipher3 驱动")
        store.close_pool()
        config.DB_KEY = "pool-key-one"
        config.DB_PATH = Path(self._tmp) / "cipher.db"
        store.init_db()
        with store.connect() as old_conn:
            old_conn.execute("SELECT 1").fetchone()
        # 同一路径换错密钥：旧空闲连接必须被关掉，新连接打不开就失败
        config.DB_KEY = "pool-key-two"
        with self.assertRaises(Exception):
            with store.connect() as conn:
                conn.execute("SELECT 1").fetchone()
        with self.assertRaises(Exception):
            old_conn.execute("SELECT 1")
        config.DB_KEY = "pool-key-one"
        with store.connect() as good:
            good.execute("SELECT 1").fetchone()

    def test_nested_connect_and_transaction_share_connection(self):
        config.DB_POOL_SIZE = 1
        with store.connect() as outer:
            with store.connect() as inner:
                self.assertIs(inner, outer)
            with store.transaction() as tx:
                self.assertIs(tx, outer)
                with store.connect() as in_tx:
                    self.assertIs(in_tx, outer)
                with store.transaction() as nested_tx:
                    self.assertIs(nested_tx, outer)
                store.ensure_device("pool-nested-dev")
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.bump("pool_rollback_counter", 1)
                    with store.connect():
                        store.bump("pool_rollback_nested", 1)
                    raise RuntimeError("boom")
        self.assertNotIn("pool_rollback_counter", store.counters())
        self.assertNotIn("pool_rollback_nested", store.counters())
        self.assertIsNotNone(store.device("pool-nested-dev"))

    def test_exception_and_closed_connection_do_not_leak(self):
        config.DB_POOL_SIZE = 1
        with self.assertRaises(RuntimeError):
            with store.connect() as conn:
                conn.execute(
                    "INSERT INTO counters(key, value) VALUES('pool_exc_counter', 1)")
                raise RuntimeError("boom")
        self.assertNotIn("pool_exc_counter", store.counters())
        self.assertEqual(store._pool_created, 1)

        with self.assertRaises(Exception):
            with store.connect() as conn:
                conn.close()
        # 关闭后的连接应被丢弃而不是放回池里
        self.assertEqual(store._pool_created, 0)
        with store.connect() as fresh:
            fresh.execute("SELECT 1").fetchone()
        self.assertEqual(store._pool_created, 1)

    def test_nested_connect_and_savepoint_semantics(self):
        config.DB_POOL_SIZE = 1
        with self.assertRaises(RuntimeError):
            with store.connect() as outer:
                outer.execute(
                    "INSERT INTO counters(key, value) VALUES('nested_outer_rollback', 1)")
                with store.connect() as inner:
                    inner.execute(
                        "INSERT INTO counters(key, value) VALUES('nested_inner_rollback', 1)")
                raise RuntimeError("outer")
        self.assertNotIn("nested_outer_rollback", store.counters())
        self.assertNotIn("nested_inner_rollback", store.counters())

        with store.transaction() as outer:
            store.bump("sp_outer", 1)
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.bump("sp_inner", 1)
                    with store.connect() as conn:
                        conn.execute(
                            "INSERT INTO counters(key, value) VALUES('sp_inner_conn', 1)")
                    raise RuntimeError("inner")
            store.bump("sp_outer_after", 1)
        counters = store.counters()
        self.assertEqual(counters.get("sp_outer"), 1)
        self.assertEqual(counters.get("sp_outer_after"), 1)
        self.assertNotIn("sp_inner", counters)
        self.assertNotIn("sp_inner_conn", counters)

        # 外层 connect 里开 transaction 也只回滚内层保存点
        with store.connect() as conn:
            conn.execute("INSERT INTO counters(key, value) VALUES('conn_outer', 1)")
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.bump("conn_inner", 1)
                    raise RuntimeError("inner")
        counters = store.counters()
        self.assertEqual(counters.get("conn_outer"), 1)
        self.assertNotIn("conn_inner", counters)

    def test_catalog_lock_not_held_across_pool_wait(self):
        config.DB_POOL_SIZE = 1
        store.close_pool()
        store.init_db()
        with store.connect() as conn:
            conn.execute(
                """INSERT INTO catalog(device_id, metric, module_id, package_id, label,
                   unit, table_name, decimals, first_seen, last_seen)
                   VALUES('dev-inv','temp',1,'','old','C','samples',1,1,1)""")
        with catalog._CACHE_LOCK:
            catalog._CACHE.clear()
        entered = threading.Event()
        errors: list[BaseException] = []
        got: list[dict | None] = []

        def writer():
            try:
                with store.transaction() as conn:
                    entered.set()
                    time.sleep(0.05)
                    catalog.upsert("dev-inv", "temp", 1, label="new", conn=conn)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        def reader():
            try:
                got.append(catalog.get("dev-inv", "temp"))
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        wt = threading.Thread(target=writer)
        wt.start()
        self.assertTrue(entered.wait(2))
        rt = threading.Thread(target=reader)
        rt.start()
        time.sleep(0.1)
        wt.join(3)
        rt.join(3)
        self.assertFalse(wt.is_alive(), "catalog 锁与连接池互等死锁")
        self.assertFalse(rt.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(got[0]["label"] if got[0] else None, "new")

    def test_catalog_cache_does_not_keep_pre_commit_row(self):
        config.DB_POOL_SIZE = 2
        store.close_pool()
        store.init_db()
        with store.connect() as conn:
            conn.execute(
                """INSERT INTO catalog(device_id, metric, module_id, package_id, label,
                   unit, table_name, decimals, first_seen, last_seen)
                   VALUES('dev-stale','temp',1,'','old','C','samples',1,1,1)""")
        with catalog._CACHE_LOCK:
            catalog._CACHE.clear()
        self.assertEqual(catalog.label("dev-stale", "temp"), "old")
        updated = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def writer():
            try:
                with store.transaction() as conn:
                    catalog.upsert("dev-stale", "temp", 1, label="new", conn=conn)
                    updated.set()
                    release.wait(3)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        wt = threading.Thread(target=writer)
        wt.start()
        self.assertTrue(updated.wait(2))
        got: list[dict | None] = []
        rt = threading.Thread(target=lambda: got.append(catalog.get("dev-stale", "temp")))
        rt.start()
        rt.join(2)
        self.assertEqual(errors, [])
        self.assertEqual(got[0]["label"] if got[0] else None, "old")
        release.set()
        wt.join(3)
        self.assertEqual(catalog.label("dev-stale", "temp"), "new")

    def test_auth_creds_lock_not_held_across_pool_wait(self):
        config.DB_POOL_SIZE = 1
        store.close_pool()
        store.init_db()
        auth.invalidate_cache()
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def holder():
            try:
                with store.transaction():
                    entered.set()
                    release.wait(3)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        def reader():
            try:
                auth._creds()
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        ht = threading.Thread(target=holder)
        ht.start()
        self.assertTrue(entered.wait(2))
        rt = threading.Thread(target=reader)
        rt.start()
        time.sleep(0.1)   # 让 reader 进入连接池等待
        done = threading.Event()

        def invalidate():
            auth.invalidate_cache()
            done.set()

        it = threading.Thread(target=invalidate)
        it.start()
        self.assertTrue(done.wait(0.5), "_creds_lock 在等连接池时被占住")
        release.set()
        ht.join(3)
        rt.join(3)
        it.join(3)
        self.assertEqual(errors, [])

    def test_warm_pool_precreates_connections(self):
        config.DB_POOL_SIZE = 3
        store.close_pool()
        store.init_db()
        self.assertEqual(store._pool_created, 1)
        made = store.warm_pool()
        self.assertEqual(made, 2)
        self.assertEqual(store._pool_created, 3)
        self.assertEqual(store.warm_pool(), 0)


if __name__ == "__main__":
    unittest.main()
