# -*- coding: utf-8 -*-
"""鹿脸唤醒哨兵：没人打开页面时，让摄像头替你看门。

为什么不能"看到框就唤醒"
------------------------
轨迹模型是单类（梅花鹿）检测器，在杂乱的桌面/宿舍场景里会把键盘、瓶子、台灯
误判成鹿，置信度能到 0.7。所以判定不能只看"有没有框"，必须四项同时成立：

    1. 置信度 ≥ conf（默认 0.62）
    2. 目标面积占画面 ≥ min_area（默认 5% —— 举到镜头前的照片/屏幕才够大）
    3. 目标中心落在画面中间区域（默认中间 78%，边角杂物不算）
    4. 连续 need 帧成立（默认 4 帧 ≈ 1.5 秒），且这段时间画面确实有变化
       （防止静止桌面上的固定误判把系统叫醒）

门槛都写在 app/sentry_config.json 里，现场用 `自测鹿脸唤醒.bat` 边举照片边看数字，
不合适就改 json，不用改代码。

工作方式
--------
- 平时 2~3 fps 低帧率看摄像头；
- 判定成立 → 先放开摄像头句柄，再拉起演示服务（先放手，服务才抢得到设备）；
- 服务活着的时候完全让位，服务一关自动回到看门状态；
- 触发记录写 app/.deer_wake.json，大屏开场白据此说"镜头里有鹿，我自己就醒了"。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from collections import deque
from pathlib import Path

import cv2

import config
import lifecycle
import postprocess

APP_DIR = Path(__file__).resolve().parent
BASE = config.ROOT
LOG_DIR = BASE / "logs"
WAKE_FILE = config.HERE / ".deer_wake.json"
STATUS_FILE = config.HERE / ".deer_sentry.json"
LOCK_FILE = config.HERE / ".deer_sentry.lock"
TUNE_FILE = config.HERE / "sentry_config.json"

TAG = "鹿脸唤醒"

# 判定默认值（可被 sentry_config.json 覆盖）
DEFAULTS = {
    "conf": 0.62,        # 置信度门槛
    "min_area": 0.03,    # 目标占画面比例门槛（3%，举到镜头前的照片实测 3~4%）
    "need": 4,           # 连续命中帧数
    "center": 0.78,      # 只认画面中间 78% 区域
    "interval": 0.4,     # 采样间隔（秒）
    "light_min": 18.0,   # 画面太暗直接跳过
    "cooldown": 20.0,    # 触发后冷却
    "motion": 0.010,     # 画面整体变化阈值（帧差均值，0~1）
    "box_motion": 0.040,  # 检测框内变化阈值：照片实测 13~29%，静止杂物 0%
    "brown": 0.25,       # 框内棕黄色像素占比：鹿毛 49~75%，人/墙/杂物 0%
    "still_area": 0.12,  # 完全静止的大目标（>12% 画面）长时间停留也认
}


def _log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "sentry.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _write_json(path: Path, data: dict) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def load_tuning() -> dict:
    tune = dict(DEFAULTS)
    cfg = _read_json(TUNE_FILE)
    for k in DEFAULTS:
        if k in cfg:
            try:
                tune[k] = type(DEFAULTS[k])(cfg[k])
            except (TypeError, ValueError):
                pass
    return tune


# ---------------------------------------------------------------- 服务探测
def _ping(url: str, timeout: float = 0.25) -> dict | None:
    try:
        req = urllib.request.Request(url.rstrip("/") + "/api/system/ping")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if data.get("app") == lifecycle.APP_TAG else None
    except Exception:  # noqa: BLE001
        return None


_svc_cache: dict = {"at": 0.0, "val": None}


def service_alive(force: bool = False) -> dict | None:
    """服务在跑就返回它的信息：此时哨兵让出摄像头（结果缓存 1 秒）。"""
    now = time.time()
    if not force and now - float(_svc_cache["at"]) < 1.0:
        return _svc_cache["val"]

    inst = None
    try:
        url = lifecycle.URL_FILE.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        url = ""
    if url:
        info = _ping(url)
        if info:
            inst = {**info, "url": url}
    if inst is None:
        lock = lifecycle.read_lock(clean=True) or {}
        port = lock.get("port")
        if port:
            info = _ping(f"http://127.0.0.1:{port}")
            if info:
                inst = {**info, "url": f"http://127.0.0.1:{port}/live"}
    if inst is None and not url:
        for p in range(8765, 8769):
            info = _ping(f"http://127.0.0.1:{p}", 0.12)
            if info:
                inst = {**info, "url": f"http://127.0.0.1:{p}/live"}
                break

    _svc_cache.update({"at": now, "val": inst})
    return inst


# ---------------------------------------------------------------- 采集与推理
def open_camera(idx: int | None) -> tuple[cv2.VideoCapture | None, int, str]:
    """逐路试拍，跳开只吐黑帧的虚拟摄像头。"""
    cands = []
    if idx is not None and idx >= 0:
        cands.append(idx)
    cands += [i for i in range(4) if i not in cands]
    dark = None
    for i in cands:
        cap = cv2.VideoCapture(i)
        if not cap.isOpened():
            cap.release()
            continue
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        ok, frame = cap.read()
        if not ok or frame is None:
            cap.release()
            continue
        try:
            light = float(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).mean())
        except Exception:  # noqa: BLE001
            light = 0.0
        size = f"{frame.shape[1]}x{frame.shape[0]} 亮度{light:.0f}"
        if light >= 12.0:
            if dark is not None:
                dark[1].release()
            return cap, i, size
        if dark is None:
            dark = (light, cap, i, size)
        else:
            cap.release()
    if dark is not None:
        return dark[1], dark[2], dark[3] + "（画面偏黑）"
    return None, -1, ""


def _brown_ratio(roi) -> float:
    """框内"鹿毛色"占比：HSV 里棕/黄段 + 有饱和度的像素。

    这是最便宜也最有效的一道判据——单类检测器会把穿深色衣服的人、青色墙面
    当成鹿，但那些区域棕色像素接近 0，而真鹿毛色能到 50% 以上。
    """
    if roi.size == 0:
        return 0.0
    try:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    except Exception:  # noqa: BLE001
        return 0.0
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    mask = (h >= 5) & (h <= 35) & (s >= 45) & (v >= 35)
    return float(mask.mean())


class Detector:
    """复用 engine 的「轨迹」会话；只看"够大、居中、够可信、颜色像鹿"的鹿。"""

    def __init__(self, conf: float, min_area: float, center: float,
                 brown_min: float = 0.25) -> None:
        self.conf = conf
        self.min_area = min_area
        self.center = center
        self.brown_min = brown_min
        self.sess = None
        self.input = ""

    def ready(self) -> bool:
        if self.sess is not None:
            return True
        try:
            import engine
            self.sess, self.input = engine._session("轨迹")
            return True
        except Exception as exc:  # noqa: BLE001
            _log(f"模型加载失败：{exc}")
            return False

    def run(self, frame) -> tuple[float, float, int, tuple, float]:
        """返回 (最高置信度, 最大面积占比, 达标目标数, 最大的那个框, 框内棕色占比)。"""
        if self.sess is None:
            return 0.0, 0.0, 0, (), 0.0
        h, w = frame.shape[:2]
        blob, p = postprocess.preprocess(frame)
        raw = self.sess.run(None, {self.input: blob})[0]
        dets = postprocess.decode(raw, p, self.conf, config.IOU_THRESHOLD)
        best_conf, best_area, n, best_box, best_brown = 0.0, 0.0, 0, (), 0.0
        half = self.center / 2.0
        for d in dets:
            x1, y1, x2, y2 = d.get("bbox", (0, 0, 0, 0))
            area = max(0.0, x2 - x1) * max(0.0, y2 - y1) / max(1.0, w * h)
            if area < self.min_area:
                continue
            cx = (x1 + x2) / 2.0 / max(1.0, w)
            cy = (y1 + y2) / 2.0 / max(1.0, h)
            if abs(cx - 0.5) > half or abs(cy - 0.5) > half:
                continue
            roi = frame[max(0, int(y1)):max(0, int(y2)), max(0, int(x1)):max(0, int(x2))]
            brown = _brown_ratio(roi)
            if brown < self.brown_min:
                continue
            n += 1
            if area > best_area:
                best_box = (x1, y1, x2, y2)
                best_brown = brown
            best_conf = max(best_conf, float(d.get("conf", 0)))
            best_area = max(best_area, area)
        return best_conf, best_area, n, best_box, best_brown


# ---------------------------------------------------------------- 触发
def fire(reason: str, conf: float, area: float, args) -> None:
    now = time.time()
    _write_json(WAKE_FILE, {
        "at": now,
        "time": time.strftime("%H:%M:%S"),
        "conf": round(conf, 3),
        "area": round(area, 4),
        "reason": reason,
        "source": args.source or "camera",
        "boot": round(lifecycle._boot_id(), 0),
    })
    _write_json(STATUS_FILE, {
        "state": "triggered", "at": now, "trigger_at": now,
        "source": args.source or "camera", "conf": round(conf, 3),
        "area": round(area, 4), "text": "看到鹿，已触发启动",
    })
    _log(f"触发：{reason} · conf={conf:.2f} · 面积 {area * 100:.1f}%")

    if args.dry_run:
        _log("dry-run：只记录，不启动服务")
        return

    # 关键顺序：先放摄像头，再拉服务，否则服务抢不到设备
    time.sleep(0.2)
    cmd = [sys.executable, str(BASE / "deer_ctl.py"), "start", "--wake"]
    if args.no_open:
        cmd.append("--no-open")
    env = dict(os.environ, DEER_DEMO_ROOT=str(BASE), PYTHONIOENCODING="utf-8")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "sentry.log", "a", encoding="utf-8") as fh:
            subprocess.Popen(cmd, cwd=str(BASE), env=env, stdout=fh, stderr=fh,
                             creationflags=0x08000000 if os.name == "nt" else 0,
                             close_fds=True)
        _log("已调用 deer_ctl.py start（等待服务接管摄像头）")
    except Exception as exc:  # noqa: BLE001
        _log(f"拉起失败：{exc}")


# ---------------------------------------------------------------- 主循环
def acquire_lock() -> bool:
    info = _read_json(LOCK_FILE)
    pid = int(info.get("pid") or 0)
    if pid and lifecycle.pid_alive(pid) and pid != os.getpid():
        _log(f"已有哨兵在跑（pid {pid}），本进程退出")
        return False
    _write_json(LOCK_FILE, {"pid": os.getpid(), "at": time.time()})
    return True


def release_lock() -> None:
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass


def _iou(a: tuple, b: tuple) -> float:
    """两个框的 IoU，用来判断"还是刚才那个目标"。"""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(1.0, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1.0, (bx2 - bx1) * (by2 - by1))
    return inter / (area_a + area_b - inter)


def main(argv: list[str] | None = None) -> int:
    tune = load_tuning()
    ap = argparse.ArgumentParser(prog="sentry", description="鹿脸唤醒哨兵")
    ap.add_argument("--index", type=int, default=None, help="摄像头索引（默认自动）")
    ap.add_argument("--conf", type=float, default=None, help=f"置信度阈值（默认 {tune['conf']}）")
    ap.add_argument("--min-area", type=float, default=None, help=f"最小面积占比（默认 {tune['min_area']}）")
    ap.add_argument("--need", type=int, default=None, help=f"连续命中帧数（默认 {tune['need']}）")
    ap.add_argument("--interval", type=float, default=None, help="采样间隔秒")
    ap.add_argument("--light-min", type=float, default=None, help="最低亮度")
    ap.add_argument("--cooldown", type=float, default=None, help="触发后冷却秒")
    ap.add_argument("--box-motion", type=float, default=None, help="框内变化阈值（自测可放宽）")
    ap.add_argument("--brown", type=float, default=None, help="框内棕色占比阈值")
    ap.add_argument("--source", default="", help="用视频文件/目录顶替摄像头（自测）")
    ap.add_argument("--dry-run", action="store_true", help="只记录触发，不启动服务")
    ap.add_argument("--no-open", action="store_true", help="启动时不打开大屏")
    ap.add_argument("--once", action="store_true", help="触发一次就退出（自测）")
    ap.add_argument("--debug", action="store_true", help="每轮打印亮度/置信度/面积（校准用）")
    args = ap.parse_args(argv)

    for k in ("conf", "min_area", "need", "interval", "light_min", "cooldown"):
        v = getattr(args, k)
        if v is None:
            setattr(args, k, tune[k])
    center = tune["center"]
    box_motion_thr = args.box_motion if args.box_motion is not None else tune["box_motion"]
    brown_thr = args.brown if args.brown is not None else tune["brown"]

    if not acquire_lock():
        return 0

    det = Detector(args.conf, args.min_area, center, brown_thr)
    if not det.ready():
        _log("缺少轨迹模型，哨兵无法工作")
        release_lock()
        return 2

    cap = None
    video = None
    cap_src = ""
    window = deque()     # 最近若干次采样：(时间, 是否命中, 是否框内变化)
    prev_gray = None
    last_fire = 0.0
    trigger_at = 0.0
    t_status = 0.0

    def put_status(force: bool = False, **kw) -> None:
        """状态文件节流写入（默认 1 秒一次）。"""
        nonlocal t_status
        now = time.time()
        if not force and now - t_status < 1.0:
            return
        t_status = now
        _write_json(STATUS_FILE, {"at": now, **kw})

    _log(f"{TAG} 启动 · pid {os.getpid()} · conf {args.conf} · 面积≥{args.min_area * 100:.0f}% · "
         f"居中 {center * 100:.0f}% · 窗口内 {args.need} 次 · 棕色≥{brown_thr * 100:.0f}% · "
         f"{'视频自测 ' + args.source if args.source else '摄像头'}")
    if TUNE_FILE.exists():
        _log(f"已读取现场阈值：{TUNE_FILE.name}")

    try:
        while True:
            # ---------- 1. 服务在跑：让出摄像头，待命
            inst = service_alive()
            if inst:
                if cap is not None:
                    cap.release()
                    cap = None
                if video is not None:
                    video.release()
                    video = None
                window.clear()
                put_status(state="standby", text="服务运行中，哨兵让位",
                           service=inst.get("url", ""))
                time.sleep(1.5)
                continue

            # ---------- 2. 准备画面源
            if cap is None and not args.source:
                cap, idx, size = open_camera(args.index)
                if cap is None:
                    put_status(force=True, state="no-camera",
                               text="未找到可用摄像头，10 秒后重试")
                    time.sleep(10)
                    continue
                cap_src = f"camera:{idx} {size}"
                _log(f"摄像头就绪 · {cap_src}")
            if video is None and args.source:
                vp = Path(args.source)
                if not vp.is_absolute():
                    vp = BASE / args.source
                if vp.is_dir():
                    found = sorted(vp.rglob("*.mp4"))
                    if not found:
                        _log(f"目录里没有视频：{vp}")
                        time.sleep(3)
                        continue
                    vp = found[0]
                video = cv2.VideoCapture(str(vp))
                if not video.isOpened():
                    _log(f"素材打开失败：{vp}")
                    video = None
                    time.sleep(3)
                    continue
                cap_src = f"file:{vp.name}"
                _log(f"自测素材就绪 · {cap_src}")

            src = cap if cap is not None else video
            ok, frame = src.read() if src is not None else (False, None)
            if not ok or frame is None:
                if video is not None:
                    video.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    continue
                _log("取帧失败，重开画面源")
                if cap is not None:
                    cap.release()
                cap = None
                time.sleep(1.0)
                continue

            # ---------- 3. 冷却
            if time.time() - last_fire < args.cooldown:
                time.sleep(args.interval)
                continue

            # 降到 640 宽再算，省 CPU
            if frame.shape[1] > 640:
                sc = 640.0 / frame.shape[1]
                frame = cv2.resize(frame, (640, int(frame.shape[0] * sc)),
                                   interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

            # ---------- 4. 亮度门限
            light = float(gray.mean())
            if light < args.light_min:
                window.clear()
                prev_gray = None
                put_status(state="watching", source=cap_src, light=round(light, 1),
                           conf=0.0, chain=0, text="画面过暗，已跳过")
                time.sleep(args.interval)
                continue

            # ---------- 5. 判定
            try:
                conf, area, n, box, brown = det.run(frame)
            except Exception as exc:  # noqa: BLE001
                _log(f"推理异常：{exc}")
                conf, area, n, box, brown = 0.0, 0.0, 0, (), 0.0

            # 框内变化量：证明"这东西是刚举到镜头前的"，静止杂物永远是 0
            box_motion = 0.0
            if box and prev_gray is not None:
                x1, y1, x2, y2 = [int(v) for v in box]
                x1, y1 = max(0, x1), max(0, y1)
                x2, y2 = min(gray.shape[1] - 1, x2), min(gray.shape[0] - 1, y2)
                if x2 - x1 > 8 and y2 - y1 > 8:
                    box_motion = float(cv2.absdiff(gray[y1:y2, x1:x2],
                                                   prev_gray[y1:y2, x1:x2]).mean()) / 255.0
            prev_gray = gray

            # 时间窗统计：举照片时框会抖动，按"最近 2.5 秒内命中几次"算更稳
            now_ts = time.time()
            if n > 0 and box:
                window.append((now_ts, 1, 1 if box_motion >= box_motion_thr else 0))
            else:
                window.append((now_ts, 0, 0))
            keep = max(2.5, args.need * args.interval * 2.5)
            while window and now_ts - window[0][0] > keep:
                window.popleft()

            hit_cnt = sum(w[1] for w in window)
            moving_cnt = sum(w[2] for w in window)
            recent_motion = any(w[2] for w in window)

            # 举得很近时框内变化很大：少等两次，别让评委干站着
            need_now = 2 if (area >= 0.05 and recent_motion) else args.need
            # 必须是"持续举了 1 秒以上"（≥3 帧有变化）；手从画面扫过只算 1~2 帧，不算
            moving_need = 3

            if args.debug:
                _log(f"看门 · 亮度 {light:.0f} · conf {conf:.2f} · 面积 {area * 100:.1f}% · "
                     f"棕色 {brown * 100:.0f}% · 框内变化 {box_motion * 100:.2f}% · 窗口命中 {hit_cnt}/{need_now}"
                     + (f" · 变化帧 {moving_cnt}" if moving_cnt else ""))

            put_status(state="watching", source=cap_src, light=round(light, 1),
                       conf=round(conf, 3), area=round(area, 4), chain=hit_cnt,
                       motion=round(box_motion, 3),
                       text="看到鹿了" if n else "画面里没有鹿")

            # 判定：窗口内命中够数 + 其中至少 2 帧框内真变化（或超大目标长时静止）
            still_ok = hit_cnt >= max(args.need * 3, 12) and area >= tune["still_area"]
            if hit_cnt >= need_now and (moving_cnt >= moving_need or still_ok):
                fire(f"{cap_src} 窗口内 {hit_cnt} 次命中居中的梅花鹿"
                     + ("（举到镜头前）" if moving_cnt >= moving_need else "（大目标长时间停留）"),
                     conf, area, args)
                last_fire = time.time()
                trigger_at = last_fire
                window.clear()
                prev_gray = None
                if video is not None:
                    _log("自测完成，哨兵退出")
                    break
                if cap is not None:
                    cap.release()
                    cap = None
                if args.once:
                    break
                time.sleep(3)
                continue

            time.sleep(args.interval)
    except KeyboardInterrupt:
        _log("哨兵被手动停止")
    finally:
        if cap is not None:
            cap.release()
        if video is not None:
            video.release()
        _write_json(STATUS_FILE, {"state": "stopped", "at": time.time(),
                                  "text": "哨兵已停止", "trigger_at": trigger_at})
        release_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())
