# 实验六阶段报告：Verifier 反馈修复与三态安全回滚机制优化

> 范围说明：本阶段严格在离线模式下完成（0 付费 LLM API 调用、未重跑完整 SWE-bench、未修改 `eval/results/swebench/` 历史评测数据与成绩、未将官方隐藏测试用于 Agent 修复决策、未针对特定题目编写硬编码规则）。仅对 `django__django-12193` 的既有候选补丁 `v2` 执行了一次独立 Docker 官方隐藏测试判分（运行目录位于 `/tmp/phase6_grade_12193_v2`，判分完成后已删除拉取的镜像）。

---

## 一、原始问题及根因审计

在实验二 Held-out-30 中，`V1` 与 `V4` 的 Pass@1 均为 `14/30 (46.7%)`，Verifier 错误检出率（EDR）为 `100% (3/3)`，但修复转化率（RCR）为 `0% (0/3)`。基于 `state.json`、`v*.diff`、`sessions.db` 全量工具日志和官方 `test_output.txt` 的逐案核实，根因如下：

### 1. `django__django-12193`（Held-out-30 V4，`pre=False -> final=False`，旧门控将 `v2` 回滚至 `v1`）

- **对先前报告归因的勘误**：`v2` 被回滚的直接原因（`fe_7`）**不是**缺少 `psycopg2`（缺少 `psycopg2` 是 `v1` 上的 `fe_1`/`fe_2`，已被 Verifier 显式驳回）。真实 `fe_7` 命令为：
  ```text
  ./tests/runtests.py --parallel 1 postgres_tests.test_forms 2>&1 | tail -20
  ```
  实际输出为不存在的测试模块名：
  ```text
  ERROR: test_forms (unittest.loader._FailedTest)
  ImportError: Failed to import test module: test_forms
  ModuleNotFoundError: No module named 'postgres_tests.test_forms'
  FAILED (errors=1)
  ```
- **实际执行情况**：`v2`（修改 `django/contrib/postgres/forms/array.py`，复制 `widget_attrs = {**final_attrs}` 并设置 `widget_attrs['id']`）已通过第 2 步复现断言（`rc=0`）、第 5 步 `postgres_tests.test_array`（`OK (skipped=109)`, `rc=0`）和第 16 步 Verifier `failed_test`（`rc=0`）。旧门控因 `if post_failures:` 无差别触发，将 `v2` 误回滚为 `v1`。
- **官方隐藏测试核验**：本阶段对 `v2`（`v2_f0d4a07aa3f3.diff`）执行了独立官方隐藏测试判分，结果为 **`resolved: false`**（见第四节），失败用例为 `forms_tests.widget_tests.test_checkboxinput.CheckboxInputTest.test_get_context_does_not_mutate_attrs`。即**回滚门控确有误判，但 `v2` 补丁本身修复层级偏高（改了调用方 `SplitArrayWidget` 而非根因 `CheckboxInput`）**。

### 2. `django__django-11815`（Held-out-30 V4，`pre=True -> final=True`，旧门控将 `v2` 回滚至 `v1`）

本案同时暴露了三个叠加缺陷：
1. **管道退出码反转与假阳性基准套件**：`v1` 第 9 步执行 `./tests/runtests.py --parallel 1 migrations.test_writer 2>&1 | grep -E "^(FAIL|ERROR):"`，因为匹配到 2 行 `FAIL:`（`test_serialize_class_based_validators`、`test_serialize_enums`），`grep` 返回 `rc=0`。旧版 `_PIPED_FAILURE_MARKERS` 未匹配行首 `FAIL:`/`ERROR:`，导致 `v1` 第 9 步被误记为 `pass=True` 并被选为“历史通过的回归套件”。
2. **修复后误报失败（`fe_5`）**：`v2` 将分支收窄为 `if isinstance(self.value.value, Promise):`，46 个测试全部通过，`grep` 匹配 0 行并返回 `rc=1`，旧门控将其误记为失败。
3. **探索性探针与摘要截断**：`v2` 第 4 步（`fe_4`）为未调用 `settings.configure()` 的 `python -c "... gettext_lazy ..."` 探针，抛出 `django.core.exceptions.ImproperlyConfigured: Requested setting USE_I18N, but settings are not configured`（第 5 步补上配置后通过）。更关键的是，旧版 `extract_failure_summary()` 丢弃了 `File "..."` 和 `ImproperlyConfigured` 行，导致 `output_excerpt` 仅保留 `"returncode: 1\nTraceback (most recent call last):"`，掩盖了真实异常类型与 traceback 路径。

- **风险提示**：`v1` 实际上**通过了官方隐藏测试**，Verifier 要求原本就失败的 `migrations.test_writer` 通过属于**上游 Verifier 误拒（FP）**。修复管道与探针误判后，新门控会 `ACCEPT` `v2`（详见第六节）。

### 3. `django__django-12273`（Held-out-30 V4，`pre=False -> final=False`，接受 `v5`）

- `v5` 修复了原始复现用例（通过 `fe_1` 和两项官方 `FAIL_TO_PASS`），但由于 Builder 在修复前未执行任何 `test_suite`，旧门控未跑任何回归套件即接受了 `v5`。
- 官方隐藏测试在 1 项回归测试上失败：`model_inheritance_regress.tests.ModelInheritanceTest.test_issue_6755`（`AssertionError: 2 != 1`）。
- **架构缺口**：独立 Verifier 已在其隔离会话中运行并确认 `./tests/runtests.py --parallel 1 model_inheritance model_inheritance_regress` 通过（74 个测试），但该通过套件从未传递给 `evaluate_repair_improvement()`。

### 4. `sphinx-doc__sphinx-7757`（Held-out-30 V4，`pre=False -> final=False`，旧门控将 `v2` 回滚至 `v1`）

- 回滚决策**完全正确**：`v2` 仍返回 `"(a, b='0', /, c='1')"` 而非 `"(a, b=0, /, c=1)"`，核心复现 `fe_1` 与 Verifier `failed_test` 均以真实 `AssertionError` 失败。

### 5. 额外发现：`django__django-12325`（Held-out-30 V4，`pre=True -> final=True`，旧门控误回滚 `v3`）

- 旧版 `_PIPED_FAILURE_MARKERS` 使用裸子串 `"failures="`，误命中 `v3` 第 4 步输出 `"Ran 296 tests in 0.565s ... OK (skipped=4, expected failures=1)"`，导致一个 296 测试全过的修复被误回滚。

---

## 二、新旧回滚策略对比

| 维度 | 旧策略（Phase 4.4） | 新策略（Phase 6） |
| :--- | :--- | :--- |
| 返回语义 | 二态布尔值（`True / False`） | **三态决策**：`ACCEPT` / `REJECT` / `UNCERTAIN`（`REJECT` 与 `UNCERTAIN` 均保守保留原候选补丁） |
| 检查项分类 | 仅区分 `post_failures` / `regression` | **四类分类**：`core_defect_repro`、`regression_suite`、`exploratory_probe`、`env_or_invalid_command` |
| 输出管道处理 | 原样执行管道命令，仅做弱子串匹配 | `strip_trailing_output_pipe()` 引号感知剥离尾部 `grep/egrep/fgrep/rg/head/tail/sed/awk/tee` 过滤管道及前置 `2>&1`；禁止复用 `grep` 族管道结果；`extract_observed_passing_suites()` 排除 `; echo`/`PIPESTATUS` 掩码命令 |
| 失败输出判定 | 裸子串 `"failures="`，漏检行首 `FAIL:`/`ERROR:` | 正则判定：匹配 `FAILED (`、行首 `FAIL:`/`ERROR:`、`^FAILED `、`(?<!expected\s)\bfailures=[1-9]\d*`、`\berrors=[1-9]\d*`、`\b[1-9]\d*\s+failed\b`，放行 `expected failures=1` |
| 历史失败摘要 | 仅保留少量关键字，丢弃 `File "..."` 与 `ImproperlyConfigured` | 保留 `File "..."`、`ImproperlyConfigured`、`SyntaxError`、`IndentationError`、`ImportError`、`ModuleNotFoundError`、`failures=`、`errors=`、`OK (` 等关键证据行 |
| 环境异常判定 | 无（任意非零退出码一律触发回滚） | `classify_env_or_invalid_failure()` 强制要求证据证明与补丁无关：**硬护栏**——traceback 进入 `changed_files` 或缺失模块名命中 `changed_files` 时一律禁止忽略 |
| 回归套件来源 | 仅取 Builder 历史通过的 `test_suite` | 合并 Builder 历史通过的 `test_suite`（最多 3 条）与独立 Verifier 会话中实测通过的 `observed_passing_suites`（最多 3 条） |
| 决策日志 | 仅计数与 `deterministic_runs` | 结构化输出 `decision`、`reason`、`pre_version`/`post_version`、`pre_patch_id`/`post_patch_id`、`classified_results`、`key_evidence`（保留全部旧字段向后兼容） |

### 三态决策矩阵

1. 任意非环境类 `core_defect_repro` / `regression_suite` / `exploratory_probe` 失败 → **`REJECT`**（回滚至修复前候选补丁）。
2. 任意 `core_defect_repro` 触发 `env_or_invalid_command`（如核心复现语法错误或依赖缺失），或仍存在未解决的 `pre_unresolved_ids`，或修复后没有任何通过的验证记录，或缺乏核心复现且缺乏强验证证据 → **`UNCERTAIN`**（保守保留修复前候选补丁，前缀标记 `rolled_back_uncertain:` / `kept_original_uncertain:`）。
3. 前置条件满足（`core_defect_repro` 通过、全部必要回归通过、无非环境类失败、至少 1 项有效验证通过） → **`ACCEPT`**。

---

## 三、核心代码改动

| 文件 | 改动内容 |
| :--- | :--- |
| [candidate_state.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/candidate_state.py) | 新增 `strip_trailing_output_pipe()`（引号感知，保留 `grep -E "^(FAIL\|ERROR):"` 引号内 `\|` 与 `\|\|`/`&&` 链）、`is_grep_piped_command()`；将 `detect_verification_passed()` 升级为正则判定并支持可选 `command` 参数；在 `record_verification_execution()` 中支持剥离尾部管道后的基础命令指纹回销（拒绝用 `grep` 管道通过结果清除原始失败）；扩展 `extract_failure_summary()` 保留 `File "..."`、`ImproperlyConfigured`、`OK (`、`failures=`、`errors=` 等关键行。 |
| [verifier.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/verifier.py) | 为 `VerifierVerdict` 增加 `observed_passing_suites` 并新增 `_extract_observed_passing_suites()`（跳过 `grep` 管道、`; echo`/`printf`、`PIPESTATUS`）；为 `VerifierRunSummary` 增加 `repair_decision`；新增 `VerificationCategory`、`RepairDecisionKind`、`classify_env_or_invalid_failure()`（含 `changed_files` traceback/模块硬护栏及截断日志下的 `python -c` 语法错误兜底）；将 `evaluate_repair_improvement()` 重构为四分类三态决策并输出结构化日志。 |
| [processor.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/processor.py) | 更新 `_execute_verifier_and_repair_cycle()` 解包三态决策，写入 `verifier_summary.repair_decision`，在 `ACCEPT` 时接受修复，在 `REJECT` / `UNCERTAIN` 时安全回滚或保留原候选补丁并附带 `decision` 事件字段。 |
| [__init__.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/__init__.py) | 导出 `RepairDecisionKind`、`VerificationCategory`、`classify_env_or_invalid_failure`、`is_grep_piped_command`、`strip_trailing_output_pipe`。 |
| [test_verifier_and_repair.py](file:///e:/学习/Coding%20Agent/tests/test_verifier_and_repair.py) | 新增 3 组定向测试方法（覆盖管道剥离、`expected failures=1`、`grep` 返回 `rc=0` 含 `FAIL:`、`extract_failure_summary` 行保留、`_extract_observed_passing_suites` 掩码过滤、`changed_files` 硬护栏、以及三态决策的 `ACCEPT`/`REJECT`/`UNCERTAIN` 与结构化日志）。 |

---

## 四、真实案例回放结果与 `django-12193` `v2` 官方判分

### 1. 全部 9 例历史修复案例离线回放对比

回放读取 `sessions.db` 中的完整 `ToolStateCompleted.output` 与 `ToolStateError.error`（无截断），对比“仅使用已存状态（Mode A）”与“叠加 Verifier 实测通过套件（Mode B）”的新门控决策：

| 数据集 / 变体 | 题目 | 官方结果（`pre -> final`） | 版本变化 | 旧门控 | 新门控（Mode A：stored-state） | 新门控（Mode B：+Verifier suites） | 关键变化说明 |
| :--- | :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| dev20 / `exp2_v2_self_reflect` | `django__django-12209` | `True -> True` | `v1 -> v2` | `rolled_back` | `REJECT (core_defect_repro_failed)` | `REJECT (core_defect_repro_failed)` | 真实 `IntegrityError`，保持正确回滚 |
| dev20 / `exp2_v4_verifier_repair` | `django__django-11999` | `True -> True` | `v1 -> v2` | `rolled_back` | `ACCEPT (verification_improved)` | `ACCEPT (verification_improved)` | 消除 Verifier `...` 伪代码 `SyntaxError` 误回滚 |
| dev20 / `exp2_v4_verifier_repair` | `sphinx-doc__sphinx-9281` | `True -> True` | `v1 -> v3` | `rolled_back` | `UNCERTAIN (core_defect_repro_env_or_invalid)` | `UNCERTAIN (core_defect_repro_env_or_invalid)` | 单行复合语句 `SyntaxError`，保守保留 `v1` |
| heldout30 / `exp2_v4_verifier_repair` | `django__django-11815` | `True -> True` | `v1 -> v2` | `rolled_back` | `ACCEPT (verification_improved)` | `ACCEPT (verification_improved)` | 剥离 `\| grep` 且识别 `ImproperlyConfigured` 探针后接受 `v2`（暴露上游 Verifier FP 风险） |
| heldout30 / `exp2_v4_verifier_repair` | `django__django-12193` | `False -> False` | `v1 -> v2` | `rolled_back` | `ACCEPT (verification_improved)` | `REJECT (regression_suite_failed)`* | Mode A 正确识别 `postgres_tests.test_forms` 为 `invalid_test_target`；Mode B 因离线桩缺 `ls && ...` 完整日志返回 `rc=None`（实测 `test_array` 在 `v2` 已通过） |
| heldout30 / `exp2_v4_verifier_repair` | `django__django-12273` | `False -> False` | `v1 -> v5` | `accepted` | `ACCEPT (verification_improved)` | `REJECT (regression_suite_failed)`* | Mode B 成功将 Verifier 的 `model_inheritance model_inheritance_regress` 纳入回归验证（真实 Docker 可捕获 `test_issue_6755` 回归） |
| heldout30 / `exp2_v4_verifier_repair` | `django__django-12325` | `True -> True` | `v1 -> v3` | `rolled_back` | `ACCEPT (verification_improved)` | `REJECT (regression_suite_failed)`* | 消除 `"OK (skipped=4, expected failures=1)"` 误回滚；Mode B 因离线桩缺更宽套件日志返回 `rc=None` |
| heldout30 / `exp2_v4_verifier_repair` | `django__django-12308` | `True -> True` | `v2 -> v5` | `kept_original` | `UNCERTAIN (unchanged_patch_after_repair)` | `UNCERTAIN (unchanged_patch_after_repair)` | 补丁指纹一致（`685d786dea7f`），保持原状 |
| heldout30 / `exp2_v4_verifier_repair` | `sphinx-doc__sphinx-7757` | `False -> False` | `v1 -> v2` | `rolled_back` | `REJECT (core_defect_repro_failed)` | `REJECT (core_defect_repro_failed)` | 真实 `AssertionError`，保持正确回滚 |

> `*` 注：离线回放中 Mode B 对 `django-12193`、`django-12273`、`django-12325` 显示 `REJECT` 是因为 `ReplayStubTools` 未命中 Verifier 独有的套件命令字符串而返回 `rc=None`（保守视为失败）。其中 `django-12273` 的 `model_inheritance_regress` 在真实 Docker 中确实会失败（拦截回归）；而 `django-12193` 的 `postgres_tests.test_array` 在 `v2` 上第 5 步已实测通过。

### 2. `django__django-12193` `v2` 官方隐藏测试独立判分

- 命令：`swebench.harness.run_evaluation --dataset_name MariusHobbhahn/swe-bench-verified-mini --split test --instance_ids django__django-12193 --run_id phase6_check_12193_v2 --cache_level instance --max_workers 1`（运行于 WSL2 `/tmp/phase6_grade_12193_v2`，判分完成后已执行 `docker rmi -f` 删除镜像）。
- 汇总结果：`submitted=1, completed=1, resolved=0, unresolved=1, errors=0`（22.20s）。
- 补丁应用与测试详情：
  - `patch_successfully_applied: true`
  - `Ran 122 tests in 0.015s` → `FAILED (failures=1, skipped=110)`
  - `PASS_TO_PASS`：11/11 全部通过
  - `FAIL_TO_PASS` 失败项：`test_get_context_does_not_mutate_attrs (forms_tests.widget_tests.test_checkboxinput.CheckboxInputTest)` → `AssertionError: True is not False`（`/testbed/tests/forms_tests/widget_tests/test_checkboxinput.py:96`）。
- 结论：回滚门控原先因 `postgres_tests.test_forms` `_FailedTest` 回滚 `v2` 确属**证据归因误判**；但 `v2` 补丁仅修改 `SplitArrayWidget` 而未修改 `CheckboxInput.get_context()`，因此即使不被误回滚，在官方隐藏测试下仍为 `unresolved`。

---

## 五、测试通过情况

| 验证项 | 命令 | 结果 |
| :--- | :--- | :--- |
| 完整单元测试 | `python -m unittest discover -s tests -v` | **`Ran 146 tests in 49.342s — OK (skipped=2)`**（含新增的 3 项 Phase 6 定向测试方法；跳过 2 项为本地未安装 `fastapi` 的 `test_server.py`） |
| 端到端回归测试 | `python scripts/run_e2e_regression.py` | **PASS**（`All E2E regression scenarios passed.`） |
| 离线 Mock 评测 CI | `python eval/runner.py --mode mock --limit 3 --out-dir .pytest_tmp/eval-ci` | **PASS**（`baseline` 与 `v2_full_harness` 均为 `100.0% (3/3)`） |

---

## 六、修复转化率及退化风险分析

1. **误回滚问题是否已解决**：是。本次修复消除了全部 4 类导致误回滚的确定性工程缺陷：
   - 不存在的测试模块名（`django-12193` `postgres_tests.test_forms` `_FailedTest`）
   - `grep` 管道退出码反转与行首 `FAIL:`/`ERROR:` 漏检（`django-11815` `v1` 第 9 步与 `v2` `fe_5`）
   - 裸子串 `"failures="` 误命中 `expected failures=1`（`django-12325`）
   - `extract_failure_summary()` 截断丢弃 `File "..."` 与 `ImproperlyConfigured`（`django-11815` `v2` 第 4 步）与 `...` 伪代码 `SyntaxError`（`django-11999`）
2. **对 Held-out-30 修复转化率（RCR）的预期影响**：
   - 本阶段未重跑真实模型，因此**历史官方成绩不变（仍为 `V1 = V4 = 14/30`, RCR = `0/3`）**。
   - 在已验证的三道真阳性（TP）案例上：`sphinx-7757` 仍正确 `REJECT`；`django-12193` 的 `v2` 即使被 `ACCEPT` 仍因修错层级失败；`django-12273` 接入 `observed_passing_suites` 后可被 `REJECT` 拦下回归，但不会凭空把 `v5` 变成通过。换言之，**修复门控本身消除了误回滚，但不会自动将错误定位的补丁转化为通过——真正提升 RCR 仍依赖下一阶段的定位与修复策略改进**。
3. **显式退化风险提示（`django-11815`）**：
   - 旧门控在 `django-11815` 上**靠两个 Bug 碰巧互相抵消**（`| grep` 假失败 + `ImproperlyConfigured` 被截断）意外将 `v2` 回滚到了正确的 `v1`。
   - 新门控修正上述两个 Bug 后，会 `ACCEPT` `v2`（若 `v2` 在官方隐藏测试中未通过，则会形成 1 例由**上游 Verifier 误拒（FP）**传导下来的退化）。
   - 该发现直接说明：在收紧/修正下游回滚门控后，**上游 Verifier 的误拒率（FRR，Held-out-30 为 `23.1% = 3/13`）成为首要风险源**。
4. **正确补丁安全性**：
   - `django-12209` 与 `sphinx-7757` 的真实失败均继续 `REJECT`；`sphinx-9281` 与 `django-12308` 均保守 `UNCERTAIN`；`changed_files` traceback/模块硬护栏确保修改文件自身的 `ImportError`/`ModuleNotFoundError` 绝不会被忽略。

---

## 七、当前仍存在的局限性

1. **上游 Verifier 误拒（FP）问题尚未治理**：如 `django-11815` 所示，当 Issue 涉及规格变更导致旧仓库测试原本就失败时，Verifier 可能误判 `FAIL`，而下游回滚门控无权覆盖上游错误需求判断。
2. **修复轮次上限仍为 1 次**：面对 `django-12193`（改错层级）或 `django-12273`（出现回归套件失败）类问题，单次修复在缺少回归失败日志反馈时难以完成二次收敛。
3. **回归套件仅在评估阶段执行，尚未提前反馈给修复器**：`observed_passing_suites` 能在事后拦下 `django-12273` 的回归，但若能在 `build_repair_feedback_prompt()` 中直接提醒修复 Agent 重跑 Verifier 验证过的套件，修复成功率会更高。
4. **离线回放对 Verifier 独有套件存在盲区**：历史 `sessions.db` 未保存新补丁在未执行命令上的输出，因此 Mode B 的最终净收益仍需在后续受控小规模实测中确认。
