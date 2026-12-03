# Item 是什么

Item 是 Waystone 独立分发、更新和记录本机归属的单位。一个目录和一份 `ITEM.json` 对应一个 item，其中可以有多种内容和多个安装入口。

这样组织是为了让总包能按条目发现、构建、更新和检查。适用范围、部署入口及依赖由 item 声明；不同机器的实际路径和运行参数由目标配置提供。

共享 item 包括 `policy:global`、`skill:session-view` 和 `skill:secrets`。

## 内容有哪些用途

下面是帮助理解内容的分类，不是代码里强制要求填写的 `kind`。一个 item 可以同时承担多种用途。

| 用途 | 是什么 | 当前例子 |
|---|---|---|
| **Policy** | 给 harness 会话提供日常工作的通用约定。 | `policy:global` 生成全局 `AGENTS.md`。 |
| **Skill** | 让 agent 知道某项能力何时、如何使用；入口是 `SKILL.md`，其他资料按需读取。 | `skill:session-view`。 |
| **工具** | agent 或人可以运行的命令和代码。 | `tool:bg-bash`。 |
| **Setup** | 分发启动器和安装指南，检查需要在宿主机合并的设置。 | `setup:agy`。 |
| **Knowledge** | 一张 Markdown 卡，按目标独立管理，适合记录可复用的流程或已验证的故障。 | [工作区文档](../items/knowledge/workspace-documents/workspace-documents.md)。 |

## 什么时候合，什么时候拆

- **一起管理就合成一个 item。** 如果说明和工具适用同一组目标，并且希望一起更新或接管，使用同一个 ID。比如 `skill:session-view` 用 `install` 同时声明 skill 和 bin 入口。人和脚本可以直接调用命令，目录内仍可按职责保留 `SKILL.md`、`bin/` 和 `lib/`。
- **需要独立管理就拆成两个 item。** 例如某台机器只需命令，或者要长期维护自己的工具实现、同时继续接收总包的 skill 更新。此时让 skill 通过 `requires` 声明工具依赖。落实 skill 时会处理该依赖，同时保留标为 `local` 的工具，因此要考虑新版说明和本机工具的兼容性。

`skill:secrets` 同时声明 skill 和 bin 入口，让使用说明和 `secret-run` 一起更新。

## 条目如何声明

构建器自动发现 `items/<类型>/<名称>/ITEM.json`，ID 为 `<类型>:<名称>`。例如 [skill:session-view 的声明](../items/skill/session-view/ITEM.json)指定 skill 和命令入口、由目标生成的配置，以及 Node 可执行文件检查。目标配置提供实际路径。

item 可在 `target_defaults` 声明缺省值，目标配置以同名字段覆盖。比如 `skill:secrets` 的 `python` 默认为 `/usr/bin/python3`，构建器用同一值生成单行绝对路径文件（`format: "absolute_path"`）及可执行文件检查。可以在 `items["skill:secrets"].python` 显式指定解释器。需要读取本机源码时，`local_source` 由该机器的目标配置登记。

`ITEM.json` 可以有简短的 `note` 给维护者使用；它是部署声明，不会被复制进 agent 使用的 skill 或工具。Skill 自身面向 agent 的描述仍放在 `SKILL.md` 中。

可选的 `guide` 指向 item 内的一份普通文件，例如 `"guide": "INSTALL.md"`。`apply` 随 item 分发该文件，`doctor` 在对应条目报告活跃安装目录下的指南绝对路径。需要合并宿主机设置时，按该指南操作后重新运行 `doctor`。

执行文件检查可用 `prefer_from_object: ["对象字段", "路径字段"]` 选择嵌套的目标路径。嵌套字段存在时会校验该值。缺省时沿用 `from_target`。例如 `skill:secrets` 会优先检查 `paths.executable`，旧目标继续检查 `sops`。

`checks` 中的 `json-value` 通过 `from_target` 指定目标配置中的 JSON 文件路径，用 `keys` 逐层定位字段。三种期望值来源选填其一。

- `equals_target` 读取 `targets/*.json` 中该 item 的一个配置值。
- `equals` 直接声明 JSON 值，例如 `"equals": true`。
- `equals_installed` 指定 item 内已经构建的路径，例如 `"equals_installed": "bin/statusline.py"`，以其活跃安装绝对路径作为期望值。

这些 JSON 值由 `doctor` 核对，安装和设置合并可以分两步进行。 [setup:agy 的声明](../items/setup/agy/ITEM.json)

`"private": "directories"` 将产物目录设为 `0700`。`"private": "all"` 还会移除普通文件的组和其他用户权限，保留所有者的执行位。构建器保留符号链接目标的原有权限。

## Skill 参考资料和知识卡

`session-view` 的 [SKILL.md](../items/skill/session-view/SKILL.md) 提供入口和常用路径，详细用法和 Codex、DSH、Kimi、Antigravity 的会话格式放在同一 skill 的 `references/`。独立工具可用命令帮助和安装指南说明参数与接入方式。通用 API 和软件行为优先查维护方的文档。本机专属流程、配置和已验证的故障适合保留为知识卡。

每个 `knowledge:<名称>` 有一份 `ITEM.json` 和一份 UTF-8 Markdown 正文，正文文件名为 `<名称>.md`，都放在总仓的 item 目录。只发给部分机器的卡用 `scope` 声明目标，例如 `scope: ["gpu-host"]`。`local_source` 用于 skill 和工具的本机源码。

`ITEM.json` 的 `knowledge` 声明包含 `title`、`topic` 和 `description`。构建器按目标选卡，用 `topic` 生成任务分组，用 `description` 说明何时读该卡。选填的 `symptom` 是一行可区分问题的报错或症状和环境条件。卡有多个故障小节时，用 `symptoms` 列出各条 `text` 和对应的 `anchor`，让症状索引直接跳到小节。

目标配置的 `knowledge_description` 控制 skill 目录里的触发说明，保持简短并突出本机任务。省略时使用通用描述。目标配置里的 Codex、DSH 和 agy 共用同一份生成的 skill，卡片在 `references/` 下按文件名互链，发布记录为 `generated:knowledge`。目标没有卡时，构建不会生成该入口。

卡片在主仓更新，发布时随同一次 release 带到目标机。按单张 `knowledge:*` 执行 `apply` 也会一起刷新该目标的卡片集合和生成入口。 `doctor` 核对每张卡的安装摘要和索引链接，以及各 harness 的安装入口。

## Policy 和 AGENTS.md

`policy:global` 生成每个 harness 的全局 `AGENTS.md`，由**模板**和**片段**组成。

- 模板是 [条目声明](../items/policy/global/ITEM.json) 里的 `policy.slots`，只描述章节顺序。
- 片段是 `fragments/*.md`，每段自带小标题，声明 `slot`，可选 `scope`（哪些机器，默认全部）、`harness`（哪些 harness，默认全部）和 `order`（槽位内顺序）。

构建器按目标机器和 harness 过滤片段，按槽位顺序用空行拼接，输出 `rendered/<harness>.md`，各 harness 的 policy 入口分别指向对应文件。空槽位自动消失，片段里的条件用声明表达，不在模板里写分支。

`scope` 决定机器维度，`harness` 决定 harness 维度，两者互相独立：同一台机器上 Codex 和 DSH 可以不同，不同机器的同一 harness 也可以不同。例如并行协作片段按 harness 选择，`local-ops` 中的盘位、GPU 和代理约定按机器选择。

机器专属内容可在总仓登记普通片段，随 Git 版本管理。全局 policy 放日常通用约定，具体用法放在相应的 skill 或工具里。示例目标的 Codex、DSH、Antigravity CLI 全局 `AGENTS.md` 分别链接到 `rendered/codex.md`、`rendered/dsh.md`、`rendered/agy.md`。各工作区自己的 `AGENTS.md` 由各工作区管理。

## 源码、构建产物和本机工作副本

```text
总包：items/ + targets/example.json
             ↓ 构建
       artifacts/ 构建缓存
             ↓ 落实
~/.local/share/waystone/items/   本机活跃工作副本
             ↓ 软链接
Codex、DSH、Antigravity CLI 和命令入口
```

以 `session-view` 为例，三个 harness 的 skill 入口指向本机工作副本的 `items/skill/session-view/`，`~/bin/session-view` 指向该目录下的 `bin/session-view`。`artifacts/` 是构建缓存，harness 平时读取的是工作副本。

## 共享内容和本机修改

`scope` 表示总包计划把 item 发给哪些目标。本机记录中的 `owner` 表示版本由总包还是本机维护。

如果本机需要调整一个已安装的 item，可以直接修改本机工作副本并标记为 `local`。之后共享发布会跳过这个 item，其他由总包维护的条目仍可更新。未标记的修改会在落实前报告。 [条目归属](design.md#共享版本和本机版本)

例如，标记 `skill:session-view` 为 `local` 时，说明、启动器和工具实现由本机一起维护。

目标机可以在 `items.<ID>.local_source` 登记 skill、工具的本机源码目录。知识卡统一放在总仓。构建器在该机器读取源，发布只更新产物。会话记录、游标、缓存和其他运行状态独立维护。
