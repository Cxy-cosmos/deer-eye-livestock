# -*- coding: utf-8 -*-
"""鹿在场判定（presence gate）：只有"确认画面里真的有鹿"，才允许 AI 解析和钉钉推送。

为什么要单独判一道
------------------
端侧两个模型都是单类（梅花鹿）检测器，在桌面/宿舍/走廊这类杂乱场景里，会把键盘、
水杯、台灯、椅背误判成鹿，置信度偶尔能到 0.6。只要"有框就当有鹿"，就会出现
「画面里明明没鹿，AI 也在解读、钉钉也在推」的假提示。

这里用五道门限把这类误检挡住（数值都能用环境变量现场覆盖，不必改代码）：

    1. 置信度 ≥ conf（默认 0.45，高于检测阈值 0.35）
    2. 目标面积占画面 min_area ~ max_area（默认 0.8% ~ 92%：
       太小是噪点，占满整屏基本是误检；只开行为模型时放宽到 0.5%）
    3. 连续 need 次推理都成立（默认 3 次），单帧抖动不算
    4. 框内棕黄色像素占比 ≥ brown（默认 0.12）；置信度 ≥ strong（0.80）时门槛减半
    5. 轮廓形状像鹿（shape.py）：长宽比、凸包实心度、填充率、腿部比例加权打分，
       木桌面/纸箱/暖色墙面这类"颜色对、形状死板"的误检在这里被挡住

判定成立后进入"在场"状态；最后一次确认后还保留 grace 秒（默认 5 秒）宽限，
鹿低头采食、转身、被同伴挡一下不会立刻判成"没鹿"，避免提示开关注定抖动。

环境变量
--------
DEER_PRESENCE_CONF / DEER_PRESENCE_AREA / DEER_PRESENCE_NEED /
DEER_PRESENCE_BROWN / DEER_PRESENCE_GRACE，形状相关见 shape.py
"""
from __future__ import annotations

import os
import time
from typing import Any, Sequence

import cv2

import shape as shape_mod


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def brown_ratio(roi) -> float:
    """框内"鹿毛色"像素占比：HSV 棕/黄段 + 有一定饱和度与亮度。

    最便宜也最有效的一道判据——单类检测器会把穿深色衣服的人、灰墙面、
    青色桌面当成鹿，但这些区域棕色像素接近 0，而真鹿毛色能到 45% 以上。
    """
    if roi is None or getattr(roi, "size", 0) == 0:
        return 0.0
    try:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    except Exception:  # noqa: BLE001 —— 颜色判据失败就当没有，不影响主流程
        return 0.0
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    mask = (h >= 5) & (h <= 35) & (s >= 45) & (v >= 35)
    return float(mask.mean())


class PresenceGate:
    """维护"画面里到底有没有鹿"的状态机。"""

    def __init__(self, conf: float | None = None, min_area: float | None = None,
                 max_area: float | None = None, need: int | None = None,
                 brown: float | None = None, strong: float | None = None,
                 grace: float | None = None) -> None:
        self.conf = float(conf) if conf is not None else _env_float("DEER_PRESENCE_CONF", 0.45)
        self.min_area = float(min_area) if min_area is not None else _env_float("DEER_PRESENCE_AREA", 0.008)
        self.max_area = float(max_area) if max_area is not None else 0.92
        self.need = max(1, int(need) if need is not None else _env_int("DEER_PRESENCE_NEED", 3))
        self.brown = float(brown) if brown is not None else _env_float("DEER_PRESENCE_BROWN", 0.12)
        self.strong = float(strong) if strong is not None else 0.80
        self.grace = float(grace) if grace is not None else _env_float("DEER_PRESENCE_GRACE", 5.0)
        # 只开行为模型时的放宽阈值：行为框通常只有鹿头/嘴那么大
        # （实测素材里采食框只占画面 0.7%~0.8%，门槛必须放到 0.5% 才不漏）
        self.loose_conf = _env_float("DEER_PRESENCE_CONF_LOOSE", 0.40)
        self.loose_area = _env_float("DEER_PRESENCE_AREA_LOOSE", 0.005)
        # 形状判定（只看整只鹿的轨迹框；行为框是头部特写，形状特征不适用）
        self.shape_on = shape_mod.enabled()
        self.shape_min = shape_mod.threshold()
        self.shape_strong_min = shape_mod.strong_threshold()

        self.present = False      # 当前是否确认有鹿
        self.hits = 0             # 连续命中次数
        self.last_seen = 0.0      # 最后一次确认看到鹿的时刻
        self.count = 0            # 最近一次确认的鹿数量
        self.best_conf = 0.0
        self.best_area = 0.0
        self.best_shape = 0.0

    # ------------------------------------------------------------ 状态
    def reset(self) -> None:
        self.present = False
        self.hits = 0
        self.last_seen = 0.0
        self.count = 0
        self.best_conf = 0.0
        self.best_area = 0.0
        self.best_shape = 0.0

    def idle_sec(self, now: float | None = None) -> float:
        """距离最后一次确认看到鹿多少秒（从未见过返回 0）。"""
        if not self.last_seen:
            return 0.0
        return max(0.0, (time.time() if now is None else now) - self.last_seen)

    # ------------------------------------------------------------ 判定
    def filter(self, dets: Sequence[dict[str, Any]] | None, frame,
               loose: bool = False) -> list[dict[str, Any]]:
        """筛出"够可信、够大、颜色像鹿"的检测框。

        loose=True 用于只开了行为模型（采食/饮水）的情况：行为框通常只是
        鹿头/嘴部，面积比整只鹿小得多，门槛要跟着放宽，否则永远判"没鹿"。
        """
        if not dets or frame is None:
            return []
        conf_min = self.loose_conf if loose else self.conf
        area_min = self.loose_area if loose else self.min_area
        brown_min = self.brown * 0.6 if loose else self.brown
        h, w = frame.shape[:2]
        frame_area = float(max(1, w * h))
        kept: list[dict[str, Any]] = []
        for d in dets:
            conf = float(d.get("conf", 0) or 0)
            if conf < conf_min:
                continue
            bbox = d.get("bbox") or (0, 0, 0, 0)
            try:
                x1, y1, x2, y2 = (float(v) for v in bbox)
            except (TypeError, ValueError):
                continue
            area = max(0.0, x2 - x1) * max(0.0, y2 - y1) / frame_area
            if area < area_min or area > self.max_area:
                continue
            # 颜色始终查，只是高置信度时门槛减半（实测误检的置信度能到 0.7，
            # 只靠置信度免检仍会漏进灰墙、木桌面这类大色块）
            need_brown = brown_min * 0.5 if conf >= self.strong else brown_min
            roi = frame[max(0, int(y1)):max(0, int(y2)),
                        max(0, int(x1)):max(0, int(x2))]
            if brown_ratio(roi) < need_brown:
                continue

            # 形状：颜色对不代表是鹿，再确认轮廓像一只四足动物（不是方块/长条）
            shape_s = 1.0
            if self.shape_on and not loose:
                info = shape_mod.score(roi)
                shape_s = float(info.get("score", 0.0) or 0.0)
                limit = (self.shape_strong_min
                         if (conf >= self.strong and area >= 0.05) else self.shape_min)
                if shape_s < limit:
                    continue

            kept.append({**d, "area": round(area, 4), "shape": round(shape_s, 3)})
        return kept

    def update(self, dets: Sequence[dict[str, Any]] | None, frame,
               now: float | None = None, loose: bool = False) -> list[dict[str, Any]]:
        """喂入一帧检测结果，返回通过门限的目标；同时推进在场状态。"""
        now = time.time() if now is None else now
        kept = self.filter(dets, frame, loose=loose)

        if kept:
            self.hits += 1
            self.last_seen = now
            self.count = len(kept)
            self.best_conf = max(float(d.get("conf", 0) or 0) for d in kept)
            self.best_area = max(float(d.get("area", 0) or 0) for d in kept)
            self.best_shape = max(float(d.get("shape", 0) or 0) for d in kept)
            if self.hits >= self.need:
                self.present = True
        else:
            self.hits = 0
            if self.present and (now - self.last_seen) > self.grace:
                self.present = False
                self.count = 0
                self.best_conf = 0.0
                self.best_area = 0.0
                self.best_shape = 0.0
        return kept

    # ------------------------------------------------------------ 输出
    def snapshot(self) -> dict[str, Any]:
        return {
            "present": bool(self.present),
            "count": int(self.count),
            "conf": round(self.best_conf, 2),
            "area": round(self.best_area, 4),
            "shape": round(self.best_shape, 2),
            "idle_sec": round(self.idle_sec(), 1),
        }
