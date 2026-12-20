# -*- coding: utf-8 -*-
"""素材发现：扫描交付包/工程内的 models 与 素材，自动配对 ONNX 权重与视频。"""
from __future__ import annotations

import threading
from typing import Any

import cv2

import config


def _video_meta(path) -> dict[str, Any]:
    cap = cv2.VideoCapture(str(path))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0) or 20.0
    frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    cap.release()
    return {"fps": round(fps, 3), "frames": frames, "width": width, "height": height,
            "duration": round(frames / fps, 2) if fps else 0.0}


def scan() -> list[dict[str, Any]]:
    """返回视频清单；每个视频按所在分组匹配对应的 ONNX 权重。"""
    items: list[dict[str, Any]] = []
    for group in config.GROUP_ORDER:
        model = config.MODELS_DIR / f"{group}.onnx"
        folder = config.ASSETS_DIR / group
        if not folder.is_dir():
            continue
        for video in sorted(folder.glob("*.mp4")):
            video_id = f"{group}/{video.stem}"
            meta = _video_meta(video)
            items.append({
                "id": video_id,
                "name": video.stem,
                "group": config.GROUPS[group],
                "group_key": group,
                "model": f"models/{group}.onnx",
                "model_path": str(model),
                "video": f"素材/{group}/{video.name}",
                "video_path": str(video),
                "model_ready": model.is_file(),
                "cache_ready": config.cache_file(video_id).is_file(),
                **meta,
            })
    return items


class Manifest:
    """清单缓存，避免每个请求都重新打开三段视频。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] | None = None

    def all(self, refresh: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if self._items is None or refresh:
                self._items = scan()
            else:  # 缓存状态会随预推理变化，逐项刷新
                for it in self._items:
                    it["cache_ready"] = config.cache_file(it["id"]).is_file()
                    it["model_ready"] = (config.MODELS_DIR / f"{it['group_key']}.onnx").is_file()
            return [dict(it) for it in self._items]

    def get(self, video_id: str) -> dict[str, Any] | None:
        for it in self.all():
            if it["id"] == video_id:
                return it
        return None

    def public(self) -> list[dict[str, Any]]:
        """给前端的清单，去掉本机绝对路径。"""
        return [{k: v for k, v in it.items() if k not in ("model_path", "video_path")}
                for it in self.all()]


MANIFEST = Manifest()
