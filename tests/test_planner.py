'''Planner 的分解与后处理校验。

用一个假的 LLM 喂各种「真实会发生的坏输出」，
验证四道后处理校验真的能拦住它们。
'''

from __future__ import annotations

import json

import pytest

from contractnet.core.planner import (
    MAX_REPLAN_TASKS, MAX_TASKS, MIN_TASKS, VALID_TASK_TYPES, Planner,
)
from contractnet.core.types import Task


GOOD_JSON = json.dumps([
    {"description": "设计 Todo 数据模型", "task_type": "design", "dependencies": []},
    {"description": "实现 Todo 接口", "task_type": "code", "dependencies": [0]},
    {"description": "编写接口测试", "task_type": "test", "dependencies": [1]},
    {"description": "编写使用文档", "task_type": "doc", "dependencies": [1]},
], ensure_ascii=False)


class FakeLLM:
    '''只实现 complete()，用来替代真实网关。'''

    def __init__(self, response: str | Exception) -> None:
        self.response = response
        self.last_prompt = ''

    def complete(self, prompt: str, **options) -> str:
        self.last_prompt = prompt
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def plan_with(response) -> 'object':
    return Planner(llm=FakeLLM(response)).plan('实现一个带 JWT 认证的 Todo API')


def types_of(dag) -> list[str]:
    return [task.task_type for task in dag.tasks.values()]


def edge_count(dag) -> int:
    return sum(len(task.depends_on) for task in dag.tasks.values())


# ──────────────────────────────────────────────
# 兜底路径
# ──────────────────────────────────────────────
def test_no_llm_uses_template():
    dag = Planner().plan('随便一个目标')
    assert len(dag.tasks) == 4
    assert types_of(dag) == ['design', 'code', 'test', 'doc']


def test_strategy_is_recorded(tmp_path=None):
    '''三条路径必须能从 last_strategy 上看出来，否则无从排查。'''
    no_llm = Planner()
    no_llm.plan('x')
    assert no_llm.last_strategy == 'template'

    ok = Planner(llm=FakeLLM(GOOD_JSON))
    ok.plan('x')
    assert ok.last_strategy == 'llm'

    broken = Planner(llm=FakeLLM('这不是 JSON'))
    broken.plan('x')
    assert broken.last_strategy == 'fallback'


def test_llm_exception_falls_back_to_template():
    dag = plan_with(RuntimeError('网络超时'))
    assert len(dag.tasks) == 4
    assert types_of(dag) == ['design', 'code', 'test', 'doc']


def test_non_json_output_falls_back_to_template():
    dag = plan_with('抱歉，我无法完成这个任务。')
    assert len(dag.tasks) == 4


# ──────────────────────────────────────────────
# 正常路径
# ──────────────────────────────────────────────
def test_llm_success_builds_expected_dag():
    dag = plan_with(GOOD_JSON)
    assert len(dag.tasks) == 4
    assert types_of(dag) == ['design', 'code', 'test', 'doc']
    assert edge_count(dag) == 3


def test_prompt_contains_goal_and_constraints():
    llm = FakeLLM(GOOD_JSON)
    Planner(llm=llm).plan('做一个计算器')
    assert '做一个计算器' in llm.last_prompt
    assert '3~8' in llm.last_prompt


def test_dependencies_point_to_real_task_ids():
    dag = plan_with(GOOD_JSON)
    known = set(dag.tasks)
    for task in dag.tasks.values():
        for dep in task.depends_on:
            assert dep in known, f'{task.task_id} 依赖了不存在的 {dep}'


def test_dag_is_schedulable_from_the_start():
    dag = plan_with(GOOD_JSON)
    ready = dag.ready_tasks()
    assert len(ready) == 1                     # 只有「设计」没有前置
    assert ready[0].task_type == 'design'


# ──────────────────────────────────────────────
# ③ 解析容错
# ──────────────────────────────────────────────
def test_output_wrapped_in_code_fence_is_parsed():
    wrapped = f'好的，分解如下：\n```json\n{GOOD_JSON}\n```\n以上。'
    dag = plan_with(wrapped)
    assert len(dag.tasks) == 4
    assert types_of(dag) == ['design', 'code', 'test', 'doc']


def test_trailing_comma_is_tolerated():
    messy = '[{"description":"甲","task_type":"code","dependencies":[],},' \
            '{"description":"乙","task_type":"test","dependencies":[0],},]'
    dag = plan_with(messy)
    assert len(dag.tasks) == 2 or len(dag.tasks) == MIN_TASKS   # 少于 3 会被补齐
    assert edge_count(dag) >= 1


# ──────────────────────────────────────────────
# ④-① 依赖清洗
# ──────────────────────────────────────────────
def test_out_of_range_dependency_is_dropped():
    payload = json.dumps([
        {"description": "设计", "task_type": "design", "dependencies": [5]},
        {"description": "实现", "task_type": "code", "dependencies": [0]},
        {"description": "测试", "task_type": "test", "dependencies": [1]},
    ], ensure_ascii=False)
    dag = plan_with(payload)
    assert edge_count(dag) == 2                # 越界的那条被删掉
    assert len(dag.ready_tasks()) == 1


def test_self_dependency_is_dropped():
    payload = json.dumps([
        {"description": "设计", "task_type": "design", "dependencies": [0]},
        {"description": "实现", "task_type": "code", "dependencies": [0]},
        {"description": "测试", "task_type": "test", "dependencies": [1]},
    ], ensure_ascii=False)
    dag = plan_with(payload)
    assert edge_count(dag) == 2
    assert len(dag.ready_tasks()) == 1         # 自依赖被删，「设计」就能跑了


def test_entry_without_description_is_dropped_and_indices_remapped():
    payload = json.dumps([
        {"description": "", "task_type": "design", "dependencies": []},
        {"description": "实现", "task_type": "code", "dependencies": []},
        {"description": "测试", "task_type": "test", "dependencies": [1]},
        {"description": "文档", "task_type": "doc", "dependencies": [2]},
    ], ensure_ascii=False)
    dag = plan_with(payload)
    assert len(dag.tasks) == MIN_TASKS or len(dag.tasks) == 3
    for task in dag.tasks.values():
        assert task.description != ''


# ──────────────────────────────────────────────
# ④-② 数量裁剪
# ──────────────────────────────────────────────
def test_too_few_tasks_are_padded():
    payload = json.dumps([
        {"description": "设计", "task_type": "design", "dependencies": []},
        {"description": "实现", "task_type": "code", "dependencies": [0]},
    ], ensure_ascii=False)
    dag = plan_with(payload)
    assert len(dag.tasks) == MIN_TASKS
    assert 'test' in types_of(dag)             # 优先补测试


def test_too_many_tasks_are_truncated():
    payload = json.dumps([
        {"description": f"任务{i}", "task_type": "code", "dependencies": [] if i == 0 else [i - 1]}
        for i in range(12)
    ], ensure_ascii=False)
    dag = plan_with(payload)
    assert len(dag.tasks) == MAX_TASKS


# ──────────────────────────────────────────────
# ④-③ 环检测
# ──────────────────────────────────────────────
def test_cycle_falls_back_to_template():
    payload = json.dumps([
        {"description": "设计", "task_type": "design", "dependencies": [2]},
        {"description": "实现", "task_type": "code", "dependencies": [0]},
        {"description": "测试", "task_type": "test", "dependencies": [1]},
    ], ensure_ascii=False)
    dag = plan_with(payload)
    assert len(dag.tasks) == 4                 # 整体兜底回模板
    assert types_of(dag) == ['design', 'code', 'test', 'doc']


def test_no_cycle_detected_for_linear_chain():
    specs = [
        {'description': 'a', 'task_type': 'code', 'dependencies': []},
        {'description': 'b', 'task_type': 'code', 'dependencies': [0]},
        {'description': 'c', 'task_type': 'code', 'dependencies': [1]},
    ]
    assert Planner()._find_cycle(specs) is None


def test_cycle_detected_for_three_node_loop():
    specs = [
        {'description': 'a', 'task_type': 'code', 'dependencies': [2]},
        {'description': 'b', 'task_type': 'code', 'dependencies': [0]},
        {'description': 'c', 'task_type': 'code', 'dependencies': [1]},
    ]
    cycle = Planner()._find_cycle(specs)
    assert cycle is not None
    assert cycle[0] == cycle[-1]


# ──────────────────────────────────────────────
# ④-④ task_type 归一化
# ──────────────────────────────────────────────
@pytest.mark.parametrize('raw_type,description,expected', [
    ('architecture', '随便', 'design'),
    ('implementation', '随便', 'code'),
    ('documentation', '随便', 'doc'),
    ('unit_test', '随便', 'test'),
    ('code_review', '随便', 'review'),
    ('data_analysis', '随便', 'analysis'),
    ('xyz', '编写单元测试', 'test'),
    ('xyz', '编写使用说明', 'doc'),
    ('', '梳理系统结构', 'design'),
    ('xyz', '完全无关的描述', 'code'),
])
def test_task_type_normalisation(raw_type, description, expected):
    assert Planner._guess_task_type(raw_type, description) == expected


def test_all_resulting_types_are_valid():
    payload = json.dumps([
        {"description": "设计", "task_type": "架构", "dependencies": []},
        {"description": "实现", "task_type": "IMPLEMENTATION", "dependencies": [0]},
        {"description": "测试", "task_type": None, "dependencies": [1]},
    ], ensure_ascii=False)
    dag = plan_with(payload)
    for task_type in types_of(dag):
        assert task_type in VALID_TASK_TYPES


# ──────────────────────────────────────────────
# 端到端
# ──────────────────────────────────────────────
def test_llm_planned_dag_can_run_through_orchestrator():
    '''LLM 拆出来的图要能被调度器完整跑完，否则前面全是空转。'''
    from contractnet.cli import build_orchestrator

    orchestrator = build_orchestrator()
    orchestrator.planner = Planner(llm=FakeLLM(GOOD_JSON))

    result = orchestrator.run('实现一个带 JWT 认证的 Todo API')

    assert result.success is True
    assert result.metrics['total_tasks'] == 4
    assert result.metrics['done'] == 4
    assert result.metrics['failed'] == 0
# ──────────────────────────────────────────────
# ④-⑤ 计算 depth
# ──────────────────────────────────────────────
def test_build_dag_calculates_depth_from_dependencies():
    '''深度取决于依赖层级，与任务在数组里的下标无关。'''
    specs = [
        {'description': 'A', 'task_type': 'code', 'dependencies': []},
        {'description': 'B', 'task_type': 'code', 'dependencies': []},
        {'description': 'C', 'task_type': 'code', 'dependencies': [0, 1]},
        {'description': 'D', 'task_type': 'code', 'dependencies': [0]},
        {'description': 'E', 'task_type': 'code', 'dependencies': [2, 3]},
    ]

    dag = Planner()._build_dag('目标', specs)

    depths = {task.description: task.depth for task in dag.tasks.values()}
    assert depths == {'A': 0, 'B': 0, 'C': 1, 'D': 1, 'E': 2}


def test_build_dag_starts_at_base_depth():
    '''重规划继承深度：base_depth=2 时根为 2、子为 3。'''
    specs = [
        {'description': 'A', 'task_type': 'code', 'dependencies': []},
        {'description': 'B', 'task_type': 'code', 'dependencies': [0]},
    ]

    dag = Planner()._build_dag('目标', specs, base_depth=2)

    depths = {task.description: task.depth for task in dag.tasks.values()}
    assert depths == {'A': 2, 'B': 3}


def test_build_dag_depth_handles_forward_dependency():
    '''依赖指回前面下标时也要算对：_clean_specs 只清越界/自依赖，不保证索引递增。'''
    specs = [
        {'description': 'A', 'task_type': 'code', 'dependencies': [1]},
        {'description': 'B', 'task_type': 'code', 'dependencies': []},
    ]

    dag = Planner()._build_dag('目标', specs)

    depths = {task.description: task.depth for task in dag.tasks.values()}
    assert depths == {'B': 0, 'A': 1}


def test_build_dag_rejects_negative_base_depth():
    specs = [{'description': 'A', 'task_type': 'code', 'dependencies': []}]

    with pytest.raises(ValueError):
        Planner()._build_dag('目标', specs, base_depth=-1)


def test_build_dag_cycle_raises_instead_of_hanging():
    '''两节点互指：必须抛错，不能无限递归。'''
    specs = [
        {'description': 'A', 'task_type': 'code', 'dependencies': [1]},
        {'description': 'B', 'task_type': 'code', 'dependencies': [0]},
    ]

    with pytest.raises(ValueError):
        Planner()._build_dag('目标', specs)


def test_plan_populates_depth_end_to_end():
    '''走完整 plan()：LLM 图与模板图都要带上 depth。'''
    assert [t.depth for t in plan_with(GOOD_JSON).tasks.values()] == [0, 1, 2, 2]
    assert [t.depth for t in Planner().plan('随便一个目标').tasks.values()] == [0, 1, 2, 2]


# ──────────────────────────────────────────────
# 重规划（replan）
# ──────────────────────────────────────────────
def replan_json(specs) -> str:
    return json.dumps({'tasks': specs}, ensure_ascii=False)


def spec(description, task_type='code', dependencies=()):
    return {'description': description, 'task_type': task_type, 'dependencies': list(dependencies)}


def failed_task(depth: int = 0) -> Task:
    return Task(
        description='实现 Todo 接口',
        task_type='code',
        input_artifacts=['art_upstream'],
        depth=depth,
    )


def replan_with(response, task=None, reason='semantic: 验收不通过'):
    planner = Planner(llm=FakeLLM(response))
    task = task or failed_task()
    dag, leaves = planner.replan(task, reason)
    return planner, dag, leaves


def test_replan_single_task_retries():
    planner, dag, leaves = replan_with(replan_json([spec('整体重做这一条')]))
    assert planner.last_strategy == 'llm'
    assert planner.last_replan_strategy == 'retry'
    assert len(dag.tasks) == 1
    assert leaves == list(dag.tasks)


def test_replan_multiple_tasks_splits():
    planner, dag, leaves = replan_with(replan_json([
        spec('设计契约', 'design'),
        spec('实现接口逻辑', dependencies=[0]),
        spec('补齐接口测试', 'test', [1]),
    ]))
    assert planner.last_strategy == 'llm'
    assert planner.last_replan_strategy == 'split'
    assert len(dag.tasks) == 3
    assert edge_count(dag) == 2
    assert len(leaves) == 1


def test_replan_accepts_exactly_max_tasks():
    planner, dag, _ = replan_with(replan_json(
        [spec(f'第 {i} 件独立的事') for i in range(MAX_REPLAN_TASKS)]
    ))
    assert planner.last_strategy == 'llm'
    assert len(dag.tasks) == MAX_REPLAN_TASKS


def test_replan_without_llm_still_gives_one_task():
    planner = Planner()
    dag, leaves = planner.replan(failed_task(), 'semantic: 不达标')
    assert planner.last_strategy == 'template'
    assert len(dag.tasks) == 1
    assert len(leaves) == 1


BAD_OUTPUTS = [
    ('空数组', replan_json([])),
    ('超上限', replan_json([spec(f'第 {i} 件独立的事') for i in range(MAX_REPLAN_TASKS + 1)])),
    ('依赖自己', replan_json([spec('整体重做', dependencies=[0])])),
    ('依赖更后的任务', replan_json([spec('先做这件事', dependencies=[1]), spec('再做那件事')])),
    ('依赖越界', replan_json([spec('整体重做', dependencies=[9])])),
    ('依赖不是整数', replan_json([spec('整体重做', dependencies=['0'])])),
    ('依赖不是数组', replan_json([
        {'description': '整体重做', 'task_type': 'code', 'dependencies': 0},
    ])),
    ('缺 tasks 字段', json.dumps({'mode': 'split'}, ensure_ascii=False)),
    ('描述为空', replan_json([spec(''), spec('真正要做的那件事')])),
    ('整体不是 JSON', '模型今天不想输出 JSON'),
]


@pytest.mark.parametrize('label, response', BAD_OUTPUTS, ids=[label for label, _ in BAD_OUTPUTS])
def test_replan_bad_output_falls_back_to_one_task(label, response):
    '''任何一份不合格的方案都整份作废，退回「原粒度重做一条」，绝不带着半张图往下跑。'''
    planner, dag, leaves = replan_with(response)
    assert planner.last_strategy == 'fallback', label
    assert len(dag.tasks) == 1, label
    assert len(leaves) == 1, label


def test_replan_llm_error_falls_back_and_keeps_task_type():
    planner, dag, _ = replan_with(RuntimeError('连接超时'))
    assert planner.last_strategy == 'fallback'
    assert types_of(dag) == ['code']


@pytest.mark.parametrize('specs', [
    [spec('重新实现 Todo 接口'), spec('重新实现Todo接口！！')],
    [spec('重新实现 Todo 接口'), spec('补一条空标题的单元测试', 'test'), spec('重新实现Todo接口。。')],
], ids=['两条同句', '三条首尾同句'])
def test_replan_rejects_same_task_twice(specs):
    planner, dag, _ = replan_with(replan_json(specs))
    assert planner.last_strategy == 'fallback'
    assert len(dag.tasks) == 1


def test_replan_allows_implement_and_its_test():
    '''「实现 X」和「实现 X 测试」是两条真任务，不能被重复检测误杀。'''
    planner, dag, _ = replan_with(replan_json([
        spec('实现登录接口'),
        spec('实现登录接口测试', 'test', [0]),
    ]))
    assert planner.last_strategy == 'llm'
    assert len(dag.tasks) == 2


@pytest.mark.parametrize('specs, leaf_count', [
    ([spec('设计契约', 'design'), spec('实现接口逻辑', dependencies=[0]),
      spec('补齐接口测试', 'test', [1])], 1),
    ([spec('修状态机非法转移'), spec('补幂等键去重'), spec('补库存回滚')], 3),
], ids=['串行链', '三条并列'])
def test_replan_leaves_are_nodes_without_successors(specs, leaf_count):
    '''叶子必须准确 —— Orchestrator 要把下游改接到它们身上，漏一个就卡死一条链。'''
    _, dag, leaves = replan_with(replan_json(specs))
    assert len(leaves) == leaf_count
    depended = {dep for task in dag.tasks.values() for dep in task.depends_on}
    assert set(leaves) == set(dag.tasks) - depended


def test_replan_inherits_input_artifacts():
    _, dag, _ = replan_with(replan_json([spec('整体重做这一条')]))
    assert all(task.input_artifacts == ['art_upstream'] for task in dag.tasks.values())


def test_replan_does_not_mutate_failed_task():
    failed = failed_task()
    before = failed.model_dump()
    _, dag, _ = replan_with(replan_json([spec('整体重做这一条')]), task=failed)
    assert failed.model_dump() == before
    assert failed.task_id not in dag.tasks


def test_replan_deep_failed_task_still_splits():
    '''Planner 继承深度，调度器负责是否发起重规划。'''
    planner, dag, _ = replan_with(
        replan_json([
            spec('先建表并落地 DAO'),
            spec('再写 Service', dependencies=[0]),
            spec('最后写 Controller', dependencies=[1]),
        ]),
        task=failed_task(depth=9),
    )
    assert planner.last_strategy == 'llm'
    assert [task.depth for task in dag.tasks.values()] == [10, 11, 12]


def test_initial_plan_accepts_a_dependency_chain_deeper_than_three():
    specs = [spec(f'步骤 {i}', dependencies=[i - 1] if i else []) for i in range(5)]
    assert [task.depth for task in plan_with(json.dumps(specs)).tasks.values()] == [0, 1, 2, 3, 4]


def test_planner_preserves_commas_inside_json_strings():
    description = '保留 "示例, }"、数组片段, ] 和反斜杠 \\'
    array = f'[{json.dumps(spec(description), ensure_ascii=False)},]'
    assert next(iter(plan_with(array).tasks.values())).description == description
    _, replacement, _ = replan_with(f'{{"tasks":{array},}}')
    assert next(iter(replacement.tasks.values())).description == description
