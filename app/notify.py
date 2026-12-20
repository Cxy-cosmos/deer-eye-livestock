# -*- coding: utf-8 -*-
"""微信预警推送（企业微信群机器人 / Server酱 / 自定义 Webhook）。

设计要点
--------
1. 纯标准库 urllib，不新增依赖；断网/超时只返回失败，不阻塞摄像头线程。
2. 配置落本机 `app/notify_config.json`，Webhook/SendKey 不在接口里回明文。
3. 同类预警默认 60 秒冷却，避免现场刷屏。
4. 摄像头检测到「长时间无采食/饮水」「画面无鹿」时调用；也可手动发测试。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).with_name("notify_config.json")
LOCK = threading.Lock()

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "channel": "dingtalk",       # dingtalk | wecom | serverchan | webhook
    "webhook": "",               # 钉钉/企业微信机器人完整 Webhook / 自定义地址
    "sendkey": "",               # Server酱 SendKey
    "idle_sec": 10,              # 连续多少秒没有采食/饮水 → 预警
    "no_target_sec": 15,         # 连续多少秒画面没有鹿 → 预警
    "cooldown_sec": 60,          # 同类预警冷却
    "behavior_alerts": True,     # 检测到采食/饮水也推送
    "track_alerts": True,        # 检测到轨迹跟踪也推送
    "behavior_cooldown_sec": 5,  # 仅用于摄像头/回放双来源去重
}

_cache: dict[str, Any] = {"mtime": None, "data": dict(DEFAULTS)}
_last: dict[str, Any] = {}
_cool: dict[str, float] = {}


def load_config() -> dict[str, Any]:
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except OSError:
        return dict(DEFAULTS)
    with LOCK:
        if _cache.get("mtime") == mtime:
            return dict(_cache["data"])
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        data = dict(DEFAULTS)
        if isinstance(raw, dict):
            data.update({k: raw[k] for k in DEFAULTS if k in raw})
        _cache.update(mtime=mtime, data=data)
        return dict(data)


def _write(cfg: dict[str, Any]) -> None:
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    with LOCK:
        _cache.update(mtime=CONFIG_PATH.stat().st_mtime, data=dict(cfg))


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    for key in ("enabled",):
        if key in patch:
            cfg[key] = bool(patch[key])
    if "channel" in patch and str(patch["channel"]) in ("dingtalk", "wecom", "serverchan", "webhook"):
        cfg["channel"] = str(patch["channel"])
    for key in ("idle_sec", "no_target_sec", "cooldown_sec", "behavior_cooldown_sec"):
        if key in patch:
            try:
                cfg[key] = max(2, int(patch[key]))
            except (TypeError, ValueError):
                pass
    if "behavior_alerts" in patch:
        cfg["behavior_alerts"] = bool(patch["behavior_alerts"])
    if "track_alerts" in patch:
        cfg["track_alerts"] = bool(patch["track_alerts"])
    # secret 留空表示保持原值
    secret = str(patch.get("secret") or "").strip()
    if secret:
        if cfg.get("channel") == "serverchan":
            cfg["sendkey"] = secret
        else:
            cfg["webhook"] = secret
    need = "sendkey" if cfg.get("channel") == "serverchan" else "webhook"
    if cfg.get("enabled") and not cfg.get(need):
        raise ValueError("开启预警需要先填写 Webhook 或 SendKey")
    _write(cfg)
    return cfg


def public_config() -> dict[str, Any]:
    cfg = load_config()
    secret = cfg.get("sendkey") if cfg.get("channel") == "serverchan" else cfg.get("webhook")
    return {
        "enabled": bool(cfg.get("enabled")),
        "channel": cfg.get("channel", "wecom"),
        "has_secret": bool(secret),
        "secret_hint": ("…" + str(secret)[-4:]) if secret else "",
        "idle_sec": cfg.get("idle_sec"),
        "no_target_sec": cfg.get("no_target_sec"),
        "cooldown_sec": cfg.get("cooldown_sec"),
        "behavior_alerts": bool(cfg.get("behavior_alerts", True)),
        "track_alerts": bool(cfg.get("track_alerts", True)),
        "behavior_cooldown_sec": cfg.get("behavior_cooldown_sec"),
        "last": dict(_last),
    }


def enabled() -> bool:
    return bool(load_config().get("enabled"))


_KIND_TEXT = {
    "no_behavior": "长时间未检测到采食/饮水",
    "no_target": "画面内长时间未检测到鹿",
    "behavior_eat": "检测到采食",
    "behavior_drink": "检测到饮水",
    "track": "检测到轨迹跟踪",
    "test": "测试预警",
}


def _message(kind: str, stats: dict[str, Any]) -> tuple[str, str]:
    title = f"鹿眸智牧 · {_KIND_TEXT.get(kind, '预警')}"
    if kind == "track":
        mode = {"camera": "实时摄像头", "playback": "素材回放"}.get(
            str(stats.get("mode") or ""), "演示流")
        demo = stats.get("demo_name") or ""
        if demo:
            mode += f"（{demo}）"
        count = stats.get("track_count") or stats.get("active") or stats.get("objects") or 0
        lines = [
            f"**{title}**",
            f"> 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"> 行为：检测到轨迹跟踪",
            f"> 画面源：{mode}",
            f"> 跟踪目标：{count} 头鹿",
            f"> 轨迹条数：{stats.get('track_total') or count} 条",
            f"> 推理延迟：{stats.get('infer_ms', 0)} ms",
        ]
        return title, "\n".join(lines)

    if kind in ("behavior_eat", "behavior_drink"):
        mode = {"camera": "实时摄像头", "playback": "素材回放"}.get(
            str(stats.get("mode") or ""), "演示流")
        demo = stats.get("demo_name") or ""
        if demo:
            mode += f"（{demo}）"
        count = stats.get("behavior_count") or stats.get("objects") or 0
        lines = [
            f"**{title}**",
            f"> 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"> 行为：{_KIND_TEXT[kind]}",
            f"> 画面源：{mode}",
            f"> 本次识别：{count} 个目标",
            f"> 当前目标：{stats.get('objects', 0)} 个 / 活跃 {stats.get('active', 0)} 头",
            f"> 累计采食：{stats.get('eat_sec', 0)} 秒 / 饮水：{stats.get('drink_sec', 0)} 秒",
            f"> 推理延迟：{stats.get('infer_ms', 0)} ms",
        ]
        return title, "\n".join(lines)

    mode = {"camera": "实时摄像头", "playback": "素材回放"}.get(
        str(stats.get("mode") or ""), "演示流")
    demo = stats.get("demo_name") or ""
    if demo:
        mode += f"（{demo}）"
    lines = [
        f"**{title}**",
        f"> 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"> 类型：{_KIND_TEXT.get(kind, kind)}",
        f"> 画面源：{mode}",
        f"> 检测结果：目标 {stats.get('objects', 0)} 个 / 活跃 {stats.get('active', 0)} 头",
        f"> 累计采食：{stats.get('eat_sec', 0)} 秒 / 饮水：{stats.get('drink_sec', 0)} 秒",
        f"> 推理延迟：{stats.get('infer_ms', 0)} ms",
        "> 建议：人工复核画面、摄像头角度或鹿群状态。",
    ]
    return title, "\n".join(lines)


def _post_json(url: str, payload: dict[str, Any], timeout: float = 6.0) -> tuple[bool, str]:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(400).decode("utf-8", "replace")
            return 200 <= r.status < 300, body[:120]
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} {exc.read(200).decode('utf-8', 'replace')[:100]}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:120]


def _post_form(url: str, data: dict[str, str], timeout: float = 6.0) -> tuple[bool, str]:
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(400).decode("utf-8", "replace")
            return 200 <= r.status < 300, body[:120]
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} {exc.read(200).decode('utf-8', 'replace')[:100]}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:120]


def _post_dingtalk(url: str, title: str, text: str, timeout: float = 6.0) -> tuple[bool, str]:
    """钉钉群机器人：HTTP 200 也可能是关键词/加签错误，必须看 errcode。"""
    payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = r.status
            raw = r.read(500).decode("utf-8", "replace")
        try:
            data = json.loads(raw)
            code = int(data.get("errcode", 0))
            msg = str(data.get("errmsg", ""))
        except Exception:
            return 200 <= status < 300, raw[:120]
        if code == 0:
            return True, "ok"
        return False, f"钉钉 errcode={code} {msg}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} {exc.read(200).decode('utf-8', 'replace')[:100]}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:120]


def send_alert(kind: str, stats: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """同步发送（调用方放到后台线程里）。"""
    cfg = load_config()
    if not cfg.get("enabled") and not force:
        return {"ok": False, "error": "未开启预警推送", "skipped": True}
    if kind.startswith("behavior_") and not cfg.get("behavior_alerts", True):
        return {"ok": False, "error": "未开启行为推送", "skipped": True}
    if kind == "track" and not cfg.get("track_alerts", True):
        return {"ok": False, "error": "未开启轨迹推送", "skipped": True}
    channel = cfg.get("channel", "dingtalk")
    if channel == "serverchan":
        secret = str(cfg.get("sendkey") or "").strip()
        if not secret:
            return {"ok": False, "error": "还没填 Server酱 SendKey", "skipped": True}
    else:
        secret = str(cfg.get("webhook") or "").strip()
        if not secret:
            return {"ok": False, "error": "还没填 Webhook 地址", "skipped": True}

    now = time.time()
    cooldown = (int(cfg.get("behavior_cooldown_sec") or 5)
                if kind.startswith("behavior_") or kind == "track"
                else int(cfg.get("cooldown_sec") or 60))
    if not force and now - float(_cool.get(kind, 0)) < cooldown:
        return {"ok": False, "error": "冷却中", "skipped": True}

    title, text = _message(kind, stats)
    if channel == "dingtalk":
        ok, detail = _post_dingtalk(secret, title, text)
    elif channel == "wecom":
        ok, detail = _post_json(secret, {"msgtype": "markdown", "markdown": {"content": text}})
    elif channel == "serverchan":
        ok, detail = _post_form(f"https://sctapi.ftqq.com/{secret}.send",
                                {"title": title, "desp": text})
    else:
        ok, detail = _post_json(secret, {"text": text, "title": title,
                                         "kind": kind, "stats": stats})
    if ok:
        _cool[kind] = now
    global _last
    _last = {
        "ok": bool(ok), "channel": channel, "kind": kind,
        "detail": detail, "clock": time.strftime("%H:%M:%S"),
    }
    return {"ok": bool(ok), "channel": channel, "kind": kind,
            "detail": detail, "error": "" if ok else detail}


def send_behavior(action: str, stats: dict[str, Any]) -> dict[str, Any]:
    """检测到采食/饮水时推送（与无行为预警共用渠道，独立冷却）。"""
    kind = "behavior_drink" if str(action) in ("饮水", "喝", "drink", "drinking") else "behavior_eat"
    return send_alert(kind, stats)


def send_track(stats: dict[str, Any]) -> dict[str, Any]:
    """检测到轨迹跟踪时推送一次。"""
    return send_alert("track", stats)


def send_test() -> dict[str, Any]:
    stats = {
        "mode": "demo", "demo_name": "测试画面", "objects": 3, "active": 3,
        "eat_sec": 12.5, "drink_sec": 4.0, "infer_ms": 28.0,
    }
    return send_alert("test", stats, force=True)
