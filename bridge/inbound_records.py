"""Project the inbound flow from the inbox, review logs, tasks and delivery acknowledgements."""

INBOUND_TYPES = ("conversation", "binding", "task_command", "unknown")
INBOUND_STATUSES = ("completed", "running", "cancelling", "cancelled", "rejected", "error")
# 节点的处理先后，各类型只用到其中一段：绑定 format→cli→verify→bind；任务命令 identity→command_parse→
# command_execute→reply；会话 identity→（续接校验）→image→review→dispatch→harness→reply。command 是旧库
# 的拒绝节点，排在取代它的新节点之后。
STEP_ORDER = ("identity", "format", "cli", "verify", "bind", "continue_validation", "command_parse",
              "command_execute", "command", "image", "review", "dispatch", "harness", "reply", "cancel", "unknown")


def _step_order(key):
    return STEP_ORDER.index(key) if key in STEP_ORDER else len(STEP_ORDER)

CALLBACK_REJECTIONS = {
    "unsupported_type": "Bridge 不支持此企微消息类型。",
    "group_image": "企微群聊的独立图片回调不在当前支持范围内。",
    "invalid_callback": "企微回调缺少有效的回复标识。",
    "oversize_message": "企微消息正文超过长度上限。",
    "empty_message": "企微消息没有可处理的正文或附件。",
}
DETAILS = {
    **CALLBACK_REJECTIONS,
    "access_denied": "当前会话或任务不再具备所需授权，Bridge 未继续处理。",
    "unregistered": "发言人在收到消息时还未完成此 Bot 的身份绑定。",
    "identity_invalid": "请整条发送【userInit:企微姓名】，姓名不能为空，不能带引用或附件。",
    "identity_unverified": "通讯录结果中没有与回调发送者 ID 精确匹配的唯一人员。",
    "task_denied": "找不到可操作的任务，或命令格式不正确。",
    "image_error": "图片读取失败；旧记录未保存具体原因。",
    "review_error": "审核接口未返回有效结论。",
    "review_blocked": "安全预检拒绝了这条请求。",
    "model_no_images": "当前 Harness 执行模型不支持图片。",
    "history_scope_denied": "会话历史使用了当前授权未覆盖的资源。",
    "timeout": "企微 CLI 查询超时。",
    "unavailable": "企微 CLI 暂不可用。",
    "unauthorized": "企微 CLI 尚未授权。",
    "bot_mismatch": "企微 CLI 授权的 Bot 与当前配置不一致。",
    "cli_failed": "企微 CLI 调用失败。",
    "failed": "企微 CLI 调用失败。",
    "invalid_response": "企微 CLI 返回了无效响应。",
    "cancelled": "任务已取消。",
}

# /取消 停下本任务尚未投递的附件后，后台把这件附件记为 cancelled，并在 detail 里写上“已取消”
# （store.py：「结果通知已取消，附件未投递」「任务执行先于取消结束，附件未投递，已取消」，
# 最终帧确定没发出或被拒的为「已请求取消，…，已取消」）。任务本身失败、结果未通知（授权失效）
# 留下的未投递附件没有这个标记，不算用户取消；「任务已取消，附件未投递」只出现在任务状态为
# cancelled 时，不满足下面的 succeeded 条件。清理过期副本只在 detail 后追加说明，所以按子串匹配。
ATTACHMENT_STOPPED = ("EXISTS (SELECT 1 FROM attachments x WHERE x.task_id=t.id AND x.status='cancelled'"
                      " AND x.detail LIKE '%已取消%')")
# 正在发送的那一件不能撤回，只打取消标记；随后仍按真实送达结果记录。
ATTACHMENT_STOPPING = "EXISTS (SELECT 1 FROM attachments x WHERE x.task_id=t.id AND x.status='sending' AND x.stop=1)"
ATTACHMENT_CANCEL_NOTE = {"cancelled": "附件投递已取消。", "cancelling": "附件投递中，已请求取消。"}

INBOUND_SELECT = f"""
    SELECT i.seq, i.received, i.message_id, a.channel, i.account_id, i.chat_type, i.chat_id,
           i.processed, i.reason,
           json_extract(i.payload, '$.message_type') AS message_type,
           json_extract(i.payload, '$.has_images') AS has_images,
           COALESCE(t.id,p.id) AS task_id, t.state AS task_state, t.submitted AS submitted, t.detail AS task_detail,
           d.status AS dispatch_status,
           r.id AS review_id, r.outcome AS review_outcome, r.reason_code AS review_reason,
           r.http_status, r.finish_reason,
           o.status AS reply_status, o.attempts AS reply_attempts, dd.detail AS reply_detail,
           -- 类型按无效回调、绑定、任务命令、会话依次判定。
           -- 任务命令只以入站时写入的 payload.task_command 为准：没有标记的旧记录保持原分类，标记由一次性
           -- 回填写入；应用不按 reason 或正文推断（task_denied 也用于 /继续）。
           CASE
             WHEN i.reason IN ('unsupported_type','group_image','invalid_callback','oversize_message','empty_message') THEN 'unknown'
             WHEN json_extract(i.payload, '$.binding') OR i.reason GLOB 'identity_*' AND i.reason != 'identity_denied'
                  OR EXISTS (SELECT 1 FROM inbound_steps s WHERE s.inbox_seq=i.seq AND s.step='format') THEN 'binding'
             WHEN json_extract(i.payload, '$.task_command') THEN 'task_command'
             ELSE 'conversation'
           END AS type,
           CASE
             WHEN t.state IS NOT 'succeeded' THEN NULL
             WHEN {ATTACHMENT_STOPPED} THEN 'cancelled'
             WHEN {ATTACHMENT_STOPPING} THEN 'cancelling'
           END AS attachment_stop,
           CASE
              WHEN t.state='cancelled' OR i.reason='cancelled' OR o.status='cancelled'
                   OR t.state='succeeded' AND {ATTACHMENT_STOPPED} THEN 'cancelled'
              WHEN t.state='cancelling' OR o.status='stop_retry'
                   OR t.state='succeeded' AND {ATTACHMENT_STOPPING} THEN 'cancelling'
              WHEN i.reason IN ('review_error','internal_error') OR t.state='uncertain'
               OR t.state='failed' AND (d.status IS NULL OR d.status!='rejected')
               OR o.status IN ('failed','unconfirmed') AND dd.detail IS NOT 'access_denied'
               OR EXISTS (SELECT 1 FROM inbound_steps s WHERE s.inbox_seq=i.seq AND s.status='error')
               OR i.reason='image_error' AND NOT EXISTS (
                  SELECT 1 FROM inbound_steps s WHERE s.inbox_seq=i.seq AND s.step='image')
               OR i.reason IN ('identity_failed','identity_timeout','identity_unavailable','identity_cli_failed',
                               'identity_invalid_response','identity_unauthorized','identity_bot_mismatch') THEN 'error'
              WHEN dd.detail='access_denied'
               OR i.reason IN ('unsupported_type','group_image','invalid_callback','oversize_message','empty_message',
                               'access_denied','identity_denied','identity_invalid','identity_unverified',
                               'unregistered','task_denied','review_blocked','image_error')
               OR EXISTS (SELECT 1 FROM inbound_steps s WHERE s.inbox_seq=i.seq AND s.status='rejected') THEN 'rejected'
              WHEN i.processed=0 OR t.state IN ('queued','running')
                OR o.status IN ('pending','sending') THEN 'running'
             ELSE 'completed'
           END AS status
     FROM inbox i JOIN accounts a ON a.id=i.account_id
     LEFT JOIN task_intake p ON p.inbox_seq=i.seq
    LEFT JOIN tasks t ON t.seq=i.seq
    LEFT JOIN inbound_steps d ON d.inbox_seq=i.seq AND d.step='dispatch'
    LEFT JOIN review_calls r ON r.id=(SELECT id FROM review_calls WHERE inbox_seq=i.seq ORDER BY id DESC LIMIT 1)
    LEFT JOIN outbox o ON o.inbox_seq=i.seq AND o.kind=CASE WHEN t.id IS NULL THEN 'reply' ELSE 'final' END
    LEFT JOIN delivery_diagnostics dd ON dd.outbox_seq=o.seq
"""


class InboundFlow:
    def __init__(self, row, steps):
        self.row = row
        self.steps = steps

    def set(self, step, status, detail=None, **metadata):
        self.steps[step] = {"key": step, "status": status, "detail": DETAILS.get(detail, detail), **metadata}

    def infer(self, step, status, detail=None):
        if step not in self.steps:
            self.set(step, status, detail)

    def review(self):
        row = self.row
        status = {"allow": "success", "block": "rejected", "error": "error"}.get(row["review_outcome"])
        if status is None:
            status = {"review_error": "error", "review_blocked": "rejected"}.get(row["reason"])
        if status is None and row["task_state"]:
            status = "success"
        if status is not None and (row["processed"] or row["task_state"]):
            self.infer("review", status, row["reason"] if status != "success" else None)
        if "review" in self.steps and row["review_id"] is not None:
            self.steps["review"].update(review_id=row["review_id"], reason_code=row["review_reason"],
                                        http_status=row["http_status"], finish_reason=row["finish_reason"])

    def task(self):
        row = self.row
        state = row["task_state"]
        if not state:
            return
        confirmed = row["dispatch_status"] == "success"
        if state in {"failed", "uncertain", "cancelled"}:
            status = "cancelled" if state == "cancelled" else "error"
            if row["dispatch_status"] not in {"rejected", "cancelled"} and (
                state != "cancelled" or row["dispatch_status"] or row["submitted"]
            ):
                step = "harness" if confirmed else "dispatch"
                detail = "cancelled" if state == "cancelled" else (
                    row["task_detail"] or f"请在会话记录中查看任务 {row['task_id']} 的详情。")
                self.set(step, status, detail)
        if state == "succeeded" or state in {"running", "cancelling"} and confirmed:
            status = {"succeeded": "success", "running": "running", "cancelling": "cancelling"}[state]
            self.set("harness", status, "正在等待 OpenCode 确认中断。" if state == "cancelling" else None)
        if state == "succeeded":
            self.set("dispatch", "success")
        elif state in {"running", "cancelling"} and row["submitted"]:
            if state == "cancelling":
                self.set("dispatch", "cancelling", "正在核对本轮是否已提交给 OpenCode。")
            else:
                self.infer("dispatch", "running")
        elif state == "cancelling" and row["dispatch_status"] == "running":
            self.set("dispatch", "cancelling", "正在结束派发准备。")

    def conversation(self):
        row = self.row
        reason = row["reason"]
        if reason in {"access_denied", "identity_denied", "unregistered"}:
            self.infer("identity", "rejected", "access_denied" if reason == "identity_denied" else reason)
        elif row["task_state"] or (row["processed"] and reason != "cancelled"):
            self.infer("identity", "success")
        # /继续 的格式、参数或续接目标被拒绝时 reason 是 task_denied。旧库把拒绝记为 command 节点：按续接校验
        # 展示（字典键与节点自身的 key 一并改写，响应取 values）；回填后两个节点并存时只留新的，不重复展示。
        if reason == "task_denied":
            legacy = self.steps.pop("command", None)
            if legacy is not None and "continue_validation" not in self.steps:
                self.steps["continue_validation"] = {**legacy, "key": "continue_validation"}
            self.infer("continue_validation", "rejected", reason)
        if reason == "image_error":
            self.infer("image", "error", reason)
        elif row["has_images"] and (row["review_id"] or row["task_state"] or reason in {"review_error", "review_blocked"}):
            self.infer("image", "success")
        self.review()
        self.task()

    def task_command(self):
        row = self.row
        reason = row["reason"]
        if reason in {"access_denied", "identity_denied", "unregistered"}:
            self.infer("identity", "rejected", "access_denied" if reason == "identity_denied" else reason)
        elif row["processed"] and reason != "cancelled":
            self.infer("identity", "success")
        # 解析与执行节点只认落库的记录（历史记录由一次性回填写入），不从 reason 推断，也不补执行成功。
        # 回填后的记录同时有旧的 command 拒绝节点和新的解析、执行节点：只展示新的。目标任务的状态不参与。
        if "command_parse" in self.steps or "command_execute" in self.steps:
            self.steps.pop("command", None)

    def binding(self):
        reason = self.row["reason"]
        if reason == "identity_invalid":
            self.infer("format", "rejected", reason)
        elif reason:
            self.infer("format", "success")
        if reason in {"identity_registered", "identity_unverified"}:
            self.infer("cli", "success")
            self.infer("verify", "success" if reason == "identity_registered" else "rejected", reason)
        elif reason and reason.startswith("identity_") and reason not in {"identity_invalid", "identity_denied"}:
            self.infer("cli", "error", reason.removeprefix("identity_"))
        if reason == "identity_registered":
            self.infer("bind", "success")

    def reply(self):
        status, detail = self.row["reply_status"], self.row["reply_detail"]
        stop = self.row["attachment_stop"]
        note = ATTACHMENT_CANCEL_NOTE[stop] if stop else ""
        if stop and status == "sent":
            # 执行已成功，/取消 只停下了附件：正文回执保持真实，附件的取消写进说明。
            self.set("reply", stop, f"结果正文已送达；{note}")
            return
        if stop and status == "cancelled":
            self.set("reply", "cancelled", f"待发送的通知已取消，{note}")
            return
        if status in {"sending", "sent"}:
            self.set("reply", {"sending": "running", "sent": "success"}[status])
        elif status == "stop_retry":
            self.set("reply", "cancelling", "正在等待本次投递结果，已停止后续重试。")
        elif status == "pending" and self.row["reply_attempts"]:
            self.set("reply", "running", "上次未发出，等待重试。")
        elif detail == "access_denied":
            self.set("reply", "rejected", detail)
        elif status == "cancelled":
            self.set("reply", "cancelled", "待发送的通知已取消。")
        elif status == "failed":
            self.set("reply", "error", detail or "企微回复发送失败。")
        elif status == "unconfirmed":
            message = "未取得企微送达确认。"
            self.set("reply", "error", f"{message}（{detail}）" if detail else message)
        if stop:
            # 正文尚未送达或结果不明：保留上面的真实回执，只补充附件已停下的事实。
            step = self.steps.get("reply")
            self.set("reply", step["status"] if step else stop, f"{step['detail']} {note}" if step else note)

    def project(self):
        row = self.row
        if row["type"] == "unknown":
            self.set("unknown", "rejected", row["reason"])
        else:
            if row["type"] == "binding":
                self.binding()
            elif row["type"] == "task_command":
                self.task_command()
            else:
                self.conversation()
            self.reply()
            # 附件被 /取消 停下时取消已写在 reply 节点，不再说“任务在开始下一步前已取消”。
            if (row["status"] == "cancelled" and not row["attachment_stop"]
                    and not any(step["status"] == "cancelled" for step in self.steps.values())):
                self.set("cancel", "cancelled", "任务在开始下一步前已取消。")
        fields = ("seq", "received", "message_id", "channel", "account_id", "chat_type", "chat_id",
                  "message_type", "task_id", "type", "status")
        # 节点按处理先后输出：inbound_steps 按主键读出时是节点名的字母序，推断补出的节点又排在最后，
        # 都不是流程顺序。不在 STEP_ORDER 里的键排在最后并保持原有相对顺序。
        steps = sorted(self.steps.values(), key=lambda step: _step_order(step["key"]))
        return {**{field: row[field] for field in fields}, "steps": steps}
