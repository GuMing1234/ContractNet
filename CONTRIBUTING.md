# 贡献指南

完整规范见 **[docs/02-collaboration.md](docs/02-collaboration.md)**。本页仅列出不可协商的六条。

---

## 六条铁律

| # | 铁律 |
|---|---|
| **1** | 绝不直接 push `main` |
| **2** | 跨模块只传 Pydantic 对象，禁止传 `dict` |
| **3** | 禁止 `except: pass` |
| **4** | 改 `core/types.py` 前先在群里声明 |
| **5** | 每个 PR 必须写明「怎么验证」 |
| **6** | 不得整段复制参考实现 |

违反上述任一条，PR 将被驳回。

---

## 开始之前

1. [docs/03-onboarding.md](docs/03-onboarding.md) —— 完成入门门槛与 10 道自测
2. [docs/01-setup.md](docs/01-setup.md) —— 走通第一次提交
3. [TASKS.md](TASKS.md) —— 认领任务

---

## 本地环境

项目声明 `requires-python = ">=3.11"`，所以**最低支持版本必须能编译**——否则别人的机器上整份测试会在收集阶段中断。

```bash
py -3.11 -m compileall -q src tests
```

> 已知坑：Python 3.11 及以下禁止在 f-string 的表达式部分出现反斜杠（如 `f"{len('a\nb')}"`），3.12 才放开。
> 把带反斜杠的字面量提到 f-string 外面即可。

---

## PR 三条硬性要求

- 改动 **≤ 400 行**、周期 **≤ 3 天**
- 一个 PR 只做一件事
- 描述必须包含可执行的验证步骤

---

## 卡住时

自行尝试 30 分钟无进展即求助，提问按三段式：**想做什么 / 试了什么 / 当前报错**。
