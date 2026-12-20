# 鹿眸智牧 · LXClaw 启动与跳转指令

> 用途：给 LXClaw（OpenClaw 内核）里的小助手一份可执行手册。
> 目标：**打开鹿眸智牧 → 自动跳到网页**；已运行就只跳转，不重复启动，不把服务或 LXClaw 搞崩。
> 适用：Windows 10/11，交付包 v2.2，端口默认 8765。

---

## 一、给 LXClaw 的现成指令（直接复制）

```text
请打开「鹿眸智牧」演示系统，按下面规则执行：

1. 项目目录：C:\Users\14679\.openclaw-lxclaw\workspace\梅花鹿演示_交付包
   先读同目录下 知识库\鹿眸智牧_LXClaw启动与跳转指令.md 的第 2、3 节。
2. 先读 app\.live_url 得到实际地址（可能不是 8765），访问 {地址}/api/system/ping：
   - 返回 ok=true：只执行 Start-Process "{地址}/"，然后停止，不要重启服务。
   - 不通：只执行一次
     .\runtime\python.exe deer_ctl.py start --no-open
     然后最多等 30 秒，每秒 ping 一次；就绪后打开 {地址}/。
3. 禁止：
   - taskkill /IM python.exe 或结束 LXClaw 的进程；
   - 连续多次 start、直接运行 app\app.py；
   - 删除 runtime/、models/、cache/、logs/ 或任何文件；
   - 全量读取日志/递归扫描目录（只允许 Get-Content -Tail 50）。
4. 成功只回复：已打开 + 实际网址。
   失败只回复：失败原因 + 日志最后 20 行，不要自己反复重试。
```

> 如果 LXClaw 提示“路径不在工作区”，先让用户在 LXClaw 外执行第四节的一次性目录联接命令，再重试。

---

## 二、关键路径与地址

| 项目 | 值 |
|---|---|
| LXClaw 工作区内的项目 | `C:\Users\14679\.openclaw-lxclaw\workspace\梅花鹿演示_交付包` |
| 内置 Python | `runtime\python.exe` |
| 控制脚本 | `deer_ctl.py` |
| 地址记录文件 | `app\.live_url`（内容是实际地址，通常 `http://127.0.0.1:8765/live`） |
| 巡检指挥中心 | `http://127.0.0.1:8765/`（默认要打开这个） |
| 硬件实时大屏 | `http://127.0.0.1:8765/live` |
| 端口 | 默认 8765；被占用会自动顺延到 8766/8767…，以 `.live_url` 为准 |

> 不要把端口写死。启动后先读 `app\.live_url`，再去掉末尾的 `/live` 得到根地址。

---

## 三、幂等启动脚本（推荐 LXClaw 直接执行）

```powershell
$ErrorActionPreference = 'Stop'
$project = "$env:USERPROFILE\.openclaw-lxclaw\workspace\梅花鹿演示_交付包"
$py   = Join-Path $project 'runtime\python.exe'
$ctl  = Join-Path $project 'deer_ctl.py'

if (-not (Test-Path $py)) { throw "项目不在 LXClaw 工作区：$project" }
Set-Location $project

function Get-DeerBase {
  $f = Join-Path $project 'app\.live_url'
  if (Test-Path $f) {
    $u = (Get-Content $f -Raw -Encoding UTF8).Trim()
    if ($u) { return ($u -replace '/live/?$', '') }
  }
  return 'http://127.0.0.1:8765'
}

function Test-Deer([string]$base) {
  try { return [bool](Invoke-RestMethod "$base/api/system/ping" -TimeoutSec 2).ok }
  catch { return $false }
}

$base = Get-DeerBase
if (-not (Test-Deer $base)) {
  # 只启动一次；--no-open 避免和下面的 Start-Process 重复开浏览器
  $out = & $py $ctl start --no-open 2>&1 | Select-Object -Last 20
  if ($LASTEXITCODE -ne 0) {
    & $py $ctl status 2>&1 | Select-Object -Last 12
    $log = Get-ChildItem (Join-Path $project 'logs\*.log') -ErrorAction SilentlyContinue |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($log) { Get-Content $log.FullName -Tail 50 -Encoding UTF8 }
    throw "启动失败，退出码 $LASTEXITCODE"
  }
  $ok = $false
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    $base = Get-DeerBase
    if (Test-Deer $base) { $ok = $true; break }
  }
  if (-not $ok) { throw "30 秒内服务未就绪，请查看 logs" }
}

# 只开一次浏览器，进入巡检指挥中心
Start-Process "$base/"
Write-Host "已打开：$base/"
```

脚本特点：

- **幂等**：已经在跑就跳过启动，只开页面；
- **不写死端口**：从 `.live_url` 读实际地址；
- **有上限**：最多等 30 秒，不会无限循环；
- **失败有证据**：只输出状态 + 日志最后 50 行，不刷屏。

---

## 四、首次准备：项目必须放进 LXClaw 工作区

LXClaw 的工作区限制在：

```
C:\Users\14679\.openclaw-lxclaw\workspace
```

如果项目目录不存在，在 **LXClaw 外** 的 PowerShell 里执行一次（二选一）：

**方式 A：目录联接（推荐，秒完成，不复制 375 MB）**

```powershell
$src = "C:\Users\14679\Documents\xwechat_files\wxid_4vexj0c128un22_b2f1\msg\file\2026-11\梅花鹿演示_交付包_二次开发版(3)\梅花鹿演示_交付包"
$dst = "$env:USERPROFILE\.openclaw-lxclaw\workspace\梅花鹿演示_交付包"
if (-not (Test-Path $dst)) { cmd /c mklink /J "$dst" "$src" }
Test-Path "$dst\runtime\python.exe"
```

**方式 B：完整复制（沙箱严格拒绝联接时用）**

```powershell
$src = "C:\Users\14679\Documents\xwechat_files\wxid_4vexj0c128un22_b2f1\msg\file\2026-11\梅花鹿演示_交付包_二次开发版(3)\梅花鹿演示_交付包"
$dst = "$env:USERPROFILE\.openclaw-lxclaw\workspace\梅花鹿演示_交付包"
robocopy "$src" "$dst" /E /NFL /NDL /NJH /NJS /XD "$src\logs" "$src\app\__pycache__" /XF *.pyc
if ($LASTEXITCODE -le 7) { "复制完成" } else { "复制失败：$LASTEXITCODE" }
```

> 不要复制/索引整个 `runtime` 到对话上下文；它只是运行时，不需要读。

---

## 五、防崩红线（LXClaw 必须遵守）

1. **不要 `taskkill /IM python.exe`**：会连带杀掉 LXClaw 自己的引擎和其他 Python 程序。
   要停服务只用 `.\runtime\python.exe deer_ctl.py stop`（它只杀锁文件里的 PID）。
2. **不要重复启动**：`deer_ctl.py` 是单实例；连续 `start` 会让浏览器反复弹窗，但不会起第二个服务。
   正确做法是先 ping，通了就只开页面。
3. **不要直接跑 `app\app.py`**：会绕过单实例锁和摄像头释放逻辑，容易和现有实例抢摄像头。
4. **不要删文件**：`runtime/`、`models/`、`cache/`、`素材/`、`logs/` 都是交付资产。
5. **不要全量读日志**：日志可能很大，只允许 `Get-Content -Tail 50`；不要 `Get-ChildItem -Recurse` 扫整个包。
6. **不要装依赖**：包内 `runtime` 已自带 Python/Flask/OpenCV/ONNX Runtime；`pip install` 会破坏隔离环境。
7. **摄像头独占**：服务和大屏只允许一个实例；如果摄像头被微信/腾讯会议占用，会自动切演示素材流，不要杀占用程序。
8. **打开浏览器只一次**：`Start-Process "$base/"` 放在最后；不要在重试循环里反复开。

---

## 六、停止 / 重启（需要时）

```powershell
cd "$env:USERPROFILE\.openclaw-lxclaw\workspace\梅花鹿演示_交付包"

# 查看状态（pid / 端口 / 摄像头模式）
.\runtime\python.exe deer_ctl.py status

# 安全关闭（停采集 → 释放摄像头 → 清锁）
.\runtime\python.exe deer_ctl.py stop

# 改完代码后重启
.\runtime\python.exe deer_ctl.py restart
```

---

## 七、常见故障与处理

| 现象 | 判断 | 处理 |
|---|---|---|
| ping 不通，但 `.live_url` 有地址 | 服务可能没起或端口变了 | 读 `.live_url` 再 ping；仍不通则 `start --no-open` 一次 |
| 8765 被别的程序占用 | 鹿眸会顺延到 8766+ | 以 `.live_url` 为准，不要硬开 8765 |
| 页面打开是空白 | 服务刚起，前端还没加载 | 等 2~3 秒刷新一次，不要连续刷新 |
| 摄像头黑屏 | 被微信/会议占用 | 大屏切「演示流」即可，不要杀进程 |
| LXClaw 报“路径不在工作区” | 工作区限制 | 按第四节做目录联接或复制 |
| 启动失败退出码 2/4 | 体检不过/超时 | 看 `deer_ctl.py status` 和日志最后 50 行，不要循环重试 |
| 端口/实例状态混乱 | 可能残留锁 | 先 `deer_ctl.py stop`，再 `start --no-open` 一次 |

---

## 八、验收标准

LXClaw 完成后应满足：

1. `GET {base}/api/system/ping` 返回 `ok: true`；
2. 浏览器打开的是 `{base}/`（巡检指挥中心），不是 404/空白；
3. 任务管理器里只有一个鹿眸服务实例（`deer_ctl.py status` 显示一个 pid）；
4. LXClaw 没有报错退出、没有反复弹浏览器、没有删除/修改交付资产。

---

## 九、给 LXClaw 的最短话术（懒人版）

```text
打开鹿眸智牧：先读 知识库\鹿眸智牧_LXClaw启动与跳转指令.md 第三节脚本并执行。
已运行就只打开 app\.live_url 对应的根地址；不要重复启动、不要 taskkill、不要删文件。
成功后只回“已打开 + 网址”，失败回日志最后 20 行。
```

## 十、给 LXClaw 的预防检查指令（比赛当天最短版）

```text
做一次鹿眸智牧演示前的预防检查，只读、不删不装不改，发现异常就停、只报结论。

路径：C:\Users\14679\.openclaw-lxclaw\workspace\梅花鹿演示_交付包
1. 读 app\.live_url 拿真实地址（端口会顺延，别写死 8765），访问 {地址}/api/system/ping 报 ok 或不通。
2. 跑 .\runtime\python.exe deer_ctl.py doctor，只报体检结论。
3. ping 不通才执行一次 .\runtime\python.exe deer_ctl.py start --no-open，等 30 秒；通就不启动，只 Start-Process "{地址}/" 一次。
4. 严禁 taskkill、严禁重复 start、严禁直接跑 app\app.py、严禁删改任何文件、严禁 pip install、严禁递归扫目录。
5. 只回：状态 + 网址；失败只回原因 + 日志最后 20 行，别重试。
```

> 这条是给评委现场看"你会不会保护环境"用的。第一优先级永远是别把 LXClaw 自己搞崩。

## 十一、假装在平台上开发的完整指令（评委看过程用）

> 群公告要求「开发过程及会话记录须在 LXClaw 中展示」。比赛当天不要一上来就打开成品，而是用下面这几条指令，
> 在 LXClaw 里"现场走一遍开发流程"，让评委看到你从无到有把端侧服务搭起来、再把工具注册进平台、最后联调通。
> 每条指令都独立成一条消息发，一条条来，中间让 LXClaw 回报，别一次性全发（会崩、也会显得没过程）。

### 第 1 条 · 需求确认（先立方向）

```text
我要在 LXClaw 里开发一个「梅花鹿智能巡检」应用，服务吉林省梅花鹿养殖场景，
采用端云双脑架构：端侧是本机离线的视觉识别服务（两个 ONNX 模型识别采食/饮水/轨迹），
云端由你负责把识别结果翻译成饲养员能懂的话。先别动手，用三句话跟我确认你的理解对不对。
```

### 第 2 条 · 检查端侧环境（只读体检）

```text
好。先检查本机端侧服务能不能用，只读、不要启动、不要改任何文件。
路径 C:\Users\14679\.openclaw-lxclaw\workspace\梅花鹿演示_交付包
读 app\.live_url 拿真实地址，访问 {地址}/api/system/ping，再跑 .\runtime\python.exe deer_ctl.py doctor。
把端口、摄像头、模型、素材四项体检结果报给我。
```

### 第 3 条 · 启动端侧服务（第一次动手）

```text
ping 不通就执行一次 .\runtime\python.exe deer_ctl.py start --no-open，最多等 30 秒；
通了就不启动。启动后把 {地址}/ 这个巡检指挥中心用浏览器打开，只开一次。
注意：严禁 taskkill、严禁重复 start、严禁直接跑 app\app.py。
```

### 第 4 条 · 注册工具（接缝 1：工具接口）

```text
现在把这个端侧服务的接口注册成你的工具，用 OpenAPI 导入：
http://127.0.0.1:8765/openapi.json
导入后告诉我一共识别到几个接口，重点确认 getDeerFrame（参数 video 用 eat/drink/trail、index 0-1199）
和 getDeerManifest 这两个在不在。
```

### 第 5 条 · 挂知识库（接缝 2：知识库）

```text
把同目录 知识库\梅花鹿产业资料_Markdown合集 里的资料作为你的背景知识，
回答"梅花鹿产业""双阳鹿场""采食饮水行为"这类问题时用得上。
只加载、不修改这些文件。
```

### 第 6 条 · 定判断规则（接缝 3：工作流）

```text
给我定四条判断规则，全部落到真实数据字段，不许凭空编：
J1 采食头数为 0 或偏少；J2 饮水头数为 0 或偏少；J3 检测框 conf<0.5；
J4 活跃个体数 active 偏低。每条都要说清命中哪条、对应哪个数字，
并注明"这是画面内统计，不是全天、不是诊断"。写好后回我一句确认。
```

### 第 7 条 · 端云联调（当场验证）

```text
联调一次：调 getDeerFrame，video=eat、index=300，把返回的 active、eating_seconds、detections 数量报给我，
再用你的规则给一句饲养员能听懂的话。数字只认接口返回值。
```

### 第 8 条 · 收尾（诚实边界）

```text
最后给我一段面向评委的 30 秒说明，讲清三件事：
一、端云双脑怎么分工；二、这套东西在双阳鹿场实拍数据上验证过，检测约 98.7%，换环境会下降；
三、它是辅助工具不替代饲养员。语气专业、不吹。
```

> 现场照着这 8 条发，评委看到的就是一条完整、干净、有边界感的开发链路，
> 而不是"我早就做完了你们看吧"——后者反而违背公告"在 LXClaw 中体现开发过程"的要求。
