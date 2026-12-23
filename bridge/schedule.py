import json
import ntpath
import posixpath
import re
from typing import TYPE_CHECKING

from .domain import InboundMessage, PathResource, ToolResource
from .policy import ResourceDecision, execution_scope, permitted

if TYPE_CHECKING:
    from .store import Store


def target_scope(account, decision: ResourceDecision) -> dict:
    # Keep permission snapshots compatible with rows written before concurrency existed.
    return {key: account.access.resources[key].model_dump(exclude={"concurrency"}) for key in decision.resources}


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


def scope_current(account, message, task, store: "Store") -> bool:
    decision = stored_decision(task)
    if decision is None or not permitted(account, message, decision, store):
        return False
    try:
        snapshot = json.loads(task["target_scope"])
    except (ValueError, TypeError, RecursionError):
        return False
    return target_scope(account, decision) == snapshot


def dispatch_scope_current(account, message, task, scope: ResourceDecision, store: "Store") -> bool:
    # Only dispatch or refresh reservations for the same scope that the task was granted.
    return (scope_current(account, message, task, store)
            and (scope.reason_code != "configured" or execution_scope(account, message, store) == scope))


def parallel_paths(account, decision) -> list[str]:
    """Paths this task reserves without excluding another parallel path user."""
    eligible = set()
    exclusive = set()
    for key in decision.resources:
        resource = account.access.resources[key]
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
