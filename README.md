# 何不问智械 · Why Not Ask Bot

![何不问智械 Logo](webui/public/logo-128.png)

何不问智械（`why-not-ask-bot`，简称 `wnab`）把企业微信智能机器人的消息转交给你工作站上的 OpenCode V2，再把结果发回原会话。你可以为不同机器人、群聊和私聊配置不同权限，在本机管理台查看消息、任务和附件。

## 能做什么

- 支持企微私聊和群聊、文本和图片、多个 Bot，以及向原会话回传文件。
- 在交给 OpenCode 执行前审核请求，按角色发放工具、Skill 和文件资源权限；可以启用企微人员登记。
- Bot、模型、提示词、意图审核、资源、角色和会话授权都在管理台维护：模型、提示词与意图审核配置改动即生效，角色与会话授权即时生效，Bots 修改后须重启桥接。Bot Secret 与模型 API key 加密存储，不出现在配置文件里。
- 同一会话按顺序处理；不同会话可并行，写入独占路径或使用相撞的 Shell 工作目录时排队。
- 在管理台查看入站流程、审核记录、会话、任务队列及排队原因、企微用户和附件；「系统管理」下有「配置指引」（人类操作与 AI 协助两个页签）和定时任务执行记录（目前只有附件清理：首次启动立即执行，此后每天当地 00:00 执行；重启时仅在已到最近当地 00:00、上次开始早于该计划点且已满 24 小时才补做一次，跳过不记新行）。

## 快速安装

准备 Python 3.11 或更新版本、已配置模型的 OpenCode V2，以及支持长连接的企业微信智能机器人。模型集成、提示词与意图审核都在管理台配置。

1. 解压 `why-not-ask-bot-v1.1.1.zip`。源码检出则先用 `python3 build_zip.py --build-web` 打包；安装包已包含管理台，不需要 Node.js。
2. 创建仅自己能访问的 `~/.wnab/config/`（Linux / macOS：`install -d -m 700 ~/.wnab ~/.wnab/config`）。将 [`config/settings.example.yaml`](config/settings.example.yaml) 复制为 `~/.wnab/config/settings.yaml`，填写 `admin.username`、`admin.password` 和其他启动项，并生成 `encryption_key`（Base64 编码的 32 字节随机数，用于加密 Bot Secret 与模型 API key）。`admin.port` 可省略，默认 `8765`。
3. 从解压后的目录运行 `python3 start.py`（Windows 可用 `py -3 start.py`）。用配置的用户名和密码登录管理台；会话有效 24 小时。`python3 start.py --no-browser` 只输出本机地址。关掉网页不会停服务。
4. 在管理台配置模型接入、提示词、意图审核器、资源、角色和 Bot。Bot 可选默认审核器和回复风格提示词，会话可覆盖角色和审核器。「系统管理 → 配置指引」有人类版和 AI 版。Bot Secret 和模型 API Key 保存后不再显示。
5. 在「机器人管理」启动桥接，从授权私聊发一条消息，或在群里 `@` 机器人。确认收到任务编号和最终结果，再扩大使用范围。

`~/.wnab` 保存配置、状态库、日志和本地运行信息。`data_root` 决定会话工作目录；已有会话升级时保留原绝对路径。可通过 `--home` 或 `WNAB_HOME` 指定其他应用目录。

## 使用和部署

| 企微命令 | 作用 |
| --- | --- |
| `/任务 <任务 ID>` | 查看所指任务的状态和结果；也可引用该任务的消息代替编号，不能列出任务 |
| `/结果 <任务 ID>` | 读取所指任务的结果；也可引用该任务的消息代替编号 |
| `/继续 <任务 ID> <说明>` | 续接既有任务，重新审核本轮委托 |
| `/取消 <任务 ID>` | 请求取消任务或还未完成的附件投递 |

在群里按机器人要求先 `@` 它。控制命令仍受会话角色和任务归属限制；「已请求取消」不会撤回已送达的消息或附件。启用人员登记的 Bot 可按配置用 `【userInit:企微姓名】` 登记。

- **持久运行：** Linux 可用 [`deploy/wnab.service`](deploy/wnab.service) 创建 systemd 用户服务。服务默认程序目录为 `~/software/why-not-ask-bot`，需先运行 `python3 start.py --prepare`。用 `systemctl --user status wnab` 和 `journalctl --user -u wnab` 查看状态。
- **权限：** 从空资源角色开始，只按需要授权。Shell、Skill 脚本、MCP 和 Code Mode 以各自进程或上游权限运行，应用授权不是操作系统沙箱。
- **远程管理：** HTTPS 反代应设置匹配的 `admin.public_origin`，保留原始 `Host`，并把 `Authorization` 转发给应用但不写入日志。默认本机地址为 `http://127.0.0.1:8765/`。
- **本机 API：** 有权访问应用目录的本机用户可运行 `wnab --get-token`，ZIP 安装可在程序目录运行 `.venv/bin/python -m bridge.main --get-token`。命令通过标准输出返回令牌，用于调用同一管理服务的 Bearer API。
- **升级：** 先让正在处理的任务结束，停止旧实例并保留一份数据库与配置备份。升级到 1.1.x 前确认已填写管理员用户名和密码，若原端口为 `0`，改为 `8765` 或其他固定端口。启动后用登录页重新登录。旧 `accounts.yaml` 的迁移步骤见 [AI_INSTALL.md](AI_INSTALL.md)。

维护代码见 [AGENTS.md](AGENTS.md)，委托 AI 安装、升级和验收见 [AI_INSTALL.md](AI_INSTALL.md)。项目采用 [Apache License 2.0](LICENSE)。
