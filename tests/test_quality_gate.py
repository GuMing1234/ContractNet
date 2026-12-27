'''QualityGate 验收测试。

真实分词器测试使用临时 WordPiece 词表，运行前执行 python -m pip install tokenizers。
不需要下载模型，也不会读取开发机上配置的词表。
'''

from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core import quality_gate
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.conflict import ConflictResolver
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import (
    Artifact,
    ConflictType,
    Contract,
    LLMResponse,
    OutputSpec,
    Task,
    TaskDAG,
)
from contractnet.memory.store import StateStore


@pytest.fixture(autouse=True)
def _isolate_tokenizer(monkeypatch):
    monkeypatch.delenv('CONTRACTNET_TOKENIZER_PATH', raising=False)


def _review(content: str, judge: Mock | None = None):
    contract = Contract(
        task_id='w3',
        description='交付一段完整说明',
        output_spec=OutputSpec(kind='text'),
    )
    artifact = Artifact(task_id=contract.task_id, content=content)
    return QualityGate(judge=judge).review(artifact, contract)


def test_empty_content_fails_schema_and_skips_judge():
    judge = Mock(spec=['chat'])

    result = _review('', judge)

    assert (result.passed, result.layer, result.score) == (False, 'schema', None)
    assert [detail.layer for detail in result.details] == ['schema']
    judge.chat.assert_not_called()


def test_negative_judge_verdict_fails_semantic_and_skips_impact():
    judge = Mock(spec=['chat'])
    judge.chat.return_value = LLMResponse(
        content='{"passed": false, "reason": "缺少结论", "score": 0.4}',
        finish_reason='stop',
    )

    result = _review('这是提交的说明。', judge)

    assert (result.passed, result.layer, result.score) == (False, 'semantic', 0.4)
    assert [detail.layer for detail in result.details] == ['schema', 'semantic']
    assert result.feedback == result.details[-1].message == '缺少结论'
    judge.chat.assert_called_once()


def test_judge_exception_fails_closed():
    judge = Mock(spec=['chat'])
    judge.chat.side_effect = TimeoutError('模拟裁判超时')

    result = _review('这是提交的说明。', judge)

    assert (result.passed, result.layer, result.score) == (False, 'semantic', None)
    assert [detail.layer for detail in result.details] == ['schema', 'semantic']
    assert '裁判调用失败' in result.details[-1].message
    judge.chat.assert_called_once()


def test_no_judge_skips_semantic_and_preserves_no_score():
    result = _review('这是提交的说明。')

    assert (result.passed, result.layer, result.score) == (True, 'none', None)
    assert [detail.layer for detail in result.details] == ['schema', 'semantic', 'impact']
    semantic, impact = result.details[1:]
    assert semantic.passed and semantic.score is None and semantic.message == '裁判未启用'
    assert impact.passed and '未配置成果库' in impact.message and '跳过' in impact.message
    assert impact.score is None and result.conflicts == []


# DeepSeek-V3 对这两份正文的计数分别为 4600 和 6000，旧正则分别高估和低估。
_CODE = 'print(1)\n' * 1150
_SUBWORDS = ' abcde' * 3000


@pytest.mark.parametrize('content', [
    pytest.param(_CODE, id='overestimate'),
    pytest.param(_SUBWORDS, id='underestimate'),
])
def test_estimate_is_advisory_and_does_not_certify_budget(content):
    judge = Mock(spec=['chat'])
    judge.chat.return_value = '{"passed": true, "reason": "内容完整"}'

    result = _review(content, judge)

    assert result.passed
    schema = result.details[0]
    assert schema.passed and '估算' in schema.message
    assert '未校验 max_tokens=5000' in schema.message
    judge.chat.assert_called_once()


def test_estimate_does_not_bypass_payload_validation():
    contract = Contract(
        task_id='w5', description='交付 JSON', output_spec=OutputSpec(kind='json')
    )
    artifact = Artifact(task_id=contract.task_id, content=_CODE)
    judge = Mock(spec=['chat'])

    result = QualityGate(judge=judge).review(artifact, contract)

    assert not result.passed and result.layer == 'schema'
    assert 'JSON' in result.feedback
    judge.chat.assert_not_called()


def _mock_token_count(monkeypatch, tokens):
    tokenizer = Mock(spec=['encode'])
    tokenizer.encode.return_value.ids = range(tokens)
    monkeypatch.setenv('CONTRACTNET_TOKENIZER_PATH', 'test-tokenizer.json')
    monkeypatch.setattr(quality_gate, '_load_tokenizer', Mock(return_value=tokenizer))
    return tokenizer


@pytest.mark.parametrize(('content', 'tokens'), [
    pytest.param('cat' + ' a' * 4999, 5000, id='exact-limit'),
    pytest.param(_CODE, 4600, id='code-with-newlines'),
])
def test_long_output_within_max_tokens_passes(monkeypatch, content, tokens):
    tokenizer = _mock_token_count(monkeypatch, tokens)

    result = _review(content)

    assert result.passed
    assert result.details[0].layer == 'schema' and result.details[0].passed
    assert f'输出 token 数为 {tokens}' in result.details[0].message
    tokenizer.encode.assert_called_once_with(content, add_special_tokens=False)


@pytest.mark.parametrize(('content', 'tokens'), [
    pytest.param('a b' + ' a' * 4999, 5001, id='same-length-one-token-over'),
    pytest.param('😀' * 2501, 5002, id='fewer-characters-than-budget'),
    pytest.param(_SUBWORDS, 6000, id='multiple-tokens-per-word'),
])
def test_output_over_max_tokens_fails_schema_and_skips_judge(monkeypatch, content, tokens):
    _mock_token_count(monkeypatch, tokens)
    judge = Mock(spec=['chat'])

    result = _review(content, judge)

    assert (result.passed, result.layer, result.score) == (False, 'schema', None)
    assert [detail.layer for detail in result.details] == ['schema']
    assert result.feedback == result.details[0].message
    assert '输出 token' in result.feedback and str(tokens) in result.feedback
    assert '超过' in result.feedback and 'max_tokens=5000' in result.feedback
    judge.chat.assert_not_called()


def test_real_tokenizer_counts_full_output_from_configured_file(tmp_path, monkeypatch):
    tokenizers = pytest.importorskip('tokenizers')
    # 每行代码分为四个词，abcde 分为 abc 和 ##de。故意将补齐、截断设在预算两侧。
    vocab = {'[UNK]': 0, 'print': 1, '(': 2, '1': 3, ')': 4, 'abc': 5, '##de': 6}
    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordPiece(vocab=vocab))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    if hasattr(tokenizer, 'compile'):
        tokenizer.truncation = tokenizers.Truncation(max_length=128)
        tokenizer.padding = tokenizers.Padding(length=5100)
    else:
        tokenizer.enable_truncation(max_length=128)
        tokenizer.enable_padding(length=5100)
    path = tmp_path / 'tokenizer.json'
    tokenizer.save(str(path))
    monkeypatch.setenv('CONTRACTNET_TOKENIZER_PATH', str(path))

    within = _review(_CODE)
    over = _review(_SUBWORDS)

    assert within.passed and '4600' in within.details[0].message
    assert not over.passed and over.layer == 'schema'
    assert '6000' in over.feedback and 'max_tokens=5000' in over.feedback


def test_configured_tokenizer_failure_never_falls_back_to_estimate(tmp_path, monkeypatch):
    monkeypatch.setenv('CONTRACTNET_TOKENIZER_PATH', str(tmp_path / 'missing.json'))
    judge = Mock(spec=['chat'])

    result = _review('简短的正文', judge)

    assert not result.passed and result.layer == 'schema'
    assert '计数失败' in result.feedback and 'CONTRACTNET_TOKENIZER_PATH' in result.feedback
    judge.chat.assert_not_called()


def test_encoding_error_is_not_reported_as_over_budget(monkeypatch):
    tokenizer = _mock_token_count(monkeypatch, 0)
    tokenizer.encode.side_effect = ValueError('编码失败')

    result = _review(_CODE)

    assert not result.passed and result.layer == 'schema'
    assert '计数失败' in result.feedback and '超过' not in result.feedback


# L3 在 review 入口验收，覆盖真实成果库和调用边界。
def _impact(candidate, *history, kind='text', inputs=()):
    store = StateStore()
    for previous in history:
        store.save_artifact(previous)
    contract = Contract(
        task_id=candidate.task_id, description='验收候选',
        output_spec=OutputSpec(kind=kind), input_artifacts=list(inputs),
    )
    return QualityGate(store=store).review(candidate, contract)


@pytest.mark.parametrize(('content', 'verdict', 'layer', 'calls'), [
    ('def broken(', None, 'schema', 0),
    ('def ok(): pass', '{"passed":false,"reason":"缺少测试"}', 'semantic', 1),
    ('def ok(): pass', '不是 JSON', 'semantic', 1),
])
def test_rejected_candidate_never_reads_store(content, verdict, layer, calls):
    judge = Mock(spec=['chat'])
    judge.chat.return_value = verdict
    store = Mock(spec=StateStore)
    contract = Contract(task_id='b', description='提交代码', output_spec=OutputSpec(kind='python'))

    result = QualityGate(judge, store).review(Artifact(task_id='b', content=content), contract)

    assert not result.passed and result.layer == layer and result.conflicts == []
    assert 'impact' not in [item.layer for item in result.details]
    assert judge.chat.call_count == calls
    store.all_artifacts.assert_not_called()


def test_empty_store_is_checked_once_and_distinct_from_skipping(capsys):
    store = Mock(wraps=StateStore())
    candidate = Artifact(task_id='b', content='合格')
    result = QualityGate(store=store).review(candidate, Contract(task_id='b', description='交付'))

    store.all_artifacts.assert_called_once_with()
    assert (result.passed, result.layer, result.score) == (True, 'none', None)
    assert [item.layer for item in result.details] == ['schema', 'semantic', 'impact']
    assert '跳过' not in result.details[-1].message
    assert 'impact' in capsys.readouterr().out


def test_compatible_store_preserves_judge_feedback():
    store = StateStore()
    store.save_artifact(Artifact(task_id='a', file_path='one.txt', content='第一份'))
    judge = Mock(spec=['chat'])
    judge.chat.return_value = '{"passed":true,"reason":"合格","score":0.91}'
    result = QualityGate(judge, store).review(
        Artifact(task_id='b', file_path='two.txt', content='第二份'),
        Contract(task_id='b', description='交付'),
    )

    assert (result.passed, result.layer, result.score) == (True, 'none', 0.91)
    assert result.feedback == '合格' and result.conflicts == []
    assert result.details[-1].score is None
    judge.chat.assert_called_once()


def test_store_failure_does_not_look_like_an_empty_store():
    store = Mock(spec=StateStore)
    store.all_artifacts.side_effect = OSError('无法读取成果')
    with pytest.raises(OSError):
        QualityGate(store=store).review(
            Artifact(task_id='b', content='报告'), Contract(task_id='b', description='交付')
        )


@pytest.mark.parametrize('score', [0.0, 0.93])
def test_file_conflicts_collect_evidence_without_writes_or_rescoring(score):
    old = Artifact(task_id='a', content='首稿', file_path=r'src\app.txt')
    other = Artifact(task_id='c', content='旧稿', file_path='src/./app.txt')
    candidate = Artifact(task_id='b', file_path='./src/temp/../app.txt', content='新稿')
    contract = Contract(task_id='b', description='交付')
    store = StateStore()
    store.save_artifact(old)
    store.save_artifact(other)
    before = [x.model_dump() for x in (old, other, candidate, contract)]
    judge = Mock(spec=['chat'])
    judge.chat.return_value = f'{{"passed":true,"reason":"合格","score":{score}}}'

    result = QualityGate(judge, store).review(candidate, contract)

    judge.chat.assert_called_once()
    assert (result.passed, result.layer, result.score) == (False, 'impact', score)
    assert result.details[1].score == score and result.details[-1].score is None
    assert not result.details[-1].passed and result.feedback == result.details[-1].message
    for conflict, previous in zip(result.conflicts, (old, other), strict=True):
        assert conflict.conflict_type is ConflictType.FILE_WRITE
        assert conflict.file_path == 'src/app.txt'
        assert conflict.task_ids == [previous.task_id, candidate.task_id]
        assert conflict.artifact_ids == [previous.artifact_id, candidate.artifact_id]
        assert previous.artifact_id in result.feedback
    assert store.all_artifacts() == [old, other]
    assert [x.model_dump() for x in (old, other, candidate, contract)] == before


def test_retired_self_and_same_task_writes_do_not_block_updates():
    store = StateStore()
    retired = Artifact(task_id='a', file_path='out.md', content='历史')
    store.save_artifact(retired)
    assert store.retire_artifact(retired.artifact_id)
    store.save_artifact(Artifact(task_id='b', file_path='out.md', content='旧稿'))
    candidate = Artifact(task_id='b', file_path='out.md', content='新稿')
    store.save_artifact(candidate)

    result = QualityGate(store=store).review(candidate, Contract(task_id='b', description='修订'))

    assert result.passed and result.conflicts == []
    assert '比对 1 份' in result.details[-1].message


@pytest.mark.parametrize('path', [None, 'a/../../out', '/out'])
def test_missing_or_invalid_path_is_not_evidence(path):
    prior = Artifact(task_id='a', file_path=path, content='旧稿')
    result = _impact(Artifact(task_id='b', file_path=path, content='新稿'), prior)
    assert result.passed and not result.conflicts


@pytest.mark.parametrize(('old_path', 'new_path', 'expected'), [
    (' src/./api.py ', r'src\api.py', ['src/api.py']),
    (r'C:\api.py', 'C:/api.py', []),
])
def test_gate_and_resolver_agree_on_logical_paths(old_path, new_path, expected):
    store = StateStore()
    store.save_artifact(Artifact(task_id='a', file_path=old_path, content='first'))
    second = Artifact(task_id='b', file_path=new_path, content='second')
    gate = QualityGate(store=store).review(second, Contract(task_id='b', description='交付'))
    store.save_artifact(second)
    dag = TaskDAG(tasks={k: Task(task_id=k, description='交付') for k in ('a', 'b')})
    resolved = ConflictResolver().detect(dag, store)
    assert [c.file_path for c in gate.conflicts] == [c.file_path for c in resolved] == expected


@pytest.mark.parametrize(('definition', 'passed'), [
    ('def get_todo(todo_id): return todo_id', True),
    ('@app.get("/todo")\ndef get_todo(): ...', False),
    ('def other(): ...', False),
])
def test_same_module_preserves_public_interface(definition, passed):
    old = Artifact(task_id='a', file_path='api.py', content='def get_todo(todo_id): ...')
    current = Artifact(task_id='a', file_path='./api.py', content=definition)
    result = _impact(current, old, kind='python')

    assert result.passed is passed
    if not passed:
        conflict, = result.conflicts
        assert conflict.conflict_type is ConflictType.INTERFACE_MISMATCH
        assert 'get_todo' in conflict.description and conflict.task_ids == ['a']


def test_explicit_stub_requires_matching_signature():
    stub = Artifact(task_id='a', file_path='api.pyi', content='def build(x: str, *, n=1): ...')
    candidate = Artifact(task_id='b', file_path='api.py', content='def build(x: int, *, n=1): ...')
    result = _impact(candidate, stub, kind='python', inputs=[stub.artifact_id])

    assert (result.passed, result.layer, result.score) == (False, 'impact', None)
    conflict, = result.conflicts
    assert conflict.conflict_type is ConflictType.INTERFACE_MISMATCH
    assert conflict.artifact_ids == [stub.artifact_id, candidate.artifact_id]
    assert 'build' in conflict.description and conflict.file_path is None
    assert _impact(candidate, stub, kind='python').passed


def test_input_can_be_wrapped_by_a_different_public_interface():
    source = Artifact(task_id='a', artifact_id='art_a', file_path='api.py', content='def f(x): ...')
    wrapper = Artifact(
        task_id='b', file_path='adapter.py',
        content='from inputs.art_a import f as upstream\ndef f(x, y): return upstream(x) + y',
    )
    result = _impact(wrapper, source, inputs=['art_a'])
    assert result.passed and not result.conflicts


def test_malformed_history_does_not_hide_later_invalid_call():
    broken = Artifact(task_id='bad', artifact_type='code', content='def ?')
    source = Artifact(task_id='a', artifact_id='art_a', file_path='a.py', content='def f(x): ...')
    current = Artifact(task_id='b', artifact_type='code', content='from inputs.art_a import f\nf()')
    result = _impact(current, broken, source, inputs=[broken.artifact_id, 'art_a'])

    assert not result.passed and '无法解析' in result.details[-1].message
    conflict, = result.conflicts
    assert conflict.artifact_ids == ['art_a', current.artifact_id]


def test_overload_is_incomplete_but_regular_function_is_still_checked():
    stub = Artifact(task_id='a', file_path='api.pyi', content=(
        'from typing import overload\n'
        '@overload\ndef f(x: int) -> int: ...\n'
        '@overload\ndef f(x: str) -> str: ...\n'
        'def build(x): ...'
    ))
    for args, passed in [('x', True), ('', False)]:
        candidate = Artifact(task_id='b', file_path='api.py', content=(
            f'def f(x: str) -> str: return x\ndef build({args}): ...'
        ))
        result = _impact(candidate, stub, kind='python', inputs=[stub.artifact_id])
        assert result.passed is passed
        assert '未完整比较' in result.details[-1].message and '重载' in result.details[-1].message
        if not passed:
            conflict, = result.conflicts
            assert 'build' in conflict.description


@pytest.mark.parametrize(('code', 'outcome'), [
    ('from inputs.art_a import get_todo\nget_todo(1)', 'pass'),
    ('from inputs.art_a import get_todo\ndef test_read(): assert get_todo() == 1', 'reject'),
    ('import inputs.art_a as api\napi.get_todo(1, True)', 'reject'),
    ('from inputs.art_a import get_todo as read\nread(1, brief=True)', 'pass'),
    ('from inputs.art_a import get_todo\ndef use(get_todo): return get_todo()', 'skip'),
    ('from inputs.art_a import get_todo\ndef check(): return get_todo()', 'skip'),
    ('def check():\n    from inputs.art_a import get_todo\n    return get_todo()', 'skip'),
    ('from inputs.art_a import get_todo\nif flag: from other import get_todo\nget_todo()', 'skip'),
    ('from inputs.art_a import get_todo\nget_todo(*args, **kwargs)', 'skip'),
])
def test_direct_calls_to_pathless_input(code, outcome):
    source = Artifact(
        task_id='a', artifact_id='art_a', artifact_type='code',
        content='def get_todo(todo_id, *, brief=False): ...',
    )
    candidate = Artifact(task_id='b', artifact_type='code', content=code)
    result = _impact(candidate, source, inputs=['art_a'])

    assert result.passed is (outcome != 'reject')
    assert ('未完整比较' in result.details[-1].message) is (outcome == 'skip')
    if not result.passed:
        conflict, = result.conflicts
        assert conflict.conflict_type is ConflictType.INTERFACE_MISMATCH
        assert conflict.artifact_ids == ['art_a', candidate.artifact_id]
        assert 'get_todo' in conflict.description
        assert _impact(candidate, source).passed


def test_shared_inputs_package_keeps_both_imports_bound_to_their_sources():
    a = Artifact(task_id='a', artifact_id='art_a', file_path='a.py', content='def build(x): ...')
    b = Artifact(task_id='b', artifact_id='art_b', file_path='b.py', content='def draw(a): ...')
    candidate = Artifact(task_id='c', content=(
        'import inputs.art_a\nimport inputs.art_b\n'
        'inputs.art_a.build()\ninputs.art_b.draw(1)\n'
    ))
    result = _impact(candidate, a, b, kind='python', inputs=['art_a', 'art_b'])
    conflict, = result.conflicts
    assert conflict.artifact_ids == ['art_a', candidate.artifact_id]
    assert 'build' in conflict.description


@pytest.mark.parametrize(('old', 'new', 'linked', 'passed'), [
    ('1.0', '1', True, True),
    ('true', '1', True, False),
    ('1.00000000000000001', '1', True, False),
    ('119', '120', False, True),
])
def test_only_explicit_inputs_constrain_scalar_facts(old, new, linked, passed):
    prior = Artifact(task_id='a', content='{"facts":{"value":' + old + '}}')
    current = Artifact(task_id='b', content='{"facts":{"value":' + new + '}}')
    result = _impact(current, prior, kind='json', inputs=[prior.artifact_id] if linked else [])
    assert result.passed is passed


def test_last_of_five_inputs_can_contradict_candidate():
    candidate = Artifact(task_id='b', content='{"facts":{"row_count":120}}')
    sources = [Artifact(task_id=f't{i}', content=candidate.content) for i in range(4)]
    last = Artifact(task_id='last', content='{"facts":{"row_count":119}}')
    sources.append(last)
    result = _impact(candidate, *sources, kind='json', inputs=[s.artifact_id for s in sources])

    assert (result.passed, result.layer, result.score) == (False, 'impact', None)
    conflict, = result.conflicts
    assert conflict.conflict_type is ConflictType.SEMANTIC_CONTRADICTION
    assert conflict.artifact_ids == [last.artifact_id, candidate.artifact_id]
    assert 'row_count' in conflict.description and '5/5' in result.details[-1].message


def test_fact_sampling_is_repeatable_and_does_not_sample_path_checks():
    history = [
        Artifact(task_id='invalid', content='{"facts":'),
        Artifact(task_id='other', content='{"facts":{"other":false}}'),
        Artifact(task_id='nested', content='{"facts":{"ok":[1]}}'),
    ]
    history.extend(
        Artifact(task_id=f'a{i}', artifact_id=f'art_{i}', content='{"facts":{"ok":false}}',
                 file_path='out.json' if i == 9 else None)
        for i in range(10)
    )
    candidate = Artifact(task_id='b', file_path='out.json', content='{"facts":{"ok":true}}')
    inputs = [art.artifact_id for art in history]

    for order in (history, history[::-1]):
        result = _impact(candidate, *order, kind='json', inputs=inputs)
        assert not result.passed and '5/10' in result.details[-1].message
        assert {(c.conflict_type, c.artifact_ids[0]) for c in result.conflicts} == {
            (ConflictType.FILE_WRITE, 'art_9'),
            *((ConflictType.SEMANTIC_CONTRADICTION, f'art_{i}') for i in range(5)),
        }


def test_shared_store_rejects_conflicting_output_and_retries_with_evidence():
    """真实调度器和 Gate，共享一个 Store。仅替换规划和 Agent 的执行结果。"""
    planner = Mock()
    planner.plan.return_value = TaskDAG(tasks={
        'a': Task(task_id='a', description='交付原稿'),
        'b': Task(task_id='b', description='交付新版', depends_on=['a']),
    })
    store = StateStore()
    scheduler = Orchestrator(
        planner, Auctioneer(ScoringWeights()), QualityGate(store=store), store=store,
    )
    agent = BaseAgent('writer', 'Writer', ['*'])
    original = Artifact(task_id='a', content='原稿', file_path='report.md')
    rejected = Artifact(task_id='b', content='新版', file_path='./report.md')
    fixed = Artifact(task_id='b', content='新版', file_path='new.md')
    agent.execute = Mock(side_effect=[original, rejected, fixed])
    scheduler.register(agent)

    result = scheduler.run('保留原稿并交付新版')

    assert result.success and agent.execute.call_count == 3
    retry = agent.execute.call_args.args[0]
    assert retry.retry_attempt == 2 and retry.input_artifacts == [original.artifact_id]
    feedback = retry.retry_feedback
    assert feedback.layer == 'impact' and not feedback.passed and feedback.score is None
    conflict, = feedback.conflicts
    assert conflict.artifact_ids == [original.artifact_id, rejected.artifact_id]
    assert conflict.file_path == 'report.md' and conflict.description in feedback.feedback
    saved_ids = [a.artifact_id for a in store.all_artifacts()]
    assert saved_ids == [original.artifact_id, fixed.artifact_id]
    assert store.get_artifact(rejected.artifact_id) is None
