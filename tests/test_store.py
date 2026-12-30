'''StateStore 单测（§5.9）。

覆盖：
- 成果物存取往返不丢字段（含 provenance / quality=None）
- 同一 artifact_id 覆盖写入
- all_artifacts 返回快照列表
- 事件按写入顺序返回、按 trace_id 过滤
'''

from __future__ import annotations

import pytest

from contractnet.core.types import Artifact, Event, EventType, Provenance
from contractnet.memory.store import StateStore


def make_artifact(**overrides) -> Artifact:
    data = {
        'task_id': 'task_1',
        'content': 'print(1)',
        'artifact_type': 'code',
        'file_path': 'src/x.py',
        'quality': 0.87,
        'provenance': Provenance(
            produced_by='ctr_1',
            agent_id='agent_a',
            consumed_by=['ctr_2'],
            parent_artifact_ids=['art_parent'],
            version=2,
        ),
    }
    data.update(overrides)
    return Artifact(**data)


def test_save_artifact_returns_id():
    store = StateStore()
    artifact = make_artifact()

    assert store.save_artifact(artifact) == artifact.artifact_id


def test_artifact_roundtrip_preserves_all_fields():
    store = StateStore()
    artifact = make_artifact()
    store.save_artifact(artifact)

    got = store.get_artifact(artifact.artifact_id)

    assert got is not None
    assert got.model_dump() == artifact.model_dump()


def test_artifact_roundtrip_preserves_none_fields():
    store = StateStore()
    artifact = make_artifact(quality=None, file_path=None, provenance=None)
    store.save_artifact(artifact)

    got = store.get_artifact(artifact.artifact_id)

    assert got is not None
    assert got.quality is None
    assert got.file_path is None
    assert got.provenance is None


def test_get_missing_artifact_returns_none():
    assert StateStore().get_artifact('art_missing') is None


def test_save_artifact_overwrites_same_id():
    store = StateStore()
    first = make_artifact(artifact_id='art_fixed', content='v1')
    second = make_artifact(artifact_id='art_fixed', content='v2')

    store.save_artifact(first)
    store.save_artifact(second)

    got = store.get_artifact('art_fixed')
    assert got is not None
    assert got.content == 'v2'
    assert len(store.all_artifacts()) == 1


def test_all_artifacts_returns_snapshot_list():
    store = StateStore()
    store.save_artifact(make_artifact(artifact_id='art_1'))
    store.save_artifact(make_artifact(artifact_id='art_2'))

    snapshot = store.all_artifacts()
    assert {artifact.artifact_id for artifact in snapshot} == {'art_1', 'art_2'}

    # 修改返回的 list 不能影响 store 内部
    snapshot.clear()
    assert len(store.all_artifacts()) == 2


def test_events_keep_insertion_order():
    store = StateStore()
    events = [
        Event(trace_id='trace_a', event_type=EventType.TASK_CREATED),
        Event(trace_id='trace_b', event_type=EventType.BID_RECEIVED),
        Event(trace_id='trace_a', event_type=EventType.TASK_AWARDED),
    ]
    for event in events:
        store.log_event(event)

    got = store.events()
    assert [event.event_id for event in got] == [event.event_id for event in events]

    # 修改返回的 list 不能影响 store 内部
    got.clear()
    assert len(store.events()) == 3


def test_events_filter_by_trace_id():
    store = StateStore()
    a1 = Event(trace_id='trace_a', event_type=EventType.TASK_CREATED)
    b1 = Event(trace_id='trace_b', event_type=EventType.BID_RECEIVED)
    a2 = Event(trace_id='trace_a', event_type=EventType.TASK_AWARDED)
    for event in (a1, b1, a2):
        store.log_event(event)

    assert [event.event_id for event in store.events('trace_a')] == [
        a1.event_id,
        a2.event_id,
    ]
    assert [event.event_id for event in store.events('trace_b')] == [b1.event_id]
    assert store.events('trace_missing') == []


def test_event_payload_and_task_id_roundtrip():
    store = StateStore()
    event = Event(
        trace_id='trace_a',
        task_id=None,
        event_type=EventType.CONFLICT_DETECTED,
        payload={'conflict_type': 'file_write', 'paths': ['a.py']},
    )
    store.log_event(event)

    got = store.events('trace_a')

    assert len(got) == 1
    assert got[0].task_id is None
    assert got[0].payload == {'conflict_type': 'file_write', 'paths': ['a.py']}

# ──────────────────────────────────────────────
# W5 5.2：Orchestrator 注入 StateStore 后，成果物必须真的写入
# ──────────────────────────────────────────────
def test_orchestrator_writes_artifacts_into_store():
    from contractnet.cli import build_orchestrator

    orch = build_orchestrator()          # 离线假实现，不调模型、零成本
    assert orch.store is not None, 'build_orchestrator 必须注入 StateStore'

    result = orch.run('写一个 hello world')

    stored = orch.store.all_artifacts()
    assert len(stored) == len(result.artifacts)
    assert {a.artifact_id for a in stored} == {
        a.artifact_id for a in result.artifacts
    }

# ──────────────────────────────────────────────
# W6 6.3：成果物退役与有效快照
# ──────────────────────────────────────────────
def test_retire_artifact_hides_from_effective_reads():
    store = StateStore()
    art = make_artifact(artifact_id='art_retire', task_id='task_1')
    store.save_artifact(art)

    assert store.retire_artifact('art_retire') is True
    assert store.get_artifact('art_retire') is None
    assert store.all_artifacts() == []
    assert [a.artifact_id for a in store.retired_artifacts()] == ['art_retire']


def test_retire_artifact_unknown_or_repeated_returns_false():
    store = StateStore()
    assert store.retire_artifact('art_missing') is False

    store.save_artifact(make_artifact(artifact_id='art_once', task_id='task_1'))
    assert store.retire_artifact('art_once') is True
    assert store.retire_artifact('art_once') is False
    assert store.all_artifacts() == []

def test_events_save_load_roundtrip_with_chinese_payload(tmp_path):
    store = StateStore()
    events = [
        Event(trace_id='trace_a', task_id='t1', event_type=EventType.TASK_CREATED,
              payload={'attempt': 1, 'feedback': '中文反馈'}),
        Event(trace_id='trace_a', task_id='t1', event_type=EventType.GATE_FAILED,
              payload={'reason': '格式错误', 'score': None}),
        Event(trace_id='trace_b', task_id='t2', event_type=EventType.BID_RECEIVED),
    ]
    for e in events:
        store.log_event(e)
    path = tmp_path / 'trace_a' / 'events.jsonl'
    assert store.save_events(path, trace_id='trace_a') == 2
    loaded = store.load_events(path)
    assert loaded == events[:2]

    assert store.save_events(path) == 3          # 覆盖写，不追加
    assert store.load_events(path) == events
    assert store.load_events(path, trace_id='trace_b') == [events[2]]

def test_load_events_corrupt_line_reports_line_number_and_keeps_store_empty(tmp_path):
    path = tmp_path / 'events.jsonl'
    path.write_text('{not-json}\n', encoding='utf-8')
    store = StateStore()
    with pytest.raises(ValueError, match='第 1 行'):
        store.load_events(path)
    assert store.events() == []

def test_save_events_snapshot_with_concurrent_log_event(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = StateStore()
    for i in range(50):
        store.log_event(Event(trace_id='trace_a', event_type=EventType.TASK_CREATED,
                              payload={'i': i}))
    path = tmp_path / 'events.jsonl'
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(store.log_event, Event(
                trace_id='trace_a', event_type=EventType.TASK_AWARDED, payload={'n': i}))
            for i in range(50)
        ]
        saved = pool.submit(store.save_events, path).result()
        for f in futures:
            f.result()
    all_events = store.events('trace_a')
    loaded = store.load_events(path)
    assert len(all_events) == 100
    assert len(loaded) == saved
    assert len(loaded) >= 50
    assert [e.event_id for e in loaded] == [
        e.event_id for e in all_events[:len(loaded)]
    ]

def test_save_events_atomic_replace_visibility(tmp_path, monkeypatch):
    from threading import Event as ThreadEvent
    from threading import Thread

    import contractnet.memory.store as store_module

    store = StateStore()
    old_event = Event(trace_id='trace_a', event_type=EventType.TASK_CREATED,
                      payload={'v': 'old'})
    store.log_event(old_event)
    path = tmp_path / 'events.jsonl'
    store.save_events(path)
    old_loaded = store.load_events(path)

    new_event = Event(trace_id='trace_a', event_type=EventType.GATE_PASSED,
                      payload={'v': 'new'})
    store.log_event(new_event)

    started = ThreadEvent()
    release = ThreadEvent()
    real_replace = store_module.os.replace

    def paused_replace(src, dst):
        started.set()
        assert release.wait(timeout=5)
        real_replace(src, dst)

    monkeypatch.setattr(store_module.os, 'replace', paused_replace)
    saved: list[int] = []
    worker = Thread(target=lambda: saved.append(store.save_events(path)))
    worker.start()
    assert started.wait(timeout=5)

    # 替换前：读到的仍是完整旧数据
    assert store.load_events(path) == old_loaded
    release.set()
    worker.join(timeout=5)
    assert saved == [2]
    # 放行后：读到完整新数据；目录里不留临时文件
    assert store.load_events(path) == [old_event, new_event]
    assert sorted(p.name for p in tmp_path.iterdir()) == ['events.jsonl']


def test_save_events_failure_keeps_old_file_and_cleans_temp(tmp_path, monkeypatch):
    store = StateStore()
    store.log_event(Event(trace_id='trace_a', event_type=EventType.TASK_CREATED,
                          payload={'v': 'old'}))
    path = tmp_path / 'events.jsonl'
    store.save_events(path)
    old_content = path.read_bytes()

    store.log_event(Event(trace_id='trace_a', event_type=EventType.GATE_PASSED,
                          payload={'v': 'new-1'}))
    store.log_event(Event(trace_id='trace_a', event_type=EventType.GATE_FAILED,
                          payload={'v': 'new-2'}))

    calls = 0
    real_dump = Event.model_dump_json

    def fail_on_second(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError('模拟写到一半失败')
        return real_dump(self, *args, **kwargs)

    monkeypatch.setattr(Event, 'model_dump_json', fail_on_second)
    with pytest.raises(RuntimeError, match='写到一半失败'):
        store.save_events(path)

    # 旧文件内容原样保留，临时文件已清理
    assert path.read_bytes() == old_content
    assert sorted(p.name for p in tmp_path.iterdir()) == ['events.jsonl']