# Codex 后台命令安装任务

在目标机上以运行 Codex App Server 的账户完成安装和验收。收据和工具目录由 Waystone 维护，本机 Codex 注册、依赖目录和运行状态由实际运行账户维护。

1. 确认 Waystone 安装了 `tool:bg-bash`，定位 item 目录和其中的 `config/paths.json`。使用目标指定的 Node，确认能访问配置的 state 目录。以下命令中的 `item`、`state` 和 `node` 是目标机实际路径。
2. 在 `state/runtime` 安装锁定依赖。用当前 Node 对应的 npm，把临时目录和 npm cache 放在任务工作区。依赖放在 state 下，Waystone 可以继续按摘要核对工具产物。

   ```sh
   (
     umask 077
     mkdir -p "$state/runtime"
     cp "$item/package.json" "$item/package-lock.json" "$state/runtime/"
     npm ci --prefix "$state/runtime" --ignore-scripts --no-audit --no-fund
   )
   ```

3. 用 `codex app-server daemon version` 查运行版本和控制套接字。默认使用当前 Codex home 的 `app-server-control/app-server-control.sock`，自管 App Server 可传入 `WAYSTONE_BG_BASH_SOCKET`。受管会话把工具结果送给承载原线程的 App Server。macOS 上启用 `desktop_queue`，私有 stdio 的 Desktop 会话用同一 Codex home 的受管 daemon 入队完成事件。该路径只入队，原 Desktop 继续负责运行回合。
4. 用 `codex mcp get bg_bash --json` 检查是否已有注册。若已有不同条目，先保留并报告；相同注册可沿用。确认名称可用时，用 `codex mcp add bg_bash -- "$node" "$item/server.mjs"` 注册。维持正常的 Codex 工具审批设置。自管套接字在注册时用 `--env WAYSTONE_BG_BASH_SOCKET=<绝对路径>` 提供。
5. 以相同账户运行 `codex sandbox -P :read-only -- /bin/true` 检查宿主沙箱。记录启动失败的具体原因。在任务的私有临时目录运行 `"$node" "$item/verify.mjs" "$(command -v codex)" "$tmp"` 验证真实 Codex 会话、沙箱交接及回传。加 `--managed` 使用正在运行的受管 daemon。验收脚本仅在合成会话内为测试工具设预授权。若本机无法启动只读沙箱，但还需验收当前已配置的权限下的回传，可加 `--configured-permissions` 运行无副作用的测试，并分别报告两种结果。
6. 用实际 App Server 的新会话确认安装身份和工具加载。报告 Waystone 版本、MCP 实际入口、起始会话的 App Server、审批、沙箱及结果回传分别验到了哪一步。

工具要求 Codex 随调用提供调用线程、沙箱策略和 launcher，由 launcher 执行命令。目录或 namespace 权限错误会作为原命令失败返回。App Server 路径在提交和回传前都核对原线程已加载，Desktop 路径核对调用方 UUID 已在本机持久化。Desktop 队列消息仅包含 job ID 和终态，原会话用 `status` 读取同一个 job 的结果与回传状态。`queued` 表示已入队，`accepted` 表示 App Server 受理工具输出。

`bg_bash(command, yield_time_ms?)` 默认最多等 5000 毫秒。传 `0` 会直接进入后台，返回 `running` 和 `job_id`，完成时回传一次。传正整数时，等待期间完成的命令直接返回退出信息和日志末尾；超过等待时间的命令继续运行。调用方的 MCP 超时应留出相应的等待时间。

命令继承启动 MCP 服务时的 `umask`。例如在 `0022` 下，普通重定向新建的文件通常为 `0644`。私密任务可在命令开头写 `umask 077`，随后新建的普通文件通常为 `0600`。工具自己的任务目录和日志始终按 `0700` 和 `0600` 创建。

回执的 `execution_context` 包含实际 Bash 在执行命令前的物理工作目录 `cwd` 和四位八进制 `umask`。这两个值包含 Bash 启动脚本的影响。后台启动时，工具最多预留 250 毫秒等候这两个值。若首个回执为 `null`，可稍后用 `status({job_id})` 查看。若 Bash 未启动或启动器关闭了采集通道，该值保持 `null`。

每个新任务在自己的状态目录分别保存完整的 `stdout.log` 和 `stderr.log`。受管 App Server 的自动完成通知在两路正文合计不超过 128 字节时附上全文，更长时给出退出信息、任务 ID 和读取提示。Desktop 队列始终只发任务 ID 和终态。

`status({job_id})` 默认显示每路最后 8192 字节。查看先前片段可用 `status({job_id, stream: "stderr", offset: 0, limit: 4096})`，继续读取时把该路 `output_ranges.stderr.end` 传给下一次的 `offset`。偏移量按字节从零计算。旧任务仍可查询，旧版截掉的字节无法补回。

终态先落盘。提交回传前的连接或会话校验失败时，worker 最多重试三次，已执行的命令只运行一次。发送后的接收结果不确定时记录为 `unknown`，由会话核对。运行记录和日志保留在 state 下，磁盘用量由本机管理。

结果由承载线程的进程接收，这个进程到时可能已经不在：`codex exec` 跑完即退出，终端会话或 Codex Desktop 会被关掉，受管 App Server 会卸载空闲的线程。worker 启动后不挂在任何进程名下，Codex Desktop 退出时按父进程清理子进程也不会带走它和正在跑的命令，所以它比这些宿主活得久。命令结束后，原宿主已退出而事件仍在队列里的，worker 让受管 App Server 载入该线程并执行事件；受管 App Server 已卸载线程的，worker 重新载入后再投递；投递失败的，重新入队。宿主还在时由宿主自己取走事件。Codex 只允许一个进程写同一线程，别的进程已承载该线程时载入会被拒绝，事件留给那个进程。这一步的结果记在任务目录的 `adoption.json`。接管的一轮在受管 App Server 上无界面运行，它卸载线程（空闲约一分钟）后其他宿主才能再写这个线程。
