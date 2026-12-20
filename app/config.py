# -*- coding: utf-8 -*-
"""集中配置：开发工程与免安装交付包共用，所有路径相对 ROOT，不硬编码任何绝对路径。

开发时 ROOT = 演示页面/（由 config.py 所在目录推断）；
交付包内由 启动演示.bat 设置 DEER_DEMO_ROOT 指向包根目录。
"""
from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _guess_root() -> Path:
    """定位包根目录：优先环境变量，其次「本目录或其上一级含 models/」的那一个。

    这样无论用 bat 启动、还是手敲 `runtime\\python.exe app\\app.py`，都能找到
    models / 素材 / cache，不会莫名其妙报「模型缺失」。
    """
    env = os.environ.get("DEER_DEMO_ROOT")
    if env:
        return Path(env).resolve()
    for cand in (HERE, HERE.parent):
        if (cand / "models").is_dir():
            return cand.resolve()
    return HERE.resolve()


ROOT = _guess_root()

# 应用标识
APP_NAME = "鹿眸智牧"
APP_VERSION = "2.2"

# 目录
MODELS_DIR = ROOT / "models"
ASSETS_DIR = ROOT / "素材"
CACHE_DIR = ROOT / "cache"
STATIC_DIR = HERE / "static"


def _guess_kb_dir() -> Path:
    """知识库目录：包根 / app / app 上一级都找一遍，避免改目录后读不到。"""
    for cand in (ROOT / "知识库", HERE.parent / "知识库", HERE / "知识库"):
        if cand.is_dir():
            return cand.resolve()
    return ROOT / "知识库"


KB_DIR = _guess_kb_dir()
KB_TOP_K = 3

# 推理
IMGSZ = 640
DEFAULT_CONF = 0.35
IOU_THRESHOLD = 0.45
MAX_DET = 100
DEFAULT_MAPPING = {"0": "采食 eating", "1": "饮水 drinking"}
# 预推理缓存用更低阈值落盘，页面调阈值时无需重跑模型
CACHE_CONF = 0.05

# 渲染与传输
JPEG_WIDTH = 1280
JPEG_QUALITY = 82
FRAME_LRU_SIZE = 90
TRAIL_LEN = 120
TRAIL_COLORS = [
    (31, 209, 161), (245, 185, 66), (56, 189, 248),
    (239, 68, 68), (167, 139, 250), (34, 197, 94),
    (251, 146, 60), (236, 72, 153),
]

# 服务
HOST = "127.0.0.1"
PORT = int(os.environ.get("DEER_DEMO_PORT", "8765"))

# 素材分组：素材/<组名>/*.mp4 对应 models/<组名>.onnx
GROUPS = {"行为": "行为识别", "轨迹": "轨迹跟踪"}
GROUP_ORDER = ("行为", "轨迹")

# 运行时（仅用于页面状态展示）
RUNTIME_LABEL = "ONNX Runtime · CPU"


def cache_file(video_id: str) -> Path:
    """video_id -> 缓存文件（把 '/' 换成 '__' 避免子目录穿越）。"""
    return CACHE_DIR / (video_id.replace("/", "__").replace("\\", "__") + ".json")


def ensure_dirs() -> None:
    """确保运行期可写目录存在（只读素材目录不会被写入）。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
