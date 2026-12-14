# SWE-bench Verified-mini Mode 1B Full-50 Ablation & Generalization Report

在 `MariusHobbhahn/swe-bench-verified-mini` 完整 **50/50** 官方题目（`25 django/django` + `25 sphinx-doc/sphinx`）上，锁定同一模型 **`deepseek-chat`**（`temperature=0.1`、`max_turns=32`、官方 SWE-bench Linux Docker `/testbed` 隔离容器内真单测闭环、`--network none`、`--memory 2g`、`--cpus 2.0`、`--pids-limit 128`），通过 WSL2 官方隐藏单测完成 **100 次完整运行（0 基础设施报错，71/71 非空补丁 100% Apply）**。

- **Dev-20（调优集）**：[eval/swebench_subset_20.json](../eval/swebench_subset_20.json)（10 Django + 10 Sphinx）
- **Held-out-30（严格未见泛化集，零代码/Prompt 调参）**：[eval/swebench_heldout_30.json](../eval/swebench_heldout_30.json)（15 Django + 15 Sphinx）

## 1. 三口径主消融对比表（Dev-20 / Held-out-30 / Full-50）

| Split | Variant | Resolved (Pass@1) | Patch Rate | Apply Rate | 提交精准率 | Avg Steps | Avg Tokens | Tool Err Rate | P95 Latency | Bash Calls | CodeRAG | Prune | Est. Cost* |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Dev-20** | `v4_harness_1b` | **80.0%** (16/20) | 80.0% (16/20) | 100% (16/16) | 100.0% | 16.40 | 200,466 | 9.6% | 145.5s | 172 | 5 | 3 (`26,619`t) | \$1.1239 |
| Dev-20 | `ablation_bare_baseline_1b` | **55.0%** (11/20) | 70.0% (14/20) | 100% (14/14) | 78.6% | 17.65 | 191,862 | 14.5% | 117.3s | 237 | 0 | 0 (`0`t) | \$1.0618 |
| **Held-out-30** | `v4_harness_1b` | **50.0%** (15/30) | 80.0% (24/30) | 100% (24/24) | 62.5% | 21.60 | 294,246 | 11.1% | 171.1s | 368 | 6 | 5 (`41,223`t) | \$2.4749 |
| Held-out-30 | `ablation_bare_baseline_1b` | **43.3%** (13/30) | 56.7% (17/30) | 100% (17/17) | 76.5% | 19.60 | 231,807 | 11.7% | 99.7s | 421 | 0 | 0 (`0`t) | \$1.9301 |
| **Full-50** | `v4_harness_1b` | **62.0%** (31/50) | 80.0% (40/50) | 100% (40/40) | 77.5% | 19.52 | 256,734 | 10.6% | 150.5s | 540 | 11 | 8 (`67,842`t) | \$3.5988 |
| Full-50 | `ablation_bare_baseline_1b` | **48.0%** (24/50) | 62.0% (31/50) | 100% (31/31) | 77.4% | 18.82 | 215,829 | 12.8% | 117.3s | 658 | 0 | 0 (`0`t) | \$2.9919 |

- *费用按无缓存原价估算（DeepSeek 自动 Prefix Cache 下实际账单约低 3 倍）。

## 2. 分仓库与 Failure Taxonomy 统计（Full-50）

| Split & Repo | `v4_harness_1b` | `ablation_bare_baseline_1b` | 净差值 |
| :--- | :---: | :---: | :---: |
| **Dev-20 Django (10)** | **80.0%** (8/10) | 60.0% (6/10) | **+20.0 pp** |
| **Dev-20 Sphinx (10)** | **80.0%** (8/10) | 50.0% (5/10) | **+30.0 pp** |
| **Held-out-30 Django (15)** | **66.7%** (10/15) | 66.7% (10/15) | 0.0 pp |
| **Held-out-30 Sphinx (15)** | **33.3%** (5/15) | 20.0% (3/15) | **+13.3 pp** |
| **Full-50 Django (25)** | **72.0%** (18/25) | 64.0% (16/25) | **+8.0 pp** |
| **Full-50 Sphinx (25)** | **52.0%** (13/25) | 32.0% (8/25) | **+20.0 pp** |
| **Full-50 Total (50)** | **62.0%** (31/50) | 48.0% (24/50) | **+14.0 pp** |

### Failure Taxonomy（Full-50）

| Variant | `resolved` | `test_failed` | `doom_loop_blocked` | `max_turns_exhausted` | `timeout_or_runtime_error` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `v4_harness_1b` | **31** | 9 | 2 | **8** | 0 |
| `ablation_bare_baseline_1b` | 24 | 7 | 2 | 17 | 0 |

## 3. 关键工程发现与方法论审计

1. **泛化增益成立（Full-50 +14.0 pp，Win=9 / Loss=2）**：在零调参的 Held-out-30 上，`v4_harness_1b` 仍稳定领先同环境基线 **+6.7 pp**（`50.0%` vs `43.3%`，Win=4 / Loss=2），尤其是在难度显著上升的 Held-out Sphinx（基线从 Dev 50% 骤降至 20.0%）上反超 **+13.3 pp**（`33.3%` vs `20.0%`）。
2. **显著压降空转与 Shell 试错**：Full-50 上 `v4_harness_1b` 将 `max_turns_exhausted` 由 `17` 题减半至 **`8` 题（-52.9%）**，将 Patch Rate 从 `62.0%` 推高至 **`80.0%`（40/50）**，同时 `bash` 调用总数降低 **17.9%**（`540` vs `658`），工具错误率由 `12.8%` 降至 **`10.6%`**。
3. **捕获并永久修复评估设施顺序偏差（Order-Bias Bug）**：首轮 Held-out-30 批跑中，排在每批首位的 `v4` 遭遇 3 次 Docker Hub 冷拉超时/失败（`steps=0`）而排在第二位的基线吃到缓存红利，导致 `v4` 被误计为 `46.7%` 且 P95 延迟虚高至 `620.4s`。排查定位后已在 `scripts/swebench_run_mode1b.py` 增加**批前镜像预拉（Pre-Pull）阶段**，并对这 4 次未启动（`steps=0`）运行独立预拉补跑还原无偏对比（全部 100 次运行最终 `0` 基础设施错误）。
4. **暴露下一阶段清晰瓶颈**：Held-out-30 上 `v4` 提交率比基线高出 `+23.3 pp`（`24/30` vs `17/30`），但其中 `test_failed` 为 `9` 题（基线 `4` 题）——说明 Harness 已将大量“超时空转题”转化为“产出可运行补丁”，下一步收益最大的优化点是引入**独立 `verifier` 子 Agent 边界测试审查**以进一步提升复杂题提交精准率。

## 4. 全量 50 题逐题结果与 Win/Loss 差异矩阵

- **Full-50 Win/Loss（`v4_harness_1b` vs `ablation_bare_baseline_1b`）**：**Win=9**（`django__django-11790`, `django__django-11964`, `django__django-12209`, `django__django-12262`, `sphinx-doc__sphinx-10323`, `sphinx-doc__sphinx-10435`, `sphinx-doc__sphinx-7757`, `sphinx-doc__sphinx-8551`, `sphinx-doc__sphinx-8721`） | **Loss=2**（`django__django-12308`, `django__django-12325`）
- **Held-out-30 Win/Loss**：**Win=4**（`django__django-11964`, `django__django-12262`, `sphinx-doc__sphinx-7757`, `sphinx-doc__sphinx-8721`） | **Loss=2**（`django__django-12308`, `django__django-12325`）

| Split | Instance ID | `v4_harness_1b` | `ablation_bare_baseline_1b` |
| :--- | :--- | :---: | :---: |
| Dev-20 | `django__django-11790` | ✅ `resolved` (7s/35307t) | ❌ `max_turns_exhausted` (32s/294372t) |
| Dev-20 | `django__django-11848` | ✅ `resolved` (9s/50177t) | ✅ `resolved` (6s/20163t) |
| Dev-20 | `django__django-11880` | ✅ `resolved` (8s/39394t) | ✅ `resolved` (8s/29146t) |
| Dev-20 | `django__django-11885` | ❌ `max_turns_exhausted` (32s/524679t) | ❌ `max_turns_exhausted` (32s/393506t) |
| Dev-20 | `django__django-11999` | ✅ `resolved` (7s/30226t) | ✅ `resolved` (6s/20677t) |
| Dev-20 | `django__django-12039` | ✅ `resolved` (5s/25820t) | ✅ `resolved` (5s/21627t) |
| Dev-20 | `django__django-12209` | ✅ `resolved` (29s/373810t) | ❌ `max_turns_exhausted` (32s/283820t) |
| Dev-20 | `django__django-12406` | ❌ `max_turns_exhausted` (32s/560939t) | ❌ `test_failed` (26s/324764t) |
| Dev-20 | `django__django-12774` | ✅ `resolved` (13s/82210t) | ✅ `resolved` (8s/37702t) |
| Dev-20 | `django__django-9296` | ✅ `resolved` (7s/34790t) | ✅ `resolved` (4s/15149t) |
| Dev-20 | `sphinx-doc__sphinx-10323` | ✅ `resolved` (14s/135588t) | ❌ `max_turns_exhausted` (32s/356479t) |
| Dev-20 | `sphinx-doc__sphinx-10435` | ✅ `resolved` (32s/360868t) | ❌ `test_failed` (32s/364648t) |
| Dev-20 | `sphinx-doc__sphinx-10466` | ✅ `resolved` (7s/50557t) | ✅ `resolved` (7s/47569t) |
| Dev-20 | `sphinx-doc__sphinx-8475` | ✅ `resolved` (19s/199814t) | ✅ `resolved` (7s/24319t) |
| Dev-20 | `sphinx-doc__sphinx-8551` | ✅ `resolved` (30s/568921t) | ❌ `test_failed` (32s/472478t) |
| Dev-20 | `sphinx-doc__sphinx-9229` | ❌ `doom_loop_blocked` (23s/354259t) | ❌ `max_turns_exhausted` (32s/617257t) |
| Dev-20 | `sphinx-doc__sphinx-9230` | ❌ `max_turns_exhausted` (32s/420745t) | ❌ `max_turns_exhausted` (32s/413513t) |
| Dev-20 | `sphinx-doc__sphinx-9281` | ✅ `resolved` (7s/32738t) | ✅ `resolved` (6s/20447t) |
| Dev-20 | `sphinx-doc__sphinx-9320` | ✅ `resolved` (10s/101590t) | ✅ `resolved` (10s/61122t) |
| Dev-20 | `sphinx-doc__sphinx-9367` | ✅ `resolved` (5s/26883t) | ✅ `resolved` (4s/18489t) |
| Held-out-30 | `django__django-11815` | ✅ `resolved` (16s/131554t) | ✅ `resolved` (8s/35347t) |
| Held-out-30 | `django__django-11951` | ✅ `resolved` (10s/50371t) | ✅ `resolved` (5s/15865t) |
| Held-out-30 | `django__django-11964` | ✅ `resolved` (32s/477411t) | ❌ `max_turns_exhausted` (32s/431763t) |
| Held-out-30 | `django__django-12050` | ✅ `resolved` (7s/27514t) | ✅ `resolved` (5s/14911t) |
| Held-out-30 | `django__django-12143` | ✅ `resolved` (9s/39193t) | ✅ `resolved` (8s/28420t) |
| Held-out-30 | `django__django-12155` | ✅ `resolved` (7s/36873t) | ✅ `resolved` (7s/24593t) |
| Held-out-30 | `django__django-12193` | ❌ `test_failed` (32s/500227t) | ❌ `test_failed` (16s/103237t) |
| Held-out-30 | `django__django-12262` | ✅ `resolved` (13s/83635t) | ❌ `test_failed` (20s/149181t) |
| Held-out-30 | `django__django-12273` | ❌ `test_failed` (32s/481803t) | ❌ `doom_loop_blocked` (26s/214845t) |
| Held-out-30 | `django__django-12276` | ✅ `resolved` (5s/23120t) | ✅ `resolved` (5s/17103t) |
| Held-out-30 | `django__django-12304` | ✅ `resolved` (12s/80255t) | ✅ `resolved` (10s/49995t) |
| Held-out-30 | `django__django-12308` | ❌ `test_failed` (10s/63308t) | ✅ `resolved` (9s/45700t) |
| Held-out-30 | `django__django-12325` | ❌ `test_failed` (16s/159910t) | ✅ `resolved` (6s/28659t) |
| Held-out-30 | `django__django-12708` | ❌ `max_turns_exhausted` (32s/385469t) | ❌ `max_turns_exhausted` (32s/349352t) |
| Held-out-30 | `django__django-12713` | ✅ `resolved` (6s/25345t) | ✅ `resolved` (5s/17130t) |
| Held-out-30 | `sphinx-doc__sphinx-10673` | ❌ `max_turns_exhausted` (32s/643809t) | ❌ `max_turns_exhausted` (32s/430668t) |
| Held-out-30 | `sphinx-doc__sphinx-11510` | ❌ `test_failed` (29s/528482t) | ❌ `max_turns_exhausted` (32s/472035t) |
| Held-out-30 | `sphinx-doc__sphinx-7590` | ❌ `test_failed` (29s/538409t) | ❌ `max_turns_exhausted` (32s/517574t) |
| Held-out-30 | `sphinx-doc__sphinx-7748` | ❌ `test_failed` (32s/426962t) | ❌ `test_failed` (32s/465358t) |
| Held-out-30 | `sphinx-doc__sphinx-7757` | ✅ `resolved` (8s/51136t) | ❌ `test_failed` (8s/50261t) |
| Held-out-30 | `sphinx-doc__sphinx-7985` | ❌ `test_failed` (32s/561688t) | ❌ `max_turns_exhausted` (32s/412422t) |
| Held-out-30 | `sphinx-doc__sphinx-8035` | ✅ `resolved` (31s/478225t) | ✅ `resolved` (32s/395576t) |
| Held-out-30 | `sphinx-doc__sphinx-8056` | ❌ `max_turns_exhausted` (32s/493654t) | ❌ `max_turns_exhausted` (32s/445717t) |
| Held-out-30 | `sphinx-doc__sphinx-8265` | ❌ `doom_loop_blocked` (15s/144587t) | ❌ `doom_loop_blocked` (18s/176034t) |
| Held-out-30 | `sphinx-doc__sphinx-8269` | ✅ `resolved` (32s/435480t) | ✅ `resolved` (7s/33569t) |
| Held-out-30 | `sphinx-doc__sphinx-8548` | ❌ `test_failed` (32s/488452t) | ❌ `max_turns_exhausted` (32s/607080t) |
| Held-out-30 | `sphinx-doc__sphinx-8638` | ❌ `max_turns_exhausted` (32s/495708t) | ❌ `max_turns_exhausted` (32s/428043t) |
| Held-out-30 | `sphinx-doc__sphinx-8721` | ✅ `resolved` (29s/372196t) | ❌ `max_turns_exhausted` (32s/346759t) |
| Held-out-30 | `sphinx-doc__sphinx-9461` | ❌ `max_turns_exhausted` (32s/527674t) | ❌ `max_turns_exhausted` (32s/606671t) |
| Held-out-30 | `sphinx-doc__sphinx-9698` | ✅ `resolved` (12s/74930t) | ✅ `resolved` (9s/40344t) |
