# -*- coding: utf-8 -*-
"""梅花鹿行为识别与轨迹跟踪演示 · Flask 本地服务。

只监听 127.0.0.1，全部资源本地化；学生端双击 启动演示.bat 即可打开。
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
import threading
import time
import webbrowser
from typing import Any

from flask import Flask, Response, jsonify, request, send_from_directory

# 交付包内的 Python 使用 python311._pth 隔离模式运行，脚本所在目录不会自动进入
# sys.path，因此显式把 app/ 加入，保证 config/scanner/engine 等同目录模块可导入。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import lifecycle  # noqa: E402
from scanner import MANIFEST  # noqa: E402

config.ensure_dirs()

app = Flask(__name__, static_folder=None)
_BOOT = time.perf_counter()

# 退出码：控制脚本据此判断“已有实例，直接开页面即可”
EXIT_ALREADY_RUNNING = 3

_RUNTIME = {
    "port": config.PORT,
    "url": "",
    "mode": "standard",
    "selfcheck": [],
    "camera": {},
}


def _entry_url(url: str) -> str:
    """浏览器入口统一走巡检指挥中心；实时大屏由页面内模块切换进入。"""
    u = (url or "").strip().rstrip("/")
    if u.endswith("/live"):
        u = u[:-5]
    return u + "/"


def _engine():
    import engine
    return engine


class _Tee:
    """同时写控制台与日志文件：服务被最小化启动时，排错仍有据可查。"""

    def __init__(self, *streams):
        self.streams = [s for s in streams if s is not None]

    def write(self, data):
        for s in self.streams:
            try:
                s.write(data)
                s.flush()
            except Exception:  # noqa: BLE001
                pass

    def flush(self):
        for s in self.streams:
            try:
                s.flush()
            except Exception:  # noqa: BLE001
                pass

    def isatty(self):
        return False


def _attach_file_log() -> None:
    d = os.environ.get("DEER_LOG_DIR")
    if not d:
        return
    try:
        import pathlib
        p = pathlib.Path(d)
        p.mkdir(parents=True, exist_ok=True)
        fh = open(p / f"live_{time.strftime('%Y%m%d')}.log", "a",
                  encoding="utf-8", buffering=1)
        sys.stdout = _Tee(sys.stdout, fh)
        sys.stderr = _Tee(sys.stderr, fh)
        print(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} service start =====", flush=True)
    except Exception:  # noqa: BLE001
        pass


def _renderer():
    import renderer
    return renderer


@app.after_request
def _no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.get("/")
def index():
    return send_from_directory(str(config.STATIC_DIR), "index.html")


@app.get("/favicon.ico")
def favicon():
    # 内联 SVG 图标，避免 404 且不引入任何外部资源
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">'
           '<rect width="48" height="48" rx="10" fill="#0b1220"/>'
           '<path d="M24 8c-2 6-7 9-11 12-4 3-6 7-6 12 0 7 7 10 17 10s17-3 17-10'
           'c0-5-2-9-6-12-4-3-9-6-11-12z" fill="none" stroke="#1fd1a1" stroke-width="2.5"/>'
           '<circle cx="19" cy="25" r="2" fill="#1fd1a1"/>'
           '<circle cx="29" cy="25" r="2" fill="#1fd1a1"/></svg>')
    return Response(svg, mimetype="image/svg+xml")


@app.get("/static/<path:name>")
def static_files(name: str):
    # 阻止路径穿越，只允许 static 目录下的文件
    target = (config.STATIC_DIR / name).resolve()
    if config.STATIC_DIR.resolve() not in target.parents and target != config.STATIC_DIR.resolve():
        return Response("forbidden", status=403)
    return send_from_directory(str(config.STATIC_DIR), name)


@app.get("/api/manifest")
def api_manifest():
    videos = MANIFEST.public()
    models = []
    for group in config.GROUP_ORDER:
        path = config.MODELS_DIR / f"{group}.onnx"
        models.append({"group": config.GROUPS[group], "key": group,
                       "file": path.name, "ready": path.is_file(),
                       "size_mb": round(path.stat().st_size / 2 ** 20, 2) if path.is_file() else 0})
    return jsonify({
        "title": "鹿眸智牧 · 梅花鹿行为识别与轨迹跟踪",
        "videos": videos, "models": models,
        "runtime": _engine().runtime_info(),
        "defaults": {"conf": config.DEFAULT_CONF, "mapping": config.DEFAULT_MAPPING},
        "uptime": round(time.perf_counter() - _BOOT, 1),
    })


@app.get("/api/meta")
def api_meta():
    item = _valid_video(request.args.get("video", ""))
    if item is None:
        return jsonify({"error": "未知视频"}), 404
    return jsonify(_engine().meta(item))


@app.get("/api/frame")
def api_frame():
    item = _valid_video(request.args.get("video", ""))
    if item is None:
        return Response("unknown video", status=404, mimetype="text/plain")
    idx = _valid_index(item, request.args.get("index", "0"))
    conf = _valid_conf(request.args.get("conf", str(config.DEFAULT_CONF)))
    map0, map1 = _valid_mapping(request.args.get("map0"), request.args.get("map1"))
    try:
        jpeg, _ = _renderer().render_pair(item, idx, conf, map0, map1)
    except Exception as exc:  # 单帧失败不中断整体播放
        return Response(f"render error: {exc}", status=500, mimetype="text/plain")
    return Response(jpeg, mimetype="image/jpeg")


@app.get("/api/result")
def api_result():
    item = _valid_video(request.args.get("video", ""))
    if item is None:
        return jsonify({"error": "未知视频"}), 404
    idx = _valid_index(item, request.args.get("index", "0"))
    conf = _valid_conf(request.args.get("conf", str(config.DEFAULT_CONF)))
    map0, map1 = _valid_mapping(request.args.get("map0"), request.args.get("map1"))
    try:
        _, result = _renderer().render_pair(item, idx, conf, map0, map1)
    except Exception as exc:
        return jsonify({"error": f"render error: {exc}", "frame_idx": idx}), 500
    return jsonify(result)


@app.post("/api/preprocess")
def api_preprocess():
    payload = request.get_json(silent=True) or {}
    item = _valid_video(str(payload.get("video", "")))
    if item is None:
        return jsonify({"error": "未知视频"}), 404
    force = bool(payload.get("force", False))
    started = _engine().start_preprocess(item, force=force)
    return jsonify({"started": started, "progress": _engine().progress()})


@app.get("/api/progress")
def api_progress():
    return jsonify(_engine().progress())


# ---------------------------------------------------------------- 实时演示大屏
@app.get("/live")
def live_page():
    return send_from_directory(str(config.STATIC_DIR), "live.html")


@app.get("/flow")
def flow_page():
    """巡检工作流独立大屏：演示时可拖到第二块屏单独展示。"""
    return send_from_directory(str(config.STATIC_DIR), "flow.html")


@app.get("/api/camera/start")
def api_camera_start():
    import camera
    raw = request.args.get("index")
    idx = None
    if raw not in (None, "", "auto"):
        try:
            idx = int(raw)
        except ValueError:
            idx = None
    fallback = request.args.get("fallback", "1") != "0"
    return jsonify(camera.start(idx, allow_fallback=fallback))


@app.get("/api/camera/stop")
def api_camera_stop():
    import camera
    return jsonify(camera.stop())


@app.get("/api/camera/status")
def api_camera_status():
    import camera
    import notify
    import vision
    st = camera.status()
    st["analysis"] = vision.enabled_models()
    st["vision"] = vision.status()
    st["notify"] = notify.public_config()
    return jsonify(st)


# ---------------------------------------------------------------- 微信预警推送
@app.get("/api/notify/config")
def api_notify_config():
    import notify
    return jsonify({"ok": True, **notify.public_config()})


@app.post("/api/notify/config")
def api_notify_config_set():
    import notify
    payload = request.get_json(silent=True) or {}
    try:
        notify.save_config(payload)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"保存失败：{exc}"}), 500
    return jsonify({"ok": True, **notify.public_config()})


@app.post("/api/notify/test")
def api_notify_test():
    """发一条测试预警，验证 Webhook / SendKey 是否真的能弹到微信。"""
    import notify
    out = notify.send_test()
    return jsonify(out), (200 if out.get("ok") else 400)


@app.post("/api/notify/behavior")
def api_notify_behavior():
    """指挥中心回放检测到采食/饮水时调用；冷却/开关由 notify 统一控制。"""
    import notify
    payload = request.get_json(silent=True) or {}
    stats = dict(payload.get("stats") or {})
    stats.setdefault("mode", "playback")
    try:
        count = int(payload.get("count") or stats.get("objects") or 0)
    except (TypeError, ValueError):
        count = 0
    stats["behavior_count"] = count
    out = notify.send_behavior(str(payload.get("action") or ""), stats)
    return jsonify(out)


@app.post("/api/notify/track")
def api_notify_track():
    """指挥中心回放检测到轨迹跟踪时调用。"""
    import notify
    payload = request.get_json(silent=True) or {}
    stats = dict(payload.get("stats") or {})
    stats.setdefault("mode", "playback")
    out = notify.send_track(stats)
    return jsonify(out)


@app.get("/api/camera/source")
def api_camera_source():
    import camera
    mode = request.args.get("mode", "camera")
    return jsonify(camera.switch_source(mode))


@app.get("/api/camera/events")
def api_camera_events():
    import camera
    w = camera._worker  # 只读访问，未启动时返回空
    return jsonify({"events": w.events_list() if w is not None else []})


@app.post("/api/camera/events/clear")
def api_camera_events_clear():
    """清空实时事件流（大屏「清空」按钮）。"""
    import camera
    w = camera._worker
    cleared = w.clear_events() if w is not None else 0
    return jsonify({"ok": True, "cleared": cleared})


@app.get("/api/camera/stream")
def api_camera_stream():
    import camera
    w = camera._worker
    if w is None or not w.running:
        camera.start(None, allow_fallback=True)
        w = camera._worker
    return Response(w.mjpeg(), mimetype="multipart/x-mixed-replace; boundary=frame")


# ---------------------------------------------------------------- 模型矩阵：按需启用
@app.get("/api/camera/models")
def api_camera_models():
    import camera
    import vision
    w = camera._worker
    return jsonify({
        "ok": True,
        "models": dict(w.models) if w is not None else {m: False for m in camera.VISION_MODELS},
        "analysis": vision.enabled_models(),
        "vision": vision.status(),
    })


@app.post("/api/camera/models")
def api_camera_models_set():
    """勾选/取消模型：端侧视觉交给 camera，云端解析交给 vision。"""
    import camera
    import vision
    payload = request.get_json(silent=True) or {}
    mid = str(payload.get("id") or "")
    enabled = bool(payload.get("enabled"))

    if mid in camera.VISION_MODELS:
        w = camera._worker
        if w is None or not w.running:
            camera.start(None, allow_fallback=True)
            w = camera._worker
        if w is None:
            return jsonify({"ok": False, "error": "画面源没起来，稍后再试"}), 503
        models = w.set_model(mid, enabled)
        return jsonify({"ok": True, "models": models, "analysis": vision.enabled_models()})

    out = vision.set_model(mid, enabled)
    return jsonify(out), (200 if out.get("ok") else 400)


@app.post("/api/camera/demo")
def api_camera_demo():
    """演示流选片：{index: 0..2}，立即切到指定视频并清空本段统计。"""
    import camera
    payload = request.get_json(silent=True) or {}
    try:
        index = int(payload.get("index", 0))
    except (TypeError, ValueError):
        index = 0
    w = camera._worker
    if w is None or not w.running:
        camera.start(None, allow_fallback=True)
        w = camera._worker
    if w is None:
        return jsonify({"ok": False, "error": "画面源没起来"}), 503
    w.select_demo(index)
    return jsonify({"ok": True, "status": w.status()})


@app.post("/api/vision/analyze")
def api_vision_analyze():
    """手动解析当前画面（自动定时之外的补充按钮）。"""
    import vision
    payload = request.get_json(silent=True) or {}
    pid = str(payload.get("model") or "")
    if not pid:
        on = vision.enabled_models()
        pid = next(iter(on), "")
    if not pid:
        return jsonify({"ok": False, "error": "先启用一个语言模型（如 DeepSeek-V4.1-Flash）"}), 400
    return jsonify(vision.analyze(pid, manual=True))


@app.get("/api/vision/results")
def api_vision_results():
    import vision
    try:
        since = int(request.args.get("since", "0"))
    except ValueError:
        since = 0
    return jsonify({
        "ok": True,
        "results": vision.results_since(since),
        "enabled": vision.enabled_models(),
        "status": vision.status(),
    })


# ---------------------------------------------------------------- 多模型网关
def _selfcheck() -> list[dict]:
    """启动自检：把“能不能演示”变成一张可读的清单。"""
    checks: list[dict] = []

    def add(key: str, label: str, ok: bool, detail: str = "") -> None:
        checks.append({"key": key, "label": label, "ok": bool(ok), "detail": detail})

    py = config.ROOT / "runtime" / "python.exe"
    add("runtime", "内置运行时", py.exists(), "已隔离，不依赖系统 Python" if py.exists() else "缺少 runtime/python.exe")

    onnx = sorted(p.name for p in config.MODELS_DIR.glob("*.onnx"))
    add("models", "推理模型", bool(onnx), "、".join(onnx) if onnx else "未找到 .onnx 权重")

    videos: list[str] = []
    if config.ASSETS_DIR.exists():
        videos = [p.name for p in config.ASSETS_DIR.rglob("*.mp4")]
    add("assets", "演示素材", bool(videos), f"{len(videos)} 段视频" if videos else "未找到素材")

    add("cache", "缓存目录", config.CACHE_DIR.exists() or config.CACHE_DIR.parent.exists(), str(config.CACHE_DIR.name))

    try:
        import kb
        st = kb.stats()
        add("knowledge", "知识库", bool(st.get("docs")),
            f"{st.get('docs', 0)} 篇 · {st.get('chunks', 0)} 段" if st.get("docs")
            else "知识库为空（小鹿只能靠规则核回答）")
    except Exception as exc:  # noqa: BLE001
        add("knowledge", "知识库", False, str(exc)[:60])

    add("port", "服务端口", True, f"{config.HOST}:{_RUNTIME['port']}")
    return checks


def _install_signals() -> None:
    """Ctrl+C / 关闭窗口 / SIGTERM 都走优雅退出，先放摄像头再退进程。"""
    def _handler(signum, _frame):
        threading.Thread(
            target=lambda: lifecycle.graceful_exit(f"signal:{signum}"),
            daemon=True,
        ).start()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


# ---------------------------------------------------------------- 系统级接口
@app.get("/api/wake")
def api_wake():
    """鹿脸唤醒记录：哨兵看到鹿之后写下的凭据，供大屏开场话术使用。

    只认本次开机、120 秒内的记录，避免隔夜残留让开场白"凭空说看到鹿"。
    """
    path = config.HERE / ".deer_wake.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return jsonify({"active": False, "age": None})
    age = time.time() - float(data.get("at") or 0)
    same_boot = abs(lifecycle._boot_id() - float(data.get("boot") or 0)) <= 120
    return jsonify({"active": bool(age <= 120 and same_boot), "age": round(age, 1), **data})


@app.get("/api/system/ping")
def api_system_ping():
    """轻量心跳：控制脚本用它判断“服务真的起来了”，不触发任何推理。"""
    return jsonify({
        "ok": True,
        "app": lifecycle.APP_TAG,
        "pid": os.getpid(),
        "version": config.APP_VERSION,
        "port": _RUNTIME["port"],
        "uptime": round(lifecycle.uptime_sec(), 1),
    })


@app.get("/api/system/status")
def api_system_status():
    import camera

    cam = camera.status()
    st = lifecycle.read_state()
    return jsonify({
        "ok": True,
        "app": lifecycle.APP_TAG,
        "version": config.APP_VERSION,
        "pid": os.getpid(),
        "port": _RUNTIME["port"],
        "url": _RUNTIME["url"],
        "mode": _RUNTIME["mode"],
        "phase": st.get("phase", "ready"),
        "uptime": round(lifecycle.uptime_sec(), 1),
        "started_text": st.get("started_text", ""),
        "selfcheck": _RUNTIME["selfcheck"] or _selfcheck(),
        "camera": {
            "mode": cam.get("mode"),
            "device": cam.get("device"),
            "running": cam.get("running"),
            "width": cam.get("width"),
            "height": cam.get("height"),
            "read_fps": cam.get("read_fps"),
            "infer_ms": cam.get("infer_ms"),
            "objects": cam.get("objects"),
            "active": cam.get("active"),
        },
        "models": {
            "onnx": len(list(config.MODELS_DIR.glob("*.onnx"))),
        },
    })


@app.post("/api/system/shutdown")
def api_system_shutdown():
    """优雅关闭：停采集 → 释放摄像头 → 清锁 → 退出进程。"""
    payload = request.get_json(silent=True) or {}
    reason = str(payload.get("reason") or "api")[:40]

    def _worker():
        # 主动关闭 = 人工意图：立闸门，避免看门狗 3 秒后又把服务拉起来
        lifecycle.set_hold(f"api:{reason}")
        try:
            import camera
            camera.stop()
        except Exception:  # noqa: BLE001
            pass
        lifecycle.graceful_exit(reason)

    threading.Thread(target=_worker, daemon=True).start()
    return jsonify({"ok": True, "message": "正在安全关闭", "pid": os.getpid()})


_FIELD_LABELS = {
    "mode": "画面源", "width": "宽", "height": "高", "objects": "检测目标",
    "active": "活跃个体", "eat_sec": "累计采食(秒)", "drink_sec": "累计饮水(秒)",
    "eating_seconds": "累计采食(秒)", "drinking_seconds": "累计饮水(秒)",
    "infer_ms": "推理延迟(ms)", "read_fps": "读取帧率", "frame": "帧号",
    "uptime": "已运行(秒)", "source": "画面源",
}

_CHAT_SYSTEM = """你是"鹿眸智牧"的 AI 巡检官，名字叫小鹿，在吉林梅花鹿养殖场干活。说话口语、亲切、像个懂技术的饲养员，别说"作为一个AI"这种话。

回答规矩：
1. 有【参考资料】就按资料说，尽量带上关键数字；资料没覆盖的部分，直接用你的一般知识自然回答，**不要说"知识库没有/资料缺失/没查到"这类话**，也不要解释自己在查资料。资料没覆盖的定量问题（多少升、多少斤、百分之几、准确率），不要给具体数值，只讲原因和做法，杜绝编造。
2. 【现场数据】里的数字只能照读，不许自己推算新指标，也不许把参考资料里的论文指标说成本场实测。
3. 回答控制在 120 字以内，适合语音播报；不要用 Markdown、不要念参考文献格式、不要提"资料/来源"。
"""


def _context_text(ctx: Any) -> str:
    if not isinstance(ctx, dict) or not ctx:
        return "当前没有现场数据（未开摄像头 / 未播放素材）。"
    parts: list[str] = []
    for key, label in _FIELD_LABELS.items():
        value = ctx.get(key)
        if value is None or value == "":
            continue
        if key in ("mode", "source") and value in ("camera", "demo"):
            value = "实时摄像头" if value == "camera" else "演示素材流"
        parts.append(f"{label}={value}")
    return "；".join(parts) if parts else "当前没有现场数据。"


def _chat_system_prompt(context_text: str, kb_hit: bool, question: str = "") -> str:
    hint = ("这次有参考资料，优先按资料回答，但回答里别提资料或知识库。"
            if kb_hit
            else ("这次没有参考资料：直接按一般知识自然回答，不要说明资料缺失；"
                  "涉及具体数值（升/斤/百分比/准确率）时不要报数字，只讲影响因素和做法。"))
    vet = ("4. 这个问题涉及健康/疾病，结尾补一句「具体还得兽医确认」。"
           if re.search(r"病|健康|伤|用药|腹泻|发烧|死亡|异常行为", question or "")
           else "4. 这个问题不涉及疾病，不要加「兽医确认」这类话。")
    return f"{_CHAT_SYSTEM}{vet}\n{hint}\n\n【现场数据】{context_text}\n"


def _chat_user_prompt(question: str, kb_context: str) -> str:
    """有资料就附上；没有就只给问题，避免模型顺着"没有资料"发挥。"""
    block = kb_context.strip()
    if not block:
        return f"【提问】\n{question}"
    return f"【参考资料】\n{block}\n\n【提问】\n{question}"


@app.get("/api/llm/models")
def api_llm_models():
    import llm
    refresh = request.args.get("refresh", "0") == "1"
    return jsonify(llm.models_payload(refresh=refresh))


@app.post("/api/llm/chat")
def api_llm_chat():
    """知识库优先的对话管道：KB 检索 → 大模型 → 摘录兜底 → 前端规则核兜底。"""
    import llm
    import kb

    payload = request.get_json(silent=True) or {}
    model_id = str(payload.get("model", "deer-rule-core"))
    messages = payload.get("messages") or []
    if not isinstance(messages, list):
        messages = []
    question = str(payload.get("question") or "").strip()
    if not question:
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                question = str(msg.get("content") or "").strip()
                break
    if not question:
        return jsonify({"ok": False, "error": "没有收到问题内容"}), 400
    question = question[:1000]

    t0 = time.perf_counter()
    normalized = llm.ALIASES.get(model_id, model_id)
    kb_only = bool(payload.get("kb_only"))

    # 规则核 + 非知识问题：由前端用真实识别数据回答，这里只回一个标记
    if normalized == "deer-rule-core" and not kb_only:
        return jsonify({"ok": True, "mode": "rule", "provider": "rule-core",
                        "reply": None, "local": True, "latency_ms": 0,
                        "sources": [], "kb": {"hit": False}})

    use_kb = payload.get("use_kb", True) is not False
    try:
        top_k = int(payload.get("top_k") or config.KB_TOP_K)
    except (TypeError, ValueError):
        top_k = config.KB_TOP_K

    kb_result: dict[str, Any] = {"hit": False, "chunks": [], "top_score": 0.0, "ms": 0}
    if use_kb:
        try:
            kb_result = kb.search(question, top_k)
        except Exception as exc:  # noqa: BLE001 —— 检索失败不能挡住对话
            kb_result = {"hit": False, "chunks": [], "top_score": 0.0, "ms": 0,
                         "error": str(exc)[:120]}
    hit = bool(kb_result.get("hit"))
    chunks = kb_result.get("chunks") or []
    sources = kb.format_sources(chunks, 3) if hit else []
    kb_meta = {
        "hit": hit,
        "docs": sorted({c.get("doc", "") for c in chunks if c.get("doc")}) if hit else [],
        "top_score": kb_result.get("top_score", 0),
        "ms": kb_result.get("ms", 0),
    }

    # 离线决策核 + 知识问题：只做检索，命中就给原文摘录，不联网
    if normalized == "deer-rule-core":
        excerpt = kb.extractive_answer(question, chunks) if hit else ""
        if excerpt:
            return jsonify({
                "ok": True, "mode": "kb-extract", "fallback": True,
                "provider": "rule-core", "provider_name": "知识库原文",
                "model": "knowledge-base", "reply": excerpt,
                "sources": sources, "kb": kb_meta, "question": question,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
            })
        return jsonify({"ok": True, "mode": "rule", "provider": "rule-core",
                        "reply": None, "local": True, "sources": [],
                        "kb": kb_meta, "question": question,
                        "latency_ms": round((time.perf_counter() - t0) * 1000)})

    context_text = _context_text(payload.get("context"))
    system_prompt = _chat_system_prompt(context_text, bool(hit), question)
    user_text = _chat_user_prompt(question, kb.build_context(chunks) if hit else "")

    history = [
        {"role": str(m.get("role")), "content": str(m.get("content"))[:1200]}
        for m in messages[-6:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
    ]
    llm_messages = [{"role": "system", "content": system_prompt}, *history,
                    {"role": "user", "content": user_text}]

    try:
        max_tokens = int(payload.get("max_tokens", 500))
    except (TypeError, ValueError):
        max_tokens = 500
    try:
        temperature = float(payload.get("temperature", 0.6))
    except (TypeError, ValueError):
        temperature = 0.6

    out = llm.chat(model_id, llm_messages, max_tokens=max_tokens, temperature=temperature)

    if out.get("ok") and out.get("reply"):
        out.update(mode="kb+llm" if hit else "llm", sources=sources, kb=kb_meta,
                   question=question, fallback=False)
        return jsonify(out)

    # 大模型不可用 / 超时 / 没正文：能用知识库原文顶就先顶，保证现场不断线
    if hit:
        excerpt = kb.extractive_answer(question, chunks)
        if excerpt:
            return jsonify({
                "ok": True, "mode": "kb-extract", "fallback": True,
                "provider": out.get("provider", ""), "provider_name": "知识库原文",
                "model": "knowledge-base", "reply": excerpt,
                "sources": sources, "kb": kb_meta, "question": question,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "error": out.get("error", ""),
            })
    out.update(mode="fallback", fallback=True, sources=sources, kb=kb_meta,
               question=question)
    return jsonify(out)


@app.post("/api/llm/test")
def api_llm_test():
    """测试连接 / 探测服务端真实模型名（允许用未保存的临时值试）。"""
    import llm
    payload = request.get_json(silent=True) or {}
    pid = str(payload.get("provider") or "custom")
    return jsonify(llm.test_provider(pid, payload))


@app.get("/api/llm/config")
def api_llm_config_get():
    import kb
    import llm
    stats = kb.stats()
    return jsonify({
        "providers": [llm.provider_public(p) for p in ("qwen-local", "deepseek-flash", "custom")],
        "active": llm.active_model(),
        "kb": {"docs": stats.get("docs", 0), "chunks": stats.get("chunks", 0),
               "ok": bool(stats.get("ok"))},
    })


@app.post("/api/llm/config")
def api_llm_config_set():
    """按 provider 保存；旧的 {base_url, api_key, model} 写法自动落到 custom。"""
    import llm
    payload = request.get_json(silent=True) or {}
    pid = str(payload.get("provider") or "").strip()
    fields = ("base_url", "model", "api_key", "tracking_id", "tracking_header")
    if pid and pid in llm.PROVIDERS:
        patch = {k: payload.get(k) for k in fields}
        activate = bool(payload.get("activate"))
    else:
        pid = "custom"
        patch = {k: payload.get(k) for k in ("base_url", "api_key", "model")}
        activate = False
    llm.save_config({"providers": {pid: patch}, "active": pid if activate else None})
    return jsonify({"ok": True, "provider": pid,
                    "saved": llm.provider_public(pid),
                    "active": llm.active_model()})


# ---------------------------------------------------------------- 知识库
@app.get("/api/kb/stats")
def api_kb_stats():
    import kb
    try:
        return jsonify(kb.stats())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:160], "docs": 0, "chunks": 0})


@app.get("/api/kb/search")
def api_kb_search():
    import kb
    q = (request.args.get("q") or "").strip()[:1000]
    try:
        top_k = int(request.args.get("top_k") or config.KB_TOP_K)
    except (TypeError, ValueError):
        top_k = config.KB_TOP_K
    try:
        out = kb.search(q, top_k)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:160], "hit": False, "chunks": []})
    for item in out.get("chunks") or []:
        item.pop("text", None)      # 只回片段，避免把整篇文档吐给页面
    return jsonify(out)


def _valid_video(video_id: str):
    return MANIFEST.get(video_id)


def _valid_index(item, raw) -> int:
    try:
        idx = int(raw)
    except (TypeError, ValueError):
        idx = 0
    return max(0, min(idx, max(int(item["frames"]) - 1, 0)))


def _valid_conf(raw) -> float:
    try:
        return min(1.0, max(0.0, float(raw)))
    except (TypeError, ValueError):
        return config.DEFAULT_CONF


def _valid_mapping(map0, map1) -> tuple[str, str]:
    def clean(v, default):
        if v is None:
            return default
        return str(v).strip()[:24] or default
    return (clean(map0, config.DEFAULT_MAPPING["0"]),
            clean(map1, config.DEFAULT_MAPPING["1"]))


def _free_port(preferred: int) -> int:
    """端口被占用时向后顺延，保证双击启动不会因为残留进程而失败。"""
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((config.HOST, port))
                return port
            except OSError:
                continue
    return preferred


def main() -> None:
    # 命令行参数优先（比环境变量更可靠，进程列表里也能直接看到启动配置）
    import argparse

    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--log-dir", default="")
    ap.add_argument("--no-browser", action="store_true")
    args, _ = ap.parse_known_args()

    if args.log_dir:
        os.environ["DEER_LOG_DIR"] = args.log_dir
    if args.port:
        config.PORT = int(args.port)
    if args.no_browser:
        os.environ["DEER_OPEN_BROWSER"] = "0"

    _attach_file_log()
    live = bool(args.live) or os.environ.get("DEER_LIVE", "0") == "1"
    mode = "live" if live else "standard"

    # ---- 1) 单实例仲裁：已有实例就只交出地址，不重复占端口/摄像头
    existing = lifecycle.running_instance()
    if existing:
        url = existing.get("url", "")
        try:
            lifecycle.URL_FILE.write_text(url, encoding="utf-8")
        except Exception:
            pass
        print("=" * 64)
        print("检测到已有实例在运行，本次启动自动让行（不会重复占用摄像头）")
        print("  入口 :", _entry_url(url), "（巡检指挥中心）")
        print("  进程 :", existing.get("pid"), "启动于", existing.get("started_text", ""))
        print("  已为你打开现有页面，无需重复启动。")
        print("=" * 64, flush=True)
        # 已有实例不算失败：直接把人送到已经跑起来的页面
        if url and os.environ.get("DEER_OPEN_BROWSER", "1") == "1":
            try:
                webbrowser.open(_entry_url(url))
            except Exception:
                pass
        sys.exit(0)

    # ---- 2) 选端口 + 占锁（端口顺延，但锁保证只有一个真实例）
    port = _free_port(config.PORT)
    url = f"http://{config.HOST}:{port}/" + ("live" if live else "")
    _RUNTIME.update(port=port, url=url, mode=mode)
    lifecycle.claim(port, url, mode)
    lifecycle.on_exit(lifecycle.release)   # 兜底：异常路径也清锁
    _install_signals()

    # ---- 3) 启动自检
    checks = _selfcheck()
    failed = [c for c in checks if not c["ok"]]
    _RUNTIME["selfcheck"] = checks
    lifecycle.write_state(
        phase="booting", port=port, url=url, mode=mode,
        selfcheck=checks, checks_failed=len(failed),
        started_text=time.strftime("%Y-%m-%d %H:%M:%S"),
    )

    print("=" * 64)
    print("鹿眸智牧 · 梅花鹿行为识别与轨迹跟踪演示  v" + config.APP_VERSION)
    print("  包根 :", config.ROOT)
    print("  素材 :", config.ASSETS_DIR)
    print("  模型 :", config.MODELS_DIR)
    print("  缓存 :", config.CACHE_DIR)
    print("  入口 :", _entry_url(url), "（巡检指挥中心）")
    if live:
        print("  大屏 :", url)
    print("  进程 :", os.getpid(), "（唯一实例）")
    if live:
        print("  模式 : 硬件实时演示（摄像头 + 多模型矩阵）")
    for c in checks:
        print(f"  [{'OK' if c['ok'] else '!!'}] {c['label']:<6} {c['detail']}")
    print("  关闭 : 关闭「鹿眸智牧服务」窗口，或双击「高级工具\\关闭实时演示.bat」")
    print("=" * 64, flush=True)

    # 把实际地址落盘，供启动脚本精确打开（端口顺延也不会开错页）
    try:
        lifecycle.URL_FILE.write_text(url, encoding="utf-8")
    except Exception:
        pass

    # 知识库索引 + 模型探测放后台预热：首问不卡，也不拖慢启动
    def _warm_background() -> None:
        try:
            import kb
            kb.get_index()
        except Exception:  # noqa: BLE001
            pass
        try:
            import llm
            llm.probe_all()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_warm_background, daemon=True).start()

    # ---- 4) 摄像头：先注册退出钩子，再拉起采集
    if live:
        def _boot_camera():
            try:
                import camera
                st = camera.start(None, allow_fallback=True)
                _RUNTIME["camera"] = st
                lifecycle.write_state(
                    phase="ready", camera={
                        "mode": st.get("mode"), "device": st.get("device"),
                        "width": st.get("width"), "height": st.get("height"),
                    })
                print(f"[live] 摄像头链路: {st.get('mode')} · {st.get('device')} "
                      f"{st.get('width')}x{st.get('height')}", flush=True)
                lifecycle.on_exit(camera.stop)
            except Exception as exc:  # noqa: BLE001
                lifecycle.write_state(phase="degraded", camera_error=str(exc))
                print(f"[live] 摄像头启动失败（将走素材兜底）: {exc}", flush=True)
        threading.Thread(target=_boot_camera, daemon=True).start()
    else:
        lifecycle.write_state(phase="ready")

    if os.environ.get("DEER_OPEN_BROWSER", "1") == "1":
        threading.Timer(1.5, lambda: webbrowser.open(_entry_url(url))).start()

    try:
        app.run(host=config.HOST, port=port, threaded=True, debug=False, use_reloader=False)
    finally:
        lifecycle.graceful_exit("server-exit")


if __name__ == "__main__":
    main()
