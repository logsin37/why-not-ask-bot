# AI 安装与迁移指引

本指引供被授权安装或维护何不问智械（`wnab`）的 AI 使用。普通使用见 [README.md](README.md)，维护代码见 [AGENTS.md](AGENTS.md)。

## 先识别现有状态

1. 确认可用的 Python（至少 3.11）、OpenCode V2、本机可用模型、目标安装位置、现有服务与应用目录。默认程序目录是 `~/software/why-not-ask-bot`，默认应用目录是 `~/.wnab`；显式 `--home` 优先于 `WNAB_HOME`，旧变量仍兼容。
2. 有现有实例时获取服务状态、活动任务和待投递记录。确认配置、日志和 SQLite 的实际位置；尤其不要用新样例覆盖现有配置。企微每个 Bot 只可维持一条长连接。
3. 检查 ZIP 顶层目录、版本和完整性。只解压到空目录，禁止覆盖现有安装；运行 `python3 start.py --prepare` 创建本地虚拟环境并安装锁定依赖。源码构建时运行 `python3 build_zip.py --build-web`。

## 新装或升级

**新装：** 创建仅当前用户可访问的应用目录和 `config/`，从样例复制 `accounts.yaml`；用用户授权的本地密码输入或环境变量填凭据，避免把凭据带进工具回显、日志和命令参数。根据本机可用模型填写审核和执行模型。配置资源路径时，如果改了 `data_root` 或 `--home`，同步更新样例中相应路径。

**升级：** 等待在途任务结束并停止旧实例，再对 SQLite 做一致性备份，核对完整性。迁移配置、状态库和仍需使用的 `state/attachments/`；日志可随迁，运行锁、管理令牌和附件启动器需要由新版重新生成。更新配置指向搬动的回复风格文件，但不要重命名账号、会话 ID 或 RBAC 资源，也不要移动旧会话目录。如果旧配置未写 `data_root`，为保留历史会话的绝对路径，将它显式设为原应用目录并保留该目录的 `conversations/`。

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

验收时区分静态配置通过、管理台可访问、Bot 认证成功和端到端回信。让授权会话发送一条测试消息，核对任务编号和最终回复；升级时再检查历史任务、会话及可读附件，并在「系统管理 → 定时任务记录」确认桥接启动后的第一条附件清理记录已有开始和结束时间。记下实测范围。若新版未接收新消息，可停新版并恢复旧目录与服务；如果已收消息或已产生投递，先保全新版状态并核对两侧，避免回滚覆盖新记录或重复投递。
