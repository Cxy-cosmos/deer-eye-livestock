# -*- coding: utf-8 -*-
"""多模型网关：模型清单 + 可用性探测 + OpenAI 兼容对话代理 + 按 provider 持久化配置。

设计要点
--------
1. 模型分两类：vision（端侧视觉引擎，实时跑在摄像头/视频上）与 chat（可对话的
   决策/语言模型）。大屏「模型矩阵」两类都展示，对话只允许选 chat 类。
2. 端侧规则核 deer-rule-core 永远可用、离线、0 延迟，是断网兜底的最后一层。
3. chat 侧统一成 provider：
   - qwen-local   本地部署 Qwen3-27B，内网 10.120.60.11:9999，免 Key；
   - deepseek-flash  DeepSeek-V4.1-Flash（API 名称 CXY），走 OpenAI 兼容云端；
   - custom      自建 API，字段与旧版本完全兼容。
4. 任何 OpenAI 兼容端点都走同一套 /v1/chat/completions 协议；配置持久化到本地
   `app/llm_config.json`，Key 只落本机、接口只回「是否已保存」。
5. 探测只读、超时 1.5s、并行且带 30s 缓存；`GET {base}/models` 顺便把服务端真实的
   模型名列出来，用户填错模型名时不用猜。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import config

CONFIG_FILE = config.HERE / "llm_config.json"
PROBE_TTL = 30.0
PROBE_TIMEOUT = 1.5
CHAT_TIMEOUT = 45.0

# 兼容旧版本里出现过的模型 id（页面历史状态 / 老配置）
ALIASES = {
    "qwen2.5-7b": "qwen-local",
    "qwen": "qwen-local",
    "deepseek-v3": "deepseek-flash",
    "deepseek": "deepseek-flash",
    "rule-core": "deer-rule-core",
}

# 默认配置：用户给的接入信息直接内置，现场零配置可用；界面改过会覆盖这里
DEFAULTS: dict[str, dict[str, Any]] = {
    "qwen-local": {
        "base_url": "http://10.120.60.11:9999/v1",
        "model": "qwen3.8-27b",   # 现场实测 /v1/models 返回的真实 id
        "api_key": "",
        "need_key": False,
        # 本地 Qwen3 是思考模型：默认让它别思考，否则 600 token 全花在推理上、正文为空，
        # 演示时还会多等 8 秒。需要深度推理时可在配置里删掉这一项。
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    },
    "deepseek-flash": {
        "base_url": "https://api.deepseek.com/v1",
        # 官网 /v1/models 实际返回：deepseek-flash、deepseek-v4-pro
        "model": "deepseek-flash",
        # 官网「API keys」页的 Key 列是 sk- 开头；Tracking ID 只是请求追踪，不能当 Key
        "api_key": "",
        "tracking_header": "X-Tracking-Id",
        "need_key": True,
        "key_hint": "Key 列是 sk- 开头的那串；Tracking ID 只做请求追踪，不是 Key",
        # Flash 默认带思考：不关掉的话小 max_tokens 会被 reasoning 吃光、正文为空
        "extra_body": {"thinking": {"type": "disabled"}},
    },
    "custom": {
        "base_url": "",
        "model": "",
        "api_key": "",
        "need_key": True,
    },
}

# provider 元信息（展示用）+ 环境变量名（现场临时覆盖用，不写文件）
PROVIDERS: dict[str, dict[str, Any]] = {
    "deer-rule-core": {
        "name": "鹿眸·决策核",
        "vendor": "端侧自研",
        "kind": "rule",
        "params": "规则引擎 · 6 类意图",
        "size": "0 KB（内置）",
        "task": "现场问答 / 异常判定",
        "runtime": "离线 · 0 ms",
        "endpoint": "local",
        "badge": "离线可用",
        "desc": "不依赖网络与算力，断网也能回答，答辩最稳的兜底。",
        "need_key": False,
        "env": (),
    },
    "qwen-local": {
        "name": "Qwen3-27B · 本地",
        "vendor": "本地部署",
        "kind": "llm",
        "params": "27B",
        "size": "内网 · 免 Key",
        "task": "知识问答 / 巡检讲解",
        "runtime": "OpenAI 兼容",
        "endpoint": "auto",
        "badge": "可接入",
        "desc": "内网 http://10.120.60.11:9999/v1，无需 API Key，数据不出内网。",
        "env": ("DEER_QWEN_BASE", "DEER_QWEN_KEY", "DEER_QWEN_MODEL"),
    },
    "deepseek-flash": {
        "name": "DeepSeek-V4.1-Flash",
        "vendor": "深度求索 · CXY",
        "kind": "llm",
        "params": "V4.1 Flash",
        "size": "云端",
        "task": "看图解析 / 复杂推理",
        "runtime": "OpenAI 兼容",
        "endpoint": "auto",
        "vision": True,          # 支持图像输入：可抽帧做视频内容解析
        "badge": "可接入",
        "desc": "支持看图：选中它可按间隔抽帧解析画面；接口地址与模型名可在「模型设置」里改。",
        "env": ("DEER_DEEPSEEK_BASE", "DEER_DEEPSEEK_KEY", "DEER_DEEPSEEK_MODEL"),
    },
    "custom": {
        "name": "梅花鹿行业微调模型",
        "vendor": "我们的 API",
        "kind": "custom",
        "params": "可配置",
        "size": "自建",
        "task": "行业知识问答 / 私有部署",
        "runtime": "OpenAI 兼容",
        "endpoint": "custom",
        "badge": "待接入",
        "desc": "接入你们自己的 API 与模型，数据不出场。",
        "env": ("DEER_LLM_BASE", "DEER_LLM_KEY", "DEER_LLM_MODEL"),
    },
}

# 大屏「模型矩阵」卡片（与旧版字段保持一致，只换了两个语言模型的指向）
MODEL_MATRIX: list[dict[str, Any]] = [
    {
        "id": "deer-vision-behavior",
        "name": "鹿眸·视界 v2",
        "vendor": "端侧自研",
        "kind": "vision",
        "params": "YOLO11n · 2.6M",
        "size": "10.08 MB",
        "task": "采食 / 饮水行为检测",
        "runtime": "ONNX Runtime · CPU",
        "endpoint": "local",
        "badge": "实时运行",
        "desc": "摄像头每一帧都在跑，检测框与大屏画面同源。",
    },
    {
        "id": "deer-vision-track",
        "name": "鹿眸·轨迹 v2",
        "vendor": "端侧自研",
        "kind": "vision",
        "params": "YOLO11n · 2.6M",
        "size": "10.08 MB",
        "task": "个体检测 + 轨迹跟踪",
        "runtime": "ONNX Runtime · CPU",
        "endpoint": "local",
        "badge": "就绪",
        "desc": "单类个体检测，配合 SimpleTracker 输出运动轨迹。",
    },
    {
        "id": "deer-rule-core",
        "name": "鹿眸·决策核",
        "vendor": "端侧自研",
        "kind": "rule",
        "params": "规则引擎 · 6 类意图",
        "size": "0 KB（内置）",
        "task": "巡检问答 / 异常判定",
        "runtime": "离线 · 0 ms",
        "endpoint": "local",
        "badge": "离线可用",
        "desc": "不依赖网络与算力，断网也能回答，答辩最稳的兜底。",
    },
    {
        "id": "qwen-local",
        "name": "Qwen3-27B · 本地",
        "vendor": "本地部署",
        "kind": "llm",
        "params": "27B",
        "size": "内网 · 免 Key",
        "task": "知识问答 / 巡检讲解",
        "runtime": "OpenAI 兼容",
        "endpoint": "auto",
        "badge": "可接入",
        "desc": "10.120.60.11:9999 本地推理，免 Key，答辩现场数据不出内网。",
    },
    {
        "id": "deepseek-flash",
        "name": "DeepSeek-V4.1-Flash",
        "vendor": "深度求索 · CXY",
        "kind": "llm",
        "params": "V4.1 Flash",
        "size": "云端",
        "task": "复杂推理 / 长文总结",
        "runtime": "OpenAI 兼容",
        "endpoint": "auto",
        "badge": "可接入",
        "desc": "长上下文推理强，适合把知识库资料揉成一段汇报。",
    },
    {
        "id": "custom",
        "name": "梅花鹿行业微调模型",
        "vendor": "我们的 API",
        "kind": "custom",
        "params": "可配置",
        "size": "自建",
        "task": "行业知识问答 / 私有部署",
        "runtime": "OpenAI 兼容",
        "endpoint": "custom",
        "badge": "待接入",
        "desc": "接入你们自己的 API 与模型，数据不出场。",
    },
]

# 常见本机端点（用于自动探测与一键预填，保留旧行为）
LOCAL_PROBES = [
    {"id": "ollama", "name": "Ollama", "base": "http://127.0.0.1:11434/v1",
     "probe": "http://127.0.0.1:11434/api/tags"},
    {"id": "lmstudio", "name": "LM Studio", "base": "http://127.0.0.1:1234/v1",
     "probe": "http://127.0.0.1:1234/v1/models"},
    {"id": "lxclaw", "name": "LXClaw", "base": "http://127.0.0.1:19190/v1",
     "probe": "http://127.0.0.1:19190/v1/models"},
]


# ---------------------------------------------------------------- 配置读写
_CFG_LOCK = threading.Lock()
_CFG_CACHE: dict[str, Any] = {"mtime": None, "data": {}}


def _normalize(raw: dict[str, Any]) -> dict[str, Any]:
    """兼容旧结构：顶层 base_url/api_key/model 视为 custom。"""
    cfg = dict(raw or {})
    providers = dict(cfg.get("providers") or {})
    legacy = {
        "base_url": cfg.pop("base_url", None),
        "api_key": cfg.pop("api_key", None),
        "model": cfg.pop("model", None),
    }
    if any(v for v in legacy.values()) and "custom" not in providers:
        providers["custom"] = {k: v for k, v in legacy.items() if v}
    cfg["providers"] = providers
    return cfg


def load_config() -> dict[str, Any]:
    try:
        mtime = CONFIG_FILE.stat().st_mtime_ns
    except OSError:
        return _normalize({})
    with _CFG_LOCK:
        if _CFG_CACHE["mtime"] == mtime:
            return _CFG_CACHE["data"]
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    data = _normalize(raw)
    with _CFG_LOCK:
        _CFG_CACHE.update(mtime=mtime, data=data)
    return data


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    """按 provider 合并保存；patch 里的 providers 子字典逐项 update。"""
    cfg = load_config()
    providers = dict(cfg.get("providers") or {})
    for pid, values in (patch.get("providers") or {}).items():
        if pid not in PROVIDERS or not isinstance(values, dict):
            continue
        merged = dict(providers.get(pid) or {})
        for key, value in values.items():
            if value is None:
                continue          # None = 不改
            if key == "api_key" and value == "":
                continue          # 留空 = 保持原 Key
            merged[key] = value
        providers[pid] = merged
    if patch.get("active"):
        cfg["active"] = str(patch["active"])
    cfg["providers"] = providers
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    with _CFG_LOCK:
        _CFG_CACHE.update(mtime=None, data=cfg)
    return cfg


def provider_config(pid: str) -> dict[str, Any]:
    """生效配置：环境变量 > 本地 JSON > 内置默认。"""
    meta = PROVIDERS.get(pid)
    if not meta:
        return {}
    default = DEFAULTS.get(pid, {})
    saved = (load_config().get("providers") or {}).get(pid) or {}
    env_base, env_key, env_model = (meta.get("env") or ("", "", ""))
    base = (os.environ.get(env_base or "_") or saved.get("base_url")
            or default.get("base_url") or "").strip()
    model = (os.environ.get(env_model or "_") or saved.get("model")
             or default.get("model") or "").strip()
    key = (os.environ.get(env_key or "_") or saved.get("api_key")
           or default.get("api_key") or "").strip()
    tracking = (saved.get("tracking_id") or default.get("tracking_id") or "").strip()
    header = (saved.get("tracking_header") or default.get("tracking_header")
              or "X-Tracking-Id").strip()
    extra_body = saved.get("extra_body") or default.get("extra_body") or {}
    return {
        "id": pid,
        "name": meta["name"],
        "base_url": base,
        "model": model,
        "api_key": key,
        "tracking_id": tracking,
        "tracking_header": header,
        "extra_body": extra_body if isinstance(extra_body, dict) else {},
        "need_key": bool(meta.get("need_key", pid != "qwen-local")),
        "key_hint": saved.get("key_hint") or default.get("key_hint") or "",
        "configured": bool(base and (model or pid == "qwen-local")),
    }


def provider_public(pid: str) -> dict[str, Any]:
    """给前端的脱敏视图：Key / Tracking ID 只回是否已保存。"""
    cfg = provider_config(pid)
    return {
        "id": pid,
        "name": cfg.get("name", pid),
        "base_url": cfg.get("base_url", ""),
        "model": cfg.get("model", ""),
        "has_key": bool(cfg.get("api_key")),
        "has_tracking": bool(cfg.get("tracking_id")),
        "tracking_header": cfg.get("tracking_header", ""),
        "need_key": cfg.get("need_key", True),
        "key_hint": cfg.get("key_hint", ""),
        "configured": cfg.get("configured", False),
    }


def active_model() -> str:
    return str(load_config().get("active") or "deer-rule-core")


# ---------------------------------------------------------------- 探测
_PROBE_CACHE: dict[str, dict[str, Any]] = {}
_PROBE_LOCK = threading.Lock()


def _models_url(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    if not base.endswith("/v1"):
        base += "/v1"
    return base + "/models"


def _endpoint(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _headers(cfg: dict[str, Any]) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    # Tracking ID 可选：只有配置了才透传，缺省不影响任何调用
    if cfg.get("tracking_id") and cfg.get("tracking_header"):
        headers[cfg["tracking_header"]] = cfg["tracking_id"]
    return headers


def _probe_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    """对一个生效配置做连通性探测（不写缓存，测试连接也用它）。"""
    base = (cfg.get("base_url") or "").strip()
    if not base:
        return {"alive": False, "detail": "未配置接口地址", "models": [], "base": "", "ms": 0}

    t0 = time.perf_counter()
    alive = False
    detail = ""
    models: list[str] = []
    try:
        req = urllib.request.Request(_models_url(base), headers=_headers(cfg))
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as resp:
            body = resp.read(200000).decode("utf-8", "replace")
        alive = True
        try:
            raw = json.loads(body)
            data = raw.get("data") if isinstance(raw, dict) else None
            if isinstance(data, list):
                for item in data:
                    mid = item.get("id") if isinstance(item, dict) else None
                    if mid:
                        models.append(str(mid))
        except Exception:  # noqa: BLE001 —— 不是标准 /models 响应也能算活着
            detail = "已连通（响应非标准模型列表）"
    except urllib.error.HTTPError as exc:
        # 401/403：端口活着，只是要鉴权；404/405：没有 /models 不代表不能对话
        alive = exc.code in (401, 403, 404, 405)
        detail = f"HTTP {exc.code}"
        if exc.code in (401, 403):
            detail += "（鉴权未通过，检查 API Key / 网关地址）"
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)[:80]

    return {
        "alive": alive,
        "detail": detail or ("已连通" if alive else "连不上"),
        "models": models,
        "base": base,
        "ms": round((time.perf_counter() - t0) * 1000),
    }


def _probe_one(pid: str) -> dict[str, Any]:
    cfg = provider_config(pid)
    base = cfg.get("base_url", "")
    if not base:
        return {"alive": False, "detail": "未配置接口地址", "models": [], "base": "", "ms": 0}
    sig = hashlib.md5(
        f"{base}|{cfg.get('api_key', '')[:8]}|{cfg.get('model', '')}".encode("utf-8")
    ).hexdigest()

    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get(pid)
    if cached and cached.get("sig") == sig and (time.time() - cached.get("ts", 0)) < PROBE_TTL:
        return cached["data"]

    data = _probe_cfg(cfg)
    with _PROBE_LOCK:
        _PROBE_CACHE[pid] = {"sig": sig, "ts": time.time(), "data": data}
    return data


def test_provider(pid: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """「测试连接 / 探测可用模型」：允许先用未保存的临时值试，不写文件。"""
    if pid not in PROVIDERS:
        return {"ok": False, "detail": f"未知 provider：{pid}"}
    cfg = provider_config(pid)
    for key in ("base_url", "model", "api_key", "tracking_id", "tracking_header"):
        value = (overrides or {}).get(key)
        if isinstance(value, str) and value.strip():
            cfg[key] = value.strip()
    if not cfg.get("base_url"):
        return {"ok": False, "detail": "还没填接口地址", "models": [], "base": "", "ms": 0}
    data = _probe_cfg(cfg)
    return {
        "ok": bool(data.get("alive")),
        "detail": data.get("detail", ""),
        "models": data.get("models", []),
        "base": data.get("base", ""),
        "model": cfg.get("model", ""),
        "ms": data.get("ms", 0),
    }


def probe_provider(pid: str, refresh: bool = False) -> dict[str, Any]:
    if refresh:
        with _PROBE_LOCK:
            _PROBE_CACHE.pop(pid, None)
    return _probe_one(pid)


def probe_all(refresh: bool = False) -> dict[str, Any]:
    """并行探测所有配了地址的 provider；规则核不探测。"""
    targets = [pid for pid in ("qwen-local", "deepseek-flash", "custom")
               if provider_config(pid).get("base_url")]
    if refresh:
        with _PROBE_LOCK:
            for pid in targets:
                _PROBE_CACHE.pop(pid, None)
    if not targets:
        return {}
    out: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=len(targets)) as ex:
        for pid, info in zip(targets, ex.map(_probe_one, targets)):
            out[pid] = info
    return out


def discover_models(pid: str, refresh: bool = True) -> list[str]:
    return list(probe_provider(pid, refresh=refresh).get("models") or [])


# ---------------------------------------------------------------- 模型清单
def _chat_model_item(pid: str, probes: dict[str, Any]) -> dict[str, Any]:
    meta = PROVIDERS[pid]
    cfg = provider_config(pid)
    item = {
        "id": pid,
        "name": meta["name"],
        "vendor": meta["vendor"],
        "kind": meta["kind"],
        "params": meta.get("params", ""),
        "task": meta.get("task", ""),
        "desc": meta.get("desc", ""),
        "model": cfg.get("model", ""),
        "base_url": cfg.get("base_url", ""),
        "need_key": cfg.get("need_key", True),
        "has_key": bool(cfg.get("api_key")),
        "provider": pid,
        "vision": bool(meta.get("vision")),
        "candidates": [],
    }
    if pid == "deer-rule-core":
        item.update(available=True, state="ready")
        return item

    probe = probes.get(pid) or {}
    models = probe.get("models") or []
    item["candidates"] = models
    item["alive"] = bool(probe.get("alive"))
    item["detail"] = probe.get("detail", "")

    detail = str(probe.get("detail") or "")
    if not cfg.get("base_url"):
        item.update(available=False, state="unconfigured")
    elif pid == "custom" and not cfg.get("model"):
        item.update(available=False, state="unconfigured")
    elif probe.get("alive"):
        # 探测通了就用服务端真实模型名兜底，用户填错也有救
        if not item["model"] and models:
            item["model"] = models[0]
        if detail.startswith(("HTTP 401", "HTTP 403")):
            # 地址通、Key 没过：允许选，但状态说实话，失败时自动给知识库摘录
            if cfg.get("need_key") and not cfg.get("api_key"):
                warning = "还没填 API Key —— 要官网「API keys」页 sk- 开头的那串，Tracking ID 不是 Key"
            else:
                warning = "API Key 未通过鉴权：确认填的是 sk- 开头的 Key，而不是 Tracking ID"
            item.update(available=True, state="unauthorized", warning=warning)
        else:
            item.update(available=True, state="ready")
    else:
        item.update(available=False, state="offline")
    return item


def chat_models() -> list[dict[str, Any]]:
    probes = probe_all()
    return [_chat_model_item(pid, probes) for pid in
            ("deer-rule-core", "qwen-local", "deepseek-flash", "custom")]


def models_payload(refresh: bool = False) -> dict[str, Any]:
    probes = probe_all(refresh=refresh)
    custom = provider_config("custom")

    items: list[dict[str, Any]] = []
    for card in MODEL_MATRIX:
        item = dict(card)
        if card["kind"] == "vision":
            fname = "行为.onnx" if "behavior" in card["id"] else "轨迹.onnx"
            item["available"] = (config.MODELS_DIR / fname).is_file()
            item["state"] = "running" if item["available"] else "missing"
        elif card["kind"] == "rule":
            item["available"] = True
            item["state"] = "running"
        elif card["kind"] == "custom":
            item["available"] = bool(custom.get("base_url") and custom.get("model"))
            item["state"] = "ready" if item["available"] else "unconfigured"
            item["model_id"] = custom.get("model", "")
            item["base_url"] = custom.get("base_url", "")
        else:
            probe = probes.get(card["id"]) or {}
            item["available"] = bool(probe.get("alive"))
            detail = str(probe.get("detail") or "")
            if item["available"] and detail.startswith(("HTTP 401", "HTTP 403")):
                item["state"] = "unauthorized"
            else:
                item["state"] = "ready" if item["available"] else "offline"
            item["model_id"] = provider_config(card["id"]).get("model", "")
            item["base_url"] = provider_config(card["id"]).get("base_url", "")
            item["candidates"] = probe.get("models") or []
            item["vision"] = bool(PROVIDERS.get(card["id"], {}).get("vision"))
        items.append(item)

    return {
        "models": items,
        "chat_models": [_chat_model_item(pid, probes) for pid in
                        ("deer-rule-core", "qwen-local", "deepseek-flash", "custom")],
        "probes": probes,
        "custom": {
            "configured": bool(custom.get("base_url") and custom.get("model")),
            "has_key": bool(custom.get("api_key")),
            "base_url": custom.get("base_url", ""),
            "model": custom.get("model", ""),
        },
        "active": active_model(),
        "ts": time.strftime("%H:%M:%S"),
    }


# ---------------------------------------------------------------- 对话代理
def chat(model_id: str, messages: list[dict], max_tokens: int = 600,
         temperature: float = 0.7, timeout: float = CHAT_TIMEOUT) -> dict[str, Any]:
    """统一入口：rule 由前端/本地处理，其余走 OpenAI 兼容端点。"""
    pid = ALIASES.get(model_id, model_id)
    if pid == "deer-rule-core":
        return {"ok": True, "provider": "rule-core", "provider_name": "鹿眸·决策核",
                "model": "deer-rule-core", "reply": None, "local": True, "latency_ms": 0}

    if pid not in PROVIDERS:
        return {"ok": False, "error": f"未知模型：{model_id}", "code": "UNKNOWN_MODEL"}

    cfg = provider_config(pid)
    if not cfg.get("base_url"):
        return {"ok": False, "provider": pid, "code": "UNCONFIGURED",
                "error": f"{cfg.get('name', pid)} 还没配置接口地址，请在「模型设置」里填写。"}

    model = cfg.get("model") or ""
    if not model:
        candidates = discover_models(pid, refresh=False)
        model = candidates[0] if candidates else ""
    if not model:
        return {"ok": False, "provider": pid, "code": "UNCONFIGURED",
                "error": f"{cfg.get('name', pid)} 还没填模型名，点「探测可用模型」选一个。"}

    try:
        max_tokens = max(64, min(int(max_tokens), 1600))
    except (TypeError, ValueError):
        max_tokens = 600
    try:
        temperature = max(0.0, min(float(temperature), 1.5))
    except (TypeError, ValueError):
        temperature = 0.7

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    # provider 私有参数（如 Qwen3 的 chat_template_kwargs.enable_thinking），不覆盖显式字段
    extra = cfg.get("extra_body") or {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            body.setdefault(key, value)
    payload = json.dumps(body).encode("utf-8")

    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(_endpoint(cfg["base_url"]), data=payload,
                                     headers=_headers(cfg), method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", "replace"))
        latency = (time.perf_counter() - t0) * 1000
        choice = (raw.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        reply = msg.get("content") or ""
        usage = raw.get("usage") or {}
        # 兼容推理模型：正文可能在 reasoning_content（OpenAI 风格）或 reasoning（vLLM 原生）
        if not reply and msg.get("reasoning_content"):
            reply = msg["reasoning_content"]
        if not reply and msg.get("reasoning"):
            reply = msg["reasoning"]
        return {
            "ok": True,
            "provider": pid,
            "provider_name": cfg.get("name", pid),
            "model": raw.get("model", model),
            "reply": (reply or "").strip(),
            "finish": choice.get("finish_reason") or "",
            "latency_ms": round(latency, 0),
            "usage": {"prompt": usage.get("prompt_tokens"),
                      "completion": usage.get("completion_tokens")},
            "local": False,
        }
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        hint = ""
        if exc.code in (401, 403):
            hint = "（Key 未通过鉴权：请填官网 API keys 页 sk- 开头的 Key；Tracking ID 不是 Key）"
        elif exc.code == 404:
            hint = "（模型名可能不对：在「模型设置 → 测试连接」里从服务端模型列表里选）"
        return {"ok": False, "provider": pid, "code": "HTTP_ERROR", "http_status": exc.code,
                "error": f"HTTP {exc.code} {body}{hint}".strip()}
    except Exception as exc:  # noqa: BLE001 —— 超时 / 断网 / DNS 都归到这里
        name = cfg.get("name", pid)
        base = cfg.get("base_url", "")
        return {
            "ok": False, "provider": pid, "code": "NETWORK",
            "error": f"{name} 连不上（{base}）：{str(exc)[:90]}。"
                     f"本地演示不受影响，可继续用知识库摘录或离线决策核。",
        }
