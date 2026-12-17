# Experiment 2（Held-out-30 独立泛化终测）：固定预算下独立 Verifier 与安全回滚评测报告

> **严格泛化声明**：`Held-out-30`（30 道题，[swebench_heldout_30.json](file:///e:/学习/Coding%20Agent/eval/swebench_heldout_30.json)）在整个第三、第四阶段研发与 Dev-20 调优期间**从未被查看或分析**；本报告如实记录首次盲测原始成绩，不做任何事后修改或挑题。
>
> **统一实验条件**：模型 `deepseek-chat`、`temperature = 0.1`、上下文窗口 `32K`、单题累计预算上限 **`500K` Token / `40` 步**（调用前原子预留 + `4096` 输出上限，全角色统一入账）、Mode 1B Docker 沙盒 + 官方 WSL2 隐藏测试（修复前候选补丁 `pre_verifier` 与最终补丁双判分）。

---

## 1. Held-out-30 盲测主表（n=30, 60/60 完整运行，0 报错/0 超时/0 Flake）

| 实验组 | Resolved (Pass@1) | Patch Rate | Apply Rate | Avg Steps | Avg Tokens | Tool Err Rate | P95 Latency | Max Turns Exhausted | Est. Cost ($) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`V1` (`exp2_v1_v4_base`)** | **46.7%** (14/30) | 53.3% (16/30) | 100% (16/16) | 21.23 | 305,952 | 15.7% | 148.1s | 3 | `$2.5769` |
| **`V4` (`exp2_v4_verifier_repair`)** | **46.7%** (14/30) | 56.7% (17/30) | 100% (17/17) | 22.73 | 307,921 | **11.7%** | 224.0s | **1** | `$2.5938` |

- **逐题差异**：`V4` 胜出 `django__django-11964`（`V1` 步数耗尽 `470K`，`V4` 在 `85K` 干净收口通过）；`V1` 胜出 `django__django-12193`（见第 3 节深度归因）；两者在总 Token 开销上几乎完全一致（`305.9K` vs `307.9K`，仅差 `+0.6%`），`V4` 工具调用错误率下降 **4.0 个百分点**（`15.7% -> 11.7%`）。

---

## 2. Verifier 四项核心指标（Held-out-30 独立泛化 & 全量 50 题合并）

| 评估切分 | Invoked | PASS / FAIL / UNCERTAIN | 错误检出率 (EDR) | 误拒率 (FRR) | 修复转化率 (RCR) | 安全回滚次数 | 退化数 (`-Reg`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`Held-out-30` (`V4`, 未见题盲测)** | **16** | **10 / 6 / 0** | **100.0% (3/3)** | 23.1% (3/13) | 0.0% (0/3) | **4** | **`0`** |
| `Dev-20` 合并 (`V3 + V4`) | 27 | 21 / 5 / 1 | 75.0% (3/4) | 8.7% (2/23) | — | 2 | `0` |
| **50 题全量合并（独立 Verifier）** | **43** | **31 / 11 / 1** | **85.7% (6/7)** | **13.9% (5/36)** | — | **6** | **`0`（0.0%）** |

**核心泛化结论**：
1. **未见题检出率泛化极强（`100%` EDR on Held-out-30，`85.7%` across 43 invocations）**：在 30 道完全未见题中，独立 Verifier 在 16 次调用里以 **100% 准确率抓出了全部 3 份有缺陷的候选补丁**（且全部由 `debug_stagnation` 早检触发，平均在仅消耗 `71K～85K` Builder Token 时即介入）：
   - `django__django-12193`（`incomplete_fix`）：抓出补丁仅在 `id_` 为真时拷贝 `final_attrs`，未覆盖 `attrs={}` 导致 `CheckboxInput` 原地污染所有子控件；
   - `django__django-12273`（`incomplete_fix`）：抓出补丁只在 `getattr(self, field.attname) is None` 时同步父表主键，未处理 `obj1.uid = None` 但 `item_ptr_id` 仍保留旧值的场景；
   - `sphinx-doc__sphinx-7757`（`spec_mismatch`）：抓出 positional-only 参数默认值切片错位，`(a, b=0, /, c=1)` 被错误解析为 `(a='0', b='1', /, c='1')`。
2. **安全回滚在全量 140 次实验二运行（Dev-20 80 次 + Held-out-30 60 次）中实现严格 `0` 退化**：`Held-out-30` 上 3 例误拒（`django-11815`、`django-12325`、`django-12308`）全部经安全回滚或原补丁保留兜底，3 题最终全部 `resolved`。
3. **4.1 预算预留机制在全量 140 次运行中高度收敛**：单题峰值超额从实验一的 `+25,635`（`+5.1%`）收敛至 `+2,083`（`+0.4%`），压降超过 **12 倍**，且全角色（`primary / subagent:verifier / repair / forced_final`）无漏计。

---

## 3. 事后深度归因：为何 `Held-out-30` 上检出率 `100%`（3/3）而修复转化率为 `0%`（0/3）？

离线回放全部 3 例 TP（`django-12193`、`django-12273`、`sphinx-7757`）及 4 次回滚的候选补丁快照（`candidates/*/state.json` 与 `v*.diff`），揭示了一个极具研究价值的**「回滚保守度 vs 修复接受率」权衡问题**：

### 案例 A（最关键发现）：`django__django-12193` — **真修复被过于保守的回滚门控误撤回**
- **`v1`（修复前，有缺陷）**：`widget_attrs = final_attrs`（未在 `id_` 为空时复制字典）→ 独立 Verifier 精准定位并给出修复方案与可执行复现断言；
- **`v2`（修复后，完全正确的修复）**：Builder 按 Verifier 建议改为 `widget_attrs = {**final_attrs}` + `widget_attrs['id'] = ...`，且在 `v2` 上：
  - Step 2 独立复现断言：**PASS (`rc=0`)**；
  - Step 5 仓库回归套件 `./tests/runtests.py --parallel 1 postgres_tests.test_array`：**PASS (`rc=0`)**；
  - 确定性重跑 Verifier 的 `failed_test`：**PASS (`rc=0`)**；
- **误回滚根因**：Builder 在 `v2` 第 3 步曾顺手尝试运行过一个容器内缺 `psycopg2` 依赖的模块 `postgres_tests.test_forms`（报 `ModuleNotFoundError: No module named 'psycopg2'`），随后第 5 步改跑正确的 `postgres_tests.test_array` 已通过；但 `evaluate_repair_improvement()` 中的 `if post_failures:` 规则把修复过程中**任意历史失败探针**都一刀切判为不改善，导致把已经完全修好且通过所有核心验证的 `v2` 强制回滚回了有缺陷的 `v1`！
- **反事实影响**：若回滚门控仅以“确定性重跑的原失败证据 + Verifier `failed_test` + 此前通过的回归套件”为准，不因修复期偶发环境缺包探针否决已通过的核心验证，则 `django-12193` 将直接转正，使 `V4` 在 `Held-out-30` 上达到 **`15/30 (50.0%)`（超越 `V1` 的 `46.7%`）、修复转化率 `33.3% (1/3)`、净增益 `+1 (+1 / -0)`**（按科研规范，本报告仍以原始实测 `14/30` 为正式成绩，不事后改分）。

### 案例 B：`django__django-11815` — 回归命令尾部 `| grep` 退出码语义反转
- Builder 在修复前跑过 `./tests/runtests.py --parallel 1 migrations.test_writer 2>&1 | grep -E "^(FAIL|ERROR):"`；
- 修复后该测试套件全部通过（0 行匹配 `FAIL/ERROR`），`grep` 按 POSIX 规范返回 **`returncode=1`**，被确定性回归检查误判为失败并触发回滚（幸好该题属于误拒样本，回滚反而保住了 `v1`）。这进一步说明回归命令录制时必须剥离尾部 `| grep` / `| tail` / `| head` 管道过滤器，或在判定时排除带过滤管道的复合命令。

### 案例 C：`django__django-12273` 与 `sphinx-doc__sphinx-7757` — 模型单次 6 步修复能力上限
- `django-12273`：Builder 改后通过了原复现断言 `fe_1`（`verification_improved` 接受了 `v5`），但未完整覆盖官方隐藏测试中的多表继承边界；
- `sphinx-7757`：Builder 改后在 `v2` 上仍未通过 Verifier 的 `assert out == '(a, b=0, /, c=1)'` 断言（输出带引号 `b='0'`），触发正确回滚（回滚机制本身判断无误）。

---

## 4. 总结与后续工程演进方向

结合 **实验一（Dev-20 7 组 140 次）** + **实验二（Dev-20 4 组 80 次 + Held-out-30 2 组 60 次）** 共计 **280 次**真实模型 Docker 沙盒评测，核心研究方向 **「固定推理预算下 Coding Agent 的独立验证与自适应错误恢复」** 已形成完整闭环证据链：
1. **统一预算硬控制（4.1）**：原子预留 + 并发防重花 + 全角色统一记账，将超额幅度从 `+5.1%` 压降至 `+0.4%`；
2. **独立 Verifier + 失败证据保留（4.2 / 4.3）**：全量 50 题 43 次独立验证达成 **`85.7% (6/7)` 错误检出率**（未见题 `Held-out-30` 上达 **`100.0% (3/3)`**），并多次在真实任务上验证了“防弱化测试”与“独立驳回无效历史探针”；
3. **安全回滚兜底（4.4）**：全量 140 次实验二运行实现 **`0` 退化（`-0`）**，同时在未见题上暴露并准确定位了下一版优化的核心杠杆——**精细化修复接受判定门控（区分核心回归/原失败复核 vs 修复期环境探针错误，过滤 `| grep` 退出码反转）**，以在不牺牲 `0` 退化下限的前提下显著释放修复转化率。
