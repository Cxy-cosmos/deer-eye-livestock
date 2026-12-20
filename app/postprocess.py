# -*- coding: utf-8 -*-
"""YOLO11 detect 输出的纯 numpy 预处理与后处理。

不依赖 torch / ultralytics / scipy，只用 numpy + opencv，供学生端 ONNX Runtime 使用。
预处理与 ultralytics 8.4.177 的 LetterBox / scale_boxes 保持逐像素一致。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

import config


@dataclass(frozen=True)
class LetterBoxParams:
    gain: float          # 缩放比例 new/old
    pad_x: float         # 水平方向半边 padding（浮点，用于坐标反算）
    pad_y: float         # 垂直方向半边 padding（浮点，用于坐标反算）
    left: int            # 实际左 padding（round 后，用于构图）
    top: int             # 实际上 padding（round 后，用于构图）
    right: int
    bottom: int
    orig_w: int
    orig_h: int


def letterbox_params(h: int, w: int, size: int = config.IMGSZ) -> LetterBoxParams:
    """复刻 ultralytics.data.augment.LetterBox.get_params(center=True)。"""
    r = min(size / h, size / w)
    new_unpad = (round(w * r), round(h * r))
    dw, dh = size - new_unpad[0], size - new_unpad[1]
    dw2, dh2 = dw / 2, dh / 2
    top, bottom = round(dh2 - 0.1), round(dh2 + 0.1)
    left, right = round(dw2 - 0.1), round(dw2 + 0.1)
    return LetterBoxParams(r, dw2, dh2, int(left), int(top), int(right), int(bottom), w, h)


def letterbox(frame_bgr: np.ndarray, p: LetterBoxParams, size: int = config.IMGSZ) -> np.ndarray:
    h, w = frame_bgr.shape[:2]
    new_unpad = (round(w * p.gain), round(h * p.gain))
    img = frame_bgr
    if (w, h) != new_unpad:
        img = cv2.resize(img, new_unpad, interpolation=cv2.INTER_LINEAR)
    return cv2.copyMakeBorder(
        img, p.top, p.bottom, p.left, p.right,
        cv2.BORDER_CONSTANT, value=(114, 114, 114),
    )


def preprocess(frame_bgr: np.ndarray) -> tuple[np.ndarray, LetterBoxParams]:
    """BGR 原帧 -> ONNX 输入张量 (1,3,640,640) float32 /255 + 反算参数。"""
    h, w = frame_bgr.shape[:2]
    p = letterbox_params(h, w)
    img = letterbox(frame_bgr, p)
    img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    blob = np.ascontiguousarray(img.transpose(2, 0, 1)[None], dtype=np.float32) / 255.0
    return blob, p


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thres: float) -> list[int]:
    """纯 numpy 单类 NMS。"""
    if boxes.size == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size and len(keep) < config.MAX_DET:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter
        iou = inter / np.maximum(union, 1e-9)
        order = rest[iou <= iou_thres]
    return keep


def decode(
    output0: np.ndarray,
    p: LetterBoxParams,
    conf_thres: float = config.DEFAULT_CONF,
    iou_thres: float = config.IOU_THRESHOLD,
    max_det: int | None = None,
) -> list[dict[str, Any]]:
    """把 [1, 4+nc, 8400] 解码为原图坐标下的检测结果。

    返回 [{cls:int, conf:float, bbox:[x1,y1,x2,y2]}...]，按 conf 降序。
    """
    pred = np.asarray(output0, dtype=np.float32)
    if pred.ndim == 3:
        pred = pred[0]
    pred = pred.T                       # (8400, 4+nc)
    if pred.shape[1] < 5:
        return []
    coords, cls_scores = pred[:, :4], pred[:, 4:]
    cls_ids = cls_scores.argmax(axis=1)
    confs = cls_scores[np.arange(cls_scores.shape[0]), cls_ids]
    mask = confs >= conf_thres
    if not mask.any():
        return []
    coords, cls_ids, confs = coords[mask], cls_ids[mask], confs[mask]

    cx, cy, bw, bh = coords[:, 0], coords[:, 1], coords[:, 2], coords[:, 3]
    x1 = (cx - bw / 2 - p.pad_x) / p.gain
    y1 = (cy - bh / 2 - p.pad_y) / p.gain
    x2 = (cx + bw / 2 - p.pad_x) / p.gain
    y2 = (cy + bh / 2 - p.pad_y) / p.gain
    boxes = np.stack([x1, y1, x2, y2], axis=1)
    boxes[:, [0, 2]] = boxes[:, [0, 2]].clip(0, p.orig_w - 1)
    boxes[:, [1, 3]] = boxes[:, [1, 3]].clip(0, p.orig_h - 1)

    kept: list[dict[str, Any]] = []
    for c in np.unique(cls_ids):
        sel = np.flatnonzero(cls_ids == c)
        for j in _nms(boxes[sel], confs[sel], iou_thres):
            idx = int(sel[j])
            kept.append({
                "cls": int(c),
                "conf": round(float(confs[idx]), 4),
                "bbox": [round(float(v), 1) for v in boxes[idx]],
            })
    kept.sort(key=lambda d: d["conf"], reverse=True)
    limit = max_det if max_det is not None else config.MAX_DET
    return kept[:limit]


def iou_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """两批 xyxy 框的 IoU 矩阵，供一致性校验与轻量跟踪使用。"""
    if a.size == 0 or b.size == 0:
        return np.zeros((len(a), len(b)), dtype=np.float32)
    a, b = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    inter_x1 = np.maximum(a[:, None, 0], b[None, :, 0])
    inter_y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    inter_x2 = np.minimum(a[:, None, 2], b[None, :, 2])
    inter_y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.maximum(0, inter_x2 - inter_x1) * np.maximum(0, inter_y2 - inter_y1)
    area_a = np.maximum(0, a[:, 2] - a[:, 0]) * np.maximum(0, a[:, 3] - a[:, 1])
    area_b = np.maximum(0, b[:, 2] - b[:, 0]) * np.maximum(0, b[:, 3] - b[:, 1])
    union = area_a[:, None] + area_b[None, :] - inter
    return inter / np.maximum(union, 1e-9)
