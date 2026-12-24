"""配置指引：给人看的操作说明，以及给 AI 协助配置用的接口约定。

内容是固定文本加桥接器已知的原生动作列表，不含密钥、令牌或任何运行数据。
"""

HUMAN_TITLE = "何不问智械配置指引"
AI_TITLE = "何不问智械配置接口约定（供 AI 协助配置）"


def _native_actions(native_actions) -> str:
    return "、".join(f"`{action}`" for action in native_actions)


def human_guide(native_actions=()) -> dict:
    return {"title": HUMAN_TITLE, "markdown": f"""# 配置指引

启动项（`config/settings.yaml`）只有 `data_root`、`admin`、`opencode`、`parallel_tasks`、`encryption_key`。
其余配置都保存在状态库的关系表里，通过管理台维护。
管理台使用 `admin.username` 和 `admin.password` 登录，两项都必须填写；`admin.port` 默认是 `8765`。
每次登录有效 24 小时；退出会撤销当前会话。

## 配置顺序

1. **模型接入**（模型）：填写名称、API 地址（`baseUrl`，程序在其后追加 `/chat/completions`）、模型 ID 和 API Key。
   API Key 用 AES-256-GCM 加密保存，保存后不再显示；修改时留空表示保持不变。
2. **提示词**：新建时选择「意图审核」或「回复风格」场景。内置的 `intent_review` 可以编辑、可以恢复，不能删除。
3. **意图审核器**：新建审核器，选择一个模型接入、一个意图审核场景的提示词，并设置超时秒数。
   每次审核使用开始时的配置；审核记录显示实际使用的审核器。
4. **资源**：
   - `path`：手工登记的目录，含读写模式与并发策略。路径须位于 data_root、`~/code/hand` 或系统临时目录内；
     只读资源还可以位于 `~/.agents` 内。桥接器自己的私有目录永远不会被授予。
   - `tool` / `mcp`：按 OpenCode 权限动作名和匹配规则手工登记。原生动作是桥接器已知的固定列表：
     {_native_actions(native_actions)}。
     OpenCode 接口只列出 MCP 服务器的状态、不返回具体工具，所以 MCP 工具也要在这里手工登记。
   - 本机 Skill：`~/.agents/skills` 下顶层的 `*.md` 文件和含 `SKILL.md` 的目录会自动出现在资源列表里（来源为 skill），
     不需要登记；符号链接形式的条目不会出现。
5. **角色**：把资源分配给角色。角色只能引用当前资源列表里有的项；本机 Skill 被删除后，引用它的角色不会再获得这项授权。
6. **Bot 账号**：填写企微 BotID 与 Secret（加密保存），选择可用角色、默认角色和默认审核器；也可以选用回复风格场景的提示词。
   启用前必须填写 Secret。Bot 的连接信息修改后要重启桥接才生效；审核器、回复风格及权限配置即时读取。
7. **会话配置**：在会话详情可以分别覆盖角色和审核器。清空任一覆盖会继承所属 Bot 的对应默认项；没有可用审核器时，任务不会派发。
   会话角色必须是该 Bot 的可用角色。在「会话记录」也可按企微用户或群 ID 预先分配角色。
8. **启动桥接**：在「机器人管理」启动桥接；连接信息有变更时，在这里重启桥接使其生效。

## 删除规则

正在被引用的配置不能删除，包括审核器选用的模型和提示词、机器人选用的回复风格、绑定到 Bot 或会话的审核器，以及角色与资源间的引用。
默认提示词不能删除。已有任务或会话历史的 Bot 账号不能删除，请改为停用；运行中的桥接仍连接着账号时，也必须先停用并重启桥接后才能删除。

## 加密密钥

`encryption_key` 是 Base64 编码的 32 字节密钥，用来加密状态库里的 Bot Secret 和模型 API Key。密钥更换后旧密文无法解读，
只能重新填写；请只备份在自己可控的位置。生成方式：`python3 -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"`。
"""}


def ai_guide(native_actions=()) -> dict:
    return {"title": AI_TITLE, "markdown": f"""# 配置接口约定（供 AI 协助配置）

先向操作者索取本次要配置的清单，再通过已认证的管理台接口逐项执行。除操作者主动提供的 Bot Secret 和模型 API Key
（只随写请求提交一次，接口不会回传）之外，不索要、记录或输出任何凭据；在本机 Harness 里运行时按下文「本机静默认证」
自行取得授权。

## 通用约定

- 所有配置接口使用 `Authorization: Bearer <access_token>`。令牌缺失、过期或已撤销时返回 401。
  浏览器写请求须与回环地址或配置的 HTTPS 反代地址同源，带正文的写请求使用 `application/json`。
- 所有配置项的 `code` 稳定且创建后不可修改，格式为小写字母开头的 `[a-z0-9_-]`，最长 48 个字符。
- 请求与响应的字段名用 camelCase。响应里的 `hasApiKey`、`hasSecret` 只表示是否已保存，永不返回密钥本身。
- 更新（PUT）时省略的字段保持不变；可为 null 的字段传 null 表示清空；`apiKey`、`secret` 传 null 表示清除。
- 校验失败返回 400，不存在返回 404，被引用或受保护而不能删除返回 409，正文不是 JSON 返回 415。
- 模型接入、提示词、意图审核器、回复风格、角色与资源保存后即时生效；会话覆盖也是即时生效。Bot 的连接信息、名单等在桥接启动时读取。
- 修改模型接口的源地址时，显式提供用于新地址的 API Key，或以 `apiKey: null` 清除原凭据。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET / POST | `/api/models` | 模型接入：`code`、`name`、`baseUrl`、`modelId`、`apiKey` |
| GET / PUT / DELETE | `/api/models/{{code}}` | 更新可改 `name`、`baseUrl`、`modelId`、`apiKey` |
| GET / POST | `/api/prompts` | 提示词：`code`、`name`、`scene`（`intent_review` / `reply_style`，创建后不可改）、`content` |
| GET / PUT / DELETE | `/api/prompts/{{code}}` | 内置默认提示词 `intent_review` 不能删除 |
| POST | `/api/prompts/{{code}}/restore` | 把内置默认提示词恢复为出厂内容 |
| GET / POST | `/api/intent-reviewers` | 审核器列表与新建：`code`、`name`、`modelCode`、`promptCode`（意图审核场景）、`timeout`（秒，大于 0 且不超过 120） |
| GET / PUT / DELETE | `/api/intent-reviewers/{{code}}` | 审核器详情、修改和删除；只读字段 `ready` 表示配置是否就绪 |
| GET / POST | `/api/resources` | 资源：`code`、`kind`（path / tool / mcp）、`description` 及类型字段 |
| GET / PUT / DELETE | `/api/resources/{{code}}` | 路径资源：`path`、`modes`（read / write）、`concurrency`；工具资源：`action`、`pattern`、`workdir` |
| GET / POST | `/api/roles` | 角色：`code`、`name`、`description`、`resources`（资源 code 列表） |
| GET / PUT / DELETE | `/api/roles/{{code}}` | 同上 |
| GET / POST | `/api/accounts` | Bot 账号：`code`、`name`、`botId`、`secret`、`enabled`、`roles`、`defaultRole`、`defaultReviewerCode`、`replyStylePromptCode` 等 |
| GET / PUT / DELETE | `/api/accounts/{{code}}` | 有任务或会话历史的账号不能删除（409），应把 `enabled` 设为 false |
| POST | `/api/session-roles` | 为企微会话（包括尚未接收消息的会话）指定角色：`accountId`、`chatType`（`single` / `group`）、`chatId`、`roleCode` |
| GET / PUT | `/api/sessions/{{session_id}}/role` | 读取或设置指定会话的角色；PUT 正文 `{{"roleCode": "<角色 code>"}}`，也接受 `role_code`；为 null 则继承默认角色 |
| GET / PUT | `/api/sessions/{{session_id}}/reviewer` | 读取或设置会话审核器；PUT 正文 `{{"reviewerCode": "<审核器 code>"}}`，为 null 则继承 Bot 默认审核器 |
| POST | `/api/bridge/start` | 首次配置后启动桥接；正文 `{{}}` |
| POST | `/api/bridge/restart` | 重新加载 Bot 连接配置；正文 `{{}}`；有在途工作时按后台返回的原因处理 |

## 资源字段

- `path`：`path`（绝对路径，可用 `~` 或 `@system-temp`）、`modes`（`read` / `write` 至少一项）、`concurrency`（`parallel` / `exclusive`）。
  路径须位于 data_root、`~/code/hand` 或系统临时目录内，只读资源还可以位于 `~/.agents` 内。
- `tool`：`action`（OpenCode 权限动作名）、`pattern`（匹配规则，最长 512）、`workdir`（仅 shell）。
  文件动作和 `skill` 不能登记为工具。桥接器已知的原生动作：{_native_actions(native_actions)}。
- `mcp`：`action`（`服务器_工具` 形式的具体动作名）。OpenCode 接口不返回 MCP 工具列表，MCP 动作只能手工登记。
- 资源列表里 `dynamic: true`、`source: "skill"` 的项是本机 `~/.agents/skills` 下的 Skill（顶层的 `*.md` 文件，
  或含 `SKILL.md` 的目录；code 为文件名去扩展名或目录名），只读、不能创建或删除，可以直接写进角色的 `resources`。

## 本机静默认证（在操作者本机的 Harness 里运行时）

不要向操作者索要密码、令牌或加密密钥。操作者只需告知本次要写入的配置清单，以及第 1 步的应用目录（不是默认位置时）。

1. 定位应用目录：取环境变量 `WNAB_HOME`，没有则用 `~/.wnab`。操作者用 `--home` 或自定义目录启动过时，只问应用目录的路径。
2. 读取 `<应用目录>/run/admin.json` 发现 `port`，与 `GET http://127.0.0.1:<port>/healthz` 响应比对 `instance`。
   缺少运行文件或实例不匹配时，请操作者先启动管理服务（`start.py`）。
3. 使用 `wnab --home <应用目录> --get-token` 签发令牌。ZIP 安装从程序目录运行
   `.venv/bin/python -m bridge.main --home <应用目录> --get-token`（Windows：`.venv/Scripts/python.exe`）。
   由请求脚本捕获 CLI 的标准输出，令牌只保存在该脚本的进程内存中；无需读取 `admin.username`、`admin.password` 或 `encryption_key`。
4. 用令牌拼 `Authorization: Bearer <access_token>` 发给 `http://127.0.0.1:<port>/api/...`，直连回环地址，禁用代理与重定向。
   读接口直接 GET；写接口（POST、PUT、DELETE）的正文用 `application/json`。不打印令牌、不写入日志或文件、不放进命令行参数。
5. 操作结束后调用 `POST /api/auth/logout`，正文为 `{{}}`，撤销本次使用的令牌。令牌签发后 24 小时到期。

## 配置顺序建议

模型接入 → 提示词 → 意图审核器 → 资源 → 角色 → Bot 账号（启用前须有 Secret，`defaultRole` 须在 `roles` 内）→ 按需覆盖会话的角色和审核器。
配置完 Bot 账号后，通过上述接口启动或重启桥接；再读 `/api/status` 确认运行和连接状态。
"""}
