"""在线判定：端时钟偏了也要判对。

树莓派没有 RTC/NTP 时，时间会停在关机那一刻（实测慢 18 小时），它上报的
window.to 跟着旧。只看 last_seen 的话，一台正在上报的设备会一直显示离线。
所以判定改看服务端收到消息的时刻 last_ingest_at，last_seen 保留端视角。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="edge-online-")
os.environ.setdefault("EDGE_DB", os.path.join(_TMP, "edge.db"))
os.environ.setdefault("EDGE_DATA_DIR", _TMP)

from edge import config, store  # noqa: E402


class OnlineTest(unittest.TestCase):
    def setUp(self):
        store.init_db()
        with store.connect() as conn:
            conn.execute("DELETE FROM devices")

    def test_slow_clock_still_online(self):
        """端时钟慢 18 小时，但服务端刚收到消息 → 在线。"""
        store.upsert_device("dev-a", "慢时钟", "lab", "1.0", [])
        stale = store.now_ms() - 18 * 3600 * 1000
        store.touch_device("dev-a", stale)
        d = store.device("dev-a")
        self.assertTrue(d["online"])
        self.assertEqual(d["last_seen"], stale)   # 端视角原样保留

    def test_no_recent_ingest_is_offline(self):
        store.upsert_device("dev-b", "真离线", "lab", "1.0", [])
        old = store.now_ms() - 4 * config.WINDOW_MS
        store.touch_device("dev-b", old)
        # 把服务端接收时刻也压旧：确实很久没来消息
        with store.connect() as conn:
            conn.execute("UPDATE devices SET last_ingest_at=? WHERE device_id='dev-b'", (old,))
        self.assertFalse(store.device("dev-b")["online"])

    def test_legacy_row_without_ingest_falls_back(self):
        """老库的行没有 last_ingest_at：回退 last_seen，不误判在线。"""
        store.upsert_device("dev-c", "老数据", "lab", "1.0", [])
        with store.connect() as conn:
            conn.execute(
                "UPDATE devices SET last_seen=?, last_ingest_at=NULL WHERE device_id='dev-c'",
                (store.now_ms() - 4 * config.WINDOW_MS,))
        self.assertFalse(store.device("dev-c")["online"])

    def test_status_heartbeat_is_connected_but_not_online(self):
        """只有 status 心跳时不能算在线：retained 消息会让死设备永远在线。"""
        store.upsert_device("dev-d", "只有心跳", "lab", "1.0", [])
        old = store.now_ms() - 4 * config.WINDOW_MS
        store.touch_device("dev-d", old)
        with store.connect() as conn:
            conn.execute("UPDATE devices SET last_ingest_at=? WHERE device_id='dev-d'", (old,))
        store.touch_status("dev-d")
        d = store.device("dev-d")
        self.assertFalse(d["online"])
        self.assertEqual(d["link_state"], "connected")

    def test_stale_heartbeat_is_offline(self):
        store.upsert_device("dev-e", "心跳也过期", "lab", "1.0", [])
        store.touch_status("dev-e")
        with store.connect() as conn:
            conn.execute("UPDATE devices SET last_status_at=? WHERE device_id='dev-e'",
                         (store.now_ms() - 10 * config.WINDOW_MS,))
        self.assertEqual(store.device("dev-e")["link_state"], "offline")

    def test_online_wins_over_heartbeat(self):
        store.upsert_device("dev-f", "有数据", "lab", "1.0", [])
        store.touch_device("dev-f", store.now_ms())
        store.touch_status("dev-f")
        self.assertEqual(store.device("dev-f")["link_state"], "online")


if __name__ == "__main__":
    unittest.main()
