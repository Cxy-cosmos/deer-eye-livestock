# -*- coding: utf-8 -*-
"""轻量多目标跟踪器：匀速外推 + IoU 贪心匹配，纯 numpy 实现。

仅依赖 numpy，不引入 torch/scipy/lap。用于给轨迹视频分配稳定的 track_id
并维护每个 ID 的中心点历史，替代 ultralytics 的 BoTSORT（后者依赖 torch）。
注意：这是演示级近似实现，与论文 BoTSORT 指标不等价，README 中已如实说明。
"""
from __future__ import annotations

import numpy as np

import config
import postprocess


class _Track:
    __slots__ = ("tid", "bbox", "cls", "conf", "vel", "center", "hits", "missed", "age", "centers")

    def __init__(self, tid: int, det: dict, center: np.ndarray) -> None:
        self.tid = tid
        self.bbox = np.asarray(det["bbox"], dtype=np.float32)
        self.cls = int(det["cls"])
        self.conf = float(det["conf"])
        self.vel = np.zeros(4, dtype=np.float32)
        self.center = center.astype(np.float32)
        self.hits = 1
        self.missed = 0
        self.age = 0
        self.centers: list[list[float]] = [[round(float(center[0]), 1), round(float(center[1]), 1)]]

    def predict(self) -> np.ndarray:
        return self.bbox + self.vel

    def update(self, det: dict, center: np.ndarray) -> None:
        new_box = np.asarray(det["bbox"], dtype=np.float32)
        # 0.6 的位置平滑，抑制抖动；速度同样做平滑，便于短暂遮挡时外推
        self.vel = 0.6 * (new_box - self.bbox) + 0.4 * self.vel
        self.bbox = 0.6 * new_box + 0.4 * self.bbox
        self.center = 0.6 * center.astype(np.float32) + 0.4 * self.center
        self.cls = int(det["cls"])
        self.conf = float(det["conf"])
        self.hits += 1
        self.missed = 0
        self.age += 1
        self.centers.append([round(float(self.center[0]), 1), round(float(self.center[1]), 1)])
        if len(self.centers) > config.TRAIL_LEN * 2:
            del self.centers[: len(self.centers) - config.TRAIL_LEN * 2]


class SimpleTracker:
    def __init__(self, iou_thres: float = 0.30, max_missed: int = 15) -> None:
        self.iou_thres = iou_thres
        self.max_missed = max_missed
        self.reset()

    def reset(self) -> None:
        self._tracks: list[_Track] = []
        self._next_id = 1

    @staticmethod
    def _center(bbox) -> np.ndarray:
        x1, y1, x2, y2 = bbox
        return np.array([(x1 + x2) / 2, (y1 + y2) / 2], dtype=np.float32)

    def update(self, detections: list[dict]) -> list[dict]:
        """输入解码后的检测框，输出附带稳定 track_id / center 的列表。"""
        if not detections:
            for t in self._tracks:
                t.missed += 1
                t.age += 1
            self._tracks = [t for t in self._tracks if t.missed <= self.max_missed]
            return []

        det_boxes = np.asarray([d["bbox"] for d in detections], dtype=np.float32)
        pred_boxes = (np.stack([t.predict() for t in self._tracks], axis=0)
                      if self._tracks else np.zeros((0, 4), dtype=np.float32))
        ious = postprocess.iou_matrix(pred_boxes, det_boxes)

        pairs: list[tuple[int, int]] = []
        if ious.size:
            flat = np.argsort(-ious, axis=None)
            used_t, used_d = set(), set()
            for flat_idx in flat:
                ti, di = np.unravel_index(flat_idx, ious.shape)
                ti, di = int(ti), int(di)
                if ti in used_t or di in used_d:
                    continue
                if ious[ti, di] < self.iou_thres:
                    break  # 已按降序排列，后面都不达标
                used_t.add(ti)
                used_d.add(di)
                pairs.append((ti, di))

        for ti, di in pairs:
            det = detections[di]
            self._tracks[ti].update(det, self._center(det["bbox"]))

        for t in self._tracks:
            t.missed += 1
            t.age += 1
        for ti, _ in pairs:
            self._tracks[ti].missed = 0

        for di, det in enumerate(detections):
            if di in {d for _, d in pairs}:
                continue
            self._tracks.append(_Track(self._next_id, det, self._center(det["bbox"])))
            self._next_id += 1

        self._tracks = [t for t in self._tracks if t.missed <= self.max_missed]

        out: list[dict] = []
        for t in self._tracks:
            if t.hits < 1 or t.missed > 0:
                continue
            out.append({
                "cls": t.cls,
                "conf": round(t.conf, 4),
                "bbox": [round(float(v), 1) for v in t.bbox],
                "track_id": t.tid,
                "center": [round(float(t.center[0]), 1), round(float(t.center[1]), 1)],
            })
        out.sort(key=lambda d: d["track_id"])
        return out

    def trails(self) -> dict[str, list[list[float]]]:
        return {str(t.tid): list(t.centers[-config.TRAIL_LEN:]) for t in self._tracks}
