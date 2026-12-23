# Why Not Ask Bot 维护指南

这是企微到本机 OpenCode V2 的桥接器。公开名称为 `why-not-ask-bot`／何不问智械，CLI 为 `wnab` 和 `wnab-attach`。给用户的说明见 [README.md](README.md)，安装与迁移流程见 [AI_INSTALL.md](AI_INSTALL.md)。

## 代码入口

| 范围 | 入口 |
| --- | --- |
| 启动与本机服务 | `start.py`、`bridge/main.py`、`bridge/admin.py`、`deploy/wnab.service` |
| 配置、身份和权限 | `bridge/config.py`、`bridge/identity.py`、`bridge/policy.py`、`bridge/scope.py` |
| 入站、审核、任务和交付 | `bridge/wecom.py`、`bridge/service.py`、`bridge/review.py`、`bridge/store.py`、`bridge/schedule.py` |
| 会话、附件与客户端契约 | `bridge/opencode.py`、`bridge/attach.py`、`bridge/attachments.py`、`bridge/media.py` |
| 运维查询与页面 | `bridge/admin_views.py`、`bridge/admin_records.py`、`bridge/inbound_records.py`、`bridge/admin_queue.py`、`webui/` |

## 开发与验收

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock -e '.[test]'
npm --prefix webui ci
npm --prefix webui run build
.venv/bin/python -m pytest -q --timeout=60
python3 build_zip.py
git diff --check
```

Node.js 需符合 `webui/package.json` 的 `engines`。先构建前端再跑涉及 ZIP 的测试。`npm --prefix webui run dev` 监视并重新构建静态资源，页面由 Python 服务同源提供。`webui/public/` 是 Logo 源文件；`bridge/web/dist/` 是生成目录。版本由 `pyproject.toml` 决定，`build_zip.py` 用显式清单打包。

## 修改约束

- 配置、SQLite、运行凭据和测试 Bot 用临时应用目录隔离；工作树、提交和发布包不能带入真实 `accounts.yaml`、日志、运行文件或镜像中的凭据。
- 兼容已落库的会话目录、账号/资源 ID 和旧 OpenCode 元数据。继续校验会话 ID、归属、Agent 和工作目录；恢复时不要在确认发送结果前重复投递。
- 路径授权排除桥接私有目录和其他会话；不要为了安装或测试扩大现有授权。调度与排队诊断应共享阻塞逻辑；同一会话按 FIFO，全局并发与路径冲突分别判断。
- 入站类型和群聊/私聊独立。`/任务`、`/结果`、`/取消` 的节点是绑定检测、命令解析、命令执行、回送企微；`/继续` 仍走会话审核。回送状态以后端投递记录为准。
- 管理台沿用本机监听、同源和认证校验；展示与日志不得直接暴露 Secret、令牌或请求头。

## 维护时要核对的行为

- 每个 Bot 的配置、登记缓存与聊天归属独立。身份登记使用本机 `wecom-cli` 既有授权目录，须核对 Bot 与回调身份；登记成功不代替会话 RBAC。
- 审核结果只能收窄到会话角色所授资源；审核不可用或结果无效时停止派发。Shell、MCP 等不能当作操作系统沙箱。
- OpenCode 长参数请求通过已有本机后台服务发送；凭据只给登记且核验过的回环端点。结果以本轮用户消息为边界，前台、后台工作和子会话安静后才结算。
- 附件只能在本轮 `artifacts/` 登记，由本轮启动器授权；Web 预览读取已暂存且校验过的副本。切换服务后由新进程生成临时启动器，不能复用旧票据。
