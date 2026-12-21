"""文本脱敏回归：身份证不得被手机号规则截断，中文标签不能因 \\b 边界漏检。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="edge-privacy-")
os.environ.setdefault("EDGE_DB", os.path.join(_TMP, "edge.db"))
os.environ.setdefault("EDGE_DATA_DIR", _TMP)

from edge import privacy  # noqa: E402


class PrivacyScrubTest(unittest.TestCase):
    def setUp(self):
        # 不依赖部署方 data/blocklist.txt，固定只验证内置规则。
        patcher = mock.patch.object(privacy, "_extra_terms", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_id_card_takes_precedence_over_phone(self):
        cases = [
            ("110101199003071234", "登记证件 110101199003071234 的历史趋势偏高。"),
            ("44030419881215998X", "Subject ID 44030419881215998X recorded elevated pulse."),
            ("31011519750620441x", "档案编号 31011519750620441x 今日测量完成。"),
        ]
        for raw, text in cases:
            with self.subTest(raw=raw):
                cleaned, hits = privacy.scrub(text)
                self.assertIn("[证件号]", cleaned)
                self.assertEqual(hits.get("id_card"), 1)
                self.assertNotIn("phone", hits)
                self.assertNotIn(raw, cleaned)
                self.assertNotIn(raw[:6], cleaned)
                self.assertNotIn(raw[-4:], cleaned)

    def test_id_card_adjacent_chinese_is_fully_redacted(self):
        cleaned, hits = privacy.scrub("身份证11010119900307123X请核验")
        self.assertEqual(cleaned, "身份证[证件号]请核验")
        self.assertEqual(hits, {"id_card": 1})
        self.assertNotIn("110101", cleaned)
        self.assertNotIn("123X", cleaned)

    def test_phone_needs_digit_boundary(self):
        cleaned, hits = privacy.scrub("联系13812345678确认")
        self.assertEqual(cleaned, "联系[手机号]确认")
        self.assertEqual(hits, {"phone": 1})

        untouched = "订单号2138123456789保留"
        self.assertEqual(privacy.scrub(untouched), (untouched, {}))

    def test_cjk_serial_and_device_labels_without_space(self):
        cases = [
            ("设备序列号：ESP32S3-8899 电量偏低，请充电。", "[设备号] 电量偏低，请充电。"),
            ("绑定序列号SN-ORPI-9001", "绑定[设备号]"),
            ("设备号DEV-0001A", "[设备号]"),
            ("设备序列号SN-ABCD-0001请查收", "[设备号]请查收"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                cleaned, hits = privacy.scrub(text)
                self.assertEqual(cleaned, expected)
                self.assertEqual(hits.get("serial"), 1)

    def test_mixed_sentence_redacts_every_kind(self):
        raw = "用户身份证11010119900307123X，手机13812345678，邮箱ops@example.com，序列号SN-ABCD-0001。"
        cleaned, hits = privacy.scrub(raw)
        self.assertEqual(
            cleaned,
            "用户身份证[证件号]，手机[手机号]，[邮箱]，[设备号]。",
        )
        self.assertEqual(hits, {"id_card": 1, "phone": 1, "email": 1, "serial": 1})
        for token in ("11010119900307123X", "13812345678", "ops@example.com", "SN-ABCD-0001"):
            self.assertNotIn(token, cleaned)

    def test_device_id_adjacent_chinese(self):
        cleaned, hits = privacy.scrub("终端mt-3b-01室内光照偏低")
        self.assertEqual(cleaned, "终端[设备号]室内光照偏低")
        self.assertEqual(hits, {"device_id": 1})

        cleaned, hits = privacy.scrub("Gateway orpi-edge-lab01 reported stable temperature.")
        self.assertEqual(cleaned, "Gateway [设备号] reported stable temperature.")
        self.assertEqual(hits, {"device_id": 1})

    def test_clean_telemetry_has_no_false_positive(self):
        clean_cases = [
            "时间戳1797200000000，数据完整。",
            "室内温度 25.3°C，气压 1019.8 hPa，光照 235 lx，湿度 59.7%。",
            "固件版本 2.1.2，设备在线，温度平稳，电量正常。",
            "收缩压近 5 分钟均值 128.5 mmHg，整体平稳。",
            "ESP32-S3 BLE telemetry packet count 240 in 24h window, RSSI -62 dBm.",
            "2026-12-15 05:00 汇总：湿度略有下降，建议一小时后再次查看。",
        ]
        for text in clean_cases:
            with self.subTest(text=text):
                self.assertEqual(privacy.scrub(text), (text, {}))

    def test_scrub_output_is_idempotent(self):
        raw = "身份证11010119900307123X，手机13812345678，序列号SN-ABCD-0001。"
        once, hits = privacy.scrub(raw)
        self.assertTrue(hits)
        self.assertEqual(privacy.scrub(once), (once, {}))


if __name__ == "__main__":
    unittest.main()
