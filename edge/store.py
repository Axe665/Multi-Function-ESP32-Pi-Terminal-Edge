"""SQLite 存储层。单机演示用 SQLite WAL；表结构与 docs 里的 DDL 一一对应。"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from statistics import median
from typing import Any, Iterable

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  device_id   TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  scene       TEXT NOT NULL,
  cert_fp     TEXT,
  last_seen   INTEGER,
  last_ingest_at INTEGER,
  last_status_at INTEGER,
  fw          TEXT,
  modules_json TEXT,
  paired_at   INTEGER,
  link        TEXT,
  agg_json    TEXT
);

CREATE TABLE IF NOT EXISTS telemetry (
  id          INTEGER PRIMARY KEY,
  device_id   TEXT NOT NULL,
  batch_id    TEXT NOT NULL,
  ts_from     INTEGER NOT NULL,
  ts_to       INTEGER NOT NULL,
  payload     TEXT NOT NULL,
  received_at INTEGER NOT NULL,
  UNIQUE(device_id, batch_id)
);
CREATE INDEX IF NOT EXISTS ix_tel_ts_from ON telemetry(ts_from);
CREATE INDEX IF NOT EXISTS ix_tel_dev_ts_from ON telemetry(device_id, ts_from);
CREATE INDEX IF NOT EXISTS ix_tel_ts_to ON telemetry(ts_to);

CREATE TABLE IF NOT EXISTS aggregates (
  device_id  TEXT NOT NULL,
  metric     TEXT NOT NULL,
  module_id  INTEGER NOT NULL,
  ts_from    INTEGER NOT NULL,
  ts_to      INTEGER NOT NULL,
  n_subjects INTEGER NOT NULL,
  n_samples  INTEGER NOT NULL,
  mean       REAL NOT NULL,
  slope      REAL NOT NULL,
  z          REAL NOT NULL,
  k          INTEGER NOT NULL,
  PRIMARY KEY (device_id, metric, ts_from)
);
CREATE INDEX IF NOT EXISTS ix_agg_metric ON aggregates(device_id, metric, ts_from);
CREATE INDEX IF NOT EXISTS ix_agg_ts_from ON aggregates(ts_from);
CREATE INDEX IF NOT EXISTS ix_agg_ts_to ON aggregates(ts_to);
CREATE INDEX IF NOT EXISTS ix_agg_dev_ts ON aggregates(device_id, ts_from);
CREATE INDEX IF NOT EXISTS ix_agg_hot ON aggregates(ts_from, device_id, metric, mean, z, k, n_subjects);

CREATE TABLE IF NOT EXISTS catalog (
  device_id  TEXT NOT NULL,
  metric     TEXT NOT NULL,
  module_id  INTEGER NOT NULL,
  package_id TEXT,
  label      TEXT,
  unit       TEXT,
  table_name TEXT,
  decimals   INTEGER NOT NULL DEFAULT 1,
  first_seen INTEGER NOT NULL,
  last_seen  INTEGER NOT NULL,
  PRIMARY KEY (device_id, metric)
);

CREATE TABLE IF NOT EXISTS advice (
  id         INTEGER PRIMARY KEY,
  device_id  TEXT NOT NULL,
  text       TEXT NOT NULL,
  risk       TEXT NOT NULL,
  confidence REAL NOT NULL,
  source     TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_advice_time ON advice(created_at);
CREATE INDEX IF NOT EXISTS ix_advice_dev_time ON advice(device_id, created_at);

CREATE TABLE IF NOT EXISTS word_freq (
  day   TEXT NOT NULL,
  word  TEXT NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (day, word)
);

CREATE TABLE IF NOT EXISTS outbox (
  report_id  TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  payload    TEXT NOT NULL,
  sent_at    INTEGER,
  attempts   INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  next_at    INTEGER
);
CREATE INDEX IF NOT EXISTS ix_outbox_sent_time ON outbox(sent_at, created_at);
CREATE INDEX IF NOT EXISTS ix_outbox_created_at ON outbox(created_at);

CREATE TABLE IF NOT EXISTS audit (
  id         INTEGER PRIMARY KEY,
  actor      TEXT NOT NULL,
  action     TEXT NOT NULL,
  target     TEXT NOT NULL,
  detail     TEXT,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_created_at ON audit(created_at);

CREATE TABLE IF NOT EXISTS alert_state (
  device_id   TEXT NOT NULL,
  metric      TEXT NOT NULL,
  ts_from     INTEGER NOT NULL,
  acked_at    INTEGER,
  acked_by    TEXT,
  muted_until INTEGER,
  mute_reason TEXT,
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (device_id, metric, ts_from)
);
CREATE INDEX IF NOT EXISTS ix_alert_state_updated ON alert_state(updated_at);

CREATE TABLE IF NOT EXISTS counters (
  key   TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 管理员凭据（设置页写入）：单行；password_hash 为 NULL 表示「显式关闭登录」，
-- 与「没有这一行」不同——后者才回落到环境变量。
CREATE TABLE IF NOT EXISTS auth_config (
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  password_hash TEXT,
  totp_secret   TEXT,
  updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pair_codes (
  code        TEXT PRIMARY KEY,
  device_id   TEXT,
  created_at  INTEGER NOT NULL,
  expires_at  INTEGER NOT NULL,
  used_at     INTEGER,
  pubkey_fp   TEXT,
  attempts    INTEGER NOT NULL DEFAULT 0,
  locked_until INTEGER
);

CREATE TABLE IF NOT EXISTS device_certs (
  serial     TEXT PRIMARY KEY,
  device_id  TEXT NOT NULL,
  pubkey_fp  TEXT,
  issued_at  INTEGER NOT NULL,
  expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS revoked (
  serial     TEXT PRIMARY KEY,
  device_id  TEXT,
  reason     TEXT,
  revoked_at INTEGER NOT NULL
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def _sqlcipher():
    try:
        from sqlcipher3 import dbapi2 as cipher  # type: ignore
    except ImportError:
        return None
    return cipher


_key_checked = False


def _ensure_key() -> None:
    """新装默认加密：没有 EDGE_DB_KEY 时用/生成 data/edge.key。

    已有明文库不自动迁移（避免启动时重写），只标记 DB_PLAINTEXT_EXISTING，
    由运维跑 scripts/encrypt_db.py；迁移后 key 文件与库同卷，重启直接复用。
    没有 sqlcipher3 驱动时保持明文。
    """
    global _key_checked
    if _key_checked:
        return
    _key_checked = True
    if config.DB_KEY or not config.AUTO_ENCRYPT or _sqlcipher() is None:
        return

    key_file = config.DATA_DIR / "edge.key"
    try:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not key_file.exists():
            if config.DB_PATH.exists() and config.DB_PATH.stat().st_size > 0:
                config.DB_PLAINTEXT_EXISTING = True
                return
            try:
                fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(secrets.token_hex(32))
        key = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if key:
        config.DB_KEY = key
        config.DB_KEY_SOURCE = "file"


def _driver():
    """设了 EDGE_DB_KEY 就必须用 SQLCipher；没有驱动直接失败，不写明文。"""
    if not config.DB_KEY:
        return sqlite3
    cipher = _sqlcipher()
    if cipher is None:  # pragma: no cover - 取决于部署环境
        raise RuntimeError(
            "EDGE_DB_KEY 已设置但缺少 sqlcipher3 驱动；"
            "请安装 libsqlcipher-dev + pysqlcipher3，或取消该变量")
    return cipher


_thread_conn = threading.local()
_write_epoch = 0
_epoch_lock = threading.Lock()


def write_epoch() -> int:
    """本进程成功提交过写操作的次数（用于短缓存判断数据是否变了）。"""
    return _write_epoch


def is_busy_error(exc: BaseException) -> bool:
    """连接池超时或 SQLite/SQLCipher busy/locked/OperationalError：可重试。"""
    if isinstance(exc, TimeoutError):
        return True
    return type(exc).__name__ == "OperationalError"


def _bump_epoch() -> None:
    global _write_epoch
    with _epoch_lock:
        _write_epoch += 1


# ---------------------------------------------------------------- 连接池
#
# 每建一次 SQLCipher 连接都要重跑 KDF（~80 ms）。此前按线程缓存连接，
# AnyIO 线程池有 40 个线程，冷并发突发时会同时创建几十个连接、各自一份
# page cache，首屏全卡在 KDF 上。现在改成有界连接池：最多 DB_POOL_SIZE
# 个连接，线程只在一次 with connect()/transaction() 期间借出连接。

_pool_lock = threading.Lock()
_pool_cond = threading.Condition(_pool_lock)
_pool_sig: tuple[Any, ...] | None = None
_pool_gen = 0
_pool_free: list[Any] = []
_pool_created = 0
POOL_WAIT_S = 15.0


def _pool_size() -> int:
    try:
        n = int(config.DB_POOL_SIZE)
    except (AttributeError, TypeError, ValueError):
        n = 8
    return max(1, min(32, n))


def _db_sig() -> tuple[Any, ...]:
    config.ensure_dirs()
    _ensure_key()
    driver = _driver()
    path = str(config.DB_PATH)
    key = config.DB_KEY or ""
    try:
        inode = os.stat(path).st_ino
    except OSError:
        inode = None
    return (driver, path, key, inode)


def _close_quiet(conn: Any) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _new_conn(sig: tuple[Any, ...]):
    driver, path, key, _inode = sig
    conn = driver.connect(path, timeout=10, check_same_thread=False)
    try:
        if key:
            conn.execute(f"PRAGMA key='{key.replace(chr(39), '')}'")
        # sqlcipher3 的 Row 与 sqlite3.Row 不通用，跟着驱动走
        conn.row_factory = driver.Row
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA journal_mode=WAL")
        # SQLCipher WAL 默认 synchronous=FULL，每个 commit 一次 fsync；高密度上报
        # 下改为 NORMAL（WAL 下掉电最多丢最后一个事务，不会损坏库）。
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        # 建连成功但 PRAGMA/改 key 失败（例如错误密钥）时不能把连接泄漏掉
        _close_quiet(conn)
        raise
    return conn


def _reset_pool_locked(sig: tuple[Any, ...]) -> int:
    """调用方须持有 _pool_cond；换库/换密钥时关掉所有空闲旧连接。"""
    global _pool_sig, _pool_gen, _pool_created
    if _pool_sig == sig:
        return _pool_gen
    _pool_gen += 1
    _pool_sig = sig
    for c in _pool_free:
        _close_quiet(c)
    _pool_free.clear()
    _pool_created = 0
    _pool_cond.notify_all()
    return _pool_gen


def _acquire():
    global _pool_created
    deadline = time.monotonic() + POOL_WAIT_S
    while True:
        sig = _db_sig()
        reserve = False
        with _pool_cond:
            gen = _reset_pool_locked(sig)
            max_size = _pool_size()
            # 配置调小后，多出来的空闲连接顺手裁掉
            while _pool_created > max_size and _pool_free:
                _close_quiet(_pool_free.pop())
                _pool_created -= 1
            if _pool_free:
                return _pool_free.pop(), sig, gen
            if _pool_created < max_size:
                _pool_created += 1
                reserve = True
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("数据库连接池繁忙，请稍后重试")
                _pool_cond.wait(remaining)
                continue
        # KDF/建连在锁外做，避免阻塞其他线程复用已就绪连接
        conn = None
        try:
            conn = _new_conn(sig)
        except BaseException:
            with _pool_cond:
                if _pool_gen == gen:
                    _pool_created = max(0, _pool_created - 1)
                    _pool_cond.notify()
            raise
        with _pool_cond:
            if _pool_gen != gen:
                # 建连期间库/密钥变了：这张连接属于旧库，丢弃后重试
                _close_quiet(conn)
                continue
            return conn, sig, gen


def _conn_usable(conn: Any) -> bool:
    try:
        if getattr(conn, "in_transaction", False):
            conn.rollback()
        conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


def _release(conn: Any, sig: tuple[Any, ...], gen: int, broken: bool = False) -> None:
    global _pool_created
    if not broken and not _conn_usable(conn):
        broken = True
    with _pool_cond:
        if _pool_gen != gen or _pool_sig != sig or broken:
            if _pool_gen == gen:
                _pool_created = max(0, _pool_created - 1)
                _pool_cond.notify()
            discard = True
        else:
            max_size = _pool_size()
            if _pool_created > max_size or len(_pool_free) >= max_size:
                _pool_created = max(0, _pool_created - 1)
                discard = True
            else:
                _pool_free.append(conn)
                _pool_cond.notify()
                discard = False
    if discard:
        _close_quiet(conn)


def warm_pool(n: int | None = None) -> int:
    """预建最多 n 个连接（默认 min(4, pool_size)），让冷启动并发不再集体跑 KDF。"""
    global _pool_created
    size = _pool_size()
    target = min(size, 4 if n is None else max(0, int(n)))
    if target <= 0:
        return 0
    made = 0
    while True:
        sig = _db_sig()
        with _pool_cond:
            gen = _reset_pool_locked(sig)
            if _pool_created >= target or _pool_created >= _pool_size():
                return made
            _pool_created += 1
        try:
            conn = _new_conn(sig)
        except BaseException:
            with _pool_cond:
                if _pool_gen == gen:
                    _pool_created = max(0, _pool_created - 1)
                    _pool_cond.notify()
            return made
        with _pool_cond:
            if _pool_gen != gen:
                _close_quiet(conn)
                continue
            _pool_free.append(conn)
            _pool_cond.notify()
        made += 1


def close_pool() -> None:
    """关掉所有空闲连接并重置池（测试/停机用）。"""
    global _pool_sig, _pool_gen, _pool_created
    with _pool_cond:
        _pool_gen += 1
        _pool_sig = None
        for c in _pool_free:
            _close_quiet(c)
        _pool_free.clear()
        _pool_created = 0
        _pool_cond.notify_all()


@contextmanager
def connect():
    """从有界连接池借一个连接；同线程嵌套的 connect()/transaction() 复用当前连接。"""
    slot = getattr(_thread_conn, "slot", None)
    if slot is None:
        conn, sig, gen = _acquire()
        _thread_conn.slot = {"conn": conn, "sig": sig, "gen": gen}
        _thread_conn.depth = 1
        _thread_conn.save_depth = 0
        before = conn.total_changes
        broken = False
        try:
            try:
                yield conn
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    broken = True
                raise
            else:
                try:
                    conn.commit()
                    if conn.total_changes != before:
                        _bump_epoch()
                except BaseException:
                    broken = True
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
        finally:
            _thread_conn.slot = None
            _thread_conn.depth = 0
            _thread_conn.save_depth = 0
            _release(conn, sig, gen, broken)
        return
    # 嵌套 connect：共享当前连接，不提前 commit/rollback 外层工作
    _thread_conn.depth = getattr(_thread_conn, "depth", 0) + 1
    try:
        yield slot["conn"]
    finally:
        _thread_conn.depth = max(0, getattr(_thread_conn, "depth", 1) - 1)


@contextmanager
def transaction():
    """把多条写操作合并成一个事务；嵌套 connect()/transaction() 复用同一连接。

    最外层成功才 commit，任何异常整体回滚；嵌套 transaction() 用按深度命名的
    SAVEPOINT，内层异常被外层捕获时只回滚内层。普通 with connect() 语义不变。
    """
    slot = getattr(_thread_conn, "slot", None)
    if slot is None:
        conn, sig, gen = _acquire()
        _thread_conn.slot = {"conn": conn, "sig": sig, "gen": gen}
        _thread_conn.depth = 1
        _thread_conn.save_depth = 0
        before = conn.total_changes
        broken = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    broken = True
                raise
            else:
                try:
                    conn.commit()
                    if conn.total_changes != before:
                        _bump_epoch()
                except BaseException:
                    broken = True
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
        finally:
            _thread_conn.slot = None
            _thread_conn.depth = 0
            _thread_conn.save_depth = 0
            _release(conn, sig, gen, broken)
        return

    conn = slot["conn"]
    prev_depth = getattr(_thread_conn, "depth", 0)
    prev_save = getattr(_thread_conn, "save_depth", 0)
    _thread_conn.depth = prev_depth + 1
    _thread_conn.save_depth = prev_save + 1
    sp = f"edge_tx_{prev_save + 1}"
    try:
        if not getattr(conn, "in_transaction", False):
            # 外层 connect() 还没有开始事务：先起一个，RELEASE SAVEPOINT 才不会提前提交
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
            except Exception:
                pass
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {sp}")
    finally:
        _thread_conn.save_depth = prev_save
        _thread_conn.depth = prev_depth


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """老库补列：SQLite 没有 ADD COLUMN IF NOT EXISTS。"""
    def cols(table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}

    if "pubkey_fp" not in cols("pair_codes"):
        conn.execute("ALTER TABLE pair_codes ADD COLUMN pubkey_fp TEXT")
    if "attempts" not in cols("pair_codes"):
        conn.execute("ALTER TABLE pair_codes ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    if "locked_until" not in cols("pair_codes"):
        conn.execute("ALTER TABLE pair_codes ADD COLUMN locked_until INTEGER")
    outbox = cols("outbox")
    dev_cols = cols("devices")
    if "link" not in dev_cols:
        conn.execute("ALTER TABLE devices ADD COLUMN link TEXT")
    if "next_at" not in outbox:
        conn.execute("ALTER TABLE outbox ADD COLUMN next_at INTEGER")
        conn.execute("UPDATE outbox SET next_at = created_at WHERE next_at IS NULL")
    # 旧版本建过但 due_reports 实际用不到，顺手清掉
    conn.execute("DROP INDEX IF EXISTS ix_outbox_next_at")
    if "queue_depth" not in dev_cols:
        conn.execute("ALTER TABLE devices ADD COLUMN queue_depth INTEGER")
    if "last_ingest_at" not in dev_cols:
        # 服务端收到消息的时刻。老库没有这列时全部为 NULL，在线判定会回退到
        # last_seen，行为与加列前一致。
        conn.execute("ALTER TABLE devices ADD COLUMN last_ingest_at INTEGER")
    if "last_status_at" not in dev_cols:
        # 服务端收到 status 心跳的时刻，只用于界面区分「连上了但没数据」。
        conn.execute("ALTER TABLE devices ADD COLUMN last_status_at INTEGER")
    if "agg_json" not in dev_cols:
        # 端自述的聚合状态（优先看 status 里的 agg 字段）。
        conn.execute("ALTER TABLE devices ADD COLUMN agg_json TEXT")


# ---------------------------------------------------------------- 设备

def upsert_device(device_id: str, name: str, scene: str, fw: str,
                  modules: list[int], cert_fp: str | None = None) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO devices(device_id, name, scene, fw, modules_json, cert_fp, last_seen, paired_at)
               VALUES(?,?,?,?,?,?,NULL,?)
               ON CONFLICT(device_id) DO UPDATE SET
                 name=excluded.name, scene=excluded.scene, fw=excluded.fw,
                 modules_json=excluded.modules_json""",
            (device_id, name, scene, fw, json.dumps(modules), cert_fp, now_ms()),
        )


def set_link(device_id: str, link: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE devices SET link=? WHERE device_id=?", (link, device_id))


def ensure_device(device_id: str, paired: bool = True) -> None:
    """第一次见到的设备就登记，模块与场景留空，等 status 主题补。

    paired=False 用于「还没换证、只是先给它发配对码」的设备：登记了但不算已配对。
    """
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO devices(device_id, name, scene, modules_json, last_seen, paired_at) "
            "VALUES(?,?,?,?,NULL,?)",
            (device_id, device_id, "unknown", "[]", now_ms() if paired else None))


def touch_status(device_id: str) -> None:
    """记下「最近一次收到 status 心跳」的服务端时刻。

    只用于界面区分「连上了但还没有数据」和「彻底没动静」，**不参与在线判定**：
    status 是 retained 的，设备断电后 broker 还会补发最后一条，拿它算在线
    就等于让死设备永远在线。真正判在线的是 ingest 写下的 last_ingest_at。
    """
    with connect() as conn:
        conn.execute("UPDATE devices SET last_status_at=? WHERE device_id=?",
                     (now_ms(), device_id))


def touch_device(device_id: str, ts: int) -> None:
    # 补传旧窗口时 ts 比当前 last_seen 还早：直接覆盖会把在线设备打回离线
    #
    # last_ingest_at 单独记「服务端收到消息的时刻」：端没有 RTC/NTP 时时钟会
    # 慢几个小时（树莓派实测慢 18h），它上报的 window.to 也就跟着旧，只用
    # last_seen 判在线会把一台正在上报的设备一直显示成离线。
    # last_seen 仍是端视角，回答的是「最后一条数据是什么时候的」。
    now = now_ms()
    with connect() as conn:
        conn.execute(
            "UPDATE devices SET last_seen=MAX(COALESCE(last_seen, 0), ?), "
            "last_ingest_at=? WHERE device_id=?",
            (ts, now, device_id))


def _device_dict(r: Any, now: int | None = None) -> dict[str, Any]:
    now = now_ms() if now is None else now
    d = dict(r)
    d["modules"] = json.loads(d.pop("modules_json") or "[]")
    d["link"] = d.get("link") or "unknown"
    raw_agg = d.pop("agg_json", None)
    try:
        d["agg"] = json.loads(raw_agg) if raw_agg else None
    except (TypeError, ValueError):
        d["agg"] = None
    seen = d.get("last_ingest_at") or d["last_seen"]
    data_fresh = bool(seen) and now - seen < 3 * config.WINDOW_MS
    hb = d.get("last_status_at")
    # 心跳每 60 s 一条，丢 5 分钟就算掉线；但「从未收到过心跳」不是掉线，
    # 是刚配对还没等到第一条 status（awaiting），不能显示成离线。
    hb_fresh = bool(hb) and now - hb < config.WINDOW_MS
    d["online"] = data_fresh
    if data_fresh and (hb is None or hb_fresh):
        d["link_state"] = "online"
    elif hb_fresh:
        d["link_state"] = "connected"
    elif hb or seen:
        # 收到过心跳或收到过数据，但现在都过期了 → 真掉线
        d["link_state"] = "offline"
    else:
        # 刚配对，既没有心跳也没有过数据 → 等待首条心跳，不是离线
        d["link_state"] = "awaiting"
    return d


def devices() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM devices ORDER BY scene, device_id").fetchall()
    now = now_ms()
    return [_device_dict(r, now) for r in rows]


def delete_device(device_id: str) -> None:
    """解绑时只删设备登记；历史批次保留，便于事后追溯。"""
    with connect() as conn:
        conn.execute("DELETE FROM devices WHERE device_id=?", (device_id,))


def device(device_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM devices WHERE device_id=?",
                           (device_id,)).fetchone()
    return _device_dict(row) if row else None


# ---------------------------------------------------------------- 批次与聚合

def insert_batch(device_id: str, batch_id: str, ts_from: int, ts_to: int,
                 payload: dict[str, Any], aggregates: Iterable[dict[str, Any]],
                 advice: Iterable[dict[str, Any]]) -> bool:
    """返回 False 表示重复投递（幂等）。"""
    with connect() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO telemetry(device_id, batch_id, ts_from, ts_to, payload, received_at)
               VALUES(?,?,?,?,?,?)""",
            (device_id, batch_id, ts_from, ts_to,
             json.dumps(payload, ensure_ascii=False), now_ms()),
        )
        if cur.rowcount == 0:
            return False
        rows = [(device_id, a["metric"], a["module_id"], ts_from, ts_to,
                 a["n_subjects"], a["n_samples"], a["mean"], a["slope"], a["z"], a["k"])
                for a in aggregates]
        if rows:
            conn.executemany(
                """INSERT OR REPLACE INTO aggregates
                   (device_id, metric, module_id, ts_from, ts_to,
                    n_subjects, n_samples, mean, slope, z, k)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
        advice_rows = [(device_id, a["text"], a["risk"], a["confidence"],
                        a["source"], ts_to) for a in advice]
        if advice_rows:
            conn.executemany(
                """INSERT INTO advice(device_id, text, risk, confidence, source, created_at)
                   VALUES(?,?,?,?,?,?)""",
                advice_rows,
            )
        return True


def snapshot(keep: int = 7) -> str | None:
    """每日一次 SQLite 快照，保留最近 keep 份（文档 §5.1）。

    SQLCipher 库用 VACUUM INTO 生成同样加密的副本；明文库仍走 backup。
    """
    import datetime as dt
    import sqlite3

    out = config.DATA_DIR / "snapshots"
    out.mkdir(parents=True, exist_ok=True)
    name = out / f"edge-{dt.date.today():%Y%m%d}.db"
    if name.exists():
        return name.name
    if config.DB_KEY:
        with connect() as src:
            src.execute("VACUUM INTO ?", (str(name),))
    else:
        with connect() as src, sqlite3.connect(name) as dst:
            src.backup(dst)
    # 快照里有 L2 聚合与 L3 文本，同机其他用户不该读得到
    try:
        name.chmod(0o600)
    except OSError:
        pass
    for old in sorted(out.glob("edge-*.db"))[:-keep]:
        old.unlink(missing_ok=True)
    if config.DB_KEY:
        # 库加密之前留下的快照是明文副本，等于绕过磁盘加密，清掉
        removed = 0
        for stale in out.glob("edge-*.db"):
            if stale == name:
                continue
            try:
                with stale.open("rb") as fh:
                    plaintext = fh.read(16).startswith(b"SQLite format 3")
            except OSError:
                continue
            if plaintext:
                stale.unlink(missing_ok=True)
                removed += 1
        if removed:
            audit_action("system", "db.plaintext_snapshot_removed", "edge",
                         {"count": removed})
    return name.name


def set_status(device_id: str, fw: str | None, queue_depth: int | None,
               agg: dict[str, Any] | None = None) -> None:
    sets, args = [], []
    if fw:
        sets.append("fw=?")
        args.append(fw)
    if queue_depth is not None:
        sets.append("queue_depth=?")
        args.append(queue_depth)
    if agg is not None:
        sets.append("agg_json=?")
        args.append(json.dumps(agg, ensure_ascii=False))
    if not sets:
        return
    with connect() as conn:
        conn.execute(f"UPDATE devices SET {', '.join(sets)} WHERE device_id=?",
                     (*args, device_id))


def add_advice(device_id: str, text: str, risk: str, confidence: float,
               source: str, created_at: int) -> int:
    """单条建议入库（advice 主题用）。同一 (device, text, 分钟) 只算一次。"""
    with connect() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO advice(device_id, text, risk, confidence, source, created_at)
               VALUES(?,?,?,?,?,?)""",
            (device_id, text, risk, confidence, source, created_at))
        return 1 if cur.rowcount else 0


def bump(key: str, n: int = 1) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO counters(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
            (key, n),
        )


def set_counter(key: str, value: int) -> None:
    """覆盖写一个计数（TOTP 时间步防重放用，不能累加）。"""
    with connect() as conn:
        conn.execute(
            "INSERT INTO counters(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def audit_action(actor: str, action: str, target: str,
                 detail: dict[str, Any] | None = None) -> None:
    """审计动作沿用终端仓的写法：小写点分动作 + 结构化 detail。"""
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit(actor, action, target, detail, created_at) VALUES(?,?,?,?,?)",
            (actor, action, target, json.dumps(detail or {}, ensure_ascii=False), now_ms()))


def audit(limit: int = 30) -> list[dict[str, Any]]:
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit ORDER BY created_at DESC LIMIT ?", (limit,))]


def counters() -> dict[str, int]:
    with connect() as conn:
        return {r["key"]: r["value"] for r in conn.execute("SELECT * FROM counters")}


def aggregates_span(device_ids: list[str], ts_from: int, ts_to: int) -> list[dict[str, Any]]:
    """一次连接取多台设备在一段时间内的全部 5 分钟聚合点（批量 trend 用）。

    每开一次 SQLCipher 连接都要重跑 KDF（~80 ms），逐设备×逐指标查 7 天
    数据会把 overview 拖到 7 s 以上；这里一条 SQL 取回后在内存分桶。
    """
    if not device_ids:
        return []
    marks = ",".join("?" * len(device_ids))
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT device_id, metric, ts_from, mean, z, k, n_subjects
                FROM aggregates INDEXED BY ix_agg_dev_ts
                WHERE device_id IN ({marks}) AND ts_from>=? AND ts_from<=?
                ORDER BY device_id, metric, ts_from""",
            (*device_ids, ts_from, ts_to),
        ).fetchall()
    return [dict(r) for r in rows]


def series(device_id: str, metric: str, ts_from: int, ts_to: int,
           step_ms: int) -> list[dict[str, Any]]:
    """按 step 重采样（均值），返回 [{ts, mean, k, n_subjects, z}]。"""
    with connect() as conn:
        rows = conn.execute(
            """SELECT ts_from, mean, z, k, n_subjects FROM aggregates
               WHERE device_id=? AND metric=? AND ts_from>=? AND ts_from<=?
               ORDER BY ts_from""",
            (device_id, metric, ts_from, ts_to),
        ).fetchall()
    if step_ms <= config.WINDOW_MS:
        return [{"ts": r["ts_from"], "mean": r["mean"], "z": r["z"],
                 "k": r["k"], "n_subjects": r["n_subjects"]} for r in rows]
    buckets: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        buckets.setdefault(r["ts_from"] // step_ms * step_ms, []).append(r)
    return [
        {"ts": b, "mean": sum(x["mean"] for x in xs) / len(xs),
         "z": sum(x["z"] for x in xs) / len(xs),
         "k": min(x["k"] for x in xs),
         "n_subjects": max(x["n_subjects"] for x in xs)}
        for b, xs in sorted(buckets.items())
    ]


def latest_aggregates(device_id: str | None = None) -> list[dict[str, Any]]:
    if device_id:
        sql = """SELECT a.* FROM aggregates a
                 JOIN (SELECT metric, MAX(ts_from) AS m FROM aggregates
                       WHERE device_id=? GROUP BY metric) t
                   ON a.metric=t.metric AND a.ts_from=t.m
                 WHERE a.device_id=? ORDER BY a.device_id, a.metric"""
        args: tuple = (device_id, device_id)
    else:
        sql = """SELECT a.* FROM aggregates a
                 JOIN (SELECT device_id, metric, MAX(ts_from) AS m FROM aggregates
                       GROUP BY device_id, metric) t
                   ON a.device_id=t.device_id AND a.metric=t.metric AND a.ts_from=t.m
                 ORDER BY a.device_id, a.metric"""
        args = ()
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def heatmap(device_id: str, metric: str, since_ms: int) -> list[dict[str, Any]]:
    # device/metric 传 "all" 或空串 = 不过滤该维度，前端「全部设备 × 全部指标」用。
    where = ["ts_from>=?"]
    args: list[Any] = [since_ms]
    if device_id and device_id != "all":
        where.append("device_id=?")
        args.append(device_id)
    if metric and metric != "all":
        where.append("metric=?")
        args.append(metric)
    with connect() as conn:
        rows = conn.execute(
            "SELECT ts_from, z, mean FROM aggregates WHERE " + " AND ".join(where), args
        ).fetchall()
    cells: dict[tuple[int, int], list] = {}
    for r in rows:
        t = time.localtime(r["ts_from"] / 1000)
        cells.setdefault((t.tm_wday, t.tm_hour), []).append(r)
    return [{"dow": d, "hour": h,
             "mean": sum(x["mean"] for x in v) / len(v),
             "z": sum(x["z"] for x in v) / len(v),
             "n": len(v)}
            for (d, h), v in sorted(cells.items())]


def batches(device_id: str | None, limit: int = 20) -> list[dict[str, Any]]:
    sql = ("SELECT device_id, batch_id, ts_from, ts_to, received_at, payload "
           "FROM telemetry")
    args: tuple = ()
    if device_id:
        sql += " WHERE device_id=?"
        args = (device_id,)
    sql += " ORDER BY ts_from DESC LIMIT ?"
    with connect() as conn:
        rows = conn.execute(sql, args + (limit,)).fetchall()
    out = []
    for r in rows:
        p = json.loads(r["payload"])
        out.append({
            "device_id": r["device_id"], "batch_id": r["batch_id"],
            "ts_from": r["ts_from"], "ts_to": r["ts_to"],
            "received_at": r["received_at"],
            "metrics": len(p.get("aggregates", [])),
            "k_min": min([a["k"] for a in p.get("aggregates", [])] or [0]),
            "advice": len(p.get("advice", [])),
        })
    return out


def advice(device_id: str | None = None, risk: str | None = None,
           limit: int = 30, since_ms: int | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM advice WHERE 1=1"
    args: list[Any] = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    if risk:
        sql += " AND risk=?"
        args.append(risk)
    if since_ms:
        sql += " AND created_at>=?"
        args.append(since_ms)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def anomalies(since_ms: int, limit: int = 40) -> list[dict[str, Any]]:
    """文档 §5.4：稳健 z（MAD）+ 连续窗口。

    每个窗口拿过去 24 h 的 mean 算 median / MAD，稳健 z = 0.6745*(x-med)/MAD；
    样本 <5 或 MAD=0 时退回端上报的基线 z。只有相邻两个窗口都越界才算异常。
    """
    from collections import defaultdict

    history_since = since_ms - 24 * 3_600_000
    with connect() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT device_id, metric, ts_from, z, mean
               FROM aggregates INDEXED BY ix_agg_hot
               WHERE ts_from>=? ORDER BY device_id, metric, ts_from""",
            (history_since,)).fetchall()]

    by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_key[(r["device_id"], r["metric"])].append(r)

    out: list[dict[str, Any]] = []
    for xs in by_key.values():
        for i, r in enumerate(xs):
            window = [p["mean"] for p in xs[max(0, i - 288):i]
                      if p["ts_from"] >= r["ts_from"] - 24 * 3_600_000]
            if len(window) >= 5:
                med = median(window)
                mad = median([abs(x - med) for x in window])
                if mad > 0:
                    r["robust_z"] = round(0.6745 * (r["mean"] - med) / mad, 3)
                    r["robust"] = True
                    r["gate"] = 3.5
                else:
                    r["robust_z"] = r["z"]
                    r["robust"] = False
                    r["gate"] = 2.5
            else:
                r["robust_z"] = r["z"]
                r["robust"] = False
                r["gate"] = 2.5

        prev: dict[str, Any] | None = None
        for r in xs:
            if (abs(r["robust_z"]) >= r["gate"] and prev is not None
                    and abs(prev["robust_z"]) >= prev["gate"]
                    and r["ts_from"] - prev["ts_from"] <= 2 * config.WINDOW_MS):
                out.append({**r, "windows": 2,
                            "ts_to": r["ts_from"] + config.WINDOW_MS})
            prev = r

    out = [r for r in out if r["ts_from"] >= since_ms]
    out.sort(key=lambda x: -x["ts_from"])
    return out[:limit]


def hour_baseline(device_id: str, metric: str, ts: int,
                  days: int = 7) -> tuple[float, float]:
    """同小时的历史均值与标准差。实况窗口用它算 z，跟种子数据同一套口径。"""
    with connect() as conn:
        r = conn.execute(
            """SELECT AVG(mean) AS mu, AVG(mean*mean) - AVG(mean)*AVG(mean) AS var,
                      COUNT(*) AS n
               FROM aggregates
               WHERE device_id=? AND metric=? AND ts_from>=? AND ts_from<?
                 AND (ts_from/3600000) % 24 = ?""",
            (device_id, metric, ts - days * 86_400_000, ts,
             int(ts / 3_600_000) % 24)).fetchone()
    if not r or (r["n"] or 0) < 8:
        return (0.0, 0.0)
    return (float(r["mu"] or 0.0), max(float(r["var"] or 0.0), 0.0) ** 0.5)


# ---------------------------------------------------------------- 告警

ANOMALY_Z = 2.0      # 注意门槛
SEVERE_Z = 2.5       # 严重门槛，需连续两个窗口


def _alert_states() -> dict[tuple[str, str, int], dict[str, Any]]:
    with connect() as conn:
        return {(r["device_id"], r["metric"], r["ts_from"]): dict(r)
                for r in conn.execute("SELECT * FROM alert_state")}


_FEED_CACHE: dict[str, Any] = {"key": None, "ts": 0, "rows": None}
_FEED_LOCK = threading.RLock()
_FEED_COND = threading.Condition(_FEED_LOCK)
_FEED_INFLIGHT: tuple[Any, int] | None = None
_FEED_GEN = 0


def _invalidate_feed_cache() -> None:
    global _FEED_GEN
    with _FEED_COND:
        _FEED_GEN += 1
        _FEED_CACHE["key"] = None
        _FEED_COND.notify_all()


def _feed_cache_key(since_ms: int, stale_ms: int, gen: int) -> tuple[Any, ...]:
    """轻量指纹：聚合、告警状态、设备在线状态任一变化都立即失效缓存。"""
    with connect() as conn:
        agg_fp = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(ts_from), 0) FROM aggregates WHERE ts_from>=?",
            (since_ms,)).fetchone()
        state_fp = conn.execute(
            "SELECT COUNT(*),"
            " COALESCE(SUM(COALESCE(acked_at, 0)), 0),"
            " COALESCE(SUM(COALESCE(muted_until, 0)), 0),"
            " COALESCE(SUM(COALESCE(updated_at, 0)), 0)"
            " FROM alert_state").fetchone()
        device_fp = conn.execute(
            "SELECT COUNT(*),"
            " COALESCE(SUM(COALESCE(last_seen, 0)), 0),"
            " COALESCE(SUM(COALESCE(paired_at, 0)), 0),"
            " COALESCE(SUM(COALESCE(last_ingest_at, 0)), 0),"
            " COALESCE(SUM(COALESCE(last_status_at, 0)), 0)"
            " FROM devices").fetchone()
    return (gen, stale_ms, since_ms // 60_000, tuple(agg_fp),
            tuple(state_fp), tuple(device_fp))


def alert_feed(since_ms: int, stale_ms: int, at: int | None = None) -> list[dict[str, Any]]:
    # 缓存读写在锁内，重算/查库在锁外；并发未命中由 _FEED_INFLIGHT 合并成一次。
    global _FEED_INFLIGHT
    if at is not None:
        return _compute_alert_feed(since_ms, stale_ms, at)
    while True:
        with _FEED_COND:
            gen = _FEED_GEN
        cache_key = _feed_cache_key(since_ms, stale_ms, gen)
        cached_rows = None
        owner = False
        with _FEED_COND:
            now = now_ms()
            if (_FEED_CACHE["key"] == cache_key
                    and now - _FEED_CACHE["ts"] < 30_000):
                cached_rows = _FEED_CACHE["rows"]
            elif _FEED_INFLIGHT == (cache_key, gen):
                _FEED_COND.wait(1.0)
                continue
            else:
                _FEED_INFLIGHT = (cache_key, gen)
                owner = True
        if cached_rows is not None:
            # 行里都是标量，复制 dict 就够；调用方会往行上补 label/unit 等字段
            return [dict(r) for r in cached_rows]
        if owner:
            break

    now = now_ms()
    try:
        runs = _compute_alert_feed(since_ms, stale_ms, now)
    except BaseException:
        with _FEED_COND:
            if _FEED_INFLIGHT == (cache_key, gen):
                _FEED_INFLIGHT = None
            _FEED_COND.notify_all()
        raise
    with _FEED_COND:
        if _FEED_GEN == gen:
            _FEED_CACHE.update(key=cache_key, ts=now,
                               rows=[dict(r) for r in runs])
        if _FEED_INFLIGHT == (cache_key, gen):
            _FEED_INFLIGHT = None
        _FEED_COND.notify_all()
    return runs


def _compute_alert_feed(since_ms: int, stale_ms: int, at: int) -> list[dict[str, Any]]:
    """一条告警 = 一段连续越界的窗口，而不是每个窗口一条。

    注意：单窗口 |z|≥2。严重：段内有两个相隔不超过 2 个窗口的 |z|≥2.5。
    这里用端上报的基线 z；MAD 稳健 z 只用于异常页的时间轴（anomalies）。
    已恢复在读取时按后续窗口算，不落库。
    """
    now = at
    with connect() as conn:
        rows = conn.execute(
            """SELECT device_id, metric, ts_from, mean, z, k
               FROM aggregates INDEXED BY ix_agg_hot
               WHERE ts_from>=? ORDER BY device_id, metric, ts_from""",
            (since_ms,)).fetchall()

    runs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for r in rows:
        key = (r["device_id"], r["metric"])
        z = abs(r["z"] or 0)
        if z < ANOMALY_Z:
            # 后面出现了正常窗口就算恢复
            if cur is not None and (cur["device_id"], cur["metric"]) == key:
                cur["resolved"] = True
                cur = None
            continue
        contiguous = (cur is not None
                      and (cur["device_id"], cur["metric"]) == key
                      and r["ts_from"] - cur["ts_to"] <= config.WINDOW_MS)
        if contiguous:
            cur["ts_to"] = r["ts_from"] + config.WINDOW_MS
            cur["windows"] += 1
            cur["max_z"] = max(cur["max_z"], z)
            if z >= SEVERE_Z:
                if cur["_severe_at"] and r["ts_from"] - cur["_severe_at"] <= 2 * config.WINDOW_MS:
                    cur["critical"] = True
                cur["_severe_at"] = r["ts_from"]
        else:
            if cur is not None and (cur["device_id"], cur["metric"]) == key:
                cur["resolved"] = True      # 中间断了，上一段结束
            cur = {
                "kind": "anomaly", "device_id": r["device_id"], "metric": r["metric"],
                "ts_from": r["ts_from"], "ts_to": r["ts_from"] + config.WINDOW_MS,
                "mean": r["mean"], "z": r["z"], "k": r["k"],
                "windows": 1, "max_z": z, "critical": False, "resolved": False,
                "_severe_at": r["ts_from"] if z >= SEVERE_Z else 0,
            }
            runs.append(cur)

    # 数据过期本身就是一条严重告警：没有上报比数值漂移更需要处理。
    # connected（有心跳、无数据）不算掉线：端刚上线/还在等模块产出时，
    # 报「掉线」会误导演示与运维；页面用 devices_connected 显示
    # 「已连接 · 暂无数据」，只有真正 offline（心跳也没有）才产生 stale。
    for d in devices():
        # connected（有心跳没数据）与 awaiting（刚配对准没见过心跳）都不是掉线，
        # 只有曾收到心跳、现在心跳断了的 offline 才报数据过期。
        if d.get("link_state") in ("connected", "awaiting"):
            continue
        # 刚登记的设备 last_seen 还是 NULL，拿 0 去比等于「1970 年起就没上过报」，
        # 一配对就冒 critical。退回配对时间，连它都没有就不报。
        last = d["last_seen"] or d.get("paired_at") or 0
        if not last or now - last <= stale_ms:
            continue
        runs.append({
            "kind": "stale", "device_id": d["device_id"], "metric": "__stale__",
            "ts_from": last, "ts_to": last,
            "mean": None, "z": None, "k": None, "windows": 0,
            "max_z": 0, "critical": True, "resolved": False,
        })

    states = _alert_states()
    for a in runs:
        st = states.get((a["device_id"], a["metric"], a["ts_from"])) or {}
        muted = bool(st.get("muted_until")) and st["muted_until"] > now
        a["severity"] = "critical" if a["critical"] else "notice"
        a["state"] = ("muted" if muted
                      else "resolved" if a["resolved"]
                      else "acked" if st.get("acked_at") else "pending")
        a["acked_at"] = st.get("acked_at")
        a["acked_by"] = st.get("acked_by")
        a["muted_until"] = st.get("muted_until")
        a["mute_reason"] = st.get("mute_reason")
        a.pop("_severe_at", None)

    order = {"critical": 0, "notice": 1}
    rank = {"pending": 0, "acked": 1, "muted": 2, "resolved": 3}
    runs.sort(key=lambda a: (rank[a["state"]], order[a["severity"]], -a["ts_from"]))
    return runs


def ack_alert(device_id: str, metric: str, ts_from: int, actor: str) -> None:
    now = now_ms()
    with connect() as conn:
        conn.execute(
            """INSERT INTO alert_state(device_id, metric, ts_from, acked_at, acked_by, updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(device_id, metric, ts_from) DO UPDATE SET
                 acked_at=excluded.acked_at, acked_by=excluded.acked_by,
                 updated_at=excluded.updated_at""",
            (device_id, metric, ts_from, now, actor, now))
    audit_action(actor, "alert.ack", f"{device_id}/{metric}", {"ts_from": ts_from})
    _invalidate_feed_cache()


def mute_alert(device_id: str, metric: str, ts_from: int, until: int,
               reason: str, actor: str) -> None:
    now = now_ms()
    with connect() as conn:
        conn.execute(
            """INSERT INTO alert_state(device_id, metric, ts_from, muted_until,
                                       mute_reason, acked_by, updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(device_id, metric, ts_from) DO UPDATE SET
                 muted_until=excluded.muted_until, mute_reason=excluded.mute_reason,
                 acked_by=excluded.acked_by, updated_at=excluded.updated_at""",
            (device_id, metric, ts_from, until, reason, actor, now))
    audit_action(actor, "alert.mute", f"{device_id}/{metric}",
                 {"ts_from": ts_from, "until": until, "reason": reason})
    _invalidate_feed_cache()


def unmute_alert(device_id: str, metric: str, ts_from: int) -> None:
    with connect() as conn:
        conn.execute(
            """UPDATE alert_state SET muted_until=NULL, mute_reason=NULL, updated_at=?
               WHERE device_id=? AND metric=? AND ts_from=?""",
            (now_ms(), device_id, metric, ts_from))
    audit_action("admin", "alert.unmute", f"{device_id}/{metric}", {"ts_from": ts_from})
    _invalidate_feed_cache()


# ---------------------------------------------------------------- 词频

def rebuild_word_freq(terms: dict[str, dict[str, int]]) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM word_freq")
        for day, counts in terms.items():
            conn.executemany(
                "INSERT INTO word_freq(day, word, count) VALUES(?,?,?)",
                [(day, w, c) for w, c in counts.items()],
            )


def wordcloud(days: int, today: str) -> list[dict[str, Any]]:
    """词频 + TF-IDF：跨天出现越多权重越低，避免"建议""设备"这类词占满屏。"""
    import math

    since = today if days <= 0 else _shift_day(today, -(days - 1))
    with connect() as conn:
        rows = conn.execute(
            "SELECT word, SUM(count) AS count, COUNT(DISTINCT day) AS df "
            "FROM word_freq WHERE day>=? GROUP BY word ORDER BY count DESC LIMIT 120",
            (since,)).fetchall()
        span = conn.execute(
            "SELECT COUNT(DISTINCT day) AS n FROM word_freq WHERE day>=?", (since,)).fetchone()
    n_days = max(1, int(span["n"] if span else 1))
    out = []
    for r in rows:
        tf = float(r["count"])
        df = max(1, int(r["df"]))
        score = tf * (math.log((n_days + 1) / (df + 1)) + 1.0)
        out.append({"word": r["word"], "count": int(tf), "df": df,
                    "score": round(score, 1)})
    out.sort(key=lambda x: -x["score"])
    return out[:40]


def _shift_day(day: str, delta: int) -> str:
    import datetime as dt
    d = dt.date.fromisoformat(day) + dt.timedelta(days=delta)
    return d.isoformat()


# ---------------------------------------------------------------- 发件箱

def enqueue_report(report_id: str, payload: dict[str, Any]) -> None:
    t = now_ms()
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO outbox(report_id, created_at, payload, next_at) VALUES(?,?,?,?)",
            (report_id, t, json.dumps(payload, ensure_ascii=False), t),
        )


def outbox(limit: int = 50, include_payload: bool = True) -> list[dict[str, Any]]:
    cols = "*" if include_payload else (
        "report_id, created_at, sent_at, attempts, last_error, next_at")
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {cols} FROM outbox ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def latest_outbox_status() -> dict[str, Any] | None:
    """/health 只要最近一条发件箱的 sent_at/last_error，不读大 payload。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT sent_at, last_error FROM outbox ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def mark_sent(report_id: str, error: str | None) -> None:
    with connect() as conn:
        if error is None:
            conn.execute("UPDATE outbox SET sent_at=?, attempts=attempts+1, last_error=NULL "
                         "WHERE report_id=?", (now_ms(), report_id))
        else:
            conn.execute("UPDATE outbox SET attempts=attempts+1, last_error=?, next_at=? "
                         "WHERE report_id=?", (error[:300], now_ms(), report_id))


# ---------------------------------------------------------------- 设置

def get_auth_config() -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT password_hash, totp_secret FROM auth_config WHERE id = 1").fetchone()
    return dict(row) if row else None


def set_auth_config(password_hash: str | None, totp_secret: str | None) -> None:
    """写入单行凭据；两个都传 None 就是「保持开放」的墓碑行。"""
    with connect() as conn:
        conn.execute(
            "INSERT INTO auth_config(id, password_hash, totp_secret, updated_at) "
            "VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "password_hash=excluded.password_hash, totp_secret=excluded.totp_secret, "
            "updated_at=excluded.updated_at",
            (password_hash, totp_secret, now_ms()))


def get_settings() -> dict[str, Any]:
    defaults = {
        "report_cadence_min": 60,
        "cloud_enabled": True,
        "personalization": True,
        "group_analysis": False,
        "k_min": config.K_MIN,
        "retention_days": 180,
    }
    with connect() as conn:
        rows = conn.execute("SELECT * FROM settings").fetchall()
    for r in rows:
        try:
            defaults[r["key"]] = json.loads(r["value"])
        except json.JSONDecodeError:
            defaults[r["key"]] = r["value"]
    return defaults


def set_settings(patch: dict[str, Any]) -> dict[str, Any]:
    with connect() as conn:
        for k, v in patch.items():
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)",
                         (k, json.dumps(v, ensure_ascii=False)))
    return get_settings()


# ---------------------------------------------------------------- 配对码

def create_pair_code(code: str, device_id: str, ttl_ms: int) -> None:
    t = now_ms()
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO pair_codes(code, device_id, created_at, expires_at)
               VALUES(?,?,?,?)""", (code, device_id, t, t + ttl_ms))


def pair_codes() -> list[dict[str, Any]]:
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pair_codes ORDER BY created_at DESC LIMIT 10")]


def pair_code(code: str) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM pair_codes WHERE code=?", (code,)).fetchone()
    return dict(r) if r else None


def bind_pair_pubkey(code: str, fp: str) -> None:
    """首次兑换时把公钥指纹钉在配对码上。"""
    with connect() as conn:
        conn.execute("UPDATE pair_codes SET pubkey_fp=? WHERE code=? AND pubkey_fp IS NULL",
                     (fp, code))


def mark_pair_used(code: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE pair_codes SET used_at=? WHERE code=? AND used_at IS NULL",
            (now_ms(), code))
        return cur.rowcount == 1


def pair_failure(code: str, max_attempts: int, lock_ms: int) -> None:
    """失败计数与锁定都落在这一行配对码（= 这一台设备）上，不牵连别人。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT attempts, device_id FROM pair_codes WHERE code=?", (code,)).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        locked = now_ms() + lock_ms if attempts >= max_attempts else None
        conn.execute("UPDATE pair_codes SET attempts=?, locked_until=? WHERE code=?",
                     (attempts, locked, code))
    if locked:
        audit_action("system", "pair.locked", (row["device_id"] if row else "") or "-",
                     {"attempts": attempts, "until": locked})


# ---------------------------------------------------------------- 证书

def device_certs() -> list[dict[str, Any]]:
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM device_certs ORDER BY issued_at DESC LIMIT 50")]


def revoke_serial(serial: str, device_id: str, reason: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO revoked(serial, device_id, reason, revoked_at)
               VALUES(?,?,?,?)""", (serial, device_id, reason, now_ms()))


def clear_revoked(device_id: str) -> int:
    """重新配对后清掉这台设备的历史吊销记录（旧证书已不在手上）。"""
    with connect() as conn:
        return conn.execute("DELETE FROM revoked WHERE device_id=?", (device_id,)).rowcount


def is_revoked(serial: str) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM revoked WHERE serial=?", (serial,)).fetchone() is not None


def device_revoked(device_id: str) -> bool:
    with connect() as conn:
        return conn.execute(
            "SELECT 1 FROM revoked WHERE device_id=? LIMIT 1", (device_id,)).fetchone() is not None


def revoked() -> list[dict[str, Any]]:
    with connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM revoked ORDER BY revoked_at DESC")]


# ---------------------------------------------------------------- 发件箱退避

BACKOFF_MS = [60_000, 5 * 60_000, 30 * 60_000, 2 * 3600_000]
# 文档 §5.8：最多重试 7 天，过期就丢，不再无限占库
OUTBOX_MAX_AGE_MS = 7 * 86_400_000


def due_reports(limit: int = 20) -> list[dict[str, Any]]:
    now = now_ms()
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM outbox WHERE sent_at IS NULL AND created_at >= ?
               AND (next_at IS NULL OR next_at <= ?) ORDER BY created_at LIMIT ?""",
            (now - OUTBOX_MAX_AGE_MS, now, limit)).fetchall()
    return [dict(r) for r in rows]


def schedule_retry(report_id: str, error: str) -> int:
    """按 1 min / 5 min / 30 min / 2 h 退避；返回下一次尝试时间。"""
    with connect() as conn:
        row = conn.execute("SELECT attempts FROM outbox WHERE report_id=?",
                           (report_id,)).fetchone()
        attempts = row["attempts"] if row else 0
        delay = BACKOFF_MS[min(attempts, len(BACKOFF_MS) - 1)]
        nxt = now_ms() + delay
        conn.execute(
            """UPDATE outbox SET attempts=attempts+1, last_error=?, next_at=? WHERE report_id=?""",
            (error[:300], nxt, report_id))
    return nxt
