# AI 安装与迁移指引

本指引供被授权安装或维护何不问智械（`wnab`）的 AI 使用。普通使用见 [README.md](README.md)，维护代码见 [AGENTS.md](AGENTS.md)。

## 先识别现有状态

1. 确认可用的 Python（至少 3.11）、OpenCode V2、本机可用模型、目标安装位置、现有服务与应用目录。默认程序目录是 `~/software/why-not-ask-bot`，默认应用目录是 `~/.wnab`；显式 `--home` 优先于 `WNAB_HOME`，旧变量仍兼容。
2. 有现有实例时获取服务状态、活动任务和待投递记录。确认配置、日志和 SQLite 的实际位置；尤其不要用新样例覆盖现有配置。0.x 版本把账号、分类器和权限写在 `config/accounts.yaml`，1.0.0 起这些配置存入 SQLite 并由管理台维护，仅启动项保留在 `config/settings.yaml`。企微每个 Bot 只可维持一条长连接。
3. 检查 ZIP 顶层目录、版本和完整性。只解压到空目录，禁止覆盖现有安装；运行 `python3 start.py --prepare` 创建本地虚拟环境并安装锁定依赖。源码构建时运行 `python3 build_zip.py --build-web`。

## 新装或升级

**新装：** 创建仅当前用户可访问的应用目录和 `config/`，从样例复制 `settings.yaml`，填写 `admin.username`、`admin.password` 和其他启动项，并生成 `encryption_key`（Base64 编码的 32 字节随机数）。`admin.port` 默认 `8765`。启动管理台后，用配置的用户名和密码登录，按「系统管理 → 配置指引」配置模型、提示词、意图审核器、资源、角色和 Bot。给 Bot 绑定默认审核器，可按需在会话详情覆盖；然后在「机器人管理」启动桥接。

**AI 协助配置：** 先确认操作者要配置的清单。`run/admin.json` 用于发现本机服务端口和核对实例，不含凭据。使用 `wnab --home <应用目录> --get-token`，或从 ZIP 安装目录运行 `.venv/bin/python -m bridge.main --home <应用目录> --get-token`。由请求脚本捕获标准输出，只把令牌发给已核对的本机回环管理服务，不经代理或重定向。操作后调用 `POST /api/auth/logout` 撤销令牌，详见配置指引 AI 版。管理密码、访问令牌、Bot Secret 和模型 API Key 不进入对话、命令参数或日志。

**升级（1.0.x → 1.1.x）：** 等待在途任务和待投递记录收尾，停止旧实例，备份现有配置和 SQLite。保留原应用目录，确认 `admin.username`、`admin.password` 已填写；若 `admin.port` 为 `0`，改为 `8765` 或其他固定端口。HTTPS 反代需确认 `admin.public_origin` 与现用域名一致。解压并启动新版，管理台会初始化令牌记录表；用登录页重新登录。

**升级（0.x → 1.1.x）：** 本版本不附带自动迁移程序，迁移由授权操作者按以下步骤执行：

1. 等待在途任务结束并停止旧实例，对 SQLite 和配置做一致性备份，核对可恢复；只保留这一份数据库与配置备份。
2. 部署 1.1.x，按新装要求准备 `settings.yaml` 与 `encryption_key`，迁移仍需使用的 `state/attachments/`；日志可随迁，运行锁和附件启动器由新版重新生成。不要移动旧会话目录；旧配置未写 `data_root` 时，把它显式设为原应用目录，以保留历史会话的绝对路径。
3. 对照旧 `accounts.yaml`，由授权操作者迁移账号、审核器与权限（资源、角色和会话绑定）。账号 code、BotID、会话 ID 和历史记录保持原样。旧 `secret_env` / `key_env` 引用需在原环境中解析，再加密保存实际值。新版会话角色留空时继承默认角色，迁移前应先核对旧版的显式拒绝，避免给原先禁用的会话意外授予权限。
4. 在管理台核对 Bot 连通性、会话、角色和历史任务，并让授权会话发送一条测试消息。验证后移除运行目录中的旧 `accounts.yaml`，只保留第 1 步的备份。

若现有 Bot 仍配置了回复风格文件，升级前先保存对应的 Markdown 正文。新版启动后在「提示词」新建「回复风格」场景的提示词，再到机器人详情的「审核与回复」里选用。

## 启动和验收

在安装目录运行以下命令（Windows 使用 `.venv\Scripts\python.exe`）：

```bash
.venv/bin/python -m bridge.main --check-config
opencode api get /api/info
python3 start.py
```

Linux 如需常驻，安装 `deploy/wnab.service` 到 `~/.config/systemd/user/`。自定义安装位置、应用目录或 PATH 时先调整本地 unit 副本，然后验证并启用：

```bash
systemd-analyze --user verify ~/.config/systemd/user/wnab.service
systemctl --user daemon-reload
systemctl --user enable --now wnab.service
systemctl --user status wnab.service
```

验收时区分静态配置通过、管理台登录成功、Bot 认证成功和端到端回信。确认未登录访问 API 返回 401、登录后可访问、退出后原令牌再次返回 401。让授权会话发送一条测试消息，核对任务编号和最终回复；升级时再检查历史任务、会话及可读附件，并在「系统管理 → 定时任务记录」确认历史记录仍在；首次启动会新增一轮附件清理，若本次重启因当天计划已覆盖或距上次开始未满 24 小时而跳过，则不新增记录且原有记录保留。记下实测范围。若新版未接收新消息，可停新版并恢复备份的旧目录与服务；如果已收消息或已产生投递，先保全新版状态并核对两侧，避免回滚覆盖新记录或重复投递。
