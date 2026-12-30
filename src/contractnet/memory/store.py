'''StateStore —— 全局状态与成果物存储。

职责：存取成果物、任务状态、支持回放
不负责：校验、判断、决策

⚠️ 状态唯一真相源就在这里。Orchestrator 是唯一的写者，其他模块只读。
'''

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from threading import Lock

from contractnet.core.types import Artifact, Event


class StateStore:
    '''先用内存字典，W7 再换 SQLite（可选加 Redis 做热缓存）。'''

    def __init__(self) -> None:
        self._artifacts: dict[str, Artifact] = {}
        self._events: list[Event] = []
        self._retired: set[str] = set()
        self._artifact_lock = Lock()
        self._event_lock = Lock()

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
        with self._event_lock:
            self._events.append(event)

    def events(self, trace_id: str | None = None) -> list[Event]:
        '''按写入顺序取出事件；给定 trace_id 时只返回该次执行的事件。'''
        with self._event_lock:
            if trace_id is None:
                return list(self._events)
            return [e for e in self._events if e.trace_id == trace_id]

    def save_events(self, path: str | Path, trace_id: str | None = None) -> int:
        '''把有序事件原子写入 JSONL 文件；可按 trace_id 过滤；返回写出条数。

        先在目标文件同目录写临时文件，完整写完并关闭后再 os.replace 替换；
        序列化/写入失败时保留原文件并清理临时文件。
        '''
        target = Path(path)
        with self._event_lock:
            selected = (
                list(self._events)
                if trace_id is None
                else [e for e in self._events if e.trace_id == trace_id]
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=target.parent, prefix=f'.{target.name}.', suffix='.tmp'
        )
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
                for event in selected:
                    fh.write(event.model_dump_json() + '\n')
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return len(selected)

    def load_events(
        self, path: str | Path, trace_id: str | None = None
    ) -> list[Event]:
        '''从 JSONL 按文件顺序读回事件；跳过空白行；坏行抛 ValueError（1 起始行号）。'''
        events: list[Event] = []
        with Path(path).open('r', encoding='utf-8') as fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    events.append(Event.model_validate_json(line))
                except ValueError as exc:
                    raise ValueError(f'事件日志第 {lineno} 行无法解析：{exc}') from exc
        if trace_id is not None:
            return [e for e in events if e.trace_id == trace_id]
        return events
