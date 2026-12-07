# 01 · 环境与协作流程

> 本文覆盖三件事：本地环境、GitHub 仓库设置、每人第一次提交。

---

## 一、本地环境（30 分钟）

```powershell
# 1. 克隆自己的 fork（不是主仓）
git clone https://github.com/你的账号/ContractNet.git
cd ContractNet
git remote add upstream https://github.com/GuMing1234/ContractNet.git
git remote -v        # origin = 你的 fork，upstream = 主仓

# 2. 装依赖（-e 表示可编辑安装，改代码立即生效）
pip install -e ".[dev]"

# 3. 跑测试
python -m pytest -q

# 4. 跑最小示例（不调大模型，零成本）
python -X utf8 examples/quickstart.py
```

> **负责人（主仓 owner）不 fork 自己**：直接 clone 主仓即可，此时 `origin` 就是主仓，
> 下文所有 `upstream` 都换成 `origin`，其余流程完全一样。

**成功标志**：测试全绿；示例输出 4 个成果物，且「Implement the core functionality」由 **Coder** 执行。

> **Windows 必读**：项目含中文与符号字符，不加 `-X utf8` 会抛 `UnicodeEncodeError`。
> 另外 `PYTHONIOENCODING=utf-8 python x.py` 是 bash 写法，**在 PowerShell 中会报错**，请统一用 `python -X utf8 x.py`。

**配置模型（可选）**：把 `.env.example` 复制为 `.env` 并填入**你自己的** API Key。不配也能跑测试与示例。

---

## 二、仓库设置（仅负责人执行一次）

### 1. 设置分支保护（`main` 与 `dev` 各一条）

用 **Rulesets**，不用旧的 Branch protection——原因与完整步骤见
[02 协作规范 §6.3](02-collaboration.md)。

| 选项 | 值 |
|---|---|
| 位置 | `Settings → Rulesets → New branch ruleset` |
| Target | 一条 Include default branch（`main`），一条 Include `dev` |
| Require a pull request before merging | ✅ Required approvals = **1** |
| Require review from Code Owners | ✅ |
| Block force pushes / Restrict deletions | ✅ |
| Bypass list | **留空**（连管理员也不加） |

### 2. 邀请成员

**Settings** → **Collaborators** → **Add people**，输入 GitHub 用户名。

> 日常流程已改为 fork + PR，成员**不再需要主仓的写权限**就能干活（推自己 fork 即可）。
> 需要 Write 权限的只有两个人：负责人与副审——副审要 approve 并点合并。

### 3. 确认 PR 模板生效

`.github/pull_request_template.md` 已就位，开 PR 时会自动填充。

---

## 三、每人第一次提交（3 分钟）

```bash
# 1. 配置身份（只需一次）
git config user.name "你的名字"
git config user.email "你的GitHub用户名@users.noreply.github.com"

# 2. 同步 dev（日常分支是 dev，不是 main）
git fetch upstream
git checkout -b dev upstream/dev

# 3. 建分支  这后面 “docs/add-你的名字” 是一个分支名，用来区分不同人的
git checkout -b docs/add-你的名字

# 4. 编辑 docs/06-members.md，加上你自己那一行

# 5. 提交与推送（推到自己的 fork）
git add docs/06-members.md
git commit -m "docs(members): 添加 <你的名字>"
git push -u origin docs/add-你的名字

# 6. 打开终端输出的链接，PR 的 base 选 dev（不是 main），填写描述并提交
```

> 第一个 PR **只改文档**，目的是在零风险的情况下走通全流程。

---

## 四、每日标准动作

```bash
# 开工前（必做）：从最新 dev 开分支
git fetch upstream
git checkout -b feat/模块-简述 upstream/dev

# 分支已存在时，改成同步它
git checkout feat/模块-简述
git rebase upstream/dev

# 收工时
git add -A
git commit -m "feat(模块): 做了什么"
git push
```

> 提了 PR 之后**不要随手 rebase**，否则 reviewer 看到的 diff 一直在变；
> 确实要 rebase，先在 PR 里说一声。

---

## 五、常见故障

| 现象                            | 原因               | 处理                                                       |
| ----------------------------- | ---------------- | -------------------------------------------------------- |
| `push` 被拒绝                    | `main` / `dev` 受保护 | 正常。推自己的分支后开 PR，base 选 `dev`                        |
| `rejected - non-fast-forward` | 分支落后             | `git fetch upstream && git rebase upstream/dev` 后再推      |
| 出现 `<<<<<<< HEAD`             | 冲突               | 打开文件删除标记行，保留目标内容                                         |
| PR 显示几十个文件改动                  | 分支基点过旧           | 关闭 PR，从最新 `dev` 重新建分支                                   |
| 拉不到别人的 PR                    | 主仓 PR 在 `upstream`，不在 `origin` | `git fetch upstream pull/52/head:pr52 && git checkout pr52` |
| `UnicodeEncodeError`          | 缺少 `-X utf8`     | 加参数重跑                                                    |
| 误提交 `.env`                    | 使用了 `git add -f` | **立即吊销该 API Key**，流程见 [02 协作规范](02-collaboration.md) 第七节 |
