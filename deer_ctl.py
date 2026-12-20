# -*- coding: utf-8 -*-
"""鹿眸智牧 · 运行控制台（现场就靠它开关）

用法（一般由 .bat 调用，也可直接命令行）：
    python deer_ctl.py start       启动（已在运行则只打开大屏，不重复占摄像头）
    python deer_ctl.py stop        安全关闭（停采集 → 放摄像头 → 清锁 → 退进程）
    python deer_ctl.py restart     重启
    python deer_ctl.py status      查看运行状态
    python deer_ctl.py open        打开大屏
    python deer_ctl.py doctor      只做启动前体检
    python deer_ctl.py watch       看门狗：崩了自动拉起（开机自启用这个）
    python deer_ctl.py sentry      鹿脸唤醒：摄像头看到鹿就自己启动（--status / --stop）

设计原则：
- 幂等：start 重复执行不会起第二个实例；
- 可控：stop 会立“停止闸门”，看门狗不会把刚关掉的服务又拉起来；
- 可解释：每一步都有中文进度，失败时给出具体原因和日志路径。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
APP_DIR = BASE / "app"
APP_PY = APP_DIR / "app.py"
PY = BASE / "runtime" / "python.exe"
LOGS = BASE / "logs"

# 让 app/ 下的 config、lifecycle 可导入（生命周期文件都在 app/）
os.environ.setdefault("DEER_DEMO_ROOT", str(BASE))
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import lifecycle  # noqa: E402
import config  # noqa: E402

PORT_START = 8765
PORT_SPAN = 20
DEFAULT_WAIT = 90

# 鹿脸唤醒相关文件（与 app/sentry.py 共用，都放在 app/ 下）
SENTRY_PY = APP_DIR / "sentry.py"
WAKE_FILE = APP_DIR / ".deer_wake.json"
SENTRY_STATUS = APP_DIR / ".deer_sentry.json"
SENTRY_LOCK = APP_DIR / ".deer_sentry.lock"


# ------------------------------------------------------------------ 输出
try:
    # 不改编码，只把不可编码字符降级成占位符：
    # 控制台走 WriteConsoleW 显示正常，重定向到文件时跟随系统代码页（中文 Windows 为 GBK），
    # 与 .bat 里的中文输出保持一致，不会出现“一半乱码”。
    for _s in (sys.stdout, sys.stderr):
        if _s is not None:
            _s.reconfigure(errors="replace")
except Exception:  # noqa: BLE001
    pass

QUIET = False


def say(msg: str = "") -> None:
    if not QUIET:
        print(msg, flush=True)


def step(ok: bool | None, label: str, detail: str = "") -> None:
    mark = "[OK]" if ok is True else ("[!!]" if ok is False else "[..]")
    say(f"  {mark} {label}" + (f"  {detail}" if detail else ""))


# ------------------------------------------------------------------ HTTP
def _http_json(url: str, timeout: float = 0.8, method: str = "GET",
               payload: dict | None = None) -> dict | None:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def base_url(url: str) -> str:
    """把 http://host:port/live 归一成 http://host:port。"""
    u = (url or "").strip().rstrip("/")
    if u.endswith("/live"):
        u = u[:-5]
    return u


def ping(url: str, timeout: float = 0.8) -> dict | None:
    """确认这个地址后面真的是本应用（而不是别的程序占着端口）。"""
    d = _http_json(base_url(url) + "/api/system/ping", timeout=timeout)
    if d and d.get("app") == lifecycle.APP_TAG:
        return d
    return None


def read_url_file() -> str:
    try:
        return lifecycle.URL_FILE.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""


def find_instance() -> dict | None:
    """找正在运行的实例：先看锁，再兜底扫端口（锁被误删也能找到）。"""
    lock = lifecycle.read_lock(clean=True)
    if lock:
        url = lock.get("url") or f"http://127.0.0.1:{lock.get('port')}"
        info = ping(url, timeout=1.0)
        if info:
            lock.update({"url": url, "pid": info.get("pid") or lock.get("pid")})
            return lock
        # 锁在、进程在，但服务没响应：视为半死，交给 stop 清理
        if lifecycle.pid_alive(int(lock.get("pid") or 0)):
            return lock

    for port in range(PORT_START, PORT_START + PORT_SPAN):
        url = f"http://127.0.0.1:{port}"
        info = ping(url, timeout=0.35)
        if info:
            return {
                "app": lifecycle.APP_TAG,
                "pid": info.get("pid"),
                "port": port,
                "url": url + "/live",
                "version": info.get("version"),
                "uptime": info.get("uptime"),
                "started_text": "",
            }
    return None


# ------------------------------------------------------------------ 体检
def preflight() -> tuple[bool, list[tuple[bool, str, str]]]:
    checks: list[tuple[bool, str, str]] = []
    checks.append((PY.exists(), "内置运行时", str(PY.name if PY.exists() else "缺少 runtime/python.exe")))
    checks.append((APP_PY.exists(), "服务脚本", "app/app.py" if APP_PY.exists() else "缺少 app/app.py"))

    models = sorted(p.name for p in (BASE / "models").glob("*.onnx"))
    checks.append((bool(models), "推理模型", "、".join(models) if models else "未找到 .onnx"))

    videos = list((BASE / "素材").rglob("*.mp4")) if (BASE / "素材").exists() else []
    checks.append((bool(videos), "演示素材", f"{len(videos)} 段视频" if videos else "未找到视频"))

    # 端口：优先口被别的程序占着也还能顺延，所以只提示不拦
    busy = False
    for port in range(PORT_START, PORT_START + PORT_SPAN):
        inst = ping(f"http://127.0.0.1:{port}", timeout=0.2)
        if inst:
            busy = True
            break
    checks.append((not busy, "端口占用", "有本应用实例在跑" if busy else f"{PORT_START} 起可用"))

    critical = [c for c in checks[:3]]
    return all(c[0] for c in critical), checks


# ------------------------------------------------------------------ 启动
def _spawn(wait: int) -> bool:
    """用 cmd start 拉起到独立控制台（最小化），确保控制台退出后服务仍在。

    注意：不走 Popen 直接起子进程——那样在部分环境（任务组/作业对象）里，
    控制台一退就会被连带回收；start 是系统级分离，双击场景更稳。
    """
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        lifecycle.URL_FILE.unlink()
    except OSError:
        pass

    env = dict(os.environ)
    env.update({
        "DEER_DEMO_ROOT": str(BASE),
        "DEER_LIVE": "1",
        "DEER_OPEN_BROWSER": "0",      # 由控制台统一开，避免开两次
        "DEER_DEMO_PORT": str(PORT_START),
        "DEER_LOG_DIR": str(LOGS),
        "PYTHONNOUSERSITE": "1",
        "PYTHONIOENCODING": "utf-8",
    })

    cmd = (
        f'start "鹿眸智牧服务" /min "{PY}" "{APP_PY}" '
        f'--live --port {PORT_START} --log-dir "{LOGS}" --no-browser'
    )
    try:
        # 必须走 shell：把整串直接交给 cmd，避免 subprocess 再包一层引号
        subprocess.Popen(
            cmd,
            shell=True,
            cwd=str(BASE), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,  # CREATE_NO_WINDOW
            close_fds=True,
        )
    except OSError:
        return False
    return True


def _wait_ready(timeout: int) -> dict | None:
    """等“真的能访问”再开大屏，避免先白屏再刷新。

    不依赖子进程 pid：服务自己会把 pid 写进锁文件，这里只认心跳。
    """
    deadline = time.time() + timeout
    shown = 0
    start = time.time()
    while time.time() < deadline:
        url = read_url_file()
        if url:
            info = ping(url, timeout=0.6)
            if info:
                return {**info, "url": url}
        elapsed = int(time.time() - start)
        if elapsed >= shown + 5:
            shown = elapsed
            step(None, f"启动中… {shown}s", "")
        time.sleep(0.4)
    return None


def _tail_log(lines: int = 18) -> str:
    path = LOGS / f"live_{time.strftime('%Y%m%d')}.log"
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return ""
    return "\n".join(data[-lines:])


def open_screen(url: str) -> None:
    cands = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for edge in cands:
        if Path(edge).exists():
            try:
                subprocess.Popen([
                    edge, f"--app={url}", "--start-fullscreen",
                    "--window-size=1920,1080",
                    "--autoplay-policy=no-user-gesture-required",
                ], close_fds=True)
                return
            except OSError:
                continue
    try:
        os.startfile(url)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        say(f"  请手动在浏览器打开：{url}")


def entry_url(url: str, live: bool = False) -> str:
    """统一入口地址：默认进巡检指挥中心，只有鹿脸唤醒才直接进实时大屏。"""
    base = base_url(url)
    return base + ("/live" if live else "/")


def cmd_start(args) -> int:
    inst = find_instance()
    if inst and ping(inst.get("url", ""), timeout=1.0):
        step(True, "已在运行，无需重复启动", f"pid {inst.get('pid')}")
        target = entry_url(inst.get("url", ""), getattr(args, "wake", False))
        say(f"  地址 : {target}")
        if not args.no_open:
            open_screen(target)
        return 0

    # 不是被鹿唤醒启动的，就清掉上次的唤醒记录，避免开场话说得莫名其妙
    if not getattr(args, "wake", False):
        try:
            WAKE_FILE.unlink()
        except OSError:
            pass

    lifecycle.clear_hold()

    say("")
    say("  [1/3] 启动前体检")
    ok, checks = preflight()
    for c_ok, label, detail in checks:
        step(c_ok, label, detail)
    if not ok:
        say("")
        say("  体检未通过：缺少运行必需的组件，已中止启动。")
        return 2

    say("")
    say("  [2/3] 拉起服务与摄像头")
    if not _spawn(args.wait):
        step(False, "进程创建失败", "请检查 runtime/python.exe 是否被杀毒软件拦截")
        return 4
    step(True, "后台服务已创建", "最小化窗口中运行")

    info = _wait_ready(args.wait)
    if not info:
        step(False, "服务未在预期时间内就绪", f"日志：{LOGS}")
        tail = _tail_log()
        if tail:
            say("")
            say("  ---- 最近日志 ----")
            for line in tail.splitlines():
                say("  " + line)
        return 4

    # 等自检状态与摄像头落地（最多再等 8 秒，不阻塞演示）
    state = {}
    for _ in range(16):
        state = lifecycle.read_state()
        if state.get("phase") in ("ready", "degraded"):
            break
        time.sleep(0.5)

    target = entry_url(info["url"], getattr(args, "wake", False))
    say("")
    say("  [3/3] 就绪")
    step(True, "服务地址", target)
    step(True, "进程", f"pid {info.get('pid')}")
    cam = state.get("camera") or {}
    if cam:
        step(True, "画面源", f"{cam.get('mode')} · {cam.get('device')} "
                              f"{cam.get('width')}x{cam.get('height')}")
    elif state.get("phase") == "degraded":
        step(False, "画面源", "摄像头不可用，已切素材兜底")
    for c in state.get("selfcheck", []):
        step(bool(c.get("ok")), c.get("label", ""), c.get("detail", ""))

    say("")
    say("  提示：默认进「巡检指挥中心」，顶部切「硬件实时演示」模块看真机画面；")
    say("        双击「高级工具\\关闭实时演示.bat」或点大屏右上角电源键即可安全关闭。")
    if not args.no_open:
        open_screen(target)
    return 0


# ------------------------------------------------------------------ 停止
def _taskkill(pid: int) -> bool:
    try:
        # 不要 text=True：中文 Windows 的 taskkill 输出是 GBK，按 UTF-8 解会抛异常
        r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def cmd_stop(args) -> int:
    inst = find_instance()
    lifecycle.set_hold("manual-stop")   # 先立闸门：看门狗不会把服务又拉起来

    if not inst:
        say("  当前没有运行中的实例（已记录“人工停止”，看门狗待命不会自动拉起）。")
        lifecycle.force_release()
        return 0

    url = inst.get("url") or f"http://127.0.0.1:{inst.get('port')}"
    root = base_url(url)
    pid = int(inst.get("pid") or 0)

    say("")
    say("  [1/3] 通知服务安全退出")
    r = _http_json(root + "/api/system/shutdown", timeout=3.0,
                   method="POST", payload={"reason": "ctl-stop"})
    step(bool(r), "关闭指令", "已接收" if r else "无响应，将强制结束")

    say("  [2/3] 等待摄像头与端口释放")
    deadline = time.time() + 12
    freed = False
    while time.time() < deadline:
        if not ping(root, timeout=0.4) and not lifecycle.pid_alive(pid):
            freed = True
            break
        time.sleep(0.4)
    step(freed, "资源释放", "已完成" if freed else "超时")

    if not freed:
        say("  [3/3] 强制结束残留进程")
        if pid and lifecycle.pid_alive(pid):
            step(_taskkill(pid), "结束进程树", f"pid {pid}")
        deadline = time.time() + 5
        while time.time() < deadline and ping(root, timeout=0.3):
            time.sleep(0.3)

    lifecycle.force_release()
    still = find_instance()
    if still:
        say("")
        say(f"  [!!] 仍未完全停止：{still.get('url')}  pid {still.get('pid')}")
        say("       可再执行一次，或以管理员身份运行本脚本。")
        return 1

    say("")
    say("  已安全关闭：摄像头句柄已释放，端口已归还。")
    say("  下次双击「启动演示.bat」即可重新开始。")
    return 0


# ------------------------------------------------------------------ 重启
def cmd_restart(args) -> int:
    say("  正在重启…")
    rc = cmd_stop(argparse.Namespace(force=True))
    if rc != 0:
        say("  停止未完成，已中止重启（避免起两个实例抢摄像头）。")
        return rc
    time.sleep(1.0)
    ns = argparse.Namespace(no_open=getattr(args, "no_open", False), wait=getattr(args, "wait", DEFAULT_WAIT))
    return cmd_start(ns)


# ------------------------------------------------------------------ 状态
def _fmt_uptime(sec: float) -> str:
    sec = int(max(0, sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return (f"{h} 小时 {m} 分 {s} 秒") if h else (f"{m} 分 {s} 秒")


def _sentry_line() -> str:
    pid = _sentry_alive()
    if not pid:
        return "未开启（双击「开启鹿脸唤醒.bat」让摄像头看门）"
    st = _sentry_state()
    return f"运行中 pid {pid} · {SENTRY_STATE_TEXT.get(st.get('state'), '启动中')}"


def cmd_status(args) -> int:
    inst = find_instance()
    state = lifecycle.read_state()

    if args.json:
        print(json.dumps({"running": bool(inst), "instance": inst, "state": state},
                         ensure_ascii=False, indent=2))
        return 0 if inst else 1

    say("")
    say("  ============================================")
    say("   鹿眸智牧 · 运行状态")
    say("  ============================================")
    if not inst:
        say("   状态   : 未运行")
        say(f"   版本   : v{config.APP_VERSION}")
        if state.get("stopped_text"):
            say("   上次关闭: " + str(state.get("stopped_text")))
        if lifecycle.hold_active():
            say("   闸门   : 已立（看门狗待命，不会自动拉起）")
        say("   哨兵   : " + _sentry_line())
        say("   启动   : 双击「启动演示.bat」")
        say("")
        return 1

    info = ping(inst.get("url", ""), timeout=1.0) or {}
    st = _http_json(base_url(inst.get("url") or "") + "/api/system/status", timeout=1.5) or {}
    cam = st.get("camera") or {}

    say(f"   状态   : 运行中  (v{st.get('version') or inst.get('version') or '-'})")
    say(f"   地址   : {inst.get('url')}")
    say(f"   进程   : pid {inst.get('pid')}   端口 {st.get('port') or inst.get('port')}")
    say(f"   运行时长: {_fmt_uptime(st.get('uptime') or info.get('uptime') or 0)}")
    if cam:
        say(f"   画面源 : {cam.get('mode')} · {cam.get('device') or '-'} "
            f"{cam.get('width') or '-'}x{cam.get('height') or '-'} "
            f"{round(float(cam.get('read_fps') or 0))}fps "
            f"推理 {round(float(cam.get('infer_ms') or 0))}ms")
        say(f"   当前目标: {cam.get('objects')} 个 / 活跃 {cam.get('active')} 个")
    if st.get("selfcheck"):
        bad = [c for c in st["selfcheck"] if not c.get("ok")]
        say(f"   自检   : {len(st['selfcheck']) - len(bad)}/{len(st['selfcheck'])} 通过"
            + ("  （异常：" + "、".join(c['label'] for c in bad) + "）" if bad else ""))
    if lifecycle.hold_active():
        say("   闸门   : 已立（人工停止状态）")
    say("   哨兵   : " + _sentry_line())
    say("")
    return 0


# ------------------------------------------------------------------ 看门狗
def cmd_watch(args) -> int:
    """自愈循环：服务异常退出就自动拉起；人工 stop 后待命不抢拉。"""
    global QUIET
    LOGS.mkdir(parents=True, exist_ok=True)
    log_path = LOGS / "watchdog.log"

    def log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:  # noqa: BLE001
            pass

    log(f"watchdog started (pid={os.getpid()})")
    backoff = [3, 6, 12, 20, 30]
    fails = 0
    first = True
    try:
        while True:
            if lifecycle.hold_active():
                fails = 0
                time.sleep(3)
                continue

            inst = find_instance()
            if inst and ping(inst.get("url", ""), timeout=1.0):
                time.sleep(5)
                continue

            delay = backoff[min(fails, len(backoff) - 1)]
            log(f"service down, restart in {delay}s (fail #{fails + 1})")
            time.sleep(delay)
            if lifecycle.hold_active():
                continue

            old = QUIET
            QUIET = True
            try:
                # 开机首次拉起时开大屏；后续自愈重启不重复弹窗，避免现场被刷屏
                rc = cmd_start(argparse.Namespace(no_open=getattr(args, "no_open", False) or not first, wait=DEFAULT_WAIT))
            finally:
                QUIET = old
            if rc == 0:
                log("restart OK" if not first else "autostart OK")
                fails = 0
                first = False
            else:
                fails += 1
                log(f"restart failed rc={rc}")
                if fails >= 6:
                    log("too many failures, cooldown 120s")
                    time.sleep(120)
                    fails = 0
    except KeyboardInterrupt:
        log("watchdog stopped by user")
        return 0


# ------------------------------------------------------------------ 鹿脸唤醒
def _sentry_pid() -> int:
    try:
        return int(json.loads(SENTRY_LOCK.read_text(encoding="utf-8")).get("pid") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _sentry_alive() -> int:
    pid = _sentry_pid()
    return pid if pid and lifecycle.pid_alive(pid) else 0


def _sentry_state() -> dict:
    try:
        return json.loads(SENTRY_STATUS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


SENTRY_STATE_TEXT = {
    "watching": "看门中（摄像头待命）",
    "standby": "让位（演示服务在跑）",
    "cooldown": "冷却中",
    "no-camera": "未找到摄像头，重试中",
    "stopped": "已停止",
}


def cmd_sentry(args) -> int:
    pid = _sentry_alive()

    if args.status:
        st = _sentry_state()
        say("")
        say("  ============================================")
        say("   鹿脸唤醒 · 哨兵状态")
        say("  ============================================")
        if pid:
            say(f"   状态   : 运行中  pid {pid}")
            say(f"   当前   : {SENTRY_STATE_TEXT.get(st.get('state'), st.get('state') or '启动中')}")
            if st.get("source"):
                say(f"   画面源 : {st.get('source')}")
            if st.get("state") == "watching":
                say(f"   最近检测: 置信度 {st.get('conf')} · 面积 "
                    f"{round(float(st.get('area') or 0) * 100, 1)}% · 亮度 {st.get('light')}")
            if st.get("trigger_at"):
                say(f"   上次唤醒: {time.strftime('%H:%M:%S', time.localtime(float(st['trigger_at'])))}")
        else:
            say("   状态   : 未开启")
            say("   开启   : 双击「开启鹿脸唤醒.bat」")
        say("")
        return 0 if pid else 1

    if args.stop:
        if not pid:
            say("  哨兵没有在运行。")
            try:
                SENTRY_LOCK.unlink()
            except OSError:
                pass
            return 0
        say("")
        step(_taskkill(pid), "停止哨兵", f"pid {pid}")
        for _ in range(12):
            if not lifecycle.pid_alive(pid):
                break
            time.sleep(0.3)
        try:
            SENTRY_LOCK.unlink()
        except OSError:
            pass
        say("  哨兵已停止，摄像头已交还系统。")
        say("")
        return 0

    # ---- 启动
    if pid:
        say(f"  哨兵已在运行（pid {pid}），无需重复开启。")
        say("  查看状态：deer_ctl.py sentry --status")
        return 0
    if not SENTRY_PY.exists():
        step(False, "缺少哨兵脚本", "app/sentry.py")
        return 2

    env = dict(os.environ)
    # 注意：不要在这里强设 PYTHONIOENCODING。bat 里设的是 gbk（中文控制台），
    # 强改成 utf-8 会让控制台中文变乱码；日志文件本身已按 utf-8 写。
    env.update({"DEER_DEMO_ROOT": str(BASE), "PYTHONNOUSERSITE": "1"})
    extra = []
    for flag, val in (("--source", args.source), ("--min-area", args.min_area),
                      ("--box-motion", args.box_motion), ("--conf", args.conf),
                      ("--need", args.need)):
        if val not in (None, ""):
            extra += [flag, str(val)]
    if args.dry_run:
        extra.append("--dry-run")
    if args.no_open:
        extra.append("--no-open")
    if getattr(args, "debug", False):
        extra.append("--debug")

    if find_instance():
        say("  提示：演示服务正在运行，哨兵会先让位；关闭服务后它自动接管摄像头。")

    if args.foreground:
        # 前台调试：直接在当前窗口跑，Ctrl+C 结束
        cmd = [str(PY), str(SENTRY_PY)] + extra
        return subprocess.call(cmd, cwd=str(BASE), env=env)

    LOGS.mkdir(parents=True, exist_ok=True)
    cmd = f'start "鹿眸鹿脸唤醒" /min "{PY}" "{SENTRY_PY}"' + "".join(f' "{a}"' for a in extra)
    try:
        subprocess.Popen(
            cmd, shell=True, cwd=str(BASE), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0, close_fds=True,
        )
    except OSError as exc:
        step(False, "哨兵创建失败", str(exc)[:60])
        return 4

    for _ in range(24):
        if _sentry_alive():
            break
        time.sleep(0.3)

    pid2 = _sentry_alive()
    say("")
    if pid2:
        step(True, "哨兵已启动", f"pid {pid2}")
        say("  它现在用摄像头看门：画面里出现梅花鹿（含鹿的照片、屏幕上的鹿图）就自动拉起大屏。")
        say("  停止：双击「关闭鹿脸唤醒.bat」。日志：logs/sentry.log")
        say("")
        return 0
    step(False, "哨兵未能启动", f"日志：{LOGS / 'sentry.log'}")
    return 4


# ------------------------------------------------------------------ 入口
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deer_ctl", description="鹿眸智牧运行控制台")
    sub = ap.add_subparsers(dest="cmd")

    p_start = sub.add_parser("start", help="启动（幂等）")
    p_start.add_argument("--no-open", action="store_true", help="不自动打开大屏")
    p_start.add_argument("--wait", type=int, default=DEFAULT_WAIT, help="等待就绪秒数")
    p_start.add_argument("--wake", action="store_true", help="由鹿脸唤醒触发（保留唤醒记录）")

    sub.add_parser("stop", help="安全关闭")
    sub.add_parser("restart", help="重启")
    p_status = sub.add_parser("status", help="查看状态")
    p_status.add_argument("--json", action="store_true")
    sub.add_parser("open", help="打开大屏")
    sub.add_parser("doctor", help="启动前体检")
    p_watch = sub.add_parser("watch", help="看门狗自愈")
    p_watch.add_argument("--once", action="store_true", help="仅检查一次（调试）")
    p_watch.add_argument("--no-open", action="store_true", help="不自动打开大屏")

    p_sentry = sub.add_parser("sentry", help="鹿脸唤醒：摄像头看到鹿就自动启动")
    p_sentry.add_argument("--status", action="store_true", help="查看哨兵状态")
    p_sentry.add_argument("--stop", action="store_true", help="停止哨兵")
    p_sentry.add_argument("--foreground", action="store_true", help="在当前窗口前台运行（调试）")
    p_sentry.add_argument("--source", default="", help="用视频文件顶替摄像头（自测）")
    p_sentry.add_argument("--dry-run", action="store_true", help="只记录触发，不真启动")
    p_sentry.add_argument("--no-open", action="store_true", help="触发时不打开大屏")
    p_sentry.add_argument("--debug", action="store_true", help="每轮打印亮度/置信度")
    p_sentry.add_argument("--min-area", type=float, default=None, help="面积门槛（自测可放宽）")
    p_sentry.add_argument("--box-motion", type=float, default=None, help="框内变化门槛（自测可放宽）")
    p_sentry.add_argument("--conf", type=float, default=None, help="置信度门槛")
    p_sentry.add_argument("--need", type=int, default=None, help="窗口内命中次数")

    args = ap.parse_args(argv)
    if not args.cmd:
        return cmd_status(argparse.Namespace(json=False))

    handlers = {
        "start": cmd_start,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "status": cmd_status,
        "open": _cmd_open,
        "doctor": lambda a: _doctor(),
        "watch": cmd_watch,
        "sentry": cmd_sentry,
    }
    if getattr(args, "once", False):
        inst = find_instance()
        say(json.dumps(inst or {}, ensure_ascii=False))
        return 0 if inst else 1
    return handlers[args.cmd](args)


def _cmd_open(_args) -> int:
    inst = find_instance()
    if not inst:
        say("  服务未运行，请先双击「启动演示.bat」。")
        return 1
    target = entry_url(inst.get("url", ""))
    open_screen(target)
    say(f"  已打开：{target}")
    return 0


def _doctor() -> int:
    say("")
    say("  启动前体检")
    ok, checks = preflight()
    for c_ok, label, detail in checks:
        step(c_ok, label, detail)
    say("")
    say("  结论：" + ("可以启动" if ok else "缺少必需组件，无法启动"))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
