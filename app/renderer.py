# -*- coding: utf-8 -*-
"""叠加渲染：检测框、中文标签、置信度、跟踪 ID 与拖尾，输出 JPEG。

同一帧的 /api/frame 与 /api/result 共用 LRU，避免重复解码与绘制。
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import Any

import cv2
import numpy as np

import config
import engine

_lru: OrderedDict[tuple, tuple[bytes, dict]] = OrderedDict()
_lock = threading.Lock()

_FONT_PATHS = [
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyh.ttc"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyhbd.ttc"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "simhei.ttf"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "simsun.ttc"),
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
]
_font_cache: dict[int, Any] = {"obj": None, "ok": False, "checked": False}


def _pil_font(size: int):
    """Windows 系统自带中文字体；缺失时标签降级为英文，避免方块乱码。"""
    if not _font_cache["checked"]:
        try:
            from PIL import ImageFont
            for path in _FONT_PATHS:
                if os.path.isfile(path):
                    _font_cache["obj"] = path
                    _font_cache["ok"] = True
                    break
        except Exception:  # noqa: BLE001
            pass
        _font_cache["checked"] = True
    if not _font_cache["ok"]:
        return None
    from PIL import ImageFont
    try:
        return ImageFont.truetype(_font_cache["obj"], size)
    except Exception:  # noqa: BLE001
        return None


def _ascii(label: str) -> str:
    """中文标签降级为 ASCII（仅当系统字体不可用时）。"""
    mapping = [("采食", "eating"), ("饮水", "drinking"), ("梅花鹿", "deer")]
    out = label
    for zh, en in mapping:
        out = out.replace(zh, en)
    return "".join(ch if ord(ch) < 128 else " " for ch in out).strip()


def _color_for(track_id: int, cls: int, group: str):
    if group == "行为":
        return config.TRAIL_COLORS[0] if cls == 0 else config.TRAIL_COLORS[1]
    return config.TRAIL_COLORS[track_id % len(config.TRAIL_COLORS)]


def _draw(frame: np.ndarray, result: dict) -> np.ndarray:
    h, w = frame.shape[:2]
    scale = config.JPEG_WIDTH / max(w, 1)
    out_h = max(1, round(h * scale))
    small = cv2.resize(frame, (config.JPEG_WIDTH, out_h), interpolation=cv2.INTER_AREA)
    s = float(scale)
    group = result["group"]

    # 拖尾只属于轨迹跟踪视频；行为识别视频只呈现采食/饮水检测框
    if group == "轨迹":
        for tid, points in result.get("trails", {}).items():
            if len(points) < 2:
                continue
            color = config.TRAIL_COLORS[int(tid) % len(config.TRAIL_COLORS)]
            pts = np.array([[int(x * s), int(y * s)] for x, y in points], dtype=np.int32)
            for i in range(1, len(pts)):
                alpha = i / len(pts)
                c = tuple(int(v * (0.35 + 0.65 * alpha)) for v in color)
                cv2.line(small, tuple(pts[i - 1]), tuple(pts[i]), c, max(1, int(2 * s) + 1),
                         cv2.LINE_AA)
            cv2.circle(small, tuple(pts[-1]), max(3, int(5 * s)), color, -1, cv2.LINE_AA)

    font = _pil_font(max(16, int(22 * min(1.0, 1280 / max(w, 1)) + 8)))
    if font is None:
        font = _pil_font(22)
    use_pil = font is not None
    if use_pil:
        from PIL import Image, ImageDraw
        pil = Image.fromarray(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
        draw = ImageDraw.Draw(pil)

    font_h = 26 if use_pil else 18
    label_rects: list[tuple[int, int, int, int]] = []
    for d in result["detections"]:
        x1, y1, x2, y2 = [int(v * s) for v in d["bbox"]]
        color = _color_for(d["track_id"], d["cls"], group)
        cv2.rectangle(small, (x1, y1), (x2, y2), color, 2, cv2.LINE_AA)
        label = d["label"] if use_pil else _ascii(d["label"])
        text = f"{label} {d['conf']:.2f}"
        if group == "轨迹":
            text = f"id:{d['track_id']} {text}"
        tw = (int(draw.textlength(text, font=font)) + 14 if use_pil
              else len(text) * 11 + 10)
        tw = min(tw, max(small.shape[1] - x1, 20))
        ty = max(2, y1 - font_h - 4)
        if group == "行为":
            # 相邻采食/饮水框标签容易互相遮挡，逐个向下错位避让
            for _ in range(8):
                cand = (x1, ty, x1 + tw, ty + font_h + 6)
                overlap = any(cand[0] < b[2] and cand[2] > b[0]
                              and cand[1] < b[3] and cand[3] > b[1] for b in label_rects)
                if not overlap:
                    break
                ty += font_h + 8
            label_rects.append((x1, ty, x1 + tw, ty + font_h + 6))
        if use_pil:
            draw.rectangle([x1, ty, min(x1 + tw, small.shape[1]), ty + font_h + 6], fill=color)
            draw.text((x1 + 7, ty + 2), text, font=font, fill=(12, 18, 30))
        else:
            cv2.rectangle(small, (x1, ty), (x1 + tw, ty + font_h), color, -1)
            cv2.putText(small, text, (x1 + 5, ty + 17), cv2.FONT_HERSHEY_SIMPLEX,
                        0.55, (12, 18, 30), 1, cv2.LINE_AA)

    if use_pil:
        small = cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)
    return small


def _encode(small: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".jpg", small,
                           [int(cv2.IMWRITE_JPEG_QUALITY), config.JPEG_QUALITY])
    if not ok:
        raise RuntimeError("JPEG 编码失败")
    return buf.tobytes()


def _placeholder(item: dict, result: dict) -> np.ndarray:
    w = min(config.JPEG_WIDTH, 1280)
    h = round(w * item["height"] / max(item["width"], 1))
    img = np.full((h, w, 3), (17, 27, 46), dtype=np.uint8)
    cv2.putText(img, "waiting for frames...", (40, h // 2),
                cv2.FONT_HERSHEY_SIMPLEX, 1.0, (159, 176, 200), 2, cv2.LINE_AA)
    return img


def render_pair(item: dict, idx: int, conf: float, map0: str, map1: str) -> tuple[bytes, dict]:
    key = (item["id"], idx, round(conf, 3), map0, map1)
    with _lock:
        hit = _lru.get(key)
        if hit is not None:
            _lru.move_to_end(key)
            return hit

    result = engine.frame_result(item, idx, conf, map0, map1)
    frame = engine.get_raw_frame(item, idx)
    if frame is None:
        small = _placeholder(item, result)
    else:
        small = _draw(frame, result)
    jpeg = _encode(small)

    with _lock:
        _lru[key] = (jpeg, result)
        _lru.move_to_end(key)
        while len(_lru) > config.FRAME_LRU_SIZE:
            _lru.popitem(last=False)
    return jpeg, result


def clear_cache() -> None:
    with _lock:
        _lru.clear()
