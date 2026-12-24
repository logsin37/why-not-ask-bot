import json
import ntpath
import posixpath
import re
from typing import TYPE_CHECKING

from .domain import InboundMessage, PathResource, ToolResource
from .policy import ResourceDecision, current_access, execution_scope, permitted, role_for

if TYPE_CHECKING:
    from .store import Store


def target_scope(account, decision: ResourceDecision, *, access=None) -> dict:
    resources = (access if access is not None else account.access).resources
    # Keep permission snapshots compatible with rows written before concurrency existed.
    return {key: resources[key].model_dump(exclude={"concurrency"}) for key in decision.resources}


def stored_decision(task) -> ResourceDecision | None:
    """已持久化的 RBAC 决策；旧格式或损坏的记录返回 None，按未获准处理。"""
    try:
        return ResourceDecision.model_validate(json.loads(task["decision"]))
    except (ValueError, TypeError, RecursionError):
        return None


def stored_message(task) -> InboundMessage | None:
    try:
        message = InboundMessage(**json.loads(task["payload"]))
    except (ValueError, TypeError, RecursionError):
        return None
    if (message.chat != (task["account_id"], task["chat_type"], task["chat_id"])
            or message.sender_id != task["sender_id"]
            or not isinstance(message.message_id, str) or not isinstance(message.text, str)):
        return None
    return message


# YAML 时期手写的 Skill 资源码：skill-<Skill ID>，整体仍受 Key 规则约束（至多 48 个字符）。
LEGACY_SKILL_CODE = re.compile(r"skill-([a-z][a-z0-9_-]{0,41})")


def _scope_snapshot(task) -> dict | None:
    try:
        snapshot = json.loads(task["target_scope"])
    except (ValueError, TypeError, RecursionError):
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _resolve_decision(account, message, task, store, current) -> tuple[ResourceDecision, dict[str, str]] | None:
    """任务获准的 decision 对应到现行资源后的形态，以及其中 现行码 → 旧码 的映射（快照里仍写旧码）。

    历史快照里的 Skill 资源码形如 skill-<Skill ID>，现行目录按 Skill 名登记。这个码在现行资源里不存在时，
    只有快照里的 Skill ID 与该码一致，且会话当前角色获准的资源里恰有一个同 kind=skill、同 Skill ID、
    同绝对路径的资源，才换成那个资源的 code；其余资源码原样保留。对应不上，或多个旧码指向同一个
    现行资源时返回 None。任务行里的 decision 与 target_scope 不改写。
    """
    stored = stored_decision(task)
    if stored is None:
        return None
    resources = current.resources
    if all(code in resources for code in stored.resources):
        return stored, {}
    snapshot = _scope_snapshot(task)
    role = role_for(account, message, store, access=current)
    granted = {} if role is None else {code: resources[code] for code in role.resources if code in resources}
    legacy: dict[str, str] = {}
    resolved: list[str] = []
    for code in stored.resources:
        if code in resources:
            resolved.append(code)
            continue
        entry = snapshot.get(code) if snapshot is not None else None
        match = LEGACY_SKILL_CODE.fullmatch(code)
        if (match is None or not isinstance(entry, dict) or entry.get("kind") != "skill"
                or entry.get("skill") != match[1]):
            return None
        found = [key for key, resource in granted.items()
                 if resource.kind == "skill" and resource.skill == match[1] and resource.path == entry.get("path")]
        if len(found) != 1 or found[0] in resolved:
            return None
        legacy[found[0]] = code  # 现行码 -> 快照里对应的旧码
        resolved.append(found[0])
    return ResourceDecision(resources=resolved, reason_code=stored.reason_code), legacy


def _snapshot_current(task, decision: ResourceDecision, resources, legacy: dict[str, str]) -> bool:
    """获准时的 target_scope 快照与现行资源逐项一致（decision 里的现行码按 legacy 换回快照里的旧码再比）。

    Skill 资源只比 kind、Skill ID 与路径：说明文字不参与授权，新旧写法不同不算范围变化。其余资源
    逐字段一致，action、modes、path 等任何一项不同都不是同一范围。
    """
    snapshot = _scope_snapshot(task)
    if snapshot is None or set(snapshot) != {legacy.get(code, code) for code in decision.resources}:
        return False
    for code in decision.resources:
        entry, expected = snapshot[legacy.get(code, code)], resources[code].model_dump(exclude={"concurrency"})
        if expected["kind"] == "skill":
            expected.pop("description")
            if isinstance(entry, dict):
                entry = {key: value for key, value in entry.items() if key != "description"}
        if entry != expected:
            return False
    return True


def _permitted_scope(account, message, task, store, current) -> tuple[ResourceDecision, dict[str, str]] | None:
    """任务获准的范围在当前权限下仍成立的形态：会话有角色，资源都还在角色与目录内，快照逐项一致。"""
    resolved = _resolve_decision(account, message, task, store, current)
    if resolved is None:
        return None
    decision, legacy = resolved
    if not permitted(account, message, decision, store, access=current):
        return None
    return resolved if _snapshot_current(task, decision, current.resources, legacy) else None


def current_decision(account, message, task, store: "Store", *, access=None) -> ResourceDecision | None:
    """任务获准的 decision 在现行资源目录下的写法；对应不到现行资源时为 None。派发与重算预约都用它。"""
    current = access if access is not None else current_access(account, message, store)
    resolved = _resolve_decision(account, message, task, store, current)
    return None if resolved is None else resolved[0]


def scope_current(account, message, task, store: "Store", *, access=None) -> bool:
    return _permitted_scope(account, message, task, store,
                            access if access is not None else current_access(account, message, store)) is not None


def dispatch_scope_current(account, message, task, scope: ResourceDecision, store: "Store", *, access=None) -> bool:
    # Only dispatch or refresh reservations for the scope that the task was granted, read in the current
    # catalog: scope must be exactly what current_decision() gives for this task.
    current = access if access is not None else current_access(account, message, store)
    resolved = _permitted_scope(account, message, task, store, current)
    if resolved is None or resolved[0] != scope:
        return False
    if scope.reason_code == "configured":
        # 获准的是角色的全部资源：比较资源集合（历史快照换成现行 code 后排序可能不同）。
        granted = execution_scope(account, message, store, access=current)
        return granted is not None and sorted(granted.resources) == sorted(scope.resources)
    return True


def parallel_paths(account, decision, *, access=None) -> list[str]:
    """Paths this task reserves without excluding another parallel path user."""
    resources = (access if access is not None else account.access).resources
    eligible = set()
    exclusive = set()
    for key in decision.resources:
        resource = resources[key]
        if isinstance(resource, PathResource):
            if "write" not in resource.modes or resource.concurrency == "parallel":
                eligible.add(resource.path)
            else:
                exclusive.add(_normalized(resource.path))
        elif isinstance(resource, ToolResource) and resource.workdir:
            # Shell workdirs remain exclusive, including when a path resource names the same directory.
            exclusive.add(_normalized(resource.workdir))
    return sorted(path for path in eligible if _normalized(path) not in exclusive)


def _normalized(path: str) -> tuple[str, str]:
    """Normalize stored POSIX and Windows paths without resolving against this host."""
    windows = bool(re.match(r"^[A-Za-z]:", path)) or path.startswith(("\\\\", "//"))
    if windows:
        value = ntpath.normcase(ntpath.normpath(path.replace("/", "\\"))).replace("\\", "/")
        return "windows", value.rstrip("/") or "/"
    value = posixpath.normpath(path.replace("\\", "/"))
    return "posix", value


def _overlap(left: tuple[str, str], right: tuple[str, str]) -> bool:
    left_kind, left_path = left
    right_kind, right_path = right
    if left_kind != right_kind:
        return False
    if left_path == right_path:
        return True
    left_prefix = left_path.rstrip("/") + "/"
    right_prefix = right_path.rstrip("/") + "/"
    return left_path.startswith(right_prefix) or right_path.startswith(left_prefix)


def first_conflict(candidate_paths: list[str], candidate_parallel: list[str] | None,
                   blocking_paths: list[str], blocking_parallel: list[str] | None) -> tuple[str, str] | None:
    """Return candidate/blocker paths when overlapping reservations include an exclusive side.

    A NULL parallel list is an old reservation and is deliberately treated as fully exclusive.
    """
    candidate_parallel_set = {_normalized(path) for path in (candidate_parallel or [])}
    blocking_parallel_set = {_normalized(path) for path in (blocking_parallel or [])}
    blocking_keys = [(path, _normalized(path)) for path in blocking_paths]
    for candidate in candidate_paths:
        key = _normalized(candidate)
        for blocking, blocking_key in blocking_keys:
            if (key not in candidate_parallel_set or blocking_key not in blocking_parallel_set) and _overlap(key, blocking_key):
                return candidate, blocking
    return None
