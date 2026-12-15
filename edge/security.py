"""边 CA：签发设备证书、吊销、配对码。

只有边持有 CA 私钥（data/ca/edge-ca.key，0600）。设备拿到的是链路证书，
不是 CA；云端另有一套 CA，两边互不签发。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import secrets
import threading
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from . import config, store

CA_DIR = Path(config.DATA_DIR) / "ca"
CA_KEY = CA_DIR / "edge-ca.key"
CA_CRT = CA_DIR / "edge-ca.crt"
DEVICE_DAYS = 365
PAIR_TTL_MS = 10 * 60 * 1000
PAIR_MAX_ATTEMPTS = 5
PAIR_LOCK_MS = 10 * 60 * 1000
_CA_LOCK = threading.RLock()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def ensure_ca() -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    # 首次生成 CA 并发调用会各写一份文件，加锁串行化创建/读取
    with _CA_LOCK:
        CA_DIR.mkdir(parents=True, exist_ok=True)
        if CA_KEY.exists() and CA_CRT.exists():
            key = serialization.load_pem_private_key(CA_KEY.read_bytes(), password=None)
            crt = x509.load_pem_x509_certificate(CA_CRT.read_bytes())
            return crt, key  # type: ignore[return-value]

        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, f"{config.EDGE_ID} edge-ca"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Modular Terminal"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "mt-edge"),
        ])
        crt = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_now() - dt.timedelta(minutes=5))
            .not_valid_after(_now() + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                              content_commitment=False, key_encipherment=False,
                              data_encipherment=False, key_agreement=False,
                              encipher_only=False, decipher_only=False),
                critical=True,
            )
            .sign(key, hashes.SHA256())
        )
        CA_KEY.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        CA_KEY.chmod(0o600)
        CA_CRT.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
        return crt, key


_CA_FP_CACHE: tuple[Any, str] | None = None
_CA_FP_LOCK = threading.RLock()


def _ca_fp_key() -> tuple[Any, ...] | None:
    try:
        crt = CA_CRT.stat()
        key = CA_KEY.stat()
    except OSError:
        return None
    return (str(CA_CRT), crt.st_mtime_ns, crt.st_size,
            str(CA_KEY), key.st_mtime_ns, key.st_size)


def ca_fingerprint() -> str:
    """/health 每次刷新都会调；解析 CA 私钥很贵，按文件指纹缓存。"""
    global _CA_FP_CACHE
    with _CA_FP_LOCK:
        key = _ca_fp_key()
        if key is not None and _CA_FP_CACHE and _CA_FP_CACHE[0] == key:
            return _CA_FP_CACHE[1]
        crt, _ = ensure_ca()
        fp = "sha256:" + hashlib.sha256(
            crt.public_bytes(serialization.Encoding.DER)).hexdigest()[:32]
        key = _ca_fp_key()
        if key is not None:
            _CA_FP_CACHE = (key, fp)
        return fp


def _load_csr(pem: str) -> x509.CertificateSigningRequest:
    csr = x509.load_pem_x509_csr(pem.encode())
    if not csr.is_signature_valid:
        raise ValueError("CSR 签名无效")
    return csr


def issue(device_id: str, csr_pem: str) -> dict[str, Any]:
    """给某台设备签发 365 天证书。CN=device_id，OU=mt-device。"""
    ca_crt, ca_key = ensure_ca()
    csr = _load_csr(csr_pem)
    pubkey_fp = hashlib.sha256(
        csr.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()[:16]

    now = _now()
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, device_id),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "mt-device"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Modular Terminal"),
        ]))
        .issuer_name(ca_crt.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=DEVICE_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(digital_signature=True, key_encipherment=True,
                          content_commitment=False, data_encipherment=False,
                          key_agreement=False, key_cert_sign=False, crl_sign=False,
                          encipher_only=False, decipher_only=False),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]),
                       critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    serial = f"{cert.serial_number:x}"
    with store.connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO device_certs(serial, device_id, pubkey_fp, issued_at, expires_at)
               VALUES(?,?,?,?,?)""",
            (serial, device_id, pubkey_fp, store.now_ms(),
             int(cert.not_valid_after_utc.timestamp() * 1000)))
        # 签发成功即配对完成：界面的「待配对 / 0 接入」判的是 devices.paired_at，
        # 之前这里只写 cert_fp，导致终端已经换到证书、边却永远显示待配对。
        # COALESCE 保留第一次配对时间，续期不刷新它。
        conn.execute(
            "UPDATE devices SET cert_fp=?, paired_at=COALESCE(paired_at, ?) WHERE device_id=?",
            (pubkey_fp, store.now_ms(), device_id))
    return {"cert_pem": pem, "serial": serial, "device_id": device_id,
            "expires_at": int(cert.not_valid_after_utc.timestamp() * 1000),
            "pubkey_fp": pubkey_fp}


def issue_server(name: str, extra_sans: list[str] | None = None) -> dict[str, Any]:
    """给 broker 签一张 serverAuth 证书（mosquitto 的 certfile）。

    extra_sans 用来补容器里的服务名（compose 里连的是 mosquitto 这个名字）。
    """
    ca_crt, ca_key = ensure_ca()
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, name),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "mt-broker"),
        ]))
        .issuer_name(ca_crt.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                       critical=False)
        .add_extension(x509.SubjectAlternativeName(
            [x509.DNSName(n) for n in [name, "localhost", *(extra_sans or [])]]),
            critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return {
        "cert_pem": cert.public_bytes(serialization.Encoding.PEM).decode(),
        "key_pem": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode(),
        "ca_pem": ca_crt.public_bytes(serialization.Encoding.PEM).decode(),
    }


def verify(cert_pem: str) -> dict[str, Any]:
    """校验设备证书：签名、有效期、吊销状态。失败抛 ValueError。"""
    ca_crt, _ = ensure_ca()
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    cert.verify_directly_issued_by(ca_crt)
    now = _now()
    if not (cert.not_valid_before_utc <= now <= cert.not_valid_after_utc):
        raise ValueError("证书已过期")
    device_id = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    ou = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    if not ou or ou[0].value != "mt-device":
        raise ValueError("不是设备证书")
    if store.is_revoked(f"{cert.serial_number:x}"):
        raise ValueError("证书已被吊销")
    return {"device_id": device_id, "serial": f"{cert.serial_number:x}"}


def revoke(device_id: str, reason: str = "unspecified") -> int:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT serial FROM device_certs WHERE device_id=?", (device_id,)).fetchall()
    n = 0
    for r in rows:
        store.revoke_serial(r["serial"], device_id, reason)
        n += 1
    if not n:
        # 没有证书可吊销也是结论：「什么都没发生」不能报成成功
        store.audit_action("system", "cert.revoke_noop", device_id,
                           {"device_id": device_id, "matched": 0})
    if n:
        # mosquitto 的 crl_file 读这个文件；重载后断连，消息层另有即时拦截
        try:
            config.BROKER_CRL.write_bytes(crl_pem())
            config.BROKER_CRL.chmod(0o644)
        except OSError as e:
            # crl.pem 必须归 api 进程（compose 里是 APP_UID）可写，否则只剩消息层拦截，
            # broker 侧吊销会失效 —— 记审计，不留哑巴
            store.audit_action("system", "cert.crl_write_failed", device_id,
                               {"path": str(config.BROKER_CRL), "error": str(e)[:200]})
    return n


def crl_pem() -> bytes:
    ca_crt, ca_key = ensure_ca()
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(ca_crt.subject)
        .last_update(_now())
        .next_update(_now() + dt.timedelta(days=7))
    )
    for row in store.revoked():
        entry = (
            x509.RevokedCertificateBuilder()
            .serial_number(int(row["serial"], 16))
            .revocation_date(_now() - dt.timedelta(days=1))
            .add_extension(x509.CRLReason(x509.ReasonFlags.unspecified), critical=False)
            .build()
        )
        builder = builder.add_revoked_certificate(entry)
    crl = builder.sign(ca_key, hashes.SHA256())
    return crl.public_bytes(serialization.Encoding.PEM)


# ---------------------------------------------------------------- 配对

def new_pair_code(device_id: str) -> str:
    code = f"{secrets.randbelow(1_000_000):06d}"
    store.create_pair_code(code, device_id, PAIR_TTL_MS)
    return code


def redeem(code: str, csr_pem: str) -> dict[str, Any]:
    """配对码兑换。失败计数与锁定都记在这一台设备（这一行码）上。"""
    now = store.now_ms()
    row = store.pair_code(code)
    if not row:
        # 未知码不锁任何东西：全局锁等于让一个人拿乱码锁死全场配对，
        # 枚举由 /pair/redeem 的 10 次/分接口限速兜底（roles.ingest_guard）
        raise ValueError("配对码不存在")
    now = store.now_ms()
    if row["locked_until"] and row["locked_until"] > now:
        raise ValueError("失败次数过多，请 10 分钟后再试")
    if row["used_at"]:
        store.pair_failure(code, PAIR_MAX_ATTEMPTS, PAIR_LOCK_MS)
        raise ValueError("配对码已使用过")
    if row["expires_at"] < now:
        store.pair_failure(code, PAIR_MAX_ATTEMPTS, PAIR_LOCK_MS)
        raise ValueError("配对码已过期")

    # 配对码绑定公钥指纹：同一码换一把钥匙来兑换就会被拒
    fp = _csr_fingerprint(csr_pem)
    if row["pubkey_fp"] and row["pubkey_fp"] != fp:
        store.pair_failure(code, PAIR_MAX_ATTEMPTS, PAIR_LOCK_MS)
        raise ValueError("配对码与这把公钥不匹配")

    if not store.mark_pair_used(code):
        store.pair_failure(code, PAIR_MAX_ATTEMPTS, PAIR_LOCK_MS)
        raise ValueError("配对码已被占用")
    # 重新配对即视为换发了新证书：清掉这台设备的历史吊销，否则它配对成功也收发不了
    store.clear_revoked(row["device_id"])
    out = issue(row["device_id"], csr_pem)
    # 签发是设备接入的起点，审计里必须有：谁的证书、哪一串号（码本身不再落库）
    store.audit_action("device", "pair.issued", row["device_id"],
                       {"serial": out["serial"]})
    return out


def _csr_fingerprint(csr_pem: str) -> str:
    csr = _load_csr(csr_pem)
    return hashlib.sha256(
        csr.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()[:16]


def issue_edge_client(name: str) -> dict[str, Any]:
    """边节点自己连 broker 用的客户端证书（CN 要与 ACL 里的用户名一致）。"""
    ca_crt, ca_key = ensure_ca()
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, name),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "mt-edge"),
        ]))
        .issuer_name(ca_crt.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]),
                       critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return {
        "cert_pem": cert.public_bytes(serialization.Encoding.PEM).decode(),
        "key_pem": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode(),
        "ca_pem": ca_crt.public_bytes(serialization.Encoding.PEM).decode(),
    }


def device_certs() -> list[dict[str, Any]]:
    """证书清单，带剩余天数 —— 到期前 30 天要提醒续期。"""
    now = store.now_ms()
    out = []
    for row in store.device_certs():
        days = max(0, (row["expires_at"] - now) // 86_400_000)
        out.append({**row, "days_left": int(days), "expiring": days <= RENEW_BEFORE_DAYS})
    return out


RENEW_BEFORE_DAYS = 30


def renew(device_id: str, csr_pem: str) -> dict[str, Any]:
    """设备换新证书。旧证书不吊销：交接期两条链路都能连，到期自然失效。"""
    if not store.device(device_id):
        raise ValueError("设备不存在")
    out = issue(device_id, csr_pem)
    store.audit_action("device", "cert.renew", device_id, {"serial": out["serial"]})
    return out


def expiring(days: int = RENEW_BEFORE_DAYS) -> list[dict[str, Any]]:
    return [c for c in device_certs() if c["days_left"] <= days]
