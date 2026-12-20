# -*- coding: utf-8 -*-
"""ONNX Runtime 推理引擎：模型会话、逐帧预推理缓存、进度与统计。

学生端只依赖 numpy / opencv / onnxruntime，不 import torch 或 ultralytics。
缓存只落盘逐帧原始检测结果（不含渲染图），因此调阈值、换类别映射、seek 都无需重跑模型。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any

import cv2
import numpy as np

import config
import postprocess
import tracker as tracker_mod

_lock = threading.Lock()
_sessions: dict[str, Any] = {}
_cache_mem: dict[str, dict[str, Any]] = {}
_frame_readers: dict[str, "_FrameReader"] = {}
_reader_lock = threading.Lock()

_progress: dict[str, Any] = {
    "running": False, "video_id": "", "current": 0, "total": 0,
    "percent": 0.0, "message": "空闲", "error": "", "finished_at": 0.0,
}


def runtime_info() -> dict[str, Any]:
    models_ready = {g: (config.MODELS_DIR / f"{g}.onnx").is_file() for g in config.GROUP_ORDER}
    return {
        "provider": "CPUExecutionProvider",
        "device": config.RUNTIME_LABEL,
        "onnxruntime": _ort_version(),
        "python": sys.version.split()[0],
        "threads": _intra_threads(),
        "models_ready": models_ready,
        # 用于自测断言：学生端运行时不得加载重量级训练框架
        "torch_loaded": "torch" in sys.modules,
        "ultralytics_loaded": "ultralytics" in sys.modules,
    }


def _ort_version() -> str:
    import onnxruntime
    return onnxruntime.__version__


def _intra_threads() -> int:
    return max(1, min(8, (os.cpu_count() or 4)))


def _session(group: str):
    with _lock:
        if group in _sessions:
            return _sessions[group]
        import onnxruntime as ort
        path = config.MODELS_DIR / f"{group}.onnx"
        if not path.is_file():
            raise FileNotFoundError(f"缺少模型权重: {path}")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = _intra_threads()
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(str(path), sess_options=opts,
                                    providers=["CPUExecutionProvider"])
        name = sess.get_inputs()[0].name
        # 预热，避免首帧耗时异常
        dummy = np.zeros((1, 3, config.IMGSZ, config.IMGSZ), dtype=np.float32)
        sess.run(None, {name: dummy})
        _sessions[group] = (sess, name)
        print(f"[engine] 已加载 {group}.onnx ({config.RUNTIME_LABEL})", flush=True)
        return _sessions[group]


class _FrameReader:
    """顺序播放时复用 VideoCapture，避免每帧 seek。"""

    def __init__(self, path: str) -> None:
        self.cap = cv2.VideoCapture(path)
        self.last = -1
        self.lock = threading.Lock()

    def read(self, idx: int):
        with self.lock:
            if idx == self.last + 1:
                ok, frame = self.cap.read()
                if ok:
                    self.last = idx
                    return frame.copy()
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = self.cap.read()
            if ok:
                self.last = idx
                return frame.copy()
            return None

    def close(self) -> None:
        self.cap.release()


def get_raw_frame(item: dict, idx: int):
    with _reader_lock:
        reader = _frame_readers.get(item["id"])
        if reader is None:
            reader = _FrameReader(item["video_path"])
            _frame_readers[item["id"]] = reader
    return reader.read(idx)


def _progress_set(**kw) -> None:
    _progress.update(kw)


def start_preprocess(item: dict, force: bool = False) -> bool:
    """后台线程启动预推理；已在运行或缓存已就绪且非强制时返回 False。"""
    with _lock:
        if _progress["running"]:
            return False
        if config.cache_file(item["id"]).is_file() and not force:
            _progress_set(message="缓存已就绪，无需重新推理", percent=100.0,
                          video_id=item["id"], total=item["frames"], current=item["frames"])
            return False
        _progress_set(running=True, video_id=item["id"], current=0,
                      total=int(item["frames"]), percent=0.0,
                      message="正在现场推理…", error="", finished_at=0.0)
        _cache_mem.pop(item["id"], None)
    t = threading.Thread(target=_preprocess_worker, args=(item, force), daemon=True)
    t.start()
    return True


def progress() -> dict[str, Any]:
    with _lock:
        return dict(_progress)


def _preprocess_worker(item: dict, force: bool) -> None:
    try:
        precompute(item, force=force)
        _progress_set(running=False, percent=100.0, current=int(item["frames"]),
                      message="推理完成，缓存已更新", finished_at=time.time())
    except Exception as exc:  # noqa: BLE001
        print(f"[engine] 预推理失败 {item['id']}: {exc}", file=sys.stderr)
        _progress_set(running=False, message="推理失败", error=str(exc),
                      finished_at=time.time())


def precompute(item: dict, force: bool = False, limit: int | None = None) -> dict[str, Any]:
    """顺序逐帧真实推理并写入 JSON 缓存（同步版本，供 tools 与后台线程共用）。"""
    cache_path = config.cache_file(item["id"])
    if cache_path.is_file() and not force and limit is None:
        return {"skipped": True, "file": str(cache_path)}

    sess, input_name = _session(item["group_key"])
    trk = tracker_mod.SimpleTracker()
    trk.reset()
    cap = cv2.VideoCapture(item["video_path"])
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频: {item['video_path']}")

    total = int(item["frames"])
    if limit is not None:
        total = min(total, limit)
    frames_data: list[dict[str, Any]] = []
    elapsed_sum = 0.0
    idx = 0
    while idx < total:
        ok, frame = cap.read()
        if not ok:
            break
        try:
            t0 = time.perf_counter()
            blob, p = postprocess.preprocess(frame)
            raw = sess.run(None, {input_name: blob})[0]
            dets = postprocess.decode(raw, p, config.CACHE_CONF, config.IOU_THRESHOLD)
            tracked = trk.update(dets)
            elapsed_sum += (time.perf_counter() - t0) * 1000
            frames_data.append({
                "frame_idx": idx,
                "timestamp": round(idx / max(item["fps"], 1), 3),
                "detections": tracked,
            })
        except Exception as exc:  # 单帧失败不中断整段
            print(f"[engine] 帧 {idx} 推理失败: {exc}", file=sys.stderr)
            frames_data.append({"frame_idx": idx,
                                "timestamp": round(idx / max(item["fps"], 1), 3),
                                "detections": []})
        idx += 1
        if idx % 20 == 0 or idx == total:
            _progress_set(current=idx, total=total, percent=round(idx * 100 / max(total, 1), 1))
    cap.release()

    doc = {
        "video_id": item["id"], "group": item["group_key"],
        "fps": item["fps"], "frames": len(frames_data),
        "width": item["width"], "height": item["height"],
        "cache_conf": config.CACHE_CONF, "iou": config.IOU_THRESHOLD,
        "avg_ms": round(elapsed_sum / max(len(frames_data), 1), 2),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "data": frames_data,
    }
    config.ensure_dirs()
    tmp = cache_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, cache_path)
    with _lock:
        _cache_mem.pop(item["id"], None)
    print(f"[engine] 缓存写入 {cache_path.name}: {len(frames_data)} 帧, "
          f"平均 {doc['avg_ms']} ms/帧", flush=True)
    return {"skipped": False, "file": str(cache_path), "frames": len(frames_data),
            "avg_ms": doc["avg_ms"]}


def _load_cache(item: dict) -> dict[str, Any]:
    with _lock:
        cached = _cache_mem.get(item["id"])
    if cached is not None:
        return cached
    path = config.cache_file(item["id"])
    if not path.is_file():
        return {"data": [], "avg_ms": 0.0, "frames": 0, "missing": True}
    doc = json.loads(path.read_text(encoding="utf-8"))
    data = doc.get("data", [])
    cum0, cum1 = [0], [0]  # 采食/饮水累计出现帧数（除以帧率即画面时长）
    for f in data:
        has0 = any(d.get("cls") == 0 for d in f.get("detections", []))
        has1 = any(d.get("cls") == 1 for d in f.get("detections", []))
        cum0.append(cum0[-1] + int(has0))
        cum1.append(cum1[-1] + int(has1))
    out = {**doc, "data": data, "cum0": cum0, "cum1": cum1}
    with _lock:
        _cache_mem[item["id"]] = out
    return out


def _label(cls: int, group: str, map0: str, map1: str) -> str:
    if group != "行为":
        return "梅花鹿 deer"
    if cls == 0:
        return map0
    if cls == 1:
        return map1
    return f"类别 {cls}"


def frame_result(item: dict, idx: int, conf: float, map0: str, map1: str) -> dict[str, Any]:
    """按帧索引返回同一帧数据，供 /api/result 与 /api/frame 共享。"""
    doc = _load_cache(item)
    data = doc["data"]
    n = len(data)
    frame_idx = max(0, min(idx, max(n - 1, 0)))
    raw = data[frame_idx] if n else {"frame_idx": frame_idx, "timestamp": 0.0, "detections": []}

    dets = []
    for d in raw.get("detections", []):
        if float(d.get("conf", 0)) < conf:
            continue
        dets.append({
            "cls": int(d.get("cls", 0)),
            "conf": round(float(d.get("conf", 0)), 4),
            "bbox": [round(float(v), 1) for v in d.get("bbox", [0, 0, 0, 0])],
            "track_id": int(d.get("track_id", 0)),
            "center": [round(float(v), 1) for v in d.get("center", [0, 0])],
            "label": _label(int(d.get("cls", 0)), item["group_key"], map0, map1),
        })

    # 由最近 TRAIL_LEN 帧的缓存结果重建拖尾（缓存不重复存 trails，节省体积）
    trails: dict[str, list[list[float]]] = {}
    start = max(0, frame_idx - config.TRAIL_LEN + 1)
    for f in data[start: frame_idx + 1]:
        for d in f.get("detections", []):
            if float(d.get("conf", 0)) < conf:
                continue
            tid = str(int(d.get("track_id", 0)))
            if tid == "0":
                continue
            trails.setdefault(tid, []).append(
                [round(float(v), 1) for v in d.get("center", [0, 0])]
            )

    active = len({d["track_id"] for d in dets if d["track_id"] > 0})
    is_behavior = item["group_key"] == "行为"
    cum0 = doc.get("cum0", [0])
    cum1 = doc.get("cum1", [0])
    k = min(frame_idx + 1, len(cum0) - 1) if len(cum0) > 1 else 0
    eating_frames = cum0[k] if is_behavior else 0
    drinking_frames = cum1[k] if is_behavior else 0
    fps = float(item.get("fps") or 20.0) or 20.0
    return {
        "video_id": item["id"], "frame_idx": frame_idx,
        "timestamp": raw.get("timestamp", 0.0),
        "width": item["width"], "height": item["height"],
        "detections": dets, "trails": trails,
        "stats": {
            # 保留累计帧数（既有消费方兼容），另给出换算后的画面时长（秒）
            "eating": eating_frames,
            "drinking": drinking_frames,
            "eating_seconds": round(eating_frames / fps, 2),
            "drinking_seconds": round(drinking_frames / fps, 2),
            "fps": fps,
            "active": active,
            "objects": len(dets),
        },
        "timing": {"avg_ms": doc.get("avg_ms", 0.0), "cache_hit": True},
        "cache_ready": n > 0,
        "cached_frames": n,
        "total_frames": int(item["frames"]),
        "mapping": {"0": map0, "1": map1},
        "group": item["group_key"],
        "device": config.RUNTIME_LABEL,
    }


def meta(item: dict) -> dict[str, Any]:
    doc = _load_cache(item)
    return {
        "video_id": item["id"], "fps": item["fps"], "frames": int(item["frames"]),
        "width": item["width"], "height": item["height"],
        "cache_ready": config.cache_file(item["id"]).is_file(),
        "cached_frames": len(doc["data"]),
        "device": config.RUNTIME_LABEL,
        "avg_ms": doc.get("avg_ms", 0.0),
        "provider": "CPUExecutionProvider",
    }
