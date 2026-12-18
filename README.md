# QuotaWake

> **Windows 开发分支** · [Windows Codex 交接与验收](windows/HANDOFF.md) · [只读预览](windows/preview.py)
> 已有 Python 后端兼容改动和只读窗口。原生 Windows 验收、托盘、自动调度与打包尚未完成。以下为 macOS 版本说明。

**额度恢复，原会话接着跑。** 在 Mac 菜单栏查看 Codex 的 5 小时和每周额度，按服务器给出的重置时间复查。自动续跑默认关闭。

A macOS menu bar companion for Codex. It watches real quota windows and can resume the **same** interrupted thread once ordinary usage is available again. Opt-in, local state, no keystroke automation. [English guide](README.en.md)

**macOS 13+ · Apple Silicon · Swift / Python 3 · [MIT](LICENSE)**

## 从源码运行

需要 Xcode Command Line Tools（含 Swift 和 `/usr/bin/python3`）、已登录的 Codex 桌面端，以及支持所需 app-server 接口的本地 Codex CLI。没有 pip 依赖。以下命令在项目根目录运行。

```sh
./menubar/build.sh
./menubar/build/QuotaWake.app/Contents/MacOS/QuotaWake --doctor
```

构建会运行两项 Swift 自检，生成本地临时签名的应用和压缩包，不会开启续跑。**doctor 只读**：核对额度、账号与桌面会话元数据、版本和待发队列；不请求写入权，不发送「继续」。如果它无法确认信息，请先检查登录状态和接口兼容性。

自检通过后启动：

```sh
open menubar/build/QuotaWake.app
```

点击菜单栏百分比查看各窗口的剩余额度和下次重置时间。要启用自动续跑，选择「开启自动续跑…」并确认。只处理启用后新发生的故障，不补发旧任务。

> **启用前请注意：** 这是当前账号下符合条件的桌面会话共用的开关，不限于正在查看的会话。自动发送的「继续」可能使原任务继续修改文件、运行命令或消耗额度。请勿同时启用其他自动续跑工具。

## 什么时候会发送？

| 场景 | 行为 |
| --- | --- |
| 正常使用 | 约每 5 分钟读取一次额度，不遍历会话。菜单倒计时不发请求。 |
| 额度用尽 | 记录服务端 `resetsAt`。两个窗口都已满时等较晚的重置；提前 3 分钟预检，到点再查。 |
| 工作区点数耗尽 | 只有明确的工作区点数信号才进入这条路径。窗口重置仅是复查点；工作区仍受限时继续等待。 |
| Mac 休眠错过重置 | 唤醒后补查，不能仅凭时钟判断已恢复。 |
| 原任务被取消、有新输入、鉴权失败或上下文超长 | 不自动继续。 |
| 写入权被占用 | 不强抢。明确未受理时退避 30、60、120、240 秒；每会话每滚动小时最多 5 次尝试。 |
| 发送后回执丢失 | 暂停并提醒，不盲目重发。 |

只有最新一轮为 `failed` 且结构化错误为 `usageLimitExceeded`，才有资格进入候选。确认同一账号、两窗口可用、普通额度许可为真、无工作区或消费限制后，复核原会话 ID、失败轮次 ID、版本、模型和待发队列。必须获得原会话写入权且会话空闲，才用 `turn/start` 发送固定文本「继续」。不新建或分叉会话，不购买点数，不代答权限请求。

**等待中 → 已排队 → 已继续** 表示从本地等待到新轮次被接受，并不表示原任务已经完成。若显示「已暂停」，先打开原会话核对；清除锁定仅放行后续新故障。

## 限制和隐私

- 这是非官方的独立菜单栏应用。仅支持可核验的本地、持久、非归档、分页历史桌面会话。无法核验账号、窗口、错误、会话状态或版本时不发送。错过工作区限制信号时也可能跳过恢复。
- 通过本机 `codex app-server` 的标准输入输出通信，使用 `account/rateLimits/read`、`thread/list`、`thread/read`、`thread/turns/list`、`thread/queue/list` 等接口。部分接口是实验性的。只读自检通过不代表桌面端一定会释放写入权。
- 不直接读取登录令牌、不上传日志、不添加遥测，也不改写 Codex 应用或登录配置。Codex 自身仍需联网查询额度和执行任务。接口可能返回会话预览，工具不保存消息正文。
- 本地状态在 `~/Library/Application Support/QuotaWake/Recovery/`，包括开关、账号摘要、会话和轮次标识、版本、时间与次数。提交问题时不要附上真实状态文件、会话记录或登录信息。
- 「立即关闭自动续跑」撤销后续调度，不能撤销已受理的消息。退出应用会停止菜单栏调度，但会保留开关；已启动的工作进程可能继续运行。卸载前先关闭自动续跑并退出，再移除应用。不会安装登录项。
- 可选的 [Watcher](menubar/Sources/QuotaWakeWatcher/main.swift) 仅适用于它能识别的特定桌面安装路径，普通启动不依赖它。

## 离线验证

```sh
/usr/bin/python3 -B -m unittest discover -s tests -q
PRINT_REPLAY=1 /usr/bin/python3 -B tests/test_process_resume.py -v
```

第二条命令用临时主目录、模拟时钟和本地假服务重放跨进程场景，验证目标会话、发送次数、取消、延迟恢复和回执丢失，不访问真实账号。核心逻辑见 [调度与资格判定](skills/codex-usage/scripts/recovery.py)、[读写隔离与状态持久化](skills/codex-usage/scripts/autoresume.py) 和 [菜单栏](menubar/Sources/QuotaWake/main.swift)。

基于 Codex Usage Monitor 的 MIT 许可代码，原始版权声明保留在 [LICENSE](LICENSE)。
