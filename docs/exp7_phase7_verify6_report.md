# 实验七阶段报告：Verifier 提示词加固与 6 题受控实测验证（Verify-6）

> **实验定位与数据隔离**：本报告记录在第六阶段三态安全回滚机制落地后，针对上游 Verifier 误拒与回归套件交接盲区完成提示词加固，并在独立目录 `eval/results/swebench/exp2_phase7_verify6` 上对 Held-out-30 中此前触发过 Verifier `FAIL` / 修复的 **6 道关键题**执行受控 Mode 1B 实测的结果。原始 `eval/results/swebench/exp2_heldout30/` 全程保持未修改。

---

## 一、本轮改动

1. **Verifier 提示词加固**（[verifier.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/verifier.py)）：
   - 在 `build_verifier_prompt()` 的第 3 项检查（Regression check）与第 6 节 Scope discipline 中新增 **`Spec-Change vs. Regression`** 规则：判定已有仓库测试失败为 `regression` 前必须核对其断言；若测试断言的是原 Issue 明确要求替换的旧行为，则视作规格已覆盖，禁止误判为 `regression` 或诱导 Builder 弱化修复。
   - 在第 5 项检查（Fix completeness）中新增 **`Root-Cause vs. Caller Workaround`** 检查：当候选补丁仅在调用方/外层包装处绕过共享状态污染或底层缺陷时，要求检查被调用的核心类/函数并将 `suggestion` 指向根因。
2. **修复提示词提前注入回归套件**（[verifier.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/verifier.py)）：
   - 在 `build_repair_feedback_prompt()` 中，当 `verdict.observed_passing_suites` 非空时新增 `## Previously Passing Regression Suites (MUST re-run after your fix)` 段落，列出 Verifier 实测通过的套件命令（要求原样运行、禁止 `| grep`/`| tail`/`| head` 掩码）。
3. **单元测试补齐**（[test_verifier_and_repair.py](file:///e:/学习/Coding%20Agent/tests/test_verifier_and_repair.py)）：
   - 新增 `test_verifier_and_repair_prompts_include_spec_change_root_cause_and_regression_suites`，验证提示词规则与回归套件条件渲染。

---

## 二、实验设置

- **评测集**：[swebench_phase7_verify6.json](file:///e:/学习/Coding%20Agent/eval/swebench_phase7_verify6.json)（6 题：`django__django-11815`、`django__django-12193`、`django__django-12273`、`django__django-12308`、`django__django-12325`、`sphinx-doc__sphinx-7757`）。
- **运行配置**：`exp2_v4_verifier_repair`（`deepseek-chat`、`temperature=0.1`、`32K` 窗口、`500K` Token / `40` 步统一预算池、Mode 1B Docker `/testbed`、官方 WSL2 隐藏测试 `pre_verifier` + `final` 双判分）。
- **运行耗时与成本**：总耗时 `58m54s`（主要耗费在慢速 Docker Hub 镜像拉取与自动重试），退出码 `0`，无残留 `sweb.*` 镜像；按无缓存原价估算总成本 **`$0.4829`**。

---

## 三、总体指标与 Phase 5 基线对比（同 6 题）

| 指标 | Phase 5 Held-out-30（同 6 题） | Phase 7 Verify-6 | 变化说明 |
| :--- | :---: | :---: | :--- |
| **Pass@1 (Resolved)** | `50.0%` (3/6) | **`66.7%` (4/6)** | `+16.7 pp`（`12193`、`7757` 通过；`11815` 未通过） |
| **Patch Rate / Apply Rate** | — | `83.3%` (5/6) / **`100.0%` (5/5)** | `12273` 触发 `doom_loop_blocked` 空补丁 |
| **Avg Steps / Avg Tokens** | — | `23.50` / `281,680` | `P95 Latency = 178.2s`，`Cost/Resolved = $0.1207` |
| **Verifier Invoked** | 6/6 | `5/6` (`PASS=3 / FAIL=2 / UNCERTAIN=0`) | `12273` 无候选补丁未触发 |
| **Error Detection Rate (EDR)** | `100.0%` (3/3) | `0.0%` (0/1) | `11815` 出现 1 例漏检（FN） |
| **False Rejection Rate (FRR)** | `23.1%` (3/13, 全 30 题) | `50.0%` (2/4) | `12308` 与 `12325` 均安全保留原补丁 |
| **Repair Conversion Rate (RCR)** | `0.0%` (0/3) | `N/A` (0/0 TP) | 本轮 2 例 `FAIL` 均未产生新编辑（`no_edit_made`） |
| **Net Gain / Regressions / Rollbacks** | `+0 (+0 / -0)` / `0` / 4 | **`+0 (+0 / -0)` / `0` / `0`** | **全过程严格 0 退化** |

---

## 四、逐题实测明细

| Instance ID | Phase 5 (`final`) | Phase 7 (`pre -> final`) | Steps / Tokens / Cost | Verifier 结论 | 修复与三态门控决策 | 观察说明 |
| :--- | :---: | :---: | :---: | :--- | :--- | :--- |
| `django__django-12193` | ❌ | **`True -> True`** | 16 / 138,940 / `$0.0428` | `PASS` (`normal_submit`) | 未触发修复 | 首轮直接修复根因 `CheckboxInput.get_context()`（不再仅改调用方 `SplitArrayWidget`），Verifier 明确确认根因修复。 |
| `sphinx-doc__sphinx-7757` | ❌ | **`True -> True`** | 20 / 215,988 / `$0.0633` | `PASS` (`normal_submit`) | 未触发修复 | 首轮即通过全部隐藏测试。 |
| `django__django-12308` | ✅ | **`True -> True`** | 31 / 492,697 / `$0.1391` | `FAIL` (`spec_mismatch`, `debug_stagnation`) | `UNCERTAIN` (`kept_original_uncertain:no_edit_made`, `rb=False`) | Verifier 抓出 falsy JSON 值（如 `False` 返回 `'False'` 而非 `'false'`）；触及 `500K` 预算上限未产生新编辑，三态门控安全保留原通过补丁（0 退化）。 |
| `django__django-12325` | ✅ | **`True -> True`** | 27 / 320,393 / `$0.0917` | `FAIL` (`regression`, `debug_stagnation`) | `UNCERTAIN` (`kept_original_uncertain:no_edit_made`, `rb=False`) | Verifier 抓出 `parent_link=True` 过滤导致缺失 `ImproperlyConfigured` 检查；6 步修复全为 `read_file`/`grep`/`bash` 未落盘编辑，三态门控安全保留原通过补丁（0 退化）。 |
| `django__django-11815` | ✅ | `False -> False` | 18 / 175,564 / `$0.0504` | `PASS` (**FN**, `debug_stagnation`) | 未触发修复 | **已不再误报旧 `migrations.test_writer` 回归**，但 Verifier 漏检 Builder 将序列化格式写成了 `Status.GOOD` 而非官方要求的 `Status['GOOD']`。 |
| `django__django-12273` | ❌ | `False -> False` | 29 / 346,498 / `$0.0956` | 未触发（空补丁） | — | `doom_loop_blocked`，未能进入编辑与验证阶段。 |

---

## 五、结论与遗留局限

### 已验证的正面收益
1. **三态安全回滚实测 0 退化**：在 `django-12308`（触顶 500K）与 `django-12325`（6 步修复未修改代码）两例 `FAIL` 上，新门控均准确产出 `UNCERTAIN`（`kept_original_uncertain:no_edit_made`），完整保留了原本可通过官方测试的候选补丁。
2. **提示词加固定向生效**：`django-12193` 首轮即定位到根因 `CheckboxInput.get_context()`；`django-11815` 未再因旧仓库断言 `migrations.test_writer` 触发规格变更误拒。
3. **同 6 题总体通过率由 `3/6 (50.0%)` 升至 `4/6 (66.7%)`**，且全部 5 份非空补丁 `100%` 成功 Apply。

### 客观存在的局限性（不夸大 RCR）
1. **本轮未产生 `RCR` 正向转化样本（`N/A`, `0/0 TP`）**：2 例 `FAIL` 均因预算耗尽或 6 步仅做只读检索而 `no_edit_made`，因此**当前阶段仍无真实模型正向修复转化（RCR > 0）的直接实证**；后续若继续优化，需将“待修改文件上下文片段”预注入修复提示词并约束修复步数预算（例如前 2 步内落盘编辑）。
2. **`django-11815` 出现字面格式漏检（FN）**：Verifier 正确放过了旧测试变更冲突，但未严格核对 `Status.GOOD` 与 `Status['GOOD']` 的字面等价性差异。
3. **小样本波动性**：6 题单次采样结果易受 Builder 首轮采样影响（例如 `12193`/`7757` 首轮通过、`11815` 首轮格式错误、`12273` 触发 `doom_loop_blocked`），仅作为回归验证，不作为泛化主结论替代 `Held-out-30`。
