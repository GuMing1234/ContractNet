'''QualityGate 验收测试。

真实分词器测试使用临时 WordPiece 词表，运行前执行 python -m pip install tokenizers。
不需要下载模型，也不会读取开发机上配置的词表。
'''

from unittest.mock import Mock

import pytest

from contractnet.core import quality_gate
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, Contract, LLMResponse, OutputSpec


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

    assert (result.passed, result.layer, result.score) == (True, 'semantic', None)
    assert [detail.layer for detail in result.details] == ['schema', 'semantic', 'impact']
    semantic, impact = result.details[1:]
    assert semantic.passed and semantic.score is None and semantic.message == '裁判未启用'
    assert impact.passed and impact.message == '占位，W6 实现'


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
