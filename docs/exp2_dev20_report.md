# Experiment 2（Dev-20 回归对照）：固定推理预算下独立 Verifier、失败证据保留与安全回滚评测报告

> **实验定位与数据隔离**：本报告记录 **Dev-20（20 题 × V1～V4 共 80 次完整运行）** 在严格同预算条件下的 Mode 1B Docker 实测对照结果。`Held-out-30` 全程保持未触碰，用于后续独立泛化终测。
>
> **统一实验条件**：模型 `deepseek-chat`、`temperature = 0.1`、上下文窗口 `32K`、单题累计预算上限 **`500K` Token / `40` 步**（启用 4.1 原子调用前预留与 `4096` 单次输出上限，Builder / Self-Reflect / Independent Verifier / Repair / Forced-Final 共享同一 `TokenBudget` 池）、相同 Docker Mode 1B 环境与官方 WSL2 隐藏测试判分（修复前候选补丁 `pre_verifier` 与最终补丁双判分）。

---

## 1. 四组对照主表（Dev-20, n=20, 80/80 完整运行）

| 实验组 | 配置说明 | Resolved (Pass@1) | Patch Rate | Apply Rate | Avg Steps | Avg Tokens | Tool Err Rate | P95 Latency | Est. Cost ($) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`V1` (`exp2_v1_v4_base`)** | 完整 V4 Harness（无 Verifier） | **60.0%** (12/20) | 70.0% (14/20) | 100% (14/14) | 16.90 | 225,340 | 14.5% | 151.3s | `$1.2552` |
| **`V2` (`exp2_v2_self_reflect`)** | V4 + 主 Agent 自我反思 + 1 次修复/回滚 | **60.0%** (12/20) | 60.0% (12/20) | 100% (12/12) | 18.20 | 257,713 | 7.8% | 100.7s | `$1.4357` |
| **`V3` (`exp2_v3_verifier_only`)** | V4 + 独立 Verifier（仅判不修） | **55.0%** (11/20) | 70.0% (14/20) | 100% (14/14) | 20.55 | 259,862 | 9.8% | 119.9s | `$1.4780` |
| **`V4` (`exp2_v4_verifier_repair`)** | V4 + 独立 Verifier + 反馈修复 + 安全回滚 | **60.0%** (12/20) | 65.0% (13/20) | 100% (13/13) | 19.95 | 255,110 | 10.3% | 133.3s | `$1.4579` |

*(注：上述 `Est. Cost` 按无前缀缓存原价估算；DeepSeek 实际前缀缓存命中下四组 80 次运行实付合计约 ￥7～8。)*

---

## 2. Verifier 四项核心指标（离线修复前/后隐藏测试双判分）

| 实验组 | Invoked | PASS / FAIL / UNCERTAIN | 错误检出率 (EDR) | 误拒率 (FRR) | 修复转化率 (RCR) | 净增益 (+Fix / -Reg) | 安全回滚次数 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `V2` (`self_reflect`) | 12 | 11 / 1 / 0 | N/A (0 份错误候选) | 8.3% (1/12) | N/A | `+0 (+0 / -0)` | **1** |
| `V3` (`verifier_only`) | 14 | 10 / 3 / 1 | **100.0% (3/3)** | **0.0% (0/11)** | 0.0% (0/3, 设计禁修) | `+0 (+0 / -0)` | 0 |
| `V4` (`verifier_repair`) | 13 | 11 / 2 / 0 | 0.0% (0/1) | 16.7% (2/12) | N/A (0 例 TP 触发修复) | **`+0 (+0 / -0)`** | **2** |
| **独立 Verifier 合并 (`V3 + V4`)** | **27** | **21 / 5 / 1** | **75.0% (3/4)** | **8.7% (2/23)** | — | **`+0 (+0 / -0)`** | **2** |

---

## 3. 核心实证发现与机制拆解

### 3.1 独立 Verifier 精准检出与多条件触发生效（`V3` 实测 `100%` EDR、`0%` FRR）
在 `V3` 的 14 次独立验证中，全部 **3 份有缺陷的候选补丁 3/3 被准确判为 `FAIL`**，且由 **3 类不同触发条件** 分别捕获，同时 **11 份正确补丁 0 误拒**：
1. **`django__django-11885`（`budget_reserve` 早检）**：抓出候选补丁仅添加了 2 个未使用的 import、未实现快速删除合并逻辑（`incomplete_fix`）；
2. **`django__django-12774`（`normal_submit`）**：独立编写 `/tmp/verify3.py` 构造复合唯一约束 `UniqueConstraint(fields=['a', 'b'])`，抓出 Builder `any(field_name in fields for fields in fields)` 放行非唯一单字段的边界漏洞（`missing_edge_case`）；
3. **`sphinx-doc__sphinx-10435`（`debug_stagnation` 早检）**：在调试停滞期提前介入，对照 Issue 示例抓出输出缺失 `\sphinxcode{\sphinxupquote{%` 换行符（`spec_mismatch`），并精准定位 `pytest -q tests/test_build_latex.py -k "code_role"`。

### 3.2 安全回滚（4.4）在真实模型下实现 `0` 退化（3/3 保护正确补丁）
在 `V2` 与 `V4` 中共发生 **3 次对已通过候选补丁的误拒修复**：
- `V2 / django__django-12209`（`step_reserve` 触发）：修复后确定性复跑原失败证据未改善 → **字节级自动回滚至 `v1`** → 官方隐藏测试 **`resolved`**；
- `V4 / django__django-11999`（`normal_submit` 触发）：修复后验证未改善 → **字节级自动回滚至 `v1`** → 官方隐藏测试 **`resolved`**；
- `V4 / sphinx-doc__sphinx-9281`（`normal_submit` 触发）：修复后验证未改善 → **字节级自动回滚至 `v1`** → 官方隐藏测试 **`resolved`**。

这证明：**候选补丁快照 + 确定性验证改善判定 + 字节级回滚** 有效兜底了 Verifier 误拒风险，全量 80 次运行实现 **严格 `0` 退化（`-0`）**。

### 3.3 失败证据独立裁定与动态早停的真实案例（避免错误测试永久固化）
- **`V4 / sphinx-doc__sphinx-8475`（`debug_stagnation` 早停 + 证据驳回）**：Builder 在断网 Docker 容器内触发外链 DNS 失败（`fe_1/fe_2`）与临时脚本参数笔误（`fe_3/fe_4`）并陷入停滞；独立 Verifier 介入后独立编写 7 组 `unittest.mock` 边界断言并通过 14 项离线测试，经 `dismissed_failure_ids` 逐一写明理由驳回 4 条无效历史失败证据并返回 `PASS`，在 `157,906` Token 处及时收口通过官方测试（对比无 Verifier 的 `V1` 继续空转至 `395,168` Token 最终 `test_failed`）。
- **`V4 / sphinx-doc__sphinx-10466`（错误断言识别）**：Builder 早期自测写了错误断言 `len(m.uuids) == 2`（忽略 4 次 `add()` 含 3 个独立 `MsgOrigin.uid`）；独立 Verifier 核验源码后通过 `dismissed_failure_ids` 明确驳回 `fe_1` 的不合理预期，避免了错误测试被永久固化，并放行正确补丁通过官方测试。

### 3.4 4.1 统一预算预留效果
- 全部 80 次运行中，20/20 次 `token_budget_exhausted` 绝大多数精准停在 `479K～499.8K <= 500K`（单次最高仅 `500,392` 即 `+0.08%`，对比实验一最高 `525,635` 即 `+5.1%` 降低了 60 倍以上）；
- `V2 / V3 / V4` 均在 `TokenBudget` 下统一完成 `primary / self_reflect / subagent:verifier / repair / forced_final` 全链路记账，0 漏计。

---

## 4. 局限性与进入 `Held-out-30` 泛化终测前的两处收敛

1. **Dev-20 上 `V4` 修复转化率分母偏小**：`V4` 产出的 13 份补丁中 12 份首版即正确，仅 1 份有缺陷（`django-12774` 未判 `FAIL`），因此在 Dev-20 上未观测到真缺陷转化样本（3 例真缺陷恰好全部落在禁修组 `V3` 中）。后续需在难度更高、且从未参与开发的 **`Held-out-30`** 上进一步验证 `V4` 的修复转化率与净增益。
2. **基于 Dev-20 定位并修复的两项工程细节**（仅针对通用机制，不针对具体题目）：
   - **过滤伪代码省略号**：`_looks_like_runnable_command()` 拒绝包含 `...` 占位符的 `failed_test` 字符串（修复 `V4 / django-11999` 中误执行 `python -c "... class Abs..."` 报 `SyntaxError` 的问题）；
   - **范围纪律提示**：在 `build_verifier_prompt()` 明确要求仅对违背 Issue 规格、破坏已有测试或未通过有效历史证据的缺陷判 `FAIL`，不自行发明超出 Issue 范围的新需求（针对 `django-11999`、`sphinx-9281` 两例超范围误拒）。
