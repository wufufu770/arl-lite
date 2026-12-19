"""arl_lite.notify.store

Webhook 配置持久化(~/.arl-lite/webhook.json,mode 0600)。

背景:v0.7 的 `notify test` 只是一次性发送,配置无处落盘,导致
`watch start` 构造 Watcher 时永远拿不到 webhook——watch+告警整条链路断路。
本模块提供唯一的持久化入口:notify config set / show / clear 与
watch start 都走这里。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .webhook import WebhookConfig, is_valid_url

log = logging.getLogger("arl_lite.notify.store")

CONFIG_PATH = Path.home() / ".arl-lite" / "webhook.json"


def save_webhook_config(cfg: WebhookConfig) -> Path:
    """持久化 webhook 配置(O_CREAT|0600 直接落盘,避免权限窗口)"""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CONFIG_PATH.parent, 0o700)
    except OSError:
        pass
    payload = json.dumps({
        "url": cfg.url,
        "provider": cfg.provider,
        "min_severity": cfg.min_severity,
        "timeout": cfg.timeout,
        "enabled": cfg.enabled,
        "headers": cfg.headers,
    }, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    log.info(f"webhook config saved: {CONFIG_PATH}")
    return CONFIG_PATH


def load_webhook_config() -> WebhookConfig | None:
    """读取持久化配置;不存在/损坏返回 None(caller 保持旧行为:不发通知)"""
    if not CONFIG_PATH.exists():
        return None
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            log.warning(f"webhook config root must be dict (got {type(data).__name__})")
            return None
        return WebhookConfig(
            url=data.get("url", ""),
            provider=data.get("provider", "generic"),
            min_severity=data.get("min_severity", "high"),
            timeout=data.get("timeout", 10),
            enabled=bool(data.get("enabled", True)),
            headers=data.get("headers") if isinstance(data.get("headers"), dict) else {},
        )
    except (json.JSONDecodeError, OSError, ValueError, TypeError) as e:
        log.warning(f"failed to load webhook config {CONFIG_PATH}: {e}")
        return None


def clear_webhook_config() -> bool:
    """删除持久化配置,返回是否真的删了"""
    if not CONFIG_PATH.exists():
        return False
    CONFIG_PATH.unlink()
    return True
