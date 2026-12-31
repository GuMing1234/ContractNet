# ContractNet

> 契约驱动的多 Agent 协作调度框架
> 现成框架解决「编排便利性」，本项目解决「协作可靠性」

用户给出一句目标，系统自行决定：把任务拆成几块、每块派给谁、执行完如何验收、产出冲突如何处理 —— 不依赖人工预先定义的协作图。

> ⚠️ **项目状态**：进行中（W1/10）。当前为行走骨架，各模块为可运行的假实现，以 `TODO` 标注待实现位置。
> 本项目为工程实践项目，非生产级框架。

---

## 5 分钟跑起来

```powershell
# 协作成员：先 Fork，再 clone 自己的 fork（见 docs/01-setup.md）
git clone https://github.com/你的账号/ContractNet.git
cd ContractNet
git remote add upstream https://github.com/GuMing1234/ContractNet.git
pip install -e ".[dev]"

python -m pytest -q                    # 测试
python -X utf8 examples/quickstart.py  # 最小示例（不调模型，零成本）

# 零成本跑完整链路
python -X utf8 -m contractnet.cli run --offline "写一个 hello world"

# 同时保存本次运行的成果物
python -X utf8 -m contractnet.cli run --offline --out workspace/out "写一个 hello world"

# 接入真实 LLM（从项目根目录 .env 读取配置）
python -X utf8 -m contractnet.cli run "写一个 hello world"
```

> Windows 环境必须加 `-X utf8`，否则中文与符号字符会触发 `UnicodeEncodeError`。
> `run` 会先打印「模式：真实 LLM / 降级假实现 / 离线假实现」，避免把假结果当成真成功。

预期输出：4 个成果物，其中「Implement the core functionality」由 **Coder Agent** 执行。

指定 `--out <目录>` 后，每次运行会生成独立的 `<目录>/<trace_id>/`，编号与终端日志一致。
打开其中的 `manifest.json` 可以查看运行是否成功，以及每个任务的文件名、成果物 ID、类型和质量分。
同目录的 `events.jsonl` 保存有序调度事件，`spans.jsonl` 保存阶段耗时和父子层级，两份文件使用同一 `trace_id`。
即使部分任务失败，仍会保存已返回的成果物。省略 `--out` 时不导出文件。

---

## 文档地图

| 我想知道 | 看哪 |
|---|---|
| 这个项目是什么 | 本页 |
| 文档总索引 | [docs/README.md](docs/README.md) |
| 怎么开始写代码 | [docs/01-setup.md](docs/01-setup.md) |
| 有什么规矩 | [docs/02-collaboration.md](docs/02-collaboration.md) |
| 我需要具备什么能力 | [docs/03-onboarding.md](docs/03-onboarding.md) |
| 系统怎么设计的 | [docs/04-design.md](docs/04-design.md) |
| 分工与排期 | [docs/05-project-plan.md](docs/05-project-plan.md) |
| 现在有什么活 | [TASKS.md](TASKS.md) |

---

## 目录结构

```
ContractNet/
├── src/contractnet/
│   ├── core/                 types / planner / auctioneer / agent /
│   │                         orchestrator / quality_gate / conflict
│   ├── llm/gateway.py        模型调用统一入口
│   ├── tools/sandbox.py      工具沙箱
│   ├── memory/store.py       状态与成果物存储
│   ├── observability/        日志与链路追踪
│   └── cli.py                命令行入口
├── tests/                    测试
├── examples/                 示例
├── eval/                     评估与基准
├── docs/                     文档（见索引）
└── TASKS.md                  任务板
```

---

## 许可

MIT，见 [LICENSE](LICENSE)。
