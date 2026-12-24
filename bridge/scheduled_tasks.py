"""定时任务的通用调度声明与启动判断。

任务自行声明类型、默认间隔、按当前时间计算上/下一个计划点的方法，以及执行回调和详情。
这里只使用声明和该类型的历史开始时间，不内建具体的午夜或小时数。
"""
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ScheduledTask:
    """一个可周期执行的定时任务声明。

    plan(now) 返回 (最近一个不晚于 now 的计划点, 下一个晚于 now 的计划点)；
    interval 是重启时补做所需的最小间隔（也是任务默认间隔）；work/detail 是现有执行回调和详情回调。
    """
    task_type: str
    interval: float
    plan: Callable[[float], tuple[float, float]]
    work: Callable[[], Any]
    detail: Callable[[], dict] | None = None


def due_at_startup(now: float, last_started: float | None, task: ScheduledTask) -> bool:
    """启动时是否执行一次：无历史执行；有历史须已到最近计划点、上次开始严格早于它且满默认间隔。"""
    if last_started is None:
        return True
    previous, _ = task.plan(now)
    return previous <= now and last_started < previous and now - last_started >= task.interval
