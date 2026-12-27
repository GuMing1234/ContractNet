'''StateStore —— 全局状态与成果物存储。

职责：存取成果物、任务状态、支持回放
不负责：校验、判断、决策

⚠️ 状态唯一真相源就在这里。Orchestrator 是唯一的写者，其他模块只读。
'''

from __future__ import annotations

from threading import Lock

from contractnet.core.types import Artifact, Event


class StateStore:
    '''先用内存字典，W7 再换 SQLite（可选加 Redis 做热缓存）。'''

    def __init__(self) -> None:
        self._artifacts: dict[str, Artifact] = {}
        self._events: list[Event] = []
        self._retired: set[str] = set()
        self._artifact_lock = Lock()

    def save_artifact(self, artifact: Artifact) -> str:
        with self._artifact_lock:
            self._retired.discard(artifact.artifact_id)
            self._artifacts[artifact.artifact_id] = artifact
        return artifact.artifact_id


    def get_artifact(self, artifact_id: str) -> Artifact | None:
        with self._artifact_lock:
            if artifact_id in self._retired:
                return None
            return self._artifacts.get(artifact_id)


    def all_artifacts(self) -> list[Artifact]:
        with self._artifact_lock:
            return [
                artifact
                for artifact_id, artifact in self._artifacts.items()
                if artifact_id not in self._retired
            ]

    def retire_artifact(self, artifact_id: str) -> bool:
        '''退役成果物：不再出现在有效读取中，原记录保留供审计。'''
        with self._artifact_lock:
            if artifact_id not in self._artifacts or artifact_id in self._retired:
                return False
            self._retired.add(artifact_id)
            return True

    def retired_artifacts(self) -> list[Artifact]:
        '''已退役成果物（证据/审计用，不参与有效读取）。'''
        with self._artifact_lock:
            return [
                artifact
                for artifact_id, artifact in self._artifacts.items()
                if artifact_id in self._retired
            ]

    def log_event(self, event: Event) -> None:
        '''记录事件（用于回放）。'''
        self._events.append(event)

    def events(self, trace_id: str | None = None) -> list[Event]:
        '''取出事件。给定 trace_id 时只返回该次执行产生的事件。

        ⚠️ Orchestrator 尚未调用 `log_event`，当前生产路径上事件列表恒为空；
           过滤逻辑本身已有单元测试覆盖。接入归 W5（5.2）。
        '''
        if trace_id is None:
            return list(self._events)
        return [e for e in self._events if e.trace_id == trace_id]
