# -*- coding: utf-8 -*-
"""模型矩阵 · 视频内容解析（按需启用，选了才跑）。

设计要点
--------
1. 只有被显式勾选的对话模型才会定时解析视频；默认全关，零调用、零费用。
2. DeepSeek-V4.1-Flash 支持看图：抽一张无框干净帧（约 900px / 72q）再叠加端侧识别数据；
   Qwen 等纯文本模型只看数据，不发图。
3. 结果写进摄像头事件流（大屏可见），同时留一份给前端做小鹿气泡。
4. 连续失败 3 次自动关闭，避免现场空转烧额度。
"""
from __future__ import annotations

import base64
import os
import threading
import time
from collections import deque
from typing import Any

import camera
import llm

INTERVAL = max(10, int(os.environ.get("DEER_VISION_INTERVAL", "25")))
MAX_FAILS = 3

_lock = threading.Lock()
_enabled: dict[str, dict[str, Any]] = {}      # pid -> {last, fails, busy}
_results: deque = deque(maxlen=24)
_seq = 0
_loop_thread: threading.Thread | None = None

_SYSTEM = """你是吉林梅花鹿养殖场的巡检视觉分析员，名字叫小鹿。
你只能依据【画面】和【端侧识别数据】说话：
- 看得到画面时，先描述鹿在做什么、姿态/环境有没有异常，再给一句建议；
- 如果画面里没有梅花鹿，就直接说"当前画面里没看到鹿"，不要臆测鹿的行为；
- 只拿到数据时，就按数据解读群体状态，不要假装自己看到了画面；
- 不编造数字，不确定就说不确定；不提"知识库/资料/来源"；
- 100 字以内，口语、像饲养员，适合现场念出来。"""


def _clock() -> str:
    return time.strftime("%H:%M:%S")


def _worker():
    return camera._worker


def _push_event(kind: str, text: str) -> None:
    w = _worker()
    if w is not None:
        try:
            w.push_event(kind, text)
        except Exception:
            pass


def _enabled_ids() -> list[str]:
    with _lock:
        return list(_enabled.keys())


def enabled_models() -> dict[str, bool]:
    return {pid: True for pid in _enabled_ids()}


def vision_capable(pid: str) -> bool:
    return bool(llm.PROVIDERS.get(pid, {}).get("vision"))


def _stats_text(status: dict[str, Any]) -> str:
    if not status or not status.get("running"):
        return "端侧画面还没接上，识别数据暂缺。"
    models = status.get("models") or {}
    behavior_on = bool(models.get("deer-vision-behavior"))
    track_on = bool(models.get("deer-vision-track"))
    parts = [
        f"画面源={'实时摄像头' if status.get('mode') == 'camera' else '演示素材流'}",
        f"分辨率={status.get('width')}x{status.get('height')}",
        f"读取帧率={status.get('read_fps')}fps",
    ]
    if behavior_on or track_on:
        present = bool(status.get("deer_present"))
        parts += [
            f"画面里{'确认有鹿' if present else '没有确认到鹿'}",
            f"检测目标={status.get('objects')}个",
            f"活跃个体={status.get('active')}头",
            f"推理延迟={status.get('infer_ms')}ms",
        ]
        if behavior_on:
            parts += [f"累计采食={status.get('eat_sec')}秒",
                      f"累计饮水={status.get('drink_sec')}秒"]
        if track_on:
            parts.append("轨迹模型在跟踪鹿个体")
    else:
        parts.append("端侧模型均未启用，暂无目标检测数据")
    return "；".join(parts) + "。"


def _presence_sample(status: dict[str, Any]) -> dict[str, Any]:
    """端侧模型给出的"画面里有没有鹿"结论。

    没有判定依据（端侧视觉模型没开）时同样跳过：宁可不出解读，
    也不要让大模型对着空画面自由发挥，现场才不会出现"没鹿也在报"。
    """
    models = status.get("models") or {}
    vision_on = bool(models.get("deer-vision-behavior") or models.get("deer-vision-track"))
    if not vision_on:
        return {
            "present": False,
            "reason": "端侧视觉模型未启用，无法确认画面里有没有鹿；"
                      "先在模型矩阵启用「鹿眸·视界」，再开视频解析",
        }
    if not status.get("deer_present"):
        try:
            idle = float(status.get("deer_idle_sec") or 0)
        except (TypeError, ValueError):
            idle = 0.0
        tail = f"（已 {idle:.0f} 秒没看到鹿）" if idle >= 1 else ""
        return {
            "present": False,
            "reason": f"画面里没确认到鹿{tail}，本轮解析已跳过，不上屏也不推钉钉",
        }
    return {"present": True, "reason": ""}


def analyze(pid: str, manual: bool = False) -> dict[str, Any]:
    """解析当前画面一次。manual=True 时不受定时间隔限制。"""
    meta = llm.PROVIDERS.get(pid) or {}
    name = meta.get("name", pid)
    with _lock:
        slot = _enabled.get(pid)
        if slot is None:
            return {"ok": False, "error": "模型未启用"}
        if slot.get("busy"):
            return {"ok": False, "error": "上一次解析还没结束"}
        slot["busy"] = True

    try:
        w = _worker()
        if w is None or not w.running:
            raise RuntimeError("画面还没接入，先打开摄像头 / 演示流")

        status = w.status()
        stats = _stats_text(status)
        img = w.snapshot_jpeg()
        use_image = bool(img) and vision_capable(pid)

        # 关键闸门：画面里没确认到鹿，就不调用大模型（不烧额度、不上屏），
        # 否则现场会出现"画面里明明没鹿，AI 也在那儿解读"的假提示。
        sample = _presence_sample(status)
        if not sample["present"]:
            reason = sample["reason"]
            with _lock:
                slot = _enabled.get(pid)
                if slot is not None:
                    slot["fails"] = 0       # 跳过不算失败，别触发自动关闭
                    if not manual:
                        # 无鹿时本轮不算数，3 秒后再看，鹿一入镜就能出解读
                        slot["last"] = time.time() - max(0.0, INTERVAL - 3.0)
            return {"ok": False, "skipped": True, "error": reason}

        user_text = (
            f"【端侧识别数据】{stats}\n"
            "请据此说一句现场解读（鹿群状态 + 一条可执行建议）。"
        )
        if use_image:
            b64 = base64.b64encode(img).decode("ascii")
            content: Any = [
                {"type": "text", "text": user_text + "\n【画面】下面是当前摄像头的一帧，请结合画面说。"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
            ]
        elif vision_capable(pid):
            user_text += "\n（这次没拿到画面，只按数据说，不要描述画面细节。）"
            content = user_text
        else:
            user_text += "\n（你是文本模型，看不到画面，只按上述数据说，不要描述画面细节。）"
            content = user_text

        messages = [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": content},
        ]
        out = llm.chat(pid, messages, max_tokens=260, temperature=0.4)
        if not out.get("ok") or not out.get("reply"):
            raise RuntimeError(out.get("error") or "模型没有返回内容")

        text = str(out["reply"]).strip()
        global _seq
        with _lock:
            if pid not in _enabled:
                # 调用期间用户已关掉开关：结果丢弃，不再冒泡
                return {"ok": False, "error": "解析期间已关闭"}
            _seq += 1
            item = {
                "id": _seq,
                "t": round(time.time(), 2),
                "clock": _clock(),
                "model": pid,
                "model_name": name,
                "text": text,
                "image_used": use_image,
                "latency_ms": out.get("latency_ms"),
                "manual": bool(manual),
            }
            _results.appendleft(item)
            slot["last"] = time.time()
            slot["fails"] = 0
        _push_event("model", f"{name} 解析{'（看图）' if use_image else '（数据）'}：{text[:150]}")
        return {"ok": True, "result": item}
    except Exception as exc:  # noqa: BLE001 —— 任何失败都不能把服务带崩
        msg = str(exc)[:180]
        with _lock:
            slot = _enabled.get(pid)
            fails = 0
            if slot is not None:
                slot["fails"] = int(slot.get("fails", 0)) + 1
                slot["last"] = time.time()
                fails = slot["fails"]
        _push_event("warn", f"{name} 解析失败：{msg}")
        if fails >= MAX_FAILS:
            with _lock:
                _enabled.pop(pid, None)
            _push_event("warn", f"{name} 连续失败 {MAX_FAILS} 次，已自动关闭视频解析")
        return {"ok": False, "error": msg, "fails": fails}
    finally:
        with _lock:
            slot = _enabled.get(pid)
            if slot is not None:
                slot["busy"] = False


def _loop() -> None:
    while True:
        time.sleep(1.0)
        now = time.time()
        due: list[str] = []
        with _lock:
            for pid, slot in _enabled.items():
                if slot.get("busy"):
                    continue
                if now - float(slot.get("last", 0) or 0) >= INTERVAL:
                    due.append(pid)
        for pid in due:
            threading.Thread(target=analyze, args=(pid,), daemon=True).start()


def _ensure_loop() -> None:
    global _loop_thread
    with _lock:
        if _loop_thread is not None and _loop_thread.is_alive():
            return
        _loop_thread = threading.Thread(target=_loop, daemon=True, name="deer-vision")
        _loop_thread.start()


def set_model(pid: str, enabled: bool) -> dict[str, Any]:
    meta = llm.PROVIDERS.get(pid)
    if not meta or meta.get("kind") not in ("llm", "custom"):
        return {"ok": False, "error": "这个模型不参与画面解析"}
    name = meta.get("name", pid)

    if not enabled:
        with _lock:
            existed = _enabled.pop(pid, None) is not None
        if existed:
            _push_event("info", f"{name} 已关闭视频解析")
        return {"ok": True, "enabled": enabled_models()}

    try:
        item = next((m for m in llm.chat_models() if m["id"] == pid), None)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"模型状态检查失败：{exc}"}
    if item and not item.get("available"):
        return {"ok": False, "error": item.get("warning") or "模型暂不可用，请先在模型设置里配置"}

    with _lock:
        _enabled.setdefault(pid, {"last": 0.0, "fails": 0, "busy": False})
    _ensure_loop()
    way = "看图 + 识别数据" if vision_capable(pid) else "识别数据"
    _push_event("info", f"{name} 已启用视频解析（{way}，每 {INTERVAL} 秒）")
    # 没有端侧模型就无法确认"画面里有没有鹿"，解析会一直跳过，先提醒一句
    w = _worker()
    models = (w.status().get("models") if w is not None else None) or {}
    if not (models.get("deer-vision-behavior") or models.get("deer-vision-track")):
        _push_event("info", "还没启用端侧视觉模型：等它在画面上确认到鹿，解析才会出结果")

    def _first():
        time.sleep(1.2)          # 给摄像头首帧/模型加载留一点时间
        analyze(pid)

    threading.Thread(target=_first, daemon=True).start()
    return {"ok": True, "enabled": enabled_models(), "vision": vision_capable(pid)}


def results_since(since_id: int = 0) -> list[dict[str, Any]]:
    with _lock:
        return [r for r in _results if int(r.get("id", 0)) > int(since_id or 0)]


def status() -> dict[str, Any]:
    with _lock:
        enabled = {pid: {"last": round(time.time() - float(s.get("last", 0) or 0), 1),
                         "busy": bool(s.get("busy")), "fails": int(s.get("fails", 0))}
                   for pid, s in _enabled.items()}
        return {
            "enabled": list(_enabled.keys()),
            "detail": enabled,
            "interval": INTERVAL,
            "vision": {pid: vision_capable(pid) for pid in llm.PROVIDERS
                       if llm.PROVIDERS[pid].get("kind") in ("llm", "custom")},
        }
