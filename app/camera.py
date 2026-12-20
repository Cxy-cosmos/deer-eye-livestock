# -*- coding: utf-8 -*-
"""摄像头实时推理模块：采集线程 + ONNX 实时推理 + HUD 叠加 + MJPEG 推流。

设计要点
--------
1. 单一采集线程持有 VideoCapture，避免多线程争抢设备句柄；
2. 采集与推理解耦：画面按摄像头帧率刷新，推理按固定间隔（默认每 2 帧）执行，
   保证大屏画面不卡顿，同时 HUD 上能看到真实推理延迟；
3. 复用 engine 已加载的「行为.onnx」会话与 SimpleTracker，不重复加载权重；
4. 无摄像头 / 打开失败时自动降级为「素材兜底」模式（循环播放素材视频），
   保证现场演示永远不会黑屏，并在状态里如实标注数据来源。
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import cv2
import numpy as np

import config
import notify
import postprocess
import presence
import tracker as tracker_mod

# ---------------------------------------------------------------- 全局状态
_lock = threading.Lock()
_worker: "CameraWorker | None" = None

# 兜底素材：3 段素材轮流播放（行为 2 段 + 轨迹 1 段），都可在演示流里看到
def _list_fallback_videos() -> list[Path]:
    if not config.ASSETS_DIR.exists():
        return []
    return sorted(p for p in config.ASSETS_DIR.rglob("*.mp4"))


_FALLBACK_VIDEOS: list[Path] = _list_fallback_videos()

CLASSES = {0: "采食 eating", 1: "饮水 drinking"}
COLORS = {0: (31, 209, 161), 1: (245, 185, 66)}   # BGR：玉绿 / 鹿金
TRACK_COLORS = [(240, 200, 90), (110, 200, 240), (150, 160, 240), (120, 220, 180), (200, 150, 240)]

# 端侧视觉模型 id（与模型矩阵卡片一致）
MODEL_BEHAVIOR = "deer-vision-behavior"
MODEL_TRACK = "deer-vision-track"
VISION_MODELS = (MODEL_BEHAVIOR, MODEL_TRACK)


_NAMES_CACHE: list[str] | None = None


def _decode(raw: bytes) -> str:
    """PowerShell 输出在中文 Windows 是 GBK，英文系统是 ANSI；逐种试，别让解码把功能拖垮。"""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _camera_names() -> list[str]:
    """一次性读取 Windows 摄像头友好名（失败返回空列表，不影响主流程）。"""
    global _NAMES_CACHE
    if _NAMES_CACHE is not None:
        return _NAMES_CACHE
    try:
        ps = (
            "Get-PnpDevice -Class Camera -ErrorAction SilentlyContinue | "
            "Where-Object {$_.Status -eq 'OK'} | "
            "Select-Object -ExpandProperty FriendlyName"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        names = [ln.strip() for ln in _decode(out.stdout or b"").splitlines() if ln.strip()]
        _NAMES_CACHE = names
        return names
    except Exception:
        _NAMES_CACHE = []
        return []


class CameraWorker:
    """摄像头采集 + 实时推理工作线程。"""

    def __init__(self, index: int | None = None, allow_fallback: bool = True) -> None:
        self.prefer_index = index
        self.allow_fallback = allow_fallback

        self.cap: cv2.VideoCapture | None = None
        self.index = -1
        self.running = False
        self.thread: threading.Thread | None = None
        self.started_at = time.time()

        self.mode = "stopped"        # camera | demo | stopped
        self.requested_mode = ""     # 人工切换目标（camera | demo）
        self.source = ""
        self.device_name = ""
        self.width = 0
        self.height = 0
        self.error = ""
        self.camera_ok = False       # 是否成功打开过真实摄像头（切演示流后仍保留）

        # 输出
        self.latest_jpeg: bytes | None = None
        self.latest_clean_jpeg: bytes | None = None   # 未叠加框的干净帧，供大模型看图
        self.latest_result: dict[str, Any] = {}
        self.events: deque = deque(maxlen=40)   # 最近事件（供大屏滚动）

        # 模型矩阵：默认全部不启用；选择后才加载/运行
        self.models: dict[str, bool] = {m: False for m in VISION_MODELS}
        self._trails: dict[int, deque] = {}

        # 演示流：3 段素材轮流放；也支持手动指定
        self.demo_index = -1
        self.demo_name = ""
        self._pending_demo: int | None = None

        # 指标
        self.read_fps = 0.0
        self.proc_fps = 0.0
        self.infer_ms = 0.0
        self.brightness = 0.0
        self.frame_count = 0
        self.objects = 0
        self.active = 0
        self.eat_sec = 0.0
        self.drink_sec = 0.0
        self._behavior_notified: set[str] = set()   # 本次会话已推过钉钉的行为
        self._track_notified = False                # 本次会话是否已推过轨迹
        self._last_tick = 0.0
        self._last_beat = 0.0
        self._last_state: tuple[int, int] = (-1, -1)

        # 推理
        self.infer_every = max(1, int(os.environ.get("DEER_INFER_EVERY", "2")))
        self.conf = float(os.environ.get("DEER_CAM_CONF", str(config.DEFAULT_CONF)))
        self._sess = None
        self._input = ""
        self._sess_track = None
        self._input_track = ""
        self.infer_behavior_ms = 0.0
        self.infer_track_ms = 0.0
        self._trk = tracker_mod.SimpleTracker()

        # 鹿在场判定：只有确认画面里真有鹿，才计目标、发事件、推钉钉
        # 单类检测器会把桌面杂物误判成鹿，不拦一道就会出现"没鹿也报警"
        self._presence = presence.PresenceGate()
        self._confirmed_boxes: list[tuple] = []   # 已确认的框（渲染时区分灰框）

    # ------------------------------------------------------------ 生命周期
    def start(self) -> dict[str, Any]:
        if self.running:
            return self.status()
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True, name="deer-camera")
        self.thread.start()
        # 等首帧就绪，最多 9 秒（要逐路试拍，跳过只吐黑帧的虚拟摄像头）
        deadline = time.time() + 9
        while time.time() < deadline and self.latest_jpeg is None and not self.error:
            time.sleep(0.1)
        return self.status()

    def stop(self) -> None:
        self.running = False
        t = self.thread
        if t is not None:
            t.join(timeout=3)
        self.thread = None
        self.mode = "stopped"

    def _open_camera(self) -> bool:
        """枚举可用索引；优先用户指定。成功返回 True。

        摄像头在频繁释放/重开后，Windows 驱动需要一点时间交还句柄，
        因此这里做两次尝试，中间短暂等待。
        """
        for attempt in range(2):
            if self._try_open_camera():
                return True
            if attempt == 0:
                time.sleep(0.9)
        return False

    def _adopt(self, idx: int, cap: "cv2.VideoCapture", frame, width: int, height: int,
               light: float) -> None:
        self.cap = cap
        self.index = idx
        self.width = width or frame.shape[1]
        self.height = height or frame.shape[0]
        names = _camera_names()
        self.device_name = names[idx] if 0 <= idx < len(names) else f"USB 摄像头 #{idx}"
        self.mode = "camera"
        self.source = f"camera:{idx}"
        self.camera_ok = True
        self.error = ""
        self.brightness = round(float(light), 1)
        print(f"[live] 摄像头选中 index={idx} · {self.device_name} · "
              f"{self.width}x{self.height} · 亮度 {light:.0f}", flush=True)

    def _try_open_camera(self) -> bool:
        """枚举可用索引；优先用户指定。

        重要：部分机器上 index 0 是虚拟摄像头/被禁用的设备，能打开但只吐黑帧，
        所以不能"能打开就用"。这里逐路试拍一帧，取第一路有真实画面的；
        全黑时才退回第一路，交给上层提示"亮度过低"。
        """
        candidates: list[int] = []
        if self.prefer_index is not None and self.prefer_index >= 0:
            candidates.append(self.prefer_index)
        candidates += [i for i in range(4) if i not in candidates]

        dark: tuple | None = None   # (light, idx, cap, frame, w, h)
        for idx in candidates:
            cap = cv2.VideoCapture(idx)
            if not cap.isOpened():
                cap.release()
                continue
            # 尝试 720p，失败自动回退设备默认
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            ok, frame = cap.read()
            if not ok or frame is None:
                cap.release()
                continue
            try:
                light = float(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).mean())
            except Exception:
                light = 0.0
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or frame.shape[1]
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or frame.shape[0]

            if light >= 12.0:                      # 有真实画面，直接采用
                if dark is not None:
                    dark[2].release()
                self._adopt(idx, cap, frame, w, h, light)
                return True

            # 黑帧：先留着当兜底，继续试下一路
            if dark is None:
                dark = (light, idx, cap, frame, w, h)
            else:
                cap.release()

        if dark is not None:
            light, idx, cap, frame, w, h = dark
            self._adopt(idx, cap, frame, w, h, light)
            self.error = "摄像头只返回黑帧（可能是虚拟设备或被遮挡）"
            return True
        return False

    def _open_fallback(self, index: int | None = None) -> bool:
        """打开演示素材；index 为空时自动切到下一段（3 段循环）。"""
        if not self.allow_fallback or not _FALLBACK_VIDEOS:
            return False
        try:
            if self.cap is not None:
                self.cap.release()
        except Exception:
            pass
        total = len(_FALLBACK_VIDEOS)
        if index is None:
            index = (self.demo_index + 1) % total
        path = _FALLBACK_VIDEOS[index % total]
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            cap.release()
            return False
        self.cap = cap
        self.index = -1
        self.width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 2880
        self.height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1620
        self.demo_index = index % total
        self.demo_name = path.stem
        # 换段素材：清掉上一段的跟踪状态，避免轨迹 ID/拖尾跳帧
        self._trk = tracker_mod.SimpleTracker()
        self._trails.clear()
        self._last_state = (-1, -1)
        self._presence.reset()
        self.device_name = (f"演示素材流 · {self.demo_name}"
                            + ("（摄像头已连接）" if self.camera_ok else "（摄像头未就绪）"))
        self.mode = "demo"
        self.source = "demo:" + path.stem
        if not self.camera_ok and self.demo_index == 0:
            self._push_event("warn", "摄像头未打开，已切换素材兜底流")
        elif self.demo_index >= 0:
            self._push_event("info", f"演示流 {self.demo_index + 1}/{total} · {self.demo_name}")
        return True

    def _ensure_session(self) -> bool:
        if self._sess is not None:
            return True
        try:
            import engine
            sess, name = engine._session("行为")
            self._sess, self._input = sess, name
            return True
        except Exception as exc:
            self.error = f"行为模型加载失败：{exc}"
            return False

    def _ensure_track_session(self) -> bool:
        """轨迹.onnx：单类 deer 个体检测模型，与行为模型相互独立。"""
        if self._sess_track is not None:
            return True
        try:
            import engine
            sess, name = engine._session("轨迹")
            self._sess_track, self._input_track = sess, name
            return True
        except Exception as exc:
            self.error = f"轨迹模型加载失败：{exc}"
            return False

    # ------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        if not self._open_camera() and not self._open_fallback():
            self.error = "未找到可用摄像头，且素材兜底不可用"
            self.running = False
            self.mode = "stopped"
            self._push_event("error", self.error)
            return
        self.started_at = time.time()
        # 不预加载 ONNX：模型矩阵没选中时只出原画面，零推理开销
        self._push_event("info", f"实时链路就绪 · {self.device_name} · 模型未启用（点模型矩阵开启）")
        bdets: list[dict] = []   # 行为：采食/饮水
        tdets: list[dict] = []   # 轨迹：鹿个体
        last = time.perf_counter()
        read_count = 0
        tick_t0 = time.time()
        loop_i = 0

        while self.running:
            # 人工切换画面源：主循环内安全重开，不必重启线程
            if self.requested_mode and self.requested_mode != self.mode:
                self._switch(self.requested_mode)

            # 演示流里手动选片：只换视频，不动画面源
            if self._pending_demo is not None and self.mode == "demo":
                idx = self._pending_demo
                self._pending_demo = None
                if self._open_fallback(idx):
                    self._reset_metrics()

            ok, frame = self.cap.read() if self.cap is not None else (False, None)
            if not ok or frame is None:
                if self.mode == "demo" and self.cap is not None:
                    # 一段放完自动切下一段（3 段轮流）
                    self._open_fallback()
                    continue
                self._push_event("error", "取流中断，尝试重连…")
                self._reconnect()
                continue

            loop_i += 1
            now = time.perf_counter()
            read_count += 1

            # 亮度采样（每 20 帧一次，用于提示镜头是否被遮挡/太暗）
            if loop_i % 20 == 0:
                try:
                    self.brightness = float(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).mean())
                except Exception:
                    pass

            # ---- 推理（按间隔）：行为/轨迹两套模型各自独立加载、独立运行
            behavior_on = bool(self.models.get(MODEL_BEHAVIOR))
            track_on = bool(self.models.get(MODEL_TRACK))

            if loop_i % self.infer_every == 0:
                bms = tms = 0.0
                if behavior_on:
                    if not self._ensure_session():
                        self.models[MODEL_BEHAVIOR] = False
                        behavior_on = False
                        bdets = []
                        self._push_event("error", self.error or "行为模型加载失败，已自动关闭")
                    else:
                        t0 = time.perf_counter()
                        try:
                            blob, p = postprocess.preprocess(frame)
                            raw = self._sess.run(None, {self._input: blob})[0]
                            bdets = postprocess.decode(raw, p, self.conf, config.IOU_THRESHOLD)
                            for d in bdets:
                                d["track_id"] = 0
                            bms = (time.perf_counter() - t0) * 1000
                        except Exception as exc:
                            self.error = f"行为推理异常：{exc}"
                            bdets = []
                else:
                    bdets = []

                if track_on:
                    if not self._ensure_track_session():
                        self.models[MODEL_TRACK] = False
                        track_on = False
                        tdets = []
                        self._push_event("error", self.error or "轨迹模型加载失败，已自动关闭")
                    else:
                        t0 = time.perf_counter()
                        try:
                            blob, p = postprocess.preprocess(frame)
                            raw = self._sess_track.run(None, {self._input_track: blob})[0]
                            tdets = postprocess.decode(raw, p, self.conf, config.IOU_THRESHOLD)
                            tdets = self._trk.update(tdets)
                            tms = (time.perf_counter() - t0) * 1000
                        except Exception as exc:
                            self.error = f"轨迹推理异常：{exc}"
                            tdets = []
                else:
                    tdets = []

                self.infer_behavior_ms = bms
                self.infer_track_ms = tms
                self.infer_ms = bms + tms
                # 鹿在场判定：轨迹模型优先（单类鹿个体），没开轨迹时退回行为框
                gate_dets = tdets if track_on else (bdets if behavior_on else [])
                kept = self._presence.update(gate_dets, frame, loose=not track_on)
                self._confirmed_boxes = [
                    tuple(round(float(v), 1) for v in (d.get("bbox") or (0, 0, 0, 0)))
                    for d in kept
                ]
                self._update_metrics(bdets, tdets, kept, behavior_on, track_on)
                self._update_trails(tdets, track_on)
            else:
                # 非推理帧沿用上一帧结果；模型全关时清空画面标记
                if not behavior_on or not track_on:
                    if not behavior_on:
                        bdets = []
                    if not track_on:
                        tdets = []
                if not behavior_on and not track_on and (self.objects or self.infer_ms):
                    self.objects = 0
                    self.active = 0
                    self.infer_ms = 0.0
                    self.infer_behavior_ms = 0.0
                    self.infer_track_ms = 0.0
                    self._last_state = (-1, -1)
                    self._trails.clear()
                    self._presence.reset()
                    self._confirmed_boxes = []

            # ---- 秒表统计（按真实时间累计，摄像头帧率不稳也不失真）
            # 注意：这里不能依赖 active（关掉轨迹模型时没有 track_id），
            # 只要有对应行为的检测框就累计，否则采食/饮水时长会一直是 0。
            dt = now - last
            last = now
            if behavior_on and bdets and self._presence.present:
                has0 = any(int(d.get("cls", -1)) == 0 for d in bdets)
                has1 = any(int(d.get("cls", -1)) == 1 for d in bdets)
                if has0:
                    self.eat_sec += dt
                if has1:
                    self.drink_sec += dt

            self.frame_count += 1

            # 无行为/无鹿预警已取消：只保留“检测到采食/饮水推一次”

            # ---- 叠加 + 编码
            jpeg = self._annotate(frame, bdets, tdets)
            if jpeg is not None:
                self.latest_jpeg = jpeg
            if loop_i % 15 == 0:
                self._make_snapshot(frame)

            # ---- 帧率
            el = time.time() - tick_t0
            if el >= 1.0:
                self.read_fps = read_count / el
                self.proc_fps = self.frame_count / (time.time() - self.started_at)
                read_count = 0
                tick_t0 = time.time()

            # ---- 巡检心跳（每 25 秒一条，保证事件流不空、体现持续运行）
            if time.time() - self._last_beat >= 25:
                self._last_beat = time.time()
                tail = (f"当前 {self.objects} 目标" if self.models.get(MODEL_BEHAVIOR)
                        else "模型未启用")
                self._push_event("info", f"巡检进行中 · 已运行 {int(time.time() - self.started_at)} 秒 · {tail}")

    def _switch(self, mode: str) -> None:
        """在主循环内切换画面源（摄像头 ⇄ 演示素材），不清空线程。"""
        try:
            if self.cap is not None:
                self.cap.release()
        except Exception:
            pass
        self.cap = None
        time.sleep(0.35)
        self.eat_sec = 0.0
        self.drink_sec = 0.0
        self._confirmed_boxes = []
        self._behavior_notified.clear()
        self._track_notified = False
        self._trk = tracker_mod.SimpleTracker()
        self._trails.clear()
        self._last_state = (-1, -1)
        self._presence.reset()
        if mode == "demo":
            idx = self._pending_demo
            self._pending_demo = None
            if self._open_fallback(idx):
                if idx is not None:
                    self._reset_metrics()
                self._push_event("info", "画面切到演示素材流（用于展示检测效果）")
        else:
            if self._open_camera():
                self._push_event("info", f"画面切回实时摄像头 · {self.device_name}")
            elif self._open_fallback():
                self._push_event("warn", "摄像头不可用，已回退素材流")
            else:
                self._push_event("error", "画面源切换失败")
        self.requested_mode = ""   # 避免同一请求反复触发

    def request_source(self, mode: str) -> dict[str, Any]:
        if mode in ("camera", "demo"):
            self.requested_mode = mode
        return self.status()

    def _reconnect(self) -> None:
        try:
            if self.cap is not None:
                self.cap.release()
        except Exception:
            pass
        time.sleep(1.0)
        if not self._open_camera():
            self._open_fallback()

    def _update_metrics(self, bdets: list[dict], tdets: list[dict], kept: list[dict],
                        behavior_on: bool, track_on: bool) -> None:
        """目标数只统计"确认是鹿"的目标；没确认到鹿时一律不计、不推钉钉。"""
        confirmed = bool(self._presence.present)
        if track_on or behavior_on:
            if confirmed and kept:
                tids = {int(d.get("track_id", 0)) for d in kept if int(d.get("track_id", 0)) > 0}
                self.objects = len(kept)
                self.active = len(tids) if tids else len(kept)
            else:
                self.objects = 0
                self.active = 0
        else:
            self.objects = 0
            self.active = 0

        # 首次确认到轨迹 → 推一条钉钉（同一段/同一次启用不重复）
        if track_on and confirmed and kept and notify.enabled() and not self._track_notified:
            tids = {int(d.get("track_id", 0)) for d in kept if int(d.get("track_id", 0)) > 0}
            self._track_notified = True
            self._fire_alert("track", {
                "track_count": len(kept),
                "track_total": len(tids) or len(kept),
                "track_ids": sorted(tids)[:12],
            })

        if not behavior_on:
            self._last_state = (-1, -1)
            return
        prev = self._last_state
        # 只有"确认画面里有鹿"时，行为框才作数；否则视作没有采食/饮水
        state = (int(confirmed and any(d.get("cls") == 0 for d in bdets)),
                 int(confirmed and any(d.get("cls") == 1 for d in bdets)))
        if state != prev:
            eat_n = sum(1 for d in bdets if int(d.get("cls", -1)) == 0)
            drink_n = sum(1 for d in bdets if int(d.get("cls", -1)) == 1)
            names = []
            if state[0]:
                names.append("采食")
            if state[1]:
                names.append("饮水")
            if names:
                self._push_event("ok", f"检测到 {'/'.join(names)}（{len(bdets)} 个目标）")
            elif prev != (-1, -1):
                hint = ("画面内未确认到鹿，AI 解析与钉钉推送已暂停"
                        if not confirmed else "画面内暂无采食/饮水目标")
                self._push_event("idle", hint)
            # 检测到行为 → 钉钉只推一次（同一段/同一次启用内不重复）
            if confirmed and notify.enabled():
                if state[0] and prev[0] != 1 and "eat" not in self._behavior_notified:
                    self._behavior_notified.add("eat")
                    self._fire_alert("behavior_eat", {"behavior_count": eat_n})
                if state[1] and prev[1] != 1 and "drink" not in self._behavior_notified:
                    self._behavior_notified.add("drink")
                    self._fire_alert("behavior_drink", {"behavior_count": drink_n})
            self._last_state = state

    def _update_trails(self, dets: list[dict], track_on: bool) -> None:
        if not track_on:
            if self._trails:
                self._trails.clear()
            return
        seen = set()
        for d in dets:
            tid = int(d.get("track_id", 0))
            if tid <= 0:
                continue
            seen.add(tid)
            bbox = d.get("bbox") or [0, 0, 0, 0]
            cx = (float(bbox[0]) + float(bbox[2])) / 2
            cy = (float(bbox[1]) + float(bbox[3])) / 2
            self._trails.setdefault(tid, deque(maxlen=30)).append((cx, cy))
        for tid in list(self._trails):
            if tid not in seen:
                self._trails.pop(tid, None)

    def _fire_alert(self, kind: str, extra: dict | None = None) -> None:
        stats = self.status()
        if extra:
            stats.update(extra)
        label = {"behavior_eat": "采食", "behavior_drink": "饮水",
                 "track": "轨迹跟踪"}.get(kind, kind)

        def run() -> None:
            out = notify.send_alert(kind, stats)
            if out.get("ok"):
                prefix = "轨迹推送已发送" if kind == "track" else "行为推送已发送"
                self._push_event("ok", f"{prefix}：{label}")
            elif not out.get("skipped"):
                self._push_event("warn", f"钉钉推送未送达：{out.get('error') or '未知原因'}")

        threading.Thread(target=run, daemon=True, name="deer-notify").start()

    def _make_snapshot(self, frame: np.ndarray) -> None:
        """留一张无框干净帧，供大模型看图用（每 15 帧一次，成本可忽略）。"""
        try:
            h, w = frame.shape[:2]
            if w > 900:
                s = 900.0 / w
                frame = cv2.resize(frame, (900, int(h * s)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
            if ok:
                self.latest_clean_jpeg = buf.tobytes()
        except Exception:
            pass

    # ------------------------------------------------------------ 模型矩阵
    def set_model(self, mid: str, enabled: bool) -> dict[str, bool]:
        """按需启用/关闭端侧模型；未启用时完全不跑 ONNX。"""
        if mid not in self.models:
            return dict(self.models)
        enabled = bool(enabled)
        self.models[mid] = enabled

        # 两套模型互相独立：轨迹只跑 轨迹.onnx（鹿个体），行为只跑 行为.onnx（采食/饮水）
        if mid == MODEL_TRACK and not enabled:
            self._trk = tracker_mod.SimpleTracker()
            self._trails.clear()
        if mid == MODEL_TRACK and enabled:
            self._track_notified = False
        # 检测源变了，在场判定重新累计，避免用旧状态误推
        self._presence.reset()
        if not any(self.models.values()):
            self.objects = 0
            self.active = 0
            self.infer_ms = 0.0
            self.infer_behavior_ms = 0.0
            self.infer_track_ms = 0.0
            self._last_state = (-1, -1)
            self._idle_since = 0.0
            self._empty_since = 0.0
            self._trails.clear()

        names = {MODEL_BEHAVIOR: "行为模型", MODEL_TRACK: "轨迹模型"}
        self._push_event("info", f"{names.get(mid, mid)}已{'启用' if enabled else '关闭'}")
        if enabled and mid == MODEL_BEHAVIOR:
            self._behavior_notified.clear()   # 新一次启用，允许重新推送
            self._push_event("info", "行为模型开始逐帧推理（首次启用需加载 ONNX，约 1 秒）")
        if enabled and mid == MODEL_TRACK:
            self._push_event("info", "轨迹模型开始检测鹿个体并分配 ID（首次启用需加载 ONNX，约 1 秒）")
        return dict(self.models)

    def push_event(self, kind: str, text: str) -> None:
        self._push_event(kind, text)

    # ------------------------------------------------------------ 演示流选片
    def _reset_metrics(self) -> None:
        """手动切视频时清掉本段统计，看饮水片段能从 0 开始。"""
        self.eat_sec = 0.0
        self.drink_sec = 0.0
        self._behavior_notified.clear()
        self._track_notified = False
        self._trk = tracker_mod.SimpleTracker()
        self._trails.clear()
        self._last_state = (-1, -1)
        self._presence.reset()

    def select_demo(self, index: int) -> dict[str, Any]:
        """手动指定播放第几段演示视频（0 起）。"""
        if not _FALLBACK_VIDEOS:
            return self.status()
        try:
            idx = int(index)
        except (TypeError, ValueError):
            idx = 0
        idx = max(0, min(len(_FALLBACK_VIDEOS) - 1, idx))
        self._pending_demo = idx
        if self.mode != "demo":
            self.requested_mode = "demo"
        return self.status()

    def snapshot_jpeg(self) -> bytes | None:
        """给视觉分析用的当前帧：优先无框干净帧。"""
        return self.latest_clean_jpeg or self.latest_jpeg

    def _push_event(self, kind: str, text: str) -> None:
        self.events.appendleft({
            "t": round(time.time(), 2),
            "clock": time.strftime("%H:%M:%S"),
            "kind": kind,
            "text": text,
        })

    # ------------------------------------------------------------ 渲染
    def _annotate(self, frame: np.ndarray, bdets: list[dict], tdets: list[dict]) -> bytes | None:
        img = frame.copy()
        h, w = img.shape[:2]
        track_on = bool(self.models.get(MODEL_TRACK))
        behavior_on = bool(self.models.get(MODEL_BEHAVIOR))
        confirmed = set(self._confirmed_boxes)

        # 轨迹拖尾（用轨迹模型的鹿个体 ID）
        if track_on:
            for tid, pts in self._trails.items():
                if len(pts) < 2:
                    continue
                color = TRACK_COLORS[tid % len(TRACK_COLORS)]
                for i in range(1, len(pts)):
                    p1 = (int(pts[i - 1][0]), int(pts[i - 1][1]))
                    p2 = (int(pts[i][0]), int(pts[i][1]))
                    cv2.line(img, p1, p2, color, 2, cv2.LINE_AA)

        def box(d, color, label, thickness=3):
            x1, y1, x2, y2 = [int(v) for v in d.get("bbox", [0, 0, 0, 0])]
            cv2.rectangle(img, (x1, y1), (x2, y2), color, thickness, cv2.LINE_AA)
            (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
            ty = max(0, y1 - th - 12)
            cv2.rectangle(img, (x1, ty), (x1 + tw + 12, ty + th + 10), color, -1)
            cv2.putText(img, label, (x1 + 6, ty + th + 2),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (12, 18, 30), 2, cv2.LINE_AA)

        def is_confirmed(d) -> bool:
            """该框是否通过"鹿在场"门限（够大、够可信、颜色像鹿）。"""
            try:
                key = tuple(round(float(v), 1) for v in (d.get("bbox") or (0, 0, 0, 0)))
            except (TypeError, ValueError):
                return False
            return key in confirmed

        # 轨迹：鹿个体框 + ID（青蓝色，细一点，和行为框区分）
        if track_on:
            for d in tdets:
                tid = int(d.get("track_id", 0))
                if is_confirmed(d):
                    color = TRACK_COLORS[tid % len(TRACK_COLORS)] if tid > 0 else (200, 200, 200)
                    label = (f"ID{tid} · " if tid > 0 else "") + f"鹿 {float(d.get('conf', 0)):.2f}"
                    box(d, color, label, 2)
                else:  # 未确认：灰细线，只代表模型原始输出，不算"看到鹿"
                    label = "未确认 " + f"{float(d.get('conf', 0)):.2f}"
                    box(d, (150, 150, 150), label, 1)

        # 行为：采食/饮水框（玉绿 / 鹿金）
        if behavior_on:
            for d in bdets:
                cls = int(d.get("cls", 0))
                name = CLASSES.get(cls, str(cls))
                if is_confirmed(d):
                    box(d, COLORS.get(cls, (200, 200, 200)), f"{name} {float(d.get('conf', 0)):.2f}", 3)
                else:
                    box(d, (150, 150, 150), "未确认 " + f"{name} {float(d.get('conf', 0)):.2f}", 1)

        # 顶部 HUD
        bar_h = max(46, int(h * 0.055))
        overlay = img.copy()
        cv2.rectangle(overlay, (0, 0), (w, bar_h), (11, 18, 32), -1)
        cv2.addWeighted(overlay, 0.72, img, 0.28, 0, img)
        tag = ("实时摄像头" if self.mode == "camera"
               else f"演示流 {self.demo_index + 1}/{len(_FALLBACK_VIDEOS)} · {self.demo_name}")
        # 画面内 HUD 只放最必要的信息：大屏左上角已有独立状态条，
        # 这里再写长句会和它叠在一起显得脏
        if not behavior_on and not track_on:
            hud = f"{tag}  |  {self.read_fps:.0f} FPS  |  模型未启用"
        else:
            parts = []
            if behavior_on:
                parts.append(f"行为 {self.infer_behavior_ms:.0f}ms")
            if track_on:
                parts.append(f"轨迹 {self.infer_track_ms:.0f}ms")
            hud = f"{tag}  |  {self.read_fps:.0f} FPS  |  {' + '.join(parts)}  |  "
            hud += (f"目标 {self.objects} 只" if self._presence.present
                    else "未确认到鹿 · AI/推送暂停")
            if behavior_on:
                hud += f"  |  采食 {self.eat_sec:.1f}s / 饮水 {self.drink_sec:.1f}s"
        cv2.putText(img, hud, (16, int(bar_h * 0.68)),
                    cv2.FONT_HERSHEY_SIMPLEX, max(0.5, w / 2600), (31, 209, 161), 2, cv2.LINE_AA)

        # 输出降到 1280 宽，降低带宽
        if w > config.JPEG_WIDTH:
            scale = config.JPEG_WIDTH / w
            img = cv2.resize(img, (config.JPEG_WIDTH, int(h * scale)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
        return buf.tobytes() if ok else None

    # ------------------------------------------------------------ 输出
    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "mode": self.mode,
            "camera_ok": self.camera_ok,
            "source": self.source,
            "index": self.index,
            "device": self.device_name,
            "width": self.width,
            "height": self.height,
            "read_fps": round(self.read_fps, 1),
            "proc_fps": round(self.proc_fps, 1),
            "infer_ms": round(self.infer_ms, 1),
            "brightness": round(self.brightness, 1),
            "objects": self.objects,
            "active": self.active,
            # 鹿在场判定：False 时 AI 解析与钉钉推送都会自动暂停
            "deer_present": bool(self._presence.present),
            "deer_count": int(self._presence.count),
            "deer_conf": round(self._presence.best_conf, 2),
            "deer_shape": round(self._presence.best_shape, 2),
            "deer_idle_sec": round(self._presence.idle_sec(), 1),
            "eat_sec": round(self.eat_sec, 1),
            "drink_sec": round(self.drink_sec, 1),
            "frame": self.frame_count,
            "uptime": round(time.time() - self.started_at, 1),
            "error": self.error,
            "model": " + ".join(
                [n for m, n in ((MODEL_BEHAVIOR, "行为.onnx"), (MODEL_TRACK, "轨迹.onnx"))
                 if self.models.get(m)]
            ) or "未启用",
            "infer_behavior_ms": round(self.infer_behavior_ms, 1),
            "infer_track_ms": round(self.infer_track_ms, 1),
            "classes": list(CLASSES.values()),
            "infer_every": self.infer_every,
            "models": dict(self.models),
            "demo_name": self.demo_name,
            "demo_index": self.demo_index,
            "demo_total": len(_FALLBACK_VIDEOS),
            "demo_list": [
                {"index": i, "name": p.stem, "group": p.parent.name}
                for i, p in enumerate(_FALLBACK_VIDEOS)
            ],
        }

    def events_list(self) -> list[dict]:
        return list(self.events)

    def clear_events(self) -> int:
        """清空事件流（大屏点"清空"时调用），返回清掉的条数。"""
        n = len(self.events)
        self.events.clear()
        return n

    def mjpeg(self):
        """MJPEG 分块生成器；无帧时输出心跳占位，避免连接被浏览器掐断。"""
        boundary = b"--frame\r\n"
        while True:
            jpg = self.latest_jpeg
            if jpg:
                yield boundary + b"Content-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n"
            time.sleep(0.02 if jpg else 0.1)


# ---------------------------------------------------------------- 单例接口
def get_worker(index: int | None = None) -> CameraWorker:
    global _worker
    with _lock:
        if _worker is None:
            _worker = CameraWorker(index)
        return _worker


def start(index: int | None = None, allow_fallback: bool = True) -> dict[str, Any]:
    w = get_worker(index)
    w.allow_fallback = allow_fallback
    return w.start()


def stop() -> dict[str, Any]:
    with _lock:
        w = _worker
    if w is not None:
        w.stop()
        return w.status()
    return {"running": False, "mode": "stopped"}


def status() -> dict[str, Any]:
    w = _worker
    if w is None:
        return {"running": False, "mode": "stopped", "device": "", "error": "未启动"}
    return w.status()


def switch_source(mode: str) -> dict[str, Any]:
    """切换画面源：camera（实时摄像头）/ demo（演示素材流）。"""
    w = _worker
    if w is None or not w.running:
        return start(None, allow_fallback=True)
    return w.request_source(mode)
