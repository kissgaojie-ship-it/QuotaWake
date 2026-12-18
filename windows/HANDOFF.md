# QuotaWake · Windows 交接

**分支：** `windows-port`　**基线：** `v1.5.2`　**目标：** 原生 Windows 10/11 x64（先验收 Windows 11）。

> 这是开发预览，不是已经发布的 Windows 安装包。已在 macOS 上运行共享测试和模拟服务；不把跨平台模拟视作原生 Windows 验收。原版 macOS 应用不需要安装在 Windows 上。

## 复制给 Windows Codex

> 请在 QuotaWake 的 windows-port 分支接手。先读 windows/HANDOFF.md 与项目指令，检查工作树，保留所有已有修改。优先验证原生 Windows 桌面端、Python、codex.exe 和离线测试，然后做只读 doctor。修复实机差异、完成托盘和定时恢复、打包可回滚的 Windows 便携版。保留只读入口，默认关闭自动恢复。工作区与个人账号绝不混用；禁止用真实会话试发、替我开启续跑、切换账号、改登录信息或改 Codex 应用。需要实发、开机启动、安装或发布时先问我。提交前报告测试命令、实际输出摘要、未验项和回滚方法。

## 1. 先把环境与基线确认清楚

使用原生 Windows PowerShell，**不是 WSL**。选择与桌面端相同的标准用户、同一登录环境；不需要管理员。初次克隆可使用 GitHub CLI：

```powershell
gh repo clone kissgaojie-ship-it/QuotaWake QuotaWake -- --branch windows-port
cd QuotaWake
git status -sb
git log -1 --oneline
```

已有仓库时先检查未提交修改；工作树干净再 `git fetch origin` 和 `git switch windows-port`。如果收到的是源码 ZIP，先完整解压，进入含 README.md、windows、tests、skills 的根目录；没有 Git 元数据也能测试，不要猜测远端历史。

建议 CPython 3.11 或 3.12 x64，含 Tcl/Tk 和 py 启动器。不依赖第三方 Python 包。没有 `py` 时用已核验的 Python 3 绝对路径替换 `py -3`。以下测试不要求登录、不从真实会话读取或发送消息：

```powershell
py -3 -V
py -3 -X utf8 -B -c "import os,sys,tkinter,msvcrt; print(sys.platform,tkinter.TkVersion,bool(os.getenv('LOCALAPPDATA')))"
py -3 -X utf8 -B -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw '先处理离线测试失败，停止实机检查' }
$env:PRINT_REPLAY = '1'
try {
    py -3 -X utf8 -B tests\test_process_resume.py -v
    if ($LASTEXITCODE -ne 0) { throw '模拟失败' }
} finally { Remove-Item Env:PRINT_REPLAY -ErrorAction SilentlyContinue }
```

交接基线：66 项 unittest，包括 12 个跨进程子场景。`workspace_switch` 是工作区耗尽后切到个人账号，必须 `enabled=False`、`resume=0`、`simulated_start=0`。`workspace_late` 要等同账号真正恢复才发一次。`busy` 尝试五次后暂停；`lost` 模拟一次请求回执丢失，必须暂停、不重发。所有模拟服务使用临时目录和合成 ID。不要为“修好测试”而移除子进程白名单或允许模拟环境连接真实服务。

## 2. 实机只读检查

先确认已正常登录，至少有一个可核验的本地桌面会话。下面使用本地 Codex 查询服务，**不启动任务**。只在本地查看输出，勿上传账号、真实额度、工作区、路径、ID、日志或正文。

```powershell
Get-Command codex.exe -CommandType Application -All | Select-Object Source
# 如果没有找到或有多个候选，先核实受信任的原生可执行文件。
# 仅在当前 PowerShell 窗口指定完整路径，示例需替换：
# $env:CODEX_USAGE_CODEX_BINARY = 'C:\path\to\codex.exe'

$engine = '.\skills\codex-usage\scripts\autoresume.py'
py -3 -X utf8 -B $engine --status
py -3 -X utf8 -B $engine --doctor
if ($LASTEXITCODE -ne 0) { throw '只读自检未通过，不进入自动恢复' }
py -3 -X utf8 -B .\windows\preview.py --console
py -3 -X utf8 -B .\windows\preview.py
```

- 仅接受用绝对路径指定的可信原生 `.exe`，或从绝对 PATH 条目找到的 `codex.exe`。仅有 npm 的 `.cmd` 或 `.ps1` 包装器时，不要改用 shell 执行。找不到兼容的原生程序就停下来说明。
- 首次 `--status` 应为关闭，已有状态不可覆盖。doctor 通过时退出码为 0，恢复和发送请求都应为 0；未通过或检查忙碌为 2。它不能证明真实写入权可用。若桌面和 CLI 看见的会话库不同，请先定位环境差异，不能放宽身份校验。
- 切换工作区与个人账号后，能看到个人额度不代表当前会话也属于该账号。若设置了 CODEX_THREAD_ID，doctor 只核对该 ID；不匹配时停止，不改用最近会话。请由用户在目标账号自己的桌面会话中重新自检，不伪造会话变量。
- `windows\preview.cmd` 也能打开简体中文只读窗口。它只显示额度、重置时间和本机任务计数，每 5 分钟刷新额度；**没有启用或自动发送入口**。窗口关闭不改变已有授权。不要在预览模式启动另一个调度器。
- 状态目录：`%LOCALAPPDATA%\QuotaWake\Recovery\`。新用户执行只读命令不应创建该目录、锁文件或状态文件。检查目录实际 ACL，不要把 POSIX 模式位视作 Windows 权限证明。不要复制 Mac 的状态、账号绑定或待发队列。

## 3. 代码地图与待办

| 位置 | 已有功能 | Windows 接手重点 |
| --- | --- | --- |
| [preview.py](preview.py) | Tk 只读窗口、控制台状态、自检 | 保留此入口。另接正式控制器、托盘、确认框、退出和提示。 |
| [codex_usage.py](../skills/codex-usage/scripts/codex_usage.py) | CLI 发现、UTF-8 stdio、进程参数、用量格式化 | 核验原生 CLI 版本、中文与空格路径、无控制台闪烁。 |
| [autoresume.py](../skills/codex-usage/scripts/autoresume.py) | 读写白名单、账号与状态、锁、worker | 实测空文件首字节锁冲突、临时文件关闭后替换、失败不丢旧状态、禁用与写入竞争。 |
| [recovery.py](../skills/codex-usage/scripts/recovery.py) | 已有真实窗口判定、原会话复核、限次、退避 | 直接复用，不写另一套“猜恢复时间”算法。 |
| [macOS 控制器](../menubar/Sources/QuotaWake/main.swift) | 状态机、计时器、停止优先、唤醒和提示 | 参考交互，不在 Windows 编译 Swift。 |
| [移植测试](../tests/test_windows_port.py) / [进程回放](../tests/test_process_resume.py) | 时间、进程和身份测试 | 在原生系统跑；补托盘单实例、长路径、锁争用、睡眠和关机重启回归。 |

### 正式控制器的接口约定

- `--status` 仅读本地状态，`--doctor` 只读核验。其余操作会影响状态或真实会话，开发调试只能对隔离模拟服务使用。关闭时只查显示用额度，不扫会话。
- 用户明确确认并通过预检后才能调用 `--enable`。授权后控制器负责调用 `--tick`，按结果中的 `nextCheck`（Unix 秒）安排单次唤醒，复用 `usage` 刷新 UI。`--tick` 可能启动真实 worker；不要另调 `--worker`。不要用定时任务盲目发送或每几秒遍历会话。
- 复核请求串行化，唤醒与定时器同时触发只执行一次；到点重读真实许可。睡眠期间不能保证准点。`--disable` 优先于在途刷新，丢弃旧结果，停止后续调度；不影响已接受的任务。`--clear-paused` 只释放对后续新故障的锁定，不删除限次记录。
- 展示 `summary`、`tasks[].id/state/detail`、`alerts` 和下次检查。状态有 waiting / queued / continued / paused。仅展示短 ID，已继续不代表任务成功完成。
- 普通账号与工作区分别核验，不以计划名称、同一邮箱或有剩余额度判断归属。账号摘要不符应停止，绝不将另一账号的许可用于旧任务。用户明确改用新账号时重新授权，只接管此后新发生的失败。
- 只处理最新一轮结构化 `failed + usageLimitExceeded`。主动停止、鉴权失败、上下文超长、普通限流、已有新消息、会话归档、版本变化均不自动发。仅用原 ID 的 `thread/resume` 和 `turn/start`，固定输入「继续」，不新建、不强抢、不代答工具批准。每会话滚动一小时最多 5 次，明确未受理才退避 30/60/120/240 秒；回执不明立即暂停。
- 优先交付免安装的便携目录，保留用户配置，默认不开机启动。若选择冻结 Python 为 EXE，注意当前 worker 使用 `sys.executable + 脚本路径`，必须单独设计冻结后的子命令入口并重跑全套模拟，防止递归启动主窗口。

## 4. 交付标准

在 Windows 上记录操作系统与 Python 版本、测试通过数及失败摘要、doctor 退出码和只读计数、托盘/唤醒/退出测试、打包方式与回滚步骤。只有实际运行过才写“通过”。实机发消息、安装登录项、发布 EXE 或合并主分支前另行确认。未授权前保留只读预览，不改登录信息、Codex 应用文件、全局配置或系统权限。
