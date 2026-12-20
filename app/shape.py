# -*- coding: utf-8 -*-
"""鹿的形状判定：在"颜色像鹿"之外，再看轮廓像不像一只鹿。

为什么还要看形状
----------------
毛色判据能挡住灰墙、青桌面，但挡不住"同样棕黄色、形状是死板方块"的东西：
木桌面、牛皮纸箱、暖色踢脚线、穿土黄色外套的人。它们的框内棕黄像素占比
一样能到 20% 以上，于是照样被当成鹿。而梅花鹿的轮廓有明显特征：四条细腿、
躯干在上、头部前伸，属于"下窄上宽、边缘凹凸"的形状。

这里用纯 OpenCV 的几何启发式打分（零额外模型、单框 <1ms）：

    1. 长宽比 aspect：鹿侧身站立 0.6~2.4；太瘦（人/柱子/瓶子）、太扁（桌面边缘/横幅）都不像
    2. 凸包实心度 solidity：鹿有腿有头，轮廓凹口多，典型 0.5~0.9；方块、纸箱接近 1
    3. 紧致框填充率 fill：同上，矩形物体接近 1，鹿只占 0.3~0.8
    4. 腿部比例 leg：框下部前景宽度明显窄于中部 → 像四条腿

四项加权成 0~1 的形状分。分数低于阈值（默认 0.45）就判定"这框里不是鹿"。
框太小 / 前景分割不可靠时返回中性分 0.55，不额外否决，交给颜色和置信度去判。

环境变量
--------
DEER_SHAPE_ON=0 关闭形状判定；DEER_SHAPE_MIN 调整阈值；DEER_SHAPE_STRONG_MIN
调整"高置信度大目标"的放宽阈值。
"""
from __future__ import annotations

import os
from typing import Any

import cv2
import numpy as np

_WORK_MAX = 96          # 统一缩到最长边 96px 再算，单框开销恒定
_MIN_SIDE = 24          # 框太小时形状特征不可靠


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _band(v: float, lo: float, hi: float, soft: float) -> float:
    """区间内给 1 分，越界后按 soft 线性衰减到 0。"""
    if lo <= v <= hi:
        return 1.0
    if v < lo:
        return _clamp(1.0 - (lo - v) / max(soft, 1e-6))
    return _clamp(1.0 - (v - hi) / max(soft, 1e-6))


def _foreground(bgr: np.ndarray) -> np.ndarray:
    """把框里的"主体"抠出来：以四边像素的中位色当背景，颜色差得远的就是前景。"""
    h, w = bgr.shape[:2]
    border = np.concatenate([bgr[0, :], bgr[h - 1, :], bgr[:, 0], bgr[:, w - 1]], axis=0)
    bg = np.median(border.reshape(-1, 3), axis=0)
    diff = np.linalg.norm(bgr.astype(np.float32) - bg.reshape(1, 1, 3), axis=2)
    # 阈值跟着画面自身的对比度走，暗光/逆光时不至于全白或全黑
    thr = max(26.0, float(np.percentile(diff, 65)))
    mask = (diff > thr).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    return mask


def _largest_contour(mask: np.ndarray):
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    return max(cnts, key=cv2.contourArea)


def score(roi_bgr) -> dict[str, Any]:
    """给框内目标打一个"像不像鹿"的形状分（0~1，越高越像）。"""
    neutral = {"score": 0.55, "aspect": 0.0, "solidity": 0.0,
               "fill": 0.0, "leg": 0.0, "reliable": False}
    if roi_bgr is None or getattr(roi_bgr, "size", 0) == 0:
        return neutral
    h, w = roi_bgr.shape[:2]
    if h < 8 or w < 8:
        return neutral

    # 统一缩放，保证不同分辨率下单框耗时一致
    scale = _WORK_MAX / float(max(h, w))
    if scale < 1.0:
        small = cv2.resize(roi_bgr, (max(8, int(w * scale)), max(8, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
    else:
        small = roi_bgr
    if min(small.shape[:2]) < _MIN_SIDE // 2:
        return neutral

    mask = _foreground(small)
    fg_ratio = float((mask > 0).mean())
    gray_std = float(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).std())

    # 框里几乎整块都是同一个物体：纯色纸箱、木桌面、墙面、贴满镜头的手机屏，
    # 形状上就是个矩形，直接判低分
    if fg_ratio > 0.90:
        return {**neutral, "score": 0.15, "reliable": True}

    contour = _largest_contour(mask)
    if contour is None:
        # 框内没有可分离的主体：颜色方差极低说明是整块纯色（桌面/纸箱边缘），
        # 否则多半是目标与背景贴色导致分割失败，给中性分交给其他门限
        if gray_std < 10.0:
            return {**neutral, "score": 0.18, "reliable": True}
        return neutral

    area = float(cv2.contourArea(contour))
    x, y, bw, bh = cv2.boundingRect(contour)
    if bw < 8 or bh < 8:
        return neutral

    fill = area / float(max(1, bw * bh))
    hull_area = float(cv2.contourArea(cv2.convexHull(contour)))
    solidity = area / max(1.0, hull_area)
    aspect = bw / float(max(1, bh))

    # 腿部特征：紧致框下部 30% 的前景宽度，相对中部 30% 变窄 → 像四条腿
    rows = mask[y:y + bh, x:x + bw].astype(np.float32) / 255.0
    profile = rows.mean(axis=1)
    mid = float(profile[int(bh * 0.30):int(bh * 0.58)].mean()) if bh > 12 else 1.0
    low = float(profile[int(bh * 0.72):int(bh * 0.99)].mean()) if bh > 12 else 1.0
    leg_ratio = low / max(1e-6, mid)

    aspect_s = _band(aspect, 0.60, 2.40, 0.55)
    # 实心度/填充率都接近 1 → 一整块矩形，明显不是鹿
    solidity_s = _band(solidity, 0.50, 0.90, 0.30) * (0.25 if solidity > 0.965 else 1.0)
    fill_s = _band(fill, 0.28, 0.80, 0.30) * (0.25 if fill > 0.92 else 1.0)
    leg_s = _clamp(1.0 - (leg_ratio - 0.55) / 0.55)   # 0.55 以下满分，1.1 以上 0 分

    total = 0.32 * aspect_s + 0.28 * solidity_s + 0.20 * fill_s + 0.20 * leg_s
    return {
        "score": round(_clamp(total), 3),
        "aspect": round(aspect, 2),
        "solidity": round(solidity, 3),
        "fill": round(fill, 3),
        "leg": round(leg_ratio, 2),
        "reliable": True,
    }


def enabled() -> bool:
    return _env_float("DEER_SHAPE_ON", 1.0) > 0


def threshold() -> float:
    return _env_float("DEER_SHAPE_MIN", 0.45)


def strong_threshold() -> float:
    """高置信度 + 大面积时的放宽阈值：背景分割失败也不至于把真鹿拒掉。"""
    return _env_float("DEER_SHAPE_STRONG_MIN", 0.30)
