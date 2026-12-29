'''从调度事件回放一次门控失败与重规划恢复。'''

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from contractnet.core.types import Event, EventType, TaskStatus


@dataclass
class ReplayedTask:
    depends_on: list[str]
    status: TaskStatus = TaskStatus.PENDING
    failures: list[tuple[int, str]] = field(default_factory=list)
    retry_attempts: list[int] = field(default_factory=list)
    replacement_leaves: list[str] = field(default_factory=list)
    replan_failure: str | None = None
    input_artifacts: list[str] = field(default_factory=list)
    artifact_id: str | None = None


def replay_tasks(events: Iterable[Event], *, trace_id: str) -> dict[str, ReplayedTask]:
    '''按写入顺序应用指定 trace 的恢复事件，不执行任务或调用模型。'''
    tasks: dict[str, ReplayedTask] = {}
    for event in events:
        if event.trace_id != trace_id or event.task_id is None:
            continue
        task_id = event.task_id
        data = event.payload
        if event.event_type is EventType.TASK_CREATED:
            tasks[task_id] = ReplayedTask(
                depends_on=list(data.get('depends_on', ())),
                status=TaskStatus(data.get('status', TaskStatus.PENDING)),
                artifact_id=data.get('artifact_id'),
            )
            continue

        task = tasks.get(task_id)
        if task is None:
            continue
        match event.event_type:
            case EventType.GATE_FAILED:
                task.status = TaskStatus(data['status'])
                task.failures.append((data['attempt'], data['reason']))
            case EventType.RETRY_SCHEDULED:
                task.status = TaskStatus.PENDING
                task.retry_attempts.append(data['attempt'])
            case EventType.REPLAN_TRIGGERED:
                task.status = TaskStatus(data['status'])
                if task.status is TaskStatus.FAILED:
                    task.replan_failure = data['reason']
                    continue
                task.replacement_leaves = list(data['leaf_ids'])
                for key, dependencies in data['replacements'].items():
                    tasks[key] = ReplayedTask(depends_on=list(dependencies))
                for key, dependencies in data['rewired'].items():
                    tasks[key].depends_on = list(dependencies)
            case EventType.GATE_PASSED:
                task.status = TaskStatus.DONE
                task.artifact_id = data['artifact_id']
                task.input_artifacts = list(data['input_artifacts'])
    return tasks
