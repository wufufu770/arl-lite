"""arl_lite.integrations.tls_info

TLS 证书情报 — 纯 stdlib (ssl + socket),零假数据:证书信息全部来自真实握手。

能力:
  1. SAN(Subject Alternative Name)子域候选提取
  2. 过期 / 30 天内到期 / 自签 判定
  3. 签发者/主题/有效期明细(进 metadata)

证书解析路径:
  a. 证书有效:ssl 握手校验通过 → getpeercert() 直接拿 dict(公开 API)
  b. 证书无效(自签/过期/域名不匹配):关校验重连 → DER → PEM 临时文件 →
     ssl._ssl._test_decode_cert()(stdlib 私有 API,3.x 稳定存在;
     失败则如实报 error,不猜)

3 态:握手失败/超时 → (None, error, error_type),绝不吞错。
"""
from __future__ import annotations

import logging
import os
import socket
import ssl
import tempfile
import time

log = logging.getLogger("arl_lite.integrations.tls_info")


def _decode_cert_dict(der: bytes) -> dict:
    """DER 证书 → getpeercert 风格 dict(经私有 _test_decode_cert)"""
    pem = ssl.DER_cert_to_PEM_cert(der)
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
        f.write(pem)
        path = f.name
    try:
        return ssl._ssl._test_decode_cert(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _parse_cert_dict(d: dict) -> dict:
    """getpeercert/_test_decode_cert dict → 归一化情报结构(纯函数,可单测)"""
    now = time.time()
    not_before = d.get("notBefore")
    not_after = d.get("notAfter")
    nb_ts = na_ts = None
    try:
        if not_before:
            nb_ts = ssl.cert_time_to_seconds(not_before)
    except (ValueError, TypeError):
        pass
    try:
        if not_after:
            na_ts = ssl.cert_time_to_seconds(not_after)
    except (ValueError, TypeError):
        pass

    expired = bool(na_ts is not None and na_ts < now)
    days_left = int((na_ts - now) // 86400) if na_ts else None

    san: list[str] = []
    for typ, val in d.get("subjectAltName") or []:
        if typ == "DNS" and val:
            san.append(val.lower())

    def _names(field) -> list[tuple[str, str]]:
        # subject/issuer 结构:getpeercert → ((RDN), ...) → RDN → (key, value)
        out: list[tuple[str, str]] = []
        for rdn in (field or []):
            for pair in rdn:
                try:
                    k, v = pair
                except (TypeError, ValueError):
                    continue
                out.append((str(k).lower(), str(v)))
        return out

    subject_pairs = _names(d.get("subject"))
    issuer_pairs = _names(d.get("issuer"))
    subject_cn = next((v for k, v in subject_pairs if k == "commonname"), "")
    issuer_cn = next((v for k, v in issuer_pairs if k == "commonname"), "")
    subject_dict = {k: v for k, v in subject_pairs}
    issuer_dict = {k: v for k, v in issuer_pairs}
    # 自签:主题与签发者完全一致(按 k=v 序列比对)
    self_signed = (sorted(subject_pairs) == sorted(issuer_pairs)
                   and bool(subject_pairs))

    return {
        "subject_cn": subject_cn,
        "issuer_cn": issuer_cn,
        "subject": subject_dict,
        "issuer": issuer_dict,
        "san": san,
        "not_before": not_before or "",
        "not_after": not_after or "",
        "expired": expired,
        "days_left": days_left,
        "self_signed": self_signed,
    }


def inspect_cert(host: str, port: int = 443, timeout: int = 8,
                 sni: str | None = None) -> tuple[dict | None, str, str]:
    """TLS 握手取证书情报。返回 (info, error, error_type) 三态

    info 为 None 时 error 必非空;两者都非空不会出现。
    """
    server_hostname = sni or host

    def _handshake(ctx: ssl.SSLContext):
        raw = socket.create_connection((host, port), timeout=timeout)
        try:
            with ctx.wrap_socket(raw, server_hostname=server_hostname) as ts:
                return ts.getpeercert(), ts.getpeercert(True)
        finally:
            try:
                raw.close()
            except OSError:
                pass

    # a. 先按校验模式握手:成功 → 公开 API 直接拿 dict
    peer_dict: dict | None = None
    der: bytes | None = None
    try:
        ctx = ssl.create_default_context()
        peer_dict, _ = _handshake(ctx)
    except ssl.SSLCertVerificationError:
        # b. 校验失败(自签/过期/不匹配):关校验重连,DER 走私有解码
        try:
            ctx2 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx2.check_hostname = False
            ctx2.verify_mode = ssl.CERT_NONE
            _, der = _handshake(ctx2)
        except ssl.SSLCertVerificationError as e:  # pragma: no cover
            return None, f"cert verify failed even unchecked: {e}", "network"
        except Exception as e:
            return None, f"{type(e).__name__}: {e}", "network"
        if der is None:
            return None, "no certificate presented", "parse"
        try:
            peer_dict = _decode_cert_dict(der)
        except Exception as e:
            return None, f"cert decode failed: {type(e).__name__}: {e}", "parse"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", "network"

    if not peer_dict:
        return None, "empty certificate info", "parse"
    try:
        info = _parse_cert_dict(peer_dict)
    except Exception as e:
        return None, f"cert parse failed: {type(e).__name__}: {e}", "parse"
    info["verified"] = not info["self_signed"] and not info["expired"]
    return info, "", ""


def cert_findings(info: dict) -> list[dict]:
    """把证书状态翻译成 finding 草稿(纯函数)。空列表 = 证书无异常"""
    out: list[dict] = []
    if info.get("expired"):
        out.append({
            "title": "TLS 证书已过期",
            "severity": "high",
            "confidence": 95,
            "description": f"证书已于 {info.get('not_after', '?')} 过期"
                           f"(subject={info.get('subject_cn', '?')})",
        })
    elif info.get("days_left") is not None and info["days_left"] <= 30:
        out.append({
            "title": "TLS 证书 30 天内到期",
            "severity": "medium",
            "confidence": 90,
            "description": f"证书将于 {info['days_left']} 天后过期"
                           f"(not_after={info.get('not_after', '?')})",
        })
    if info.get("self_signed"):
        out.append({
            "title": "TLS 证书为自签名",
            "severity": "medium",
            "confidence": 90,
            "description": f"issuer == subject = {info.get('subject_cn', '?')}",
        })
    return out


def san_subdomains(info: dict, root_domain: str) -> list[str]:
    """SAN 里的子域候选:只收 *.root_domain,通配符条目跳过,去重保序"""
    low = root_domain.lower().lstrip(".")
    if not low:
        return []
    out: list[str] = []
    for name in info.get("san") or []:
        if name.startswith("*."):
            continue
        if name == low or not name.endswith("." + low):
            continue
        if name not in out:
            out.append(name)
    return out
