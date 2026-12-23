# Why Not Ask Bot

运行在工作站上的 Bot 桥接器。让同事在企业微信里给机器人发文本、图片或图文委托，由桥接器审核，再交给本机 OpenCode V2 的 `build` 执行，结果回到原会话。

当前版本：`v0.4.10`。

[项目与架构](#一项目与架构) · [AI 配置与运维指南](#二ai-配置与运维指南)

## 一、项目与架构

### 能做什么

- 支持企微私聊和群聊 `@`，通过官方 SDK 建立长连接，工作站无需暴露公网回调端口。一套后台可管理多个独立 Bot 账号，每个 Bot 使用自己的凭据、资源、角色和会话；飞书、钉钉暂未接入。
- 私聊可直接发截图；私聊和群聊 `@` 都可把说明和截图一起发。支持 PNG、JPEG、GIF 和 WebP，每条最多 5 张。Bridge 会按需缩小或压缩静态图片，把动图转换为按帧编号的静态分镜；审核和执行使用同一份处理后的图像。从企微表情面板发送的贴纸如果未触发平台回调，可改用普通图片发送。从 `v0.4.6` 起，新图片以内联附件保存到 OpenCode 消息历史，供桌面端显示缩略图。
- 可选启用企微人员登记门禁。未登记人员只能发送整条 `【userInit:你的企微姓名】`，桥接器按当前 Bot 调用 `wecom-cli` 通讯录搜索，并只在返回人员标识与当前回调身份完全一致时缓存姓名、别名、部门和职务；登记成功只证明身份，仍需通过现有 RBAC。
- 复用已运行的 OpenCode 服务、模型、工具、Skill 和 MCP。桥接器只给自己管理的 `sessionID` 下发权限，个人 OpenCode 会话继续使用原权限。可在 OpenCode Web 查看机器人会话记录；桥接运行任务时，避免在同一机器人会话同时发消息。
- 接收委托后即返回任务编号和可复制的查询、取消命令。审核、排队、执行和回送企微期间均可请求取消，也可以基于先前任务继续委托。工作站上可用 systemd 用户服务常驻。
- OpenCode 可以登记本轮产物，任务成功后由 Bridge 向原会话发送企微原生图片或文件。管理台可查看附件投递状态、预览和下载。

### 一条委托怎么走

```mermaid
flowchart LR
    W[企微私聊或群聊] -->|长连接| I[桥接器：校验账号、会话和任务归属]
    I -->|接收回执与任务编号| W
    I -->|本轮委托| C[DeepSeek 或兼容安全审核接口]
    C -->|放行| B[桥接器：按角色授权并排队]
    B -->|角色权限、固定限制与委托| O[本机 OpenCode V2 build]
    O -->|执行状态和结果| B
    I --- S[(SQLite)]
    B --- S
    B -->|结果通知| W
```

1. **接收和审核。** 按 `(account_id, message_id)` 去重。Bridge 检查来源和会话权限；启用人员登记门禁时，未登记消息只回复登记指引。通过这些检查的委托先拿到编号，再处理图片和送审。审核模型仅判定是否触发安全拦截规则。审核拦截、接口出错或入站取消时不派发；正常请求的歧义由 OpenCode 处理。
2. **排队和执行。** 一个 `(account_id, chat_type, chat_id)` 对应一个持久 OpenCode 会话。桥接器按会话角色下发 OpenCode 权限；消息的 `[Bridge]` 部分标明上下文版本、任务和发言人，`[User]` 部分保留用户原文，图片作为同一轮的原生附件提交。同会话顺序执行；跨会话任务受路径并发策略和全局上限 `parallel_tasks` 约束。派发复核资源快照，续用会话还会核对已提交的历史任务权限。在管理台 **Bot → 任务队列** 查看队列中和执行中的任务；点击「队列中」可查看排队原因。
3. **记录和回传。** SQLite 分开记录入站、审核调用、任务和投递状态。接收回执优先使用原企微回调；审核结论和执行结果按处理结果推送到原会话。结果发送失败或未确认时，可按编号在原会话查询。重启后会与 OpenCode 核对未完成任务，状态待确认时保留相关队列顺序。

应用 **home** 默认是 `~/.wnab/`：配置在 `config/accounts.yaml`，SQLite 在 `state/bridge.sqlite`，日志在 `logs/bridge.log`，管理页运行文件在 `run/`。`data_root` 只决定会话工作目录 `<data_root>/conversations/`，每轮有独立的 `artifacts/` 和 `tmp/`；不填时跟随应用 home。

### RBAC：资源 → 角色 → 会话

| 资源 `kind` | 配置 | 示例 |
| --- | --- | --- |
| `tool` | `action`、`pattern`；Shell 可加 `workdir` | Shell 精确匹配 `git switch test` |
| `skill` | OpenCode 的 `skill` ID 和本机 `path` | 加载 `calculator` 的说明 |
| `path` | `path`、`modes`、可选 `concurrency` | `read` 读仓库；`write` 允许原生工具修改文件；`concurrency` 决定调度时是否独占写入路径 |
| `mcp` | 具体工具的 `action` | `ticket-mcp_get_ticket` |

从 `v0.4.3` 起，每个 Bot 的授权统一通过 `access` 配置。每项资源用 `description` 说明用途。角色通过 `resources` 引用资源 ID，再由 `default_role`、`direct_roles`、`group_roles` 绑定到未单独配置的会话、指定私聊和指定群。群角色对该群成员共同生效；默认角色为 `null` 时，只接收有角色的会话。私聊或群显式绑定 `null` 会停用该会话。SQLite 中的单会话绑定优先于 YAML，修改即时影响后续准入、派发和结果回传；已提交给 OpenCode 的任务不会因此自动中断。

从 `v0.4.6` 起，桥接器在每个会话的工作目录维护一份只读 `bridge-context.md`，汇总会话信息、本轮获准资源、回复风格、任务目录、附件登记命令模板和消息约定。每次任务派发时都会重新计算应有正文并与磁盘文件对比：文件缺失、格式无效或正文不一致时写入完整内容和新版本；格式有效且正文一致时沿用版本，不重写。每轮只引用相对路径与版本；完整的同版本内容仍在模型上下文中时可以复用，否则用 `read` 读取。历史 `bridge-scope.json` 不再更新。实际授权由桥接器校验并下发，读取清单不会增加权限。

`resources: []` 可用于问答和整理会话文本。需要「切到 `test` 后读代码」时，同时授予切分支的 Shell 资源和仓库的 `path` 读取资源。OpenCode 的命令规则与目录规则分别检查，`workdir` 增加外部目录权限并提示模型使用该目录，不能将一条命令硬性绑定到该目录。

路径的 `concurrency` 可填 `exclusive`（默认）或 `parallel`（允许并发），不改变 `modes` 授予的权限。不同会话只读同一目录可以并发；允许并发的可写目录适合各任务使用独立文件或子目录。两个任务的路径相同或互为父子，且任一方有独占写权限或该路径是它的 Shell `workdir` 时，任务串行。取消中或执行状态待确认的任务继续参与冲突检查。调度器根据已配置的路径判断，不跟踪 Shell 命令实际访问了哪些文件，也不限制桥接器之外的进程。

**权限边界：** RBAC 文件资源受 `data_root`、`~/code/projects/`、`~/.agents/` 和系统临时目录限制，其中 `~/.agents/` 只读。桥接配置、状态库、日志、管理页运行文件和其他会话目录不会随整目录授权开放，当前会话和本轮产物目录有自己的规则。`read`、`edit`、`write` 和 `patch` 由路径规则控制；`glob`、`grep` 按查询式检查，无法逐文件应用排除规则，当前不开放。Shell 的 `rm *` 拒绝规则优先于角色允许规则。Shell、Skill 脚本和 MCP 仍以各自的进程或上游身份运行；Code Mode 可直接发送 HTTP 请求，内置工具权限不是操作系统沙箱。

### 快速开始

#### 工作站：解压 ZIP，从浏览器管理

需要 Python 3.11+（含 `venv` 和 `pip`）、当前用户可访问的 OpenCode V2、企微智能机器人长连接凭据，以及支持 Chat Completions JSON 输出的审核接口。解压版本 ZIP，在解压目录运行：

```sh
python start.py
```

macOS / Linux 上也可以用 `python3 start.py`；Windows 上装了 Python Launcher 时可以用 `py -3 start.py`。首次运行会在解压目录创建 `.venv`，从 Python 包源安装锁定依赖。随后启动后台并打开本机管理页；再次运行会打开已有后台。`--no-browser` 只输出本机访问链接。

管理台是只读的：**总览**显示桥接、Bot 和审核数据；**Bot** 下的机器人、审核器、审核记录、消息入站记录、会话记录、**IM 用户**和**附件**支持分页。

**消息入站记录**覆盖能归属到 Bot 和会话的企微回调，包括未生成执行任务的拒绝、取消、错误和未知类型。可按状态筛选；点取消、拒绝或错误节点查看详情。历史消息按已有的入站、审核、任务及投递数据展示，升级前未落库的回调无法补录。

从 `v0.4.10` 起，列表的「类型」列和筛选区分会话、用户绑定、任务命令和未知，会话类型（群聊 / 私聊）不变。`/任务`、`/结果`、`/取消` 只查询或停止已有任务，须用纯文本发送，不产生新委托，记录为任务命令，处理流程固定为绑定检测 → 命令解析 → 命令执行 → 回送企微。`/继续 <编号> <新要求>` 会发起新委托，仍按会话记录，新要求照常走图片处理、安全审核、任务下发和 Harness 执行；续接校验未通过时，点击绑定检测后的「续接校验」节点查看原因。

**会话记录**的私聊名称取同 Bot 的已核验身份，群聊名称取同 Bot 最近会话中精确匹配的群名；缺失时使用配置中的名称，仍未知则留空。**IM 用户**页面展示身份缓存、姓名、别名、部门、职务以及首次/最近验证时间，不提供详情页。**系统设置**展示当前 YAML 配置（省略项使用默认值），凭据只显示是否已配置。

首次配置时，先从 `config/accounts.example.yaml` 复制一份到应用 home 的 `config/accounts.yaml`，按下文填写并校验。要同时运行管理台和桥接器，先用 `python start.py --prepare` 创建环境，再用环境内的 Python 前台启动：Linux/macOS 使用 `.venv/bin/python start.py --serve --start-bridge`，Windows 使用 `.venv\Scripts\python.exe start.py --serve --start-bridge`。另开终端运行 `python start.py` 打开管理台；前台进程用 `Ctrl+C` 停止。常驻使用下方的 systemd 示例或系统进程管理器。旧版已写入的 `config/bridge-enabled` 标志仍可由 `--serve` 恢复。

管理页只监听本机 `127.0.0.1`。用 `--home ~/my-bridge` 或 `WNAB_HOME` 可更改应用 home，命令行参数优先。`data_root` 和角色继续通过 `config/accounts.yaml` 管理，编辑后重启桥接器。关闭浏览器不影响后台。升级时先停止旧进程，再解压新版，保留应用 home 和原会话路径。

`admin.password` 启用 HTTP Basic 登录，覆盖管理页、静态资源和 API；省略或设为 `null` 则继续使用本机管理链接里的临时令牌。通过公网 Nginx 和 FRP 访问时，按[公网反代配置](#公网反代配置)设置密码、固定端口和 HTTPS 域名。

维护者在仓库根目录运行 `python3 build_zip.py --build-web` 可生成 `dist/why-not-ask-bot-v<版本>.zip`。需要 Node.js 20.19+（20 系列）或 22.12+ 及 npm；同事运行发布 ZIP 时只需要 Python，不需要 Node.js。ZIP 包含 React/TypeScript 源码及 Vite 编译好的静态资源，不包含 `node_modules`、`.venv`、真实配置或状态。前端开发可在 `npm --prefix webui ci` 后执行 `npm --prefix webui run dev` 持续构建，刷新 Python 服务提供的页面即可看到修改，开发时沿用同源认证。Windows / macOS 已加入平台适配，实际发布前需在对应系统验证。

#### 开发或 Linux 常驻：命令行启动

以下是 CLI 调试方式。在仓库根目录运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
install -d -m 700 ~/.wnab ~/.wnab/config
test -e ~/.wnab/config/accounts.yaml || install -m 600 config/accounts.example.yaml ~/.wnab/config/accounts.yaml
```

按[配置样例](config/accounts.example.yaml)填写 `classifier`、`opencode` 和 `accounts`。首次试跑可沿用样例的空资源 `chat` 角色，填好一个 Bot 的 `bot_id` 和 `secret` 后将它设为 `enabled: true`。详细字段见下方的[配置与授权步骤](#2-配置与授权)。

```sh
.venv/bin/why-not-ask-bot --check-config
opencode api get /api/info
.venv/bin/why-not-ask-bot
```

看到 `wecom 已认证 account=<账号 ID>` 后，私聊发「请用一句话介绍你自己」，或在群里 `@` 机器人发同样的消息。先收到任务编号，再收到完成回复，才算端到端验证通过。前台运行时用 `Ctrl+C` 停止；长期运行按下方 [systemd 步骤](#3-启动与验证)部署。

| 企微命令 | 用途 |
| --- | --- |
| `/任务 <编号>` | 查询任务状态、投递状态以及可用结果 |
| `/结果 <编号>` | 重新查看已有结果 |
| `/取消 <编号>` | 停止尚未完成的任务；已结束时可停止尚未开始的结果通知 |
| `/继续 <编号> <新要求>` | 参考旧任务发起新委托，新要求会重新审核 |

从 `v0.4.7` 起，接收回执带有实际编号和可直接复制的查询、取消命令。在原会话内每次只发一条命令，群聊先 `@` 机器人。只有发起人或账号配置的 `task_delegates` 可操作。

```text
/任务 t-0123456789abcdef
/取消 t-0123456789abcdef
```

编号在图片处理和安全审核前分配。入站处理或排队期间取消会阻止派发。正在准备 OpenCode 会话时，Bridge 会等当前准备调用结束，再停止提交。正在提交或运行的委托先显示「正在取消」，Bridge 核对提交状态并在需要时请求 OpenCode 中断。可用 `/任务` 查询最终状态。

执行完成后，取消待发送的结果通知会让整条入站记录显示「已取消」，Harness 节点仍显示「执行成功」，原结果仍可查询。如果通知正在投递，Bridge 停止后续重试，并保留本次投递的实际结果。已送达的消息和已执行的操作不能通过任务命令撤回。

### 附件回传

需要交付文件时，Agent 将文件写完并保存到本轮的 `tasks/<任务编号>/artifacts/`，按 `bridge-context.md` 的说明把待发送的相对路径写入本轮的 `tasks/<任务编号>/tmp/attachments.json`（例如 `["报告.html", "图表.png"]`），再执行 `bridge-context.md` 附件一节给出的命令模板：把其中的 `<任务编号>` 换成本轮 `[Bridge]` 的任务编号后原样执行。模板只含解释器和启动器路径，不含票据；每轮消息里不再出现命令，实际放行的只有本轮那一条。附件登记入口不可用，或解释器与应用 home 的路径无法生成可逐字放行的命令时，本轮上下文会写明「未启用附件登记」。只有通过路径、格式和大小校验的文件才会登记；实际送达以企微回执为准。

任务成功后，Bridge 先处理文字回告，再向原会话发送已登记的附件。PNG、JPEG、GIF 作为企微原生图片发送（单件最大 10 MiB），HTML 等文件作为原生文件发送（单件最大 20 MiB）。每件至少 5 字节，每个任务最多登记 10 件。每件附件分别记录投递结果；取消会停止尚未发出的附件，已发送协议帧但回执不明确时不会自动重发。

在管理台 **Bot → 附件**，列表直接显示可复制的「任务 ID」和投递状态。点「错误」查看原因；眼睛图标在右侧抽屉打开预览，下载图标与抽屉内的「下载」获取同一文件。可预览图片、浏览器支持的音视频、Markdown、代码和纯文本。HTML 显示源码，其余不支持预览的文件仍可下载。

Bridge 每天运行环境的当地时间 `00:00:00` 清理登记满 24 小时的本地附件及其记录。只清理已登记的文件；已发到企微的消息不会被撤回。

验收时可在授权的企微私聊发送「生成一份包含标题和三行示例数据的 HTML 报告，再生成一张 PNG 图表，两份都作为附件发回」。检查原会话中的文件和图片，再到管理台「Bot → 附件」核对两件都显示「已投递」。

### 仓库结构与测试

| 路径 | 内容 |
| --- | --- |
| [`bridge/wecom.py`](bridge/wecom.py) | 企微长连接、回调身份检查、回复和主动推送 |
| [`bridge/media.py`](bridge/media.py) | 企微图片下载、解密、大小检查与缩放 |
| [`bridge/config.py`](bridge/config.py)、[`bridge/policy.py`](bridge/policy.py) | 配置校验、RBAC 与 OpenCode 规则编译 |
| [`bridge/review.py`](bridge/review.py) | 安全审核规则、调用与结果校验 |
| [`bridge/service.py`](bridge/service.py)、[`bridge/store.py`](bridge/store.py) | 任务队列、授权复查、状态和消息投递 |
| [`bridge/opencode.py`](bridge/opencode.py) | OpenCode V2 会话、提交、中断与结果获取 |
| [`webui/`](webui/)、[`bridge/admin_views.py`](bridge/admin_views.py)、[`bridge/admin_records.py`](bridge/admin_records.py) | React + Ant Design 管理台、只读 API 与 SQLite 查询 |
| [`config/accounts.example.yaml`](config/accounts.example.yaml) | 带注释的可提交配置样例 |
| [`deploy/why-not-ask-bot.service`](deploy/why-not-ask-bot.service) | systemd 用户服务参考单元 |

```sh
npm --prefix webui ci
npm --prefix webui run build
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/pytest -q
```

自动化测试覆盖策略、账号隔离、任务接收和全流程取消、任务状态、企微适配、图片处理和超限回执、身份识别及管理台认证、分页、历史兼容和发布打包。测试通过与真实企微收发验证是两个独立结果。

## 二、AI 配置与运维指南

本节供在目标工作站上协助用户安装、填写配置或启动桥接器的 AI 使用。以当前仓库的 [YAML 样例](config/accounts.example.yaml)、[配置校验](bridge/config.py) 和 [CLI 入口](bridge/main.py) 为准。

### 1. 先确认当前环境

- 在程序目录检查 `.venv`，在应用 home 检查 `config/accounts.yaml`。已有配置时只编辑用户要求的字段，保留账号 ID、凭据、资源、角色和绑定。CLI 用 `--home` 选择应用 home，也能用 `--config` 显式读取其他 YAML 或旧 TOML 文件；这不会改变 SQLite 所在的 home。
- 以实际运行桥接器的 Linux 用户检查 `opencode api get /api/info`。核对 `command -v opencode` 和用户已有的执行模型。若 OpenCode 不可用，先定位服务、PATH 或认证问题，复用原有服务。
- 确认用户要接入的 Bot、审核接口和授权目标。凭据可以由用户在本机文件填写，或由已经配置的环境变量读取；检查时只输出是否已配置。真实配置应保持 `600`，避免将其内容、凭据或连接令牌输出到日志、对话和提交中。

### 2. 配置与授权

| 选项 | 填写方法 |
| --- | --- |
| `classifier.base_url` | 填 Chat Completions 的基础地址，保留服务需要的 `/v1` 等前缀，程序会追加 `/chat/completions`。支持 HTTP 和 HTTPS；HTTP 会明文传输密钥和请求。 |
| `classifier.model`、`api_key` | 填网关支持的审核模型 ID；非空 `api_key` 优先，否则读取 `key_env` 指定的变量。 |
| `classifier.prompt`、`timeout` | `prompt` 可用 YAML 多行字符串替换内置安全规则；省略或填 `null` 使用内置规则。程序固定校验放行/拦截 JSON；内置规则的拦截结论还会记录不超过 50 个字符的中文 `reason`，仅管理台展示，企微回执不包含原因。请求不指定思考强度或输出 token 预算，沿用服务默认；`timeout` 仍限制单次调用用时。 |
| `opencode.cli`、`default_model` | 填本机 CLI 名称或绝对路径，以及该 OpenCode 服务实际可用的 `provider/model[#variant]`。新任务统一使用该执行模型；旧 `complex_model` 字段可保留。 |
| `accounts[].id`、`channel`、`bot_id` | `id` 是桥接器内部稳定 ID；`channel` 填 `wecom`；`bot_id` 填企微智能机器人长连接页面的 BotID。只换同一个 Bot 的 Secret 时保留 `id`；接入不同 Bot 时使用新 `id`。 |
| `accounts[].secret`、`enabled` | 本地 `secret` 优先。需要从环境读取时将其设为 `null`，并写 `secret_env: "env:WECOM_BOT_A_SECRET"`。旧格式的 `secret_env` 会在同名变量存在时取其值，否则按明文使用。配置齐备后再设 `enabled: true`。 |
| `mention_prefix`、`task_delegates` | 都可省略。Bot 显示名含空格时填写 `@完整显示名`；代管任务只填用户明确授权的 `userid`。 |
| `accounts[].user_names`、`accounts[].group_names` | 可选。分别用企微回调中的 `userid`、`chatid` 配置显示名，如 `user_names: {"实际 userid": "张三"}`。名称用于会话展示和模型识别，授权和任务归属仍用回调 ID。 |
| `accounts[].wecom_identity` | 可选。配置后启用人员登记门禁；`cli` 填 `wecom-cli` 或绝对路径，`config_dir` 填该 CLI 的现存授权目录（例如 `~/.config/wecom`），目录不能位于 Bridge 应用 home 或 `data_root` 中。未知人员先发 `【userInit:企微姓名】`，查询失败不放行；已缓存人员在 CLI 暂时不可用时可继续按缓存处理。 |
| `accounts[].default_reply_style_markdown_path` | 可选，仅对该 Bot 生效。填绝对路径或 `~/` 开头的 `.md` / `.markdown` 路径，例如 `~/.wnab/default_reply_style.md`。放在桥接私有子目录以外；缺失或未配置时用默认口吻。 |
| `data_root`、`parallel_tasks` | 省略 `data_root` 时，工作目录跟随应用 home；可填写独立的专用目录，例如 `~/wnab-data`。已有会话保留原 `data_root`，避免 OpenCode 会话保存的工作目录发生变化。 |

回复风格文件无需注册为 Skill。桥接器把正文写入 `bridge-context.md`，只用于调整回复口吻。编辑或删除文件在下次派发时生效；修改 YAML 里的路径按常规配置流程重启桥接器。受理、取消、审核等固定提示由桥接器生成。

[企微普通消息回调](https://developer.work.weixin.qq.com/document/path/101463)不带群名或发言人姓名。启用人员登记门禁后，Bridge 会在每轮 `[Bridge]` 中标明已核实的姓名（别名）、主部门和用于区分同名成员的企微 user ID。有群名时写入会话上下文文件。未标注发言人的历史消息仍视为作者未知。

#### 企微人员登记与名称缓存

在需要登记门禁的 Bot 下配置 `wecom_identity`，省略该配置的旧账号继续原有流程：

```yaml
wecom_identity:
  cli: "wecom-cli"
  config_dir: "~/.config/wecom"
```

先安装官方 CLI（`npm install -g @wecom/cli`），在对应的 `WECOM_CLI_CONFIG_DIR` 下完成 `wecom-cli auth init` 授权。`auth show` 显示的 Bot 必须与本 Bridge 账号一致；多 Bot 需要分别指定各自的 CLI 配置目录。授权目录必须已存在，并位于 Bridge 应用 home 和 `data_root` 之外。CLI 和授权配置独立安装，不包含在 Bridge ZIP 中。systemd 等后台进程的 PATH 不一定包含 nvm，`cli` 可以直接填可运行文件的绝对路径；使用 npm 的 Node.js 启动器时还需确保该进程能找到 `node`。

在有 RBAC 角色的私聊或群聊中，未知发言人会收到 `【userInit:你的企微姓名】` 提示。发送时保留 `【】`，姓名须与企微通讯录一致；群聊先 `@` 机器人，命令不附图片或引用。Bridge 使用姓名作为 `contact users search` 的关键词，指定 `search_mode: "list"`；仅缓存候选中与回调发送者标识完全一致的本人记录，不把自报姓名直接当作已验证资料，也不导入其他候选。平台搜索仍有数量截断且无分页；找不到本人时本次登记失败，不选择其他同名人员。

登记成功后请重新发送原请求，之前被门禁拦下的消息不会重放。同一人在同一 Bot 的私聊与各个群聊共用资料，不同 Bot 隔离。重复发送登记命令可刷新姓名、别名、部门及职务，保留首次验证时间；刷新失败保留已有资料。缓存没有强制过期时间，CLI 暂时不可用时已登记人员仍按缓存进入原有审核和 RBAC 流程。登记本身不修改角色或任务归属。

新派发正文使用已验证姓名（有别名时显示为“姓名（别名）”）、企微 user id 与主部门；群名从 CLI 的最近会话列表匹配并缓存，查询失败不阻断已登记人员。姓名或别名相同的群成员由 user id 区分，不再显示“群成员 1”等编号。管理台「IM 用户」仅展示已经登记成功的记录，可按渠道、Bot 和关键词查询，无编辑、删除或详情入口。

**按用户的用途填权限：**

1. 在目标 Bot 的 `access.resources` 定义工具、Skill、路径或 MCP，写明 `description`。Skill 要核对 OpenCode 登记的 Skill ID 和本机目录；其脚本需要的命令、文件或 MCP 能力另行定义。Shell 的 `pattern` 匹配命令，`websearch` 匹配搜索词，`webfetch` 匹配 URL，`subagent` 匹配代理 ID，`generate_image` 匹配模型。`execute`、`question` 和 `browser` 使用 `*`；`question` 的交互表单目前不经企微转发，`browser` 需要连接 OpenCode Desktop。MCP 用 OpenCode 的具体 `<server>_<tool>` 动作名。
2. 在 `access.roles.<角色名>.resources` 引用上一步的资源 ID。首次连通测试可留空。授予 Shell 时按用户需要选择命令级匹配；`shell` 的 `*` 或 `execute` 的 `*` 应作为明确的授权选择，尤其是放入默认角色时。
3. 按用户指定设置默认、私聊或群角色。临时调整单个已知会话时优先用 SQLite CLI，不必改 YAML。资源改名时同步检查角色引用；已持久化的任务还带旧资源快照，改名或改定义可能使旧任务无法通过复核。

未知会话 ID 时，从程序目录执行 `.venv/bin/python -m bridge.main --discover wecom-a`（换成实际账号 ID）。一个 Bot 同时只允许一条长连接：如果该 Bot 已在运行，先征得用户同意暂停现有服务。认证后请用户私聊发送「识别ID」，或在目标群 `@` 机器人发送「识别ID」。识别模式只在终端显示 ID，不使用审核接口、不派发任务，也不会自动授权。用 `Ctrl+C` 退出后恢复原服务。

```sh
# 把 wecom-a、ID 和角色名换成实际值；若使用自定义 home，加上 --home <路径>。
.venv/bin/python -m bridge.main --access-list wecom-a
.venv/bin/python -m bridge.main --access-set wecom-a direct '实际 userid' repo-investigation
.venv/bin/python -m bridge.main --access-set wecom-a group '实际 chatid' deny
.venv/bin/python -m bridge.main --access-clear wecom-a group '实际 chatid'
```

### 3. 启动与验证

1. **预检。** 在程序目录执行 `python3 start.py --prepare`、`.venv/bin/python -m bridge.main --check-config` 和 `opencode api get /api/info`。配置校验不连企微或审核网关；检查有无现存桥接进程。
2. **选择运行方式。** [参考 unit](deploy/why-not-ask-bot.service)使用解压到 `~/software/why-not-ask-bot/` 的 ZIP 和默认应用 home。切换前等任务结束，停止旧实例，避免重复连接。若部署位置不同，调整 `WorkingDirectory`、`PATH` 和命令路径；自定义应用 home 时向 `start.py --serve` 传入 `--home`。凭据走环境变量时，要在用户服务可见的环境中配置。systemd 管理的进程不需要再注册桌面登录自启。

   ```sh
   mkdir -p ~/.config/systemd/user
   test -e ~/.config/systemd/user/why-not-ask-bot.service || install -m 644 deploy/why-not-ask-bot.service ~/.config/systemd/user/why-not-ask-bot.service
   # 核对并按需修改上面的本地 unit，再运行以下命令。
   systemd-analyze --user verify ~/.config/systemd/user/why-not-ask-bot.service
   systemctl --user daemon-reload
   systemctl --user enable --now why-not-ask-bot.service
   ```

   需要开机后无人登录也能运行时，确认 `loginctl show-user "$(id -un)" -p Linger` 显示 `Linger=yes`；必要时由具备权限的操作者执行 `loginctl enable-linger "$(id -un)"`。OpenCode 自身也需要能在开机后启动。若非登录终端报用户总线不可用，确认用户运行时目录和总线实际存在，然后在该用户下设置 `export XDG_RUNTIME_DIR="/run/user/$(id -u)"` 再试 `systemctl --user`。

3. **确认服务与业务都正常。** `systemctl --user status why-not-ask-bot` 应显示正在运行。新版参考单元通过 `--start-bridge` 随管理台启动桥接器。在同一程序目录运行 `python3 start.py` 打开已有管理页。看页面的企微连接状态和应用 home 下的 `logs/bridge.log`，再从授权会话发测试文本核对编号和结果。在 OpenCode 中打开对应会话，检查新消息的 `[Bridge]`、`[User]` 与上下文文件版本。验收图片功能时，在私聊直接发图或把截图和问题放在同一条消息里，核对模型读图结果，并在桌面端重开会话确认新图片的缩略图。旧消息的附件来源不会自动改写。

   ```sh
   journalctl --user -u why-not-ask-bot -n 60 --no-pager
   journalctl --user -u why-not-ask-bot -f
   systemctl --user restart why-not-ask-bot
   systemctl --user stop why-not-ask-bot
   ```

配置文件变更后重新跑配置校验，再重启桥接器；改 unit 后先 `daemon-reload`。`已有桥接进程使用该状态目录` 时查现有进程，不要删除锁文件或 SQLite。审核问题可在管理台打开「Bot → 审核记录」详情，也可查 `state/bridge.sqlite` 的 `review_calls`。`block` 是模型拦截，`error` 是未取得有效结论，`started` 表示尚未记录结果（例如进程中止）。通过 `inbox_seq` 关联入站消息，历史管理页测试的该字段为空。自 v0.4.1 起，`review_payloads` 保存请求体（含提示词、委托和引用）与上游响应体（含上游返回的 `reasoning_content`）。写入前脱敏当前服务使用的凭据和响应中的凭据字段，请求头、响应头不入库。旧记录继续展示已有的调用参数、状态和结构化结论。工具被拒绝时核对角色资源和固定规则。

图片下载或处理失败时，查「消息入站记录」的图片处理节点，或 `logs/bridge.log` 中的「图片读取失败」；这类失败发生在送审前。图片连接或读取超时在原有总时限内重试一次。单张下载上限为 100 MiB，按企微返回的加密数据计。动图单张上限为 20 MiB、最长边 8192 像素、最多 120 帧且所有帧画布合计最多 1.6 亿像素；超过上限会提示缩小或截短。所有图片处理后合计最多 35 MiB。审核请求记录保留图片附件项，隐藏图片数据。

图文请求超过 CLI 参数长度时，Bridge 通过 OpenCode 本机后台服务的回环地址提交附件，沿用该服务的认证。请让 Bridge 和 OpenCode 后台服务以同一用户运行，并使用同一 `XDG_STATE_HOME`（默认 `~/.local/state`）。

#### 公网反代配置

在应用 home 的 `config/accounts.yaml` 追加或更新以下配置，保留原有账号和授权。密码使用独立的长随机值；修改配置后通过 `systemctl --user restart why-not-ask-bot` 重新加载管理端。

```yaml
admin:
  port: 8765
  username: "admin"
  password: "替换成实际随机密码"
  public_origin: "https://bridge.example.com"
```

将 FRP 的本地目标设为 `127.0.0.1:8765`，启用 FRP 传输加密，并让 FRP 在网关侧的转发端口只对 Nginx 可达。为管理端使用独立的 HTTPS 域名；在该站点已有证书的 `server` 块里添加下列配置。假设 FRP 的网关侧端口是 `18765`，且与 Nginx 同机：

```nginx
location / {
    proxy_pass http://127.0.0.1:18765;
    proxy_set_header Host $http_host;
    proxy_set_header Authorization $http_authorization;
    proxy_intercept_errors off;
}
```

`public_origin` 填浏览器实际访问的 HTTPS 源地址；使用非标准端口时写上端口。Nginx 保留原始 `Host`，桥接器校验 Host，仅提供查询接口。HTTP 入口应只重定向到 HTTPS，且不要把 `Authorization` 写入网关日志。联调时确认公网页面未登录返回 `401` 和 `WWW-Authenticate`，正确登录后可以查看状态。

### 4. 从旧布局迁移

停止旧桥接服务后，把旧配置复制到新应用 home 的 `config/accounts.yaml`，用 SQLite 备份复制旧状态库到新 home 的 `state/bridge.sqlite`。保留原 `data_root` 和会话目录（例如 `~/wnab-data/conversations/`），也保留账号 ID 与 RBAC 资源 ID。启动后核对任务、会话和权限例外，再清理旧副本。应用不会自动移动或删除旧目录。
