'''ConflictResolver —— 冲突检测与消解。

W6 实现五类冲突检测与 Resolution 方案；只读 dag/store，不改 DAG/状态（由 Orchestrator 应用）。
'''

from __future__ import annotations

import posixpath

from contractnet.core.types import (
    TERMINAL_STATUSES,
    Artifact,
    Conflict,
    ConflictType,
    DependencyEdge,
    Resolution,
    TaskDAG,
    TaskStatus,
)


def _norm_path(path: str | None) -> str | None:
    '''规范化逻辑相对路径；空值、绝对路径、越界路径不作为冲突证据。'''
    if not path:
        return None
    p = path.strip().replace('\\', '/')
    if not p or p.startswith('/') or (len(p) > 1 and p[1] == ':'):
        return None
    p = posixpath.normpath(p)
    return None if p in ('', '.', '..') or p.startswith('../') else p


def _depends_on(dag: TaskDAG, start: str, target: str) -> bool:
    '''start 是否直接/间接依赖 target（判断加边会不会成环）。'''
    seen, stack = set(), [start]
    while stack:
        cur = stack.pop()
        if cur == target:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        task = dag.tasks.get(cur)
        if task is not None:
            stack.extend(d for d in task.depends_on if d not in seen)
    return False


def _cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    '''DFS 找有向环；去重并排序，保证检测结果确定。'''
    state: dict[str, int] = {}
    stack: list[str] = []
    found: set[tuple[str, ...]] = set()

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if state.get(nxt, 0) == 0:
                dfs(nxt)
            elif state.get(nxt) == 1:
                cyc = stack[stack.index(nxt):]
                i = min(range(len(cyc)), key=lambda k: cyc[k])
                found.add(tuple(cyc[i:] + cyc[:i]))
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            dfs(node)
    return [list(c) for c in sorted(found)]

def _consumed(producer: Artifact, consumer: Artifact) -> bool:
    '''consumer 的来源记录是否明确消费了 producer 的成果物。'''
    pp, cp = producer.provenance, consumer.provenance
    if cp is not None and producer.artifact_id in cp.parent_artifact_ids:
        return True
    return bool(
        pp is not None and cp is not None and cp.produced_by in pp.consumed_by
    )

class ConflictResolver:
    def detect(self, dag: TaskDAG, store=None) -> list[Conflict]:
        '''检测当前 DAG 与 store 有效成果物中的冲突；不修改任何状态。'''
        arts: list[Artifact] = []
        if store is not None:
            arts = [
                a for a in store.all_artifacts()
                if store.get_artifact(a.artifact_id) is not None
            ]
        return [
            *self._file_write(dag, arts),
            *self._dependency_violations(dag, store),
            *self._deadlocks(dag),
        ]

    def resolve(self, conflict: Conflict, dag: TaskDAG) -> Resolution:
        '''返回消解方案；由 Orchestrator 校验并应用，本模块不写 DAG/状态。'''
        ctype = ConflictType(conflict.conflict_type)
        if ctype is ConflictType.FILE_WRITE:
            return self._resolve_file_write(conflict, dag)
        if ctype is ConflictType.DEPENDENCY_VIOLATION:
            task = dag.tasks.get(conflict.task_ids[0]) if conflict.task_ids else None
            own_output = (
                [task.output_artifact_id]
                if task is not None and task.output_artifact_id
                else []
            )
            return Resolution(
                conflict_id=conflict.conflict_id,
                strategy='rollback_wait',
                retry_task_ids=conflict.task_ids[:1],
                discard_artifact_ids=own_output,
            )
        if ctype is ConflictType.DEADLOCK:
            victim = ''
            if conflict.task_ids:
                victim = min(
                    conflict.task_ids,
                    key=lambda t: (-(dag.tasks[t].retry_count if t in dag.tasks else 0), t),
                )
            return Resolution(
                conflict_id=conflict.conflict_id,
                strategy='terminate',
                terminate_task_ids=[victim] if victim else [],
            )
        raise NotImplementedError(f'冲突类型的消解待补：{ctype.value}')

    @staticmethod
    def _serialized(dag: TaskDAG, producer: Artifact, consumer: Artifact) -> bool:
        return _depends_on(dag, consumer.task_id, producer.task_id) and _consumed(
            producer, consumer
        )

    def _file_write(self, dag: TaskDAG, arts: list[Artifact]) -> list[Conflict]:
        by_path: dict[str, list[Artifact]] = {}
        for a in arts:
            p = _norm_path(a.file_path)
            if a.task_id in dag.tasks and p:
                by_path.setdefault(p, []).append(a)
        out: list[Conflict] = []
        seen: set[tuple[str, str, str]] = set()
        for p in sorted(by_path):
            items = sorted(by_path[p], key=lambda a: (a.task_id, a.artifact_id))
            for i, x in enumerate(items):
                for y in items[i + 1:]:
                    key = (x.task_id, y.task_id, p)
                    if x.task_id == y.task_id or key in seen:
                        continue
                    if self._serialized(dag, x, y) or self._serialized(dag, y, x):
                        continue
                    seen.add(key)
                    out.append(Conflict(
                        conflict_type=ConflictType.FILE_WRITE,
                        task_ids=[x.task_id, y.task_id],
                        artifact_ids=[x.artifact_id, y.artifact_id],
                        file_path=p,
                        description=f'文件写冲突：{x.task_id} 与 {y.task_id} 都写了 {p}',
                    ))
        return out

    def _dependency_violations(self, dag: TaskDAG, store) -> list[Conflict]:
        active = {TaskStatus.RUNNING, TaskStatus.REVIEWING}
        out: list[Conflict] = []
        for tid in sorted(dag.tasks):
            task = dag.tasks[tid]
            if task.status not in active:
                continue
            for dep_id in sorted(set(task.depends_on)):
                dep = dag.tasks.get(dep_id)
                if dep is not None and dep.status is TaskStatus.DONE:
                    continue
                out.append(Conflict(
                    conflict_type=ConflictType.DEPENDENCY_VIOLATION,
                    task_ids=[task.task_id] + ([dep_id] if dep is not None else []),
                    description=f'依赖违规：{task.task_id} 的依赖 {dep_id} 未 DONE',
                ))
            if store is not None:
                for aid in sorted(set(task.input_artifacts)):
                    art = store.get_artifact(aid)
                    source = dag.tasks.get(art.task_id) if art is not None else None
                    # 生产任务不在当前 DAG → 允许 Store 中的有效历史产物作为显式输入
                    valid = art is not None and (
                        source is None
                        or (
                            source.status is TaskStatus.DONE
                            and source.output_artifact_id == aid
                        )
                    )
                    if not valid:
                        out.append(Conflict(
                            conflict_type=ConflictType.DEPENDENCY_VIOLATION,
                            task_ids=[task.task_id],
                            artifact_ids=[aid],
                            description=f'依赖违规：{task.task_id} 读取无效输入 {aid}',
                        ))
        return out

    def _deadlocks(self, dag: TaskDAG) -> list[Conflict]:
        graph: dict[str, list[str]] = {}
        for tid in sorted(dag.tasks):
            task = dag.tasks[tid]
            if task.status in TERMINAL_STATUSES:
                continue
            waits = {
                dep for dep in task.depends_on
                if (d := dag.tasks.get(dep)) is not None
                and d.status not in TERMINAL_STATUSES
                and d.status is not TaskStatus.DONE
            }
            if waits:
                graph[tid] = sorted(waits)
        return [
            Conflict(
                conflict_type=ConflictType.DEADLOCK,
                task_ids=sorted(cycle),
                description='死锁：循环等待 ' + ' → '.join(cycle + [cycle[0]]),
            )
            for cycle in _cycles(graph)
        ]

    def _resolve_file_write(self, conflict: Conflict, dag: TaskDAG) -> Resolution:
        if len(conflict.task_ids) < 2:
            return Resolution(conflict_id=conflict.conflict_id, strategy='serialize')
        t1, t2 = conflict.task_ids[:2]
        earlier, later = sorted(
            (t1, t2), key=lambda t: (dag.tasks[t].created_at if t in dag.tasks else 0.0, t)
        )
        edges: list[DependencyEdge] = []
        retry: list[str] = []
        if not _depends_on(dag, earlier, later):
            if not _depends_on(dag, later, earlier):
                edges.append(DependencyEdge(task_id=later, depends_on=earlier))
            retry.append(later)
        elif not _depends_on(dag, later, earlier):
            # 已有 earlier 依赖 later 的边，不重复返回
            retry.append(earlier)
        return Resolution(
            conflict_id=conflict.conflict_id,
            strategy='serialize',
            dependency_edges=edges,
            retry_task_ids=retry,
        )
