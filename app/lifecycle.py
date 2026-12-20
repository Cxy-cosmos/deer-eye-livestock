# -*- coding: utf-8 -*-
"""进程生命周期：单实例仲裁 · 运行状态落盘 · 优雅退出。

为什么需要它
------------
现场最怕两种情况：
1. 双击两次启动脚本 → 起两个服务、两个大屏，后一个把摄像头抢走，前一个画面卡死；
2. 关掉窗口 → 摄像头句柄/端口没释放，下次启动报错。

这里的做法：
- ``claim()`` 用 pid 锁做单实例仲裁，僵尸锁（进程已死）自动回收；
- ``write_state()`` 把 pid/端口/自检结果/阶段落盘，控制脚本和大屏都读它；
- ``on_exit()`` 注册的钩子按后进先出执行，保证“先停摄像头、再退出进程”。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

import config

LOCK_FILE = config.HERE / ".deer.lock"
STATE_FILE = config.HERE / ".deer_state.json"
URL_FILE = config.HERE / ".live_url"
HOLD_FILE = config.HERE / ".deer_hold"

APP_TAG = "deer-live"

_STARTED_AT = time.time()
_EXIT_HOOKS: list[Callable[[], None]] = []
_EXITING = False


# ------------------------------------------------------------------ 基础读写
def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001  文件不存在 / 半截写入 / 权限
        return None


def _write_json(path: Path, data: dict[str, Any]) -> bool:
    """原子写：先写 .tmp 再替换，避免被读到半截 JSON。"""
    try:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ 进程存活
def pid_alive(pid: int) -> bool:
    """判断进程是否仍活着（Windows 用 OpenProcess，避免 tasklist 的开销）。"""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


# ------------------------------------------------------------------ 单实例锁
def read_lock(clean: bool = True) -> dict[str, Any] | None:
    """读取实例锁；发现僵尸锁会顺手清掉。"""
    data = _read_json(LOCK_FILE)
    if not data:
        return None
    pid = int(data.get("pid") or 0)
    if pid_alive(pid):
        return data
    if clean:
        try:
            LOCK_FILE.unlink()
        except OSError:
            pass
    return None


def running_instance() -> dict[str, Any] | None:
    """当前是否已有本应用实例在跑；有则返回其信息。"""
    return read_lock(clean=True)


def claim(port: int, url: str, mode: str) -> dict[str, Any]:
    """占用实例锁。返回写入的锁内容。"""
    info = {
        "app": APP_TAG,
        "pid": os.getpid(),
        "port": int(port),
        "url": url,
        "mode": mode,
        "version": getattr(config, "APP_VERSION", "0"),
        "started_at": _STARTED_AT,
        "started_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_STARTED_AT)),
    }
    _write_json(LOCK_FILE, info)
    return info


def release() -> None:
    """释放实例锁（只删自己的，避免误删别人的锁）。"""
    data = _read_json(LOCK_FILE)
    if data and int(data.get("pid") or 0) == os.getpid():
        try:
            LOCK_FILE.unlink()
        except OSError:
            pass


def force_release() -> None:
    """无视归属强制清锁（控制脚本停止无响应实例后用）。"""
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ 停止闸门
def _boot_id() -> float:
    """本次开机的近似时刻（秒）。用于让“人工停止”只在本次开机内有效。"""
    if os.name == "nt":
        try:
            import ctypes
            ticks = ctypes.windll.kernel32.GetTickCount64() / 1000.0
            return time.time() - ticks
        except Exception:  # noqa: BLE001
            pass
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            return time.time() - float(f.read().split()[0])
    except Exception:  # noqa: BLE001
        return 0.0


def set_hold(reason: str = "") -> None:
    """人工停止后立闸门：看门狗看到闸门就不再自动拉起（仅限本次开机）。"""
    _write_json(HOLD_FILE, {
        "reason": reason,
        "at": time.time(),
        "text": time.strftime("%Y-%m-%d %H:%M:%S"),
        "boot": round(_boot_id(), 0),
    })


def clear_hold() -> None:
    try:
        HOLD_FILE.unlink()
    except OSError:
        pass


def hold_active() -> bool:
    data = _read_json(HOLD_FILE)
    if not data:
        return False
    boot = float(data.get("boot") or 0)
    if boot and abs(_boot_id() - boot) > 120:
        # 换了一次开机：上次的人工停止不再生效，避免开机自启被误挡
        clear_hold()
        return False
    return True


# ------------------------------------------------------------------ 状态快照
def write_state(**fields: Any) -> dict[str, Any]:
    """合并写入运行状态，供大屏与 deer_ctl.py 读取。"""
    data = _read_json(STATE_FILE) or {}
    if not data:
        data = {"started_at": _STARTED_AT}
    data.update(fields)
    data["updated_at"] = time.time()
    data["pid"] = os.getpid()
    data["app"] = APP_TAG
    _write_json(STATE_FILE, data)
    return data


def read_state() -> dict[str, Any]:
    return _read_json(STATE_FILE) or {}


def uptime_sec() -> float:
    return max(0.0, time.time() - _STARTED_AT)


# ------------------------------------------------------------------ 优雅退出
def on_exit(fn: Callable[[], None]) -> None:
    """注册退出钩子；后注册的先执行。"""
    _EXIT_HOOKS.append(fn)


def run_exit_hooks(reason: str = "") -> None:
    """执行退出钩子，每个只跑一次。异常不影响其它钩子。"""
    global _EXITING
    if _EXITING:
        return
    _EXITING = True
    write_state(phase="stopping", reason=reason)
    while _EXIT_HOOKS:
        fn = _EXIT_HOOKS.pop()
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


def graceful_exit(reason: str = "", code: int = 0) -> None:
    """跑完钩子再落盘 stopped，最后硬退出（Flask 线程无法自然收尾）。"""
    run_exit_hooks(reason)
    release()
    write_state(phase="stopped", stopped_at=time.time(),
                stopped_text=time.strftime("%Y-%m-%d %H:%M:%S"), reason=reason)
    os._exit(code)
