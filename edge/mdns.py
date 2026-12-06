"""mDNS：边广播自己（_orpi-edge._tcp），并发现待接入的终端（_orpi-device._tcp）。

TXT 只放发现所需的 ID / 型号 / 版本 / 端口 / CA 指纹——
按方案 5.9，用户与健康数据一概不进广播。
没装 zeroconf 或网络不允许组播时，退化为静态清单，不影响主流程。
"""
from __future__ import annotations

import hashlib
import os
import socket
import time
from pathlib import Path
from typing import Any

try:
    from zeroconf import ServiceBrowser, ServiceInfo, ServiceListener, Zeroconf
except ImportError:  # pragma: no cover
    Zeroconf = None  # type: ignore[assignment]

from . import config, security

EDGE_TYPE = "_orpi-edge._tcp.local."
DEVICE_TYPE = "_orpi-device._tcp.local."
CLOUD_TYPE = "_orpi-cloud._tcp.local."


def edge_txt(port: int = 8001) -> dict[bytes, bytes]:
    return {
        b"v": b"1",
        b"id": config.EDGE_ID.encode(),
        b"port": str(port).encode(),
        b"ca_fp": security.ca_fingerprint().split(":")[-1][:16].encode(),
    }


def device_txt(device_id: str, model: str, fw: str, port: int = 4580) -> dict[bytes, bytes]:
    return {
        b"v": b"1",
        b"id": device_id.encode(),
        b"model": model.encode(),
        b"fw": fw.encode(),
        b"port": str(port).encode(),
    }


class _DeviceListener(ServiceListener):
    def __init__(self, found: dict[str, dict[str, Any]]):
        self.found = found

    def _take(self, zc, type_, name) -> None:
        info = zc.get_service_info(type_, name, timeout=800)
        if not info:
            return
        props = {k.decode(): v.decode() for k, v in info.properties.items() if v is not None}
        dev = props.get("id") or name.split(".")[0]
        addresses = [socket.inet_ntoa(a) for a in info.addresses]
        self.found[dev] = {
            "device_id": dev, "model": props.get("model"), "fw": props.get("fw"),
            "port": int(props.get("port", 0) or info.port or 0),
            "address": addresses[0] if addresses else None,
            "source": "mdns",
        }

    def add_service(self, zc, type_, name):
        self._take(zc, type_, name)

    def update_service(self, zc, type_, name):
        self._take(zc, type_, name)

    def remove_service(self, zc, type_, name):
        dev = name.split(".")[0]
        self.found.pop(dev, None)


def pinned_cloud_fp(path: str | None = None) -> str:
    """预置 cloud-ca 的指纹，口径与云广播的 ca_fp 一致：DER 的 SHA256 前 16 hex。"""
    ca = path if path is not None else config.CLOUD_CA
    if not ca:
        return ""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert = x509.load_pem_x509_certificate(Path(ca).read_bytes())
        return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()[:16]
    except Exception:  # noqa: BLE001 —— 预置证书读不了就退回只看静态地址
        return ""


# 最近一次被拒的假云：给 /discovery 和审计看，不是状态机
_rejected: dict[str, str] = {"ca_fp": "", "reason": ""}


def cloud_reject_reason() -> str | None:
    return _rejected["reason"] or None


class _CloudListener(ServiceListener):
    """发现云节点：拿到地址后拼 https://host:port，静态配置仍然优先。"""

    def __init__(self) -> None:
        self.url: str | None = None

    def add_service(self, zc, type_, name) -> None:
        info = zc.get_service_info(type_, name, timeout=800)
        if not info:
            return
        props = {k.decode(): v.decode() for k, v in info.properties.items() if v is not None}
        fp = props.get("ca_fp", "")
        pin = pinned_cloud_fp()
        # 文档 §8.4：mDNS 只解决地址，信任靠 CA 指纹。没有预置 cloud-ca 就没有
        # 可比对的信任根 —— 此时 fail-open 等于谁广播就信谁，报表连同
        # Bearer 令牌都会发给攻击者。没根就不采信，走静态地址兜底。
        if not pin:
            if _rejected["reason"] != "unpinned":
                _rejected.update(ca_fp="", reason="unpinned")
                from . import store

                store.audit_action("system", "mdns.unpinned", name,
                                   {"detail": "未预置 cloud-ca，mDNS 地址不采信"})
            return
        # 广播的指纹和预置的 cloud-ca 对不上就是假云，不能拿它替换上报地址
        if fp != pin:
            reason = f"ca_fp 不符：广播 {fp or '(空)'}，预置 {pin}"
            if _rejected["ca_fp"] != fp:
                _rejected.update(ca_fp=fp, reason=reason)
                from . import store

                store.audit_action("system", "mdns.cloud_rejected", name,
                                   {"ca_fp": fp, "pinned": pin})
            return
        addresses = [socket.inet_ntoa(a) for a in info.addresses]
        if not addresses:
            return
        # 云可以用 TXT url 给域名形式（IP 字面量做 SNI 会被网关判 421）
        self.url = props.get("url") or f"https://{addresses[0]}:{info.port or 8443}"

    def update_service(self, *args) -> None:
        pass

    def remove_service(self, *args) -> None:
        pass


def browse_cloud(seconds: float = 2.5) -> list[dict]:
    """现场搜索局域网里的 `_orpi-cloud._tcp`（供“搜索云”按钮用）。

    只返回地址与广播的 ca_fp；信任仍由 pinned_cloud_fp 决定（文档 §8.4：
    mDNS 只解决地址，指纹不符不能用）。
    """
    zc = mdns.zc
    if zc is None:
        return []
    found: dict[str, dict] = {}

    class _Listener:
        def add_service(self, _zc, type_, name) -> None:
            info = _zc.get_service_info(type_, name, timeout=1500)
            if not info:
                return
            props = {k.decode(): v.decode() for k, v in info.properties.items() if v is not None}
            addresses = [socket.inet_ntoa(a) for a in info.addresses]
            if not addresses:
                return
            # 云可用 TXT 的 url 给出域名形式（IP 字面量做 SNI 在部分网关会 421）
            url = props.get("url") or f"https://{addresses[0]}:{info.port or 8443}"
            pin = pinned_cloud_fp()
            fp = props.get("ca_fp", "")
            found[url] = {"url": url, "ca_fp": fp,
                          # 没预置信任根，或指纹对不上，都只能展示不能直接用
                          "trusted": bool(pin) and fp == pin,
                          "name": name.removesuffix("." + CLOUD_TYPE)}

        def update_service(self, *args) -> None:
            pass

        def remove_service(self, *args) -> None:
            pass

    browser = ServiceBrowser(zc, CLOUD_TYPE, _Listener())
    time.sleep(seconds)
    browser.cancel()
    return list(found.values())


class Mdns:
    def __init__(self) -> None:
        self.zc: Any = None
        self.info: Any = None
        self.error: str | None = None
        self.cloud_url: str | None = None
        self.cloud = _CloudListener()

    def start(self) -> bool:
        if Zeroconf is None or not config.MDNS_ENABLED:
            self.error = "zeroconf 未安装或已关闭"
            return False
        try:
            self.zc = Zeroconf()
            self.info = ServiceInfo(
                EDGE_TYPE,
                f"{config.EDGE_ID}.{EDGE_TYPE}",
                addresses=[socket.inet_aton(_lan_ip())],
                port=8001,
                properties=edge_txt(8001),
                server=f"{config.EDGE_ID}.local.",
            )
            self.zc.register_service(self.info)
            # 文档 §5.8：云地址优先 mDNS 发现，静态地址兜底
            ServiceBrowser(self.zc, CLOUD_TYPE, self.cloud)
            self.error = None
            return True
        except Exception as e:  # noqa: BLE001 —— 组播被禁用时不能拖垮服务
            self.error = str(e)[:200]
            return False

    def stop(self) -> None:
        if self.zc:
            if self.info:
                self.zc.unregister_service(self.info)
            self.zc.close()
            self.zc = None

    def browse(self, timeout: float = 1.0) -> list[dict[str, Any]]:
        """同步发现，最多等 timeout 秒。给 /discovery 用。"""
        if not self.zc:
            return []
        found: dict[str, dict[str, Any]] = {}
        browser = ServiceBrowser(self.zc, DEVICE_TYPE, _DeviceListener(found))
        import time
        time.sleep(timeout)
        browser.cancel()
        return list(found.values())

    def discover_cloud(self, timeout: float = 1.0) -> str | None:
        """优先用后台已经发现的地址；没有就同步找一次。"""
        if self.cloud.url:
            self.cloud_url = self.cloud.url
            return self.cloud_url
        if not self.zc:
            return None
        browser = ServiceBrowser(self.zc, CLOUD_TYPE, self.cloud)
        import time
        time.sleep(timeout)
        browser.cancel()
        self.cloud_url = self.cloud.url
        return self.cloud_url

    def status(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.zc),
            "service": EDGE_TYPE,
            "ca_fp": edge_txt()[b"ca_fp"].decode(),
            "error": self.error,
            # 云侧：地址优先 mDNS，静态兜底；以及最近一次被拒的假云
            "cloud": {
                "url": self.cloud_url or self.cloud.url or config.CLOUD_URL,
                "source": "mdns" if (self.cloud_url or self.cloud.url)
                          else ("static" if config.CLOUD_URL else None),
                "pinned_fp": pinned_cloud_fp(),
                "rejected": cloud_reject_reason(),
            },
        }


def _lan_ip() -> str:
    """选一个设备真正连得上的局域网地址。

    顺序：EDGE_LAN_IP 显式覆盖 → 自动挑私有网段 → 默认路由出口 → 回环。

    旧实现只取「默认路由的出口地址」，在 Clash/VPN TUN 模式下拿到的是
    198.18.0.1 这类虚拟地址 —— mDNS 把它广播出去，设备照着连必然失败
    （实测：Pi 上 `avahi-browse` 解析出的 address 就是 198.18.0.1）。
    现在优先挑 RFC1918 私有地址并显式排除 TUN 网段，默认路由只做兜底。
    """
    import ipaddress
    import subprocess

    override = os.environ.get("EDGE_LAN_IP", "").strip()
    if override:
        return override

    # 198.18.0.0/15 覆盖 198.18.x 与 198.19.x：Clash/Meta 的 TUN 默认网段
    tun_ranges = (ipaddress.ip_network("198.18.0.0/15"),)
    # 虚拟网桥上的私有地址设备同样连不上。10.x / 172.16.x 的网里最容易踩：
    # docker0 是 172.17.0.1，扫到它就广播出去，比默认路由还错。
    virtual = ("docker", "br-", "veth", "virbr", "tun", "tap", "tailscale", "zt")
    best = ""
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                             capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        parts = line.split()
        if "inet" not in parts or len(parts) < 2:
            continue
        if parts[1].rstrip(":").startswith(virtual):
            continue
        addr = parts[parts.index("inet") + 1].split("/")[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if any(ip in net for net in tun_ranges):
            continue
        if not ip.is_private or ip.is_loopback or ip.is_link_local:
            continue
        # 实验/家庭网络最常见的是 192.168.x，优先用它
        if addr.startswith("192.168."):
            return addr
        best = best or addr
    if best:
        return best

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


mdns = Mdns()
