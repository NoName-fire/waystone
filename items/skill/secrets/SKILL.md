---
name: secrets
description: 命令需要使用 1Password 中的 API 密钥、密码或令牌时，用 secret-run 按登记名把一项凭据交给指定程序。也支持已配置的 SOPS/age 目标。
---

# 让命令使用 1Password 凭据

使用当前设备已安装的 `secret-run`。命令行只写登记名 `NAME`，实际需要凭据的程序从环境变量取值。可以先看 `secret-run --help` 确认当前入口的用法。

| 要做什么 | 命令 |
|---|---|
| 找出可用的登记名 | `secret-run --list` |
| 检查某项登记 | `secret-run --check NAME` |
| 让已获授权的程序使用这一项 | `secret-run NAME -- PROGRAM ARG...` |

**通过本机管理器使用 1Password。** 如果入口说明登记检查是离线的，`--list` 只列名称，`--check NAME` 核对本机登记与配置。它可以告诉你程序会收到哪个环境变量。运行 `secret-run NAME -- PROGRAM` 时才取用所选凭据。遇到专用账号，按本机入口返回的规程操作。

**直接使用 1Password CLI。** Waystone 目标显式设置 `provider: 1password` 时，`--list` 从本地配置取名，`--check` 核对本地配置和 CLI。带名字的 `--check NAME` 会通过 1Password 解析选中的字段，只报告成功或失败。运行程序时只为这次调用解析指定的一项。[1Password CLI 用法](https://developer.1password.com/docs/cli/reference/commands/run/)

只运行任务已授权使用的程序。发送消息、上传数据、启动任务或产生费用也须在本次授权范围内。程序及其后代可以读取注入的变量，避免打印环境、请求头或带值的异常。目标变量已经存在时，即使值为空，命令也会拒绝覆盖。需要文件或多个变量时，按该项的专用规程处理。`--file NAME` 返回退出码 3。

## 已配置 SOPS/age 的目标

旧目标未指定 `provider` 时沿用 SOPS/age。`--list` 从密文中列出名称。`--check NAME` 先确认名称存在，再解密并校验整个库。省略名字时直接检查整个库。`--check --stdin` 解密并校验从标准输入读到的 SOPS 密文。账号选择、轮换和备用条目按该库 README 的约定处理，换用备用账号时向用户说明原因。库路径在该安装的 `config/paths.json` 中。

## 配置入口

Waystone 依据目标的 `items["skill:secrets"].paths` 生成 `config/paths.json`。直接使用 1Password CLI 时，为每个名字配置唯一的环境变量和固定字段引用。下面使用虚构的条目。

```json
{
  "provider": "1password",
  "executable": "/example/bin/op",
  "entries": {
    "demo": {"env": "DEMO_KEY", "reference": "op://fictional-vault/fictional-item/fictional-field"}
  }
}
```

已有本机凭据管理器时，可选择 `{"provider":"delegate","executable":"/example/bin/credential-runner"}`。可选的 `arguments` 是放在可执行文件之后、用户参数之前的固定参数数组。委托程序按原样接收 `--list`、`--check [NAME]` 和 `NAME -- PROGRAM [ARG...]`，决定登记范围、检查语义和可用的专用入口。真实引用只保存在私有配置中。

宿主也可从稳定安装加载 `scripts/secret_run.py`，调用 `run(args, paths=配置字典)`。由 Waystone 生成过本机配置的安装可直接运行叶目录的 `scripts/secret-run`。
