'''QualityGate 验收测试。'''

from unittest.mock import Mock

import pytest

from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, Contract, LLMResponse, OutputSpec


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


def test_long_output_at_max_tokens_passes():
    # 用 DeepSeek-V3 词表核对过，10001 个字符恰好是 5000 个正文 token。
    content = 'cat' + ' a' * 4999

    result = _review(content)

    assert result.passed
    assert result.details[0].layer == 'schema' and result.details[0].passed


@pytest.mark.parametrize(('content', 'tokens'), [
    pytest.param('a b' + ' a' * 4999, 5001, id='same-length-one-token-over'),
    pytest.param('😀' * 2501, 5002, id='fewer-characters-than-budget'),
])
def test_output_over_max_tokens_fails_schema_and_skips_judge(content, tokens):
    judge = Mock(spec=['chat'])

    result = _review(content, judge)

    assert (result.passed, result.layer, result.score) == (False, 'schema', None)
    assert [detail.layer for detail in result.details] == ['schema']
    assert result.feedback == result.details[0].message
    assert '输出 token' in result.feedback and str(tokens) in result.feedback
    assert '超过' in result.feedback and 'max_tokens=5000' in result.feedback
    judge.chat.assert_not_called()
