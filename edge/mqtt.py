"""MQTT 接入：orpi/v1/{deviceId}/{telemetry|status|advice|ack|cmd}。

与 HTTP 摄取共用 ingest.process，主题 ACL 由 broker 侧限制为「只能读写自己的前缀」。
传输默认 TLS + 双向证书；不带证书时只允许连本机 broker。
"""
from __future__ import annotations

import json
import ssl
from typing import Any

from pydantic import ValidationError

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - 精简部署里可以不装
    mqtt = None  # type: ignore[assignment]

from . import catalog, config, ingest, models, store

TELEMETRY = "orpi/v1/{dev}/telemetry"
STATUS = "orpi/v1/{dev}/status"
ACK = "orpi/v1/{dev}/ack"
CMD = "orpi/v1/{dev}/cmd"
ADVICE = "orpi/v1/{dev}/advice"

# orpi.advice.v1 一条报文最多 16 条建议（契约里的 maxItems）
ADVICE_MAX = 16


def _safe_bump(key: str, n: int = 1) -> None:
    """MQTT 回调跑在 paho 线程上，记账失败不能把回调打崩。"""
    try:
        store.bump(key, n)
    except Exception as e:  # noqa: BLE001
        print(f"mqtt: counter {key} failed: {str(e)[:200]}", flush=True)


def _batch_id_of(body: dict[str, Any]) -> str | None:
    """尽力还原批次号：载荷坏了也要让端能把回执对回本地这批。"""
    try:
        return ingest.batch_id(str(body.get("device_id", "")),
                               int(body["window"]["from"]), int(body["window"]["to"]))
    except (KeyError, TypeError, ValueError):
        return None


class MqttIngest:
    def __init__(self) -> None:
        self.client: Any = None
        self.connected = False
        self.last_error: str | None = None
        self.received = 0
        self.rejected = 0

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> bool:
        if mqtt is None or not config.MQTT_HOST:
            return False
        self.client = mqtt.Client(
            client_id=f"edge-{config.EDGE_ID}", clean_session=False,
            protocol=mqtt.MQTTv311, transport="tcp")
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

        if config.MQTT_TLS:
            ctx = ssl.create_default_context(cafile=config.MQTT_CA or None)
            if config.MQTT_CERT and config.MQTT_KEY:
                ctx.load_cert_chain(config.MQTT_CERT, config.MQTT_KEY)
            # 设备证书是自签 CA 签的，主机名通常就是 edge id
            ctx.check_hostname = bool(config.MQTT_CA)
            self.client.tls_set_context(ctx)

        if config.MQTT_USER:
            self.client.username_pw_set(config.MQTT_USER, config.MQTT_PASS)

        try:
            self.client.connect_async(config.MQTT_HOST, config.MQTT_PORT, keepalive=30)
            self.client.loop_start()
            return True
        except Exception as e:  # noqa: BLE001 —— 连不上不能拖垮管理面
            self.last_error = str(e)[:200]
            return False

    def stop(self) -> None:
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()
            self.connected = False

    # ---------------------------------------------------------------- 回调

    def _on_connect(self, client, userdata, flags, rc):
        self.connected = rc == 0
        self.last_error = None if rc == 0 else f"rc={rc}"
        if rc == 0:
            client.subscribe([(TELEMETRY.replace("{dev}", "+"), 1),
                              (STATUS.replace("{dev}", "+"), 1),
                              (ADVICE.replace("{dev}", "+"), 1)])
            _safe_bump("mqtt_connects")

    def _on_disconnect(self, client, userdata, rc):
        self.connected = False
        if rc != 0:
            self.last_error = f"disconnected rc={rc}"

    def _reject_ack(self, client, device_id: str, code: str,
                    batch_id: str | None) -> None:
        try:
            client.publish(ACK.format(dev=device_id),
                           json.dumps({"batch_id": batch_id, "accepted": False,
                                       "code": code}, ensure_ascii=False),
                           qos=1)
        except Exception as pub_err:  # noqa: BLE001 —— 回执发不出去也不能崩回调
            print(f"mqtt: reject ack failed: {str(pub_err)[:200]}", flush=True)

    def _on_message(self, client, userdata, msg):
        # paho 线程上的回调边界：任何异常都不能逃出去
        device_id: str | None = None
        kind: str | None = None
        body: Any = None
        try:
            # 单条报文先按大小卡：2 MB 以上不该出现在聚合通道里，解 JSON 前就丢掉
            if len(msg.payload) > config.MAX_BODY_BYTES:
                self.rejected += 1
                _safe_bump("payload_too_large")
                return
            parts = msg.topic.split("/")
            if len(parts) != 4 or parts[0] != "orpi" or parts[1] != "v1":
                return
            device_id, kind = parts[2], parts[3]
            # 证书吊销后 broker 可能还没重载 CRL，这里先按 device_id 拦
            if store.device_revoked(device_id):
                self.rejected += 1
                return
            try:
                body = json.loads(msg.payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.rejected += 1
                if kind == "telemetry":
                    self._reject_ack(client, device_id, "SCHEMA_INVALID", None)
                return
            if not isinstance(body, dict):
                self.rejected += 1
                if kind == "telemetry":
                    self._reject_ack(client, device_id, "SCHEMA_INVALID", None)
                return

            if kind == "status":
                self._status(device_id, body)
                return
            if kind == "advice":
                self._advice(device_id, body)
                return
            if kind != "telemetry":
                return

            if not ingest.storage_ok():
                self.rejected += 1
                return

            try:
                result = ingest.process(body, transport_device=device_id)
            except ingest.IngestError as e:
                self.rejected += 1
                self._reject_ack(client, device_id, e.code, e.batch_id)
                return
            except Exception as e:  # noqa: BLE001 —— 库锁、磁盘写失败都不能静默丢批
                # 以前只捕 IngestError：其余异常被 paho 吞掉，但 PUBACK 照发，
                # 端以为投递成功，这批数据就没了。现在计数 + 审计 + 回否定回执。
                self.rejected += 1
                bid = _batch_id_of(body)
                code = "DB_BUSY" if store.is_busy_error(e) else "INTERNAL_ERROR"
                try:
                    with store.transaction():
                        store.bump("mqtt_error")
                        store.audit_action("system", "mqtt.error", device_id,
                                           {"batch_id": bid, "error": str(e)[:200]})
                except Exception as db_err:  # noqa: BLE001 —— 记账也不能拦住否定回执
                    print(f"mqtt: error bookkeeping failed: {str(db_err)[:200]}",
                          flush=True)
                self._reject_ack(client, device_id, code, bid)
                return

            self.received += 1
            try:
                client.publish(ACK.format(dev=device_id),
                               json.dumps(ingest.ack_payload(result)), qos=1)
            except Exception as pub_err:  # noqa: BLE001
                print(f"mqtt: ack publish failed: {str(pub_err)[:200]}", flush=True)
        except Exception as e:  # noqa: BLE001 —— 顶层兜底，paho 线程不能崩
            self.rejected += 1
            _safe_bump("mqtt_error")
            print(f"mqtt: message handler failed: {str(e)[:200]}", flush=True)
            if kind == "telemetry" and device_id:
                code = "DB_BUSY" if store.is_busy_error(e) else "INTERNAL_ERROR"
                bid = _batch_id_of(body) if isinstance(body, dict) else None
                self._reject_ack(client, device_id, code, bid)

    def _advice(self, device_id: str, body: dict[str, Any]) -> None:
        """设备侧就地生成的建议（文档 §5.2 的 advice 主题），与 telemetry 里的建议同一张表。"""
        from . import privacy

        try:
            items = body.get("advice") if isinstance(body.get("advice"), list) else [body]
            # 契约 advice 上限 16 条：超了截断并计数，别让一条报文把表灌爆
            truncated = max(0, len(items) - ADVICE_MAX)
            if truncated:
                items = items[:ADVICE_MAX]
            valid: list[tuple[Any, str]] = []
            scrubbed = 0
            for a in items:
                try:
                    item = models.Advice.model_validate(a)
                except ValidationError:
                    self.rejected += 1
                    continue
                clean, hits = privacy.scrub(item.text)
                scrubbed += sum(hits.values())
                valid.append((item, clean))
            saved = 0
            if truncated or scrubbed or valid:
                with store.transaction():
                    if truncated:
                        store.bump("advice_truncated", truncated)
                    if scrubbed:
                        store.bump("text_scrubbed", scrubbed)
                    for item, clean in valid:
                        saved += store.add_advice(device_id, clean, item.risk,
                                                  item.confidence, item.source,
                                                  int(item.created_at or store.now_ms()))
            if saved:
                self.received += saved
        except Exception as e:  # noqa: BLE001 —— 单条建议写失败不能崩 paho 线程
            self.rejected += 1
            _safe_bump("mqtt_error")
            print(f"mqtt: advice handler failed: {str(e)[:200]}", flush=True)

    def _status(self, device_id: str, body: dict[str, Any]) -> None:
        """status 里带模块清单：可以是 [83, 80]，也可以是带 capabilities 的对象。"""
        try:
            msg = models.StatusMessage.model_validate(body)
        except ValidationError:
            self.rejected += 1
            return
        modules = msg.modules
        # 心跳原来每行一个 commit、每个指标还有一次 catalog upsert；合并成一个事务
        try:
            with store.transaction() as conn:
                store.ensure_device(device_id)
                # status 是 retained 的：设备死了以后，边每次重连都会收到它最后一条，
                # 拿服务器时间写 last_seen 就等于把死设备刷成在线。在线判定只认
                # 数据上报（ingest.process 里按窗口时间写）
                store.touch_status(device_id)
                store.set_status(device_id, msg.fw or msg.version, msg.queue_depth, msg.agg)
                if msg.link:
                    store.set_link(device_id, msg.link)
                if not isinstance(modules, list):
                    return
                ids: list[int] = []
                for m in modules:
                    if isinstance(m, dict):
                        mid = int(m.get("module_id", 0))
                        ids.append(mid)
                        for metric in m.get("metrics") or []:
                            catalog.upsert(device_id, str(metric["metric"]), mid,
                                           str(m.get("package_id", "")),
                                           str(metric.get("label", "")),
                                           str(metric.get("unit", "")),
                                           str(metric.get("table", "samples")),
                                           int(metric.get("decimals", 1)), conn=conn)
                    elif isinstance(m, int):
                        ids.append(m)
                conn.execute("UPDATE devices SET modules_json=? WHERE device_id=?",
                             (json.dumps(sorted(set(ids))), device_id))
        except Exception as e:  # noqa: BLE001 —— 心跳写失败不能崩 paho 线程
            self.rejected += 1
            _safe_bump("mqtt_error")
            print(f"mqtt: status handler failed: {str(e)[:200]}", flush=True)

    # ---------------------------------------------------------------- 下行

    def publish_cmd(self, device_id: str, payload: dict[str, Any]) -> bool:
        if not (self.client and self.connected):
            return False
        try:
            msg = models.Command.model_validate(payload)
        except ValidationError:
            return False
        info = self.client.publish(CMD.format(dev=device_id),
                                   json.dumps(msg.model_dump(exclude_none=True),
                                              ensure_ascii=False), qos=1)
        return info.rc == 0

    def status(self) -> dict[str, Any]:
        return {
            "enabled": mqtt is not None and bool(config.MQTT_HOST),
            "host": config.MQTT_HOST or None,
            "port": config.MQTT_PORT,
            "tls": config.MQTT_TLS,
            "connected": self.connected,
            "received": self.received,
            "rejected": self.rejected,
            "last_error": self.last_error,
        }


mqtt_ingest = MqttIngest()
