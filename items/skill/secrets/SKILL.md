---
name: secrets
description: 命令或脚本需要受管 API 密钥或其他环境变量凭据时使用。查找可用条目，检查已配置的凭据来源，用 secret-run 注入一个凭据并运行命令。
---

# 使用凭据

- 用 `secret-run --list` 查看已配置的条目名。SOPS 从密文中取名，1Password 从目标配置中取名，两者都无需解密或登录。
- 用 `secret-run --check <name>` 检查指定条目是否可用。SOPS 会解密并校验库，1Password 会解析该字段并仅报告成功或失败。省略名字时，SOPS 检查整个库，1Password 仅检查本地配置和 CLI。
- 使用 SOPS 且同一服务有多条条目时，默认用不带后缀的那条，`-fallback` 是备用账号；两条注入的变量名不同（对应关系见 store README）。额度或配额不足时换一条继续，结束时报告哪条失败、换成了哪条、提醒充值；不要因为换 key 中断任务，也不要切了不说。
- 用 `secret-run <name> -- CMD [ARG...]` 运行实际用到凭据的程序。若命令不在 PATH，可直接运行此 skill 目录内的 `scripts/secret-run`。由程序自己读取环境变量。
- 目标变量已经存在时（包括空字符串），命令会拒绝覆盖。确认应使用哪个来源后，可用 `env -u VARIABLE secret-run <name> -- CMD ...` 运行一次。
- 每次注入一个变量。其他受管变量会从子进程环境剔除，嵌套调用最终也只有内层选中的变量。
- 不把值送进模型上下文、命令行参数、工具输出、日志或提交内容；需要说明时只报存在性、权限、格式或认证结果，不要先打印再脱敏。
- 避免直接解密查看值、打印环境或请求头、开启 shell 跟踪或回显原始异常。子进程及其后代可访问注入变量；同 UID/root 不被隔离。
- 持有或注入凭据不新增发送、上传、启动任务、费用或数据外发的授权。
- 文件形态的凭据暂未支持：`--file <name>` 会以 `file credentials are not implemented` 开头的信息失败（退出码 3）。不要用"先解密再写临时文件"绕开。
- 需要文件形态、或多于一个变量时（后者没有对应参数），向用户说明四件事：任务、需要的
  凭据形态、为什么现有入口不行、可能的候选办法。
- 使用 SOPS 时，条目对应哪个账号、各自何时使用，以及编辑、轮换、推送的规程，都在 store 仓的 README 里
  （路径见本 skill 目录 `config/paths.json` 的 `store`）。维护只在持有私钥的机器上做，其他机器的
  store 目录只有推送过去的密文。

## 配置凭据来源

目标的 `items["skill:secrets"].paths` 生成此 skill 的 `config/paths.json`。未设置 `provider` 时沿用现有的 SOPS/age 配置。为特定目标选择 1Password 时，可按下列虚构示例填写 `paths`。

```json
{
  "provider": "1password",
  "executable": "/example/bin/op",
  "entries": {
    "demo": {"env": "DEMO_KEY", "reference": "op://fictional-vault/fictional-item/fictional-field"}
  }
}
```

为每个名字配置一个唯一的环境变量和一个固定的字段引用。引用支持 vault、item、可选 section 和 field。含特殊字符的名称可改用 ID。真实引用只保存在私有目标及其安装产物中。运行时，CLI 仅收到所选引用。其他受管变量、继承的引用以及 1Password 的认证变量均不传给最终命令。应用仍须避免打印凭据。[1Password CLI 文档](https://developer.1password.com/docs/cli/reference/commands/run/)

已有本机凭据管理器时，`paths` 可设为 `{"provider":"delegate","executable":"/example/bin/credential-runner"}`。可选的 `arguments` 是放在程序名之后的固定字符串数组。Windows 可将解释器 EXE 设为 `executable`，脚本路径置于 `arguments`。随后原样传递 `--list`、`--check [NAME]` 或 `NAME -- CMD [ARG...]`，不经 shell。委托程序负责条目名、访问控制、子进程环境和安全输出。列表只返回条目名，无名检查只查本地就绪状态。映射和认证细节由该程序私下管理。

嵌入现有启动程序时，可在独立的 Python 进程中加载此目录的 `scripts/secret_run.py`，调用 `run(args, paths=配置字典)`。传入的配置由启动程序提供，使用与 `config/paths.json` 相同的格式和校验。该入口可替换当前进程或以命令退出码结束。配置或参数错误会抛出 `Failure`，其 `code` 可作为退出码。
