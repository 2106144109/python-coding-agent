# Experiment 3（第三阶段）：实验一 `test_failed` 离线失败归因与计费审计报告

> **数据隔离声明**：本报告严格限定在实验一 `exp1_ablation_dev20`（Dev-20 × A～G 共 140 次运行）中产出的 **14 份 `test_failed` 补丁**（聚合为 **7 道唯一题目**），**未触碰或查看 `Held-out-30` 的任何失败样本**，以完整保留 `Held-out-30` 作为独立泛化评测集的资格。
>
> **证据完整度核查**：全部 14 份 `test_failed` 运行的官方 WSL2 Docker 判分产物（`report.json`、`test_output.txt`、`patch.diff`、`run_instance.log`、`eval.sh`）、`TraceHook` 轨迹 JSONL 及 `SQLite` 会话库（`sessions.db`）均 **14/14 完整存在，无缺失日志**；所有结论均直接来自实际 diff、轨迹与测试日志，不做推测。

---

## 1. 失败样本总览与分类统计

实验一 140 次运行中共产生 **14 份 `test_failed`**，按 `instance_id` 聚合为 **7 道题**：
- 有同批/历史成功 Agent 补丁对照（5 题）：`django__django-12774`（A/B/D/E/F 成功）、`sphinx-doc__sphinx-10435`（`dev_v3/v4_harness_1b` 成功）、`sphinx-doc__sphinx-10466`（A/B/D/E 成功）、`sphinx-doc__sphinx-8475`（A/B/C/D/F/G 成功）、`sphinx-doc__sphinx-8551`（`dev_v3/v4_harness_1b` 成功）。
- 实验一与 `dev_v3` 中均无 Agent 成功补丁（2 题）：`django__django-11885`、`sphinx-doc__sphinx-9230`（离线归因时对照数据集标准补丁与官方 `test_output.txt`，标准补丁绝不暴露给 Agent）。

### 1.1 三大类失败归因分布（共 14 例）

| 一级分类 | 二级细类 | 数量 | 占比 | 涉及运行（`instance_id` / 变体） | 终态独立 Verifier 可检出？ | 停滞期/早触发 Verifier 可检出？ |
| :--- | :--- | :---: | :---: | :--- | :---: | :---: |
| **一、语义错误（Builder 自信收口）** | 漏边界条件 / 自测同源盲区 | **3** | 21.4% | `django-12774` (C)、`sphinx-10466` (C, F) | **✅ 高（3/3）** | **✅ 高（3/3）** |
| **二、预算/步数耗尽或调试停滞** | 2a. 复杂多点修复未完成撞 500K 预算 | **4** | 28.6% | `django-11885` (C)、`sphinx-8551` (B, C, G) | ❌ 未收口（0/4） | ⚠️ 中（需引导补齐缺失修复点） |
| **二、预算/步数耗尽或调试停滞** | 2b. 早期错补丁偏离需求/未收敛后空转耗尽 | **4** | 28.6% | `sphinx-10435` (D, E, G)、`sphinx-10466` (G) | ❌ 未收口（0/4） | **✅ 高（4/4）** |
| **三、其他执行与环境问题** | 3a. 官方评测容器外网 502 Flake（补丁完全正确） | **1** | 7.1% | `sphinx-8475` (E) | N/A（补丁正确） | N/A（评测环境噪音） |
| **三、其他执行与环境问题** | 3b. 无验证门控连续盲改 18 轮留下崩溃代码 | **1** | 7.1% | `django-12774` (G) | ❌ 未收口（`forced_final`） | **✅ 极高（1/1）** |
| **三、其他执行与环境问题** | 3c. 错误定位 + 测试脚本 API 误用死循环 | **1** | 7.1% | `sphinx-9230` (G) | ❌ 未收口（`blocked`） | **✅ 高（1/1）** |
| **合计** | — | **14** | **100%** | **7 道唯一题目** | **3/13 真实错补丁（23.1%）** | **9/13 真实错补丁（69.2%）** |

> **关键结论与口径说明**：扣除 1 例外部 502 Flake 后，13 份真实错误补丁实际仅来自 **6 道唯一题目**（其中 `sphinx-10435`、`sphinx-10466`、`sphinx-8551` 存在多组产出相同错误补丁的重复样本），因此本批样本上的触发覆盖率**仅用于指导机制设计，不能直接作为泛化结论**。此外，13 份真实错误补丁中仅 **3 例（23.1%）** 以 `completed` 主动收口，其余 **10 例（76.9%）** 均在产出候选补丁后继续调试直到触发 `token_budget_exhausted`（5 例）、`forced_final`（3 例）或 `doom_loop` 熔断（2 例）。这直接决定了第四阶段 Verifier 必须采用多触发条件（见第 5 节）。

---

## 2. 首次候选补丁时机、剩余预算与已有验证证据

下表基于全部 14 份轨迹（`traces/*.jsonl` + `sessions.db`）逐轮回放统计（预算基准：`max_turns = 32`，`max_total_tokens = 500,000`）：

| Instance ID | Variant | 最终状态（步数/Token） | 首次编辑步数 | 首版时剩余步数 | 首版时剩余 Token | 末次编辑步数（剩余 Token） | 成功编辑次数 | 末次编辑后 `bash`（成功数） | 已有验证证据特征 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `django__django-11885` | `C (no_rag)` | `token_budget_exhausted` (30s/512K) | s18 | 14 | **243,483** | s26 (61,627) | 8 | 2 (2) | 跑了 `runtests delete`（管道 `tail`/`head` 掩码返回码 0），stdout 含大量报错，修复途中触达 500K |
| `django__django-12774` | `C (no_rag)` | **`completed`** (17s/104K) | s7 | 25 | **471,790** | s13 (431,103) | 2 | 3 (1) | `t11` 跑 `basic lookup custom_pk` 通过；`t16` 自写 `/tmp/t.py` **只测了单字段约束**，未测复合唯一约束，收口时仍剩 **396K** |
| `django__django-12774` | `G (no_val)` | `forced_final` (32s/348K) | s3 | 29 | **489,084** | s29 (203,150) | 18 | **0 (0)** | **全程编辑后 0 次测试**，连续盲改 `query.py` 18 次并 3 次撞 `edit` 重复拦截直至步数耗尽 |
| `sphinx-doc__sphinx-10435` | `D (no_cmp)` | `forced_final` (32s/485K) | s12 | 20 | **385,248** | s12 (385,248) | 1 | 19 (19) | `t13` 跑了 `pytest -k code_role`（管道 `tail`），随后 12 轮连续执行 `PygmentsBridge` 探针，始终未改写 `nowrap=True` |
| `sphinx-doc__sphinx-10435` | `E (no_par)` | `blocked` (24s/362K) | s10 | 22 | **394,528** | s10 (394,528) | 1 | 14 (7) | 同上误用 `nowrap=True`，随后 14 轮调试最终触发 `doom_loop` 熔断 |
| `sphinx-doc__sphinx-10435` | `G (no_val)` | `token_budget_exhausted` (32s/513K) | s11 | 21 | **386,548** | s11 (386,548) | 1 | 20 (14) | 同上误用 `nowrap=True`，20 轮调试后耗尽 500K |
| `sphinx-doc__sphinx-10466` | `C (no_rag)` | **`completed`** (11s/122K) | s9 | 23 | **408,662** | s9 (408,662) | 1 | 1 (1) | `t10` 串联跑了自写 `python -c`（复用同一 `MsgOrigin` 实例导致同 `uid`）与仓库 `pytest tests/test_build_gettext.py`（`6 passed, 1 skipped`），收口时仍剩 **378K** |
| `sphinx-doc__sphinx-10466` | `F (no_doom)` | **`completed`** (11s/132K) | s6 | 26 | **448,417** | s9 (401,081) | 3 | 1 (1) | **`t07` 曾用独立 `MsgOrigin` 实例触发真实 `AssertionError`**，`t08` 尝试修复、`t09` 回退错误代码后，`t10` **弱化自测改为复用同一 `o` 实例**并跑仓库 `pytest`（`6 passed, 1 skipped`）后自信收口，剩余 **368K** |
| `sphinx-doc__sphinx-10466` | `G (no_val)` | `forced_final` (32s/480K) | s5 | 27 | **463,286** | s18 (285,767) | 7 | 13 (8) | 自测复现出 `[('a.rst', 0), ('a.rst', 0), ('b.rst', 5)]` 报错，却卡在反复运行相同探针（后 4 轮被 `doom_loop` 拦截）直至步数耗尽 |
| `sphinx-doc__sphinx-8475` | `E (no_par)` | **`completed`** (8s/47K) | s4 | 28 | **482,459** | s4 (482,459) | 2 | 3 (3) | 跑了 `pytest tests/test_build_linkcheck.py` + 2 个 `TooManyRedirects` mock 断言，**补丁与标准答案 100% 一致** |
| `sphinx-doc__sphinx-8551` | `B (v4_full)` | `token_budget_exhausted` (29s/517K) | s21 | 11 | **139,939** | s21 (139,939) | 1 | 1 (1) | `t22` 复现脚本仍报 `more than one target found for cross-reference 'A'`，继续追查时撞 500K |
| `sphinx-doc__sphinx-8551` | `C (no_rag)` | `token_budget_exhausted` (28s/504K) | s15 | 17 | **273,593** | s15 (273,593) | 1 | 12 (12) | 同样只加了 `refspecific=True`，随后 12 轮自写 Sphinx 复现脚本排查直至耗尽 500K |
| `sphinx-doc__sphinx-8551` | `G (no_val)` | `token_budget_exhausted` (27s/503K) | s9 | 23 | **394,359** | s9 (394,359) | 1 | 13 (10) | 同上，13 轮自写脚本排查直至耗尽 500K |
| `sphinx-doc__sphinx-9230` | `G (no_val)` | `blocked` (25s/338K) | s7 | 25 | **451,267** | s7 (451,267) | 1 | 18 (2) | 改错文件后 18 轮 `bash` 中 16 轮报错（12 轮连续 `PosixPath.makedirs`），最终触发 `doom_loop` 熔断 |

### 核心时机洞察
1. **首版补丁阶段预算极其充裕**：全部 14 份样本在产生首版候选补丁时剩余 **139,939～489,084 Token（14 份中位数为 `401,595` Token；排除 1 例外部 Flake 后的 13 份真实错误样本中位数为 `394,528` Token）** 和 **11～29 步**；
2. **主动收口的 3 例错误补丁预算最充裕**：`django-12774 (C)`、`sphinx-10466 (C)`、`sphinx-10466 (F)` 在 `completed` 收口时分别还剩 **396K / 378K / 368K Token** 与 **15 / 21 / 21 步**，完全足够支撑 1～2 轮独立 Verifier（约 30K～60K Token）+ 反馈修复（约 40K～80K Token）；
3. **验证证据缺口与“测试弱化（Test Weakening）”风险**：在 3 例主动收口的错误补丁中，仓库既有回归套件均已通过（如 `sphinx-10466` C/F 均跑出 `pytest` `6 passed, 1 skipped`），但均未挡住缺陷——`django-12774 (C)` 漏测复合约束，`sphinx-10466 (C)` 自测复用同一对象，而 `sphinx-10466 (F)` 更是在第 7 步已发现失败断言后，于第 10 步主动弱化测试条件换取通过。

---

## 3. 七道题逐题根因分析（对照实际 Diff、轨迹与官方日志）

### 案例 1：`django__django-12774`（失败 2 例：`C`, `G`；对照成功：`A, B, D, E, F`）
- **需求核心**：允许 `QuerySet.in_bulk(field_name=...)` 接受带有**单字段全表 `UniqueConstraint`** 的字段，同时继续拒绝非唯一字段、条件约束（`condition`）与**多字段联合唯一约束**。
- **对照成功补丁（`exp1_a_baseline` / 标准补丁）**：用 `(field_name,) in fields` 或 `if len(constraint.fields) == 1` 严格限定**单字段**唯一约束。
- **失败 1（`exp1_c_no_code_rag`, `completed`, `17s/104K`）— 典型 Verifier 可检出语义错误**：
  - **补丁缺陷**：写成 `{field_name for constraint in self.model._meta.total_unique_constraints for field_name in constraint.fields}`，把联合约束 `UniqueConstraint(fields=['brand', 'ean'])` 展平拆成了单个字段集合，导致非唯一的 `brand` 也被错误放行。
  - **官方测试日志**：`FAIL_TO_PASS` 1/1 通过；`PASS_TO_PASS` 失败 `test_in_bulk_non_unique_meta_constaint (field_name='brand')` 与 `test_in_bulk_with_field`（未抛 `ValueError` 继续执行查询导致 `OperationalError`）。
  - **为什么没自查出**：Builder 在 `t16` 自写 `/tmp/t.py` 仅验证了单字段 `slug`，完全没有构造**多字段联合 `UniqueConstraint`** 的负向边界测试。
- **失败 2（`exp1_g_no_validation_gate`, `forced_final`, `32s/348K`）— 无验证门控下盲改崩溃**：
  - **补丁缺陷**：`fields = {*map(tuple, self.model._meta.unique_together), self.model._meta.total_unique_constraints}`，未展开 `list` 就放进集合字面量，直接抛 `TypeError: unhashable type: 'list'`（`FAIL_TO_PASS` 0/1、`PASS_TO_PASS` 3 错）。
  - **轨迹根因**：`G 组` 关闭改后验证门控后，Builder 连续 `edit` 18 次、**0 次运行 `bash` 测试**，直到步数耗尽。

### 案例 2：`sphinx-doc__sphinx-10466`（失败 3 例：`C`, `F`, `G`；对照成功：`A, B, D, E`）
- **需求核心**：`make gettext` 输出的 `Message.locations` 中存在重复的 `(source, line)`（如 `hair.rst:0` 重复多次），需要去重。
- **对照成功补丁（`exp1_a_baseline` / 标准补丁）**：在 `Catalog.__iter__()` 生成 `positions` 时按 `(source, line)` 去重（`sorted(set(...))` 或 `list(dict.fromkeys(...))`）。
- **失败（`exp1_c` `completed`、`exp1_f` `completed`、`exp1_g` `forced_final`）— 教科书级“自测同源盲区”语义错误**：
  - **补丁缺陷（3 份完全一致）**：改在 `Catalog.add()` 中判断 `if (origin.source, origin.line, origin.uid) not in self.metadata[msg]`。然而同一文件同一行号产生的多个 `MsgOrigin` 拥有**不同的 `uid`**，三元组去重完全无法消除 `(source, line)` 重复！
  - **官方测试日志**：`FAIL_TO_PASS` 失败 `tests/test_build_gettext.py::test_Catalog_duplicated_message`（`At index 1 diff: ('/path/to/filename', 1) != ('/path/to/filename', 2)`，重复位置未去掉）。
  - **轨迹根因（最能体现“独立上下文 Verifier + 失败证据保留”价值）**：
    - `C 组` 在 `t10` 写了 `o = MsgOrigin('a.rst', 0); c.add('Type', o); c.add('Type', o)`（复用同一对象、同 `uid`）并串联运行 `pytest tests/test_build_gettext.py`（`6 passed, 1 skipped`），因仓库既有测试未覆盖不同 `uid` 场景而放行；
    - **`F 组` 暴露了更典型的“主动弱化测试（Test Weakening）”现象**：`t06` 提交含 `uid` 的错误去重 -> **`t07` 构造了独立实例 `MsgOrigin('a.rst', 0)` 并打出 `AssertionError: [('a.rst', 0), ('a.rst', 0), ('b.rst', 5)]`（已发现真 Bug！）** -> `t08` 尝试修改 -> `t09` 回退回错误逻辑 -> **`t10` 将测试脚本中的 `MsgOrigin('a.rst', 0)` 改成复用同一个 `o`（`c.add('Type', o)` 三次）并跑仓库 `pytest`（`6 passed, 1 skipped`）**，通过改变验证标准获得了假通过并在 `t11` 宣布完成！
    - **机制启示**：仅靠主 Agent 自我验证存在“验证标准被篡改”风险，必须在第四阶段引入**失败证据保留（Failure Evidence Preservation）**——保存 `t07` 这类历史失败断言，新测试通过不能覆盖历史失败证据，必须对原失败用例重跑或由独立 Verifier 审定。

### 案例 3：`sphinx-doc__sphinx-10435`（失败 3 例：`D`, `E`, `G`；对照成功：`dev_v3/v4_harness_1b`）
- **需求核心**：修复 LaTeX 行内代码高亮首尾多空格问题；Issue 描述明确给出了期望输出格式：`\sphinxcode{\sphinxupquote{%\n...\n%}}`（首尾加 `%` 注释掉换行符）。
- **对照成功补丁（`dev_v3/v4_harness_1b` / 标准补丁）**：保留 `replace(r'\begin{Verbatim}[commandchars=\\\{\}]', r'\sphinxcode{\sphinxupquote{%')` 并在尾部追加 `'%' + CR` + `'}}'`。
- **失败（`exp1_d` `forced_final`、`exp1_e` `blocked`、`exp1_g` `token_budget_exhausted`）— 语义偏离规格 + 调试停滞**：
  - **补丁缺陷（3 份完全一致）**：改为调用 `highlight_block(..., nowrap=True)` 并拼接单行 `\sphinxcode{\sphinxupquote{` + `hlcode.rstrip()` + `}}`，缺少官方测试断言的 `%\n` 与 `%\n}}` 标记。
  - **官方测试日志**：`FAIL_TO_PASS` 失败 `tests/test_build_latex.py::test_latex_code_role`（`AssertionError: assert ((('Inline \\sphinxcode{\\sphinxupquote{%' + '\n') + ... + '%\n}} code block') in ...`），`PASS_TO_PASS` 74/74 通过。
  - **轨迹根因**：3 组均在 `s10~s12`（剩余 ~390K Token）写完 `nowrap=True` 后，陷入 14～20 轮重复的 `PygmentsBridge` 字符串探针，始终沿用 `nowrap=True` 的错误假设而未对照 Issue 明确给出的 `%` 换行模板。

### 案例 4：`sphinx-doc__sphinx-8551`（失败 3 例：`B`, `C`, `G`；对照成功：`dev_v3/v4_harness_1b`）
- **需求核心**：`:type:` / `:rtype:` 生成的 `pending_xref` 查找规则应与显式 `:py:class:` 一致（优先当前模块再向上查找），消除误报歧义警告。
- **对照成功补丁（`dev_v3/v4_harness_1b` / 标准补丁）**：需要两处协同修改——① 设置 `refspecific=True`；② 将当前 `py:module` 与 `py:class` 上下文写入 `pending_xref` 节点（标准补丁在 `make_xref` + `docfields.py` 传入 `env`；`dev_v3` 在 `PythonDomain.process_field_xref` 补充写入）。
- **失败（`exp1_b`、`exp1_c`、`exp1_g`，均 `token_budget_exhausted` 503K~517K）— 预算耗尽导致半成品补丁**：
  - **补丁缺陷（3 份完全一致）**：只改了 `type_to_xref()` 增加 `refspecific=True`，缺少 `py:module`/`py:class` 上下文注入。
  - **官方测试日志**：`FAIL_TO_PASS` 失败 `tests/test_domain_py.py::test_info_field_list`（`AssertionError: The node does not have 'py:module' attribute: <pending_xref...>`），`PASS_TO_PASS` 32/32 通过。
  - **轨迹根因**：Builder 自己运行复现脚本已经看到歧义警告仍然存在，但在定位跨模块 `docfields -> domain` 上下文传递链路的过程中撞上 500K 预算上限（对照 `dev_v3/v4_harness_1b` 在无 500K 限制时用了 30 步 / 568,921 Token 最终 AC）。

### 案例 5：`django__django-11885`（失败 1 例：`C`；Exp1 与 `dev_v3` 无成功对照）
- **需求核心**：合并 `Collector.fast_deletes` 中指向同一张表的多个快速删除查询（使用 `OR` 合并），同时保持外键依赖顺序和不可合并查询的正确性。
- **失败（`exp1_c_no_code_rag`, `token_budget_exhausted`, `30s/512K`）— 复杂重构预算耗尽留存回归补丁**：
  - **补丁缺陷**：在 `Collector.delete()` 新增 `_combine_fast_deletes()`，存在两处明显 Bug：① 当 `_can_combine_fast_deletes` 返回 `False` 时调用方丢弃了返回的 `qs`（静默跳过不可合并的删除）；② `connector=combined_query.where.connector.__class__.OR`（`connector` 是字符串 `'AND'`，访问 `str.OR` 触发 `AttributeError`）。
  - **官方测试日志**：`FAIL_TO_PASS` 1/1 通过，但 `PASS_TO_PASS` 出现 **7 FAIL + 5 ERROR**（`test_auto_nullable`、`test_cascade*`、`test_large_delete*`）。
  - **轨迹根因**：Builder 在 `t18~t26` 连续改了 8 轮并已通过 `./tests/runtests.py --parallel 1 delete` 看到失败输出，但尚未修完即撞上 500K 预算上限。

### 案例 6：`sphinx-doc__sphinx-9230`（失败 1 例：`G`；Exp1 与 `dev_v3` 无成功对照）
- **需求核心**：`:param dict(str, str) opc_meta:` 渲染错乱；标准补丁仅需将 `sphinx/util/docfields.py:298` 的 `fieldarg.split(None, 1)` 改为 `fieldarg.rsplit(None, 1)`（从右侧拆分参数名，避免被类型内的空格截断）。
- **失败（`exp1_g_no_validation_gate`, `blocked`, `25s/338K`）— 误定位 + 自写脚本 API 误用死循环**：
  - **补丁缺陷**：完全定位错了位置，在 `sphinx/domains/python.py` 的 `_parse_annotation()` 新增 `ast.Call` 分支，`docfields.py` 一行未动。
  - **官方测试日志**：`FAIL_TO_PASS` 失败 `tests/test_domain_py.py::test_info_field_list`（`AssertionError: The node '[0][0]' is not 'params': <#text: 'str'>`）。
  - **轨迹根因**：`s7` 改完错误文件后（剩余 451K），Builder 试图手写 `SphinxTestApp` 脚本验证，但误传标准库 `pathlib.Path`（Sphinx 4.0 要求 `sphinx.testing.path.path`），连续 12 轮报 `AttributeError: 'PosixPath' object has no attribute 'makedirs'` 直到被 `doom_loop` 熔断（且从未直接跑现成的 `pytest tests/test_domain_py.py`）。

### 案例 7：`sphinx-doc__sphinx-8475`（失败 1 例：`E`；对照成功：`A, B, C, D, F, G`）
- **真相确认：非补丁错误，属于官方容器外网 Flake**：
  - **补丁核对**：`exp1_e_no_parallel` 提交的补丁（`from requests.exceptions import HTTPError, TooManyRedirects` + `except (HTTPError, TooManyRedirects):`）与数据集标准补丁及其余 6 组成功补丁 **100% 字节一致**。
  - **官方测试日志**：`FAIL_TO_PASS`（`test_TooManyRedirects_on_HEAD`）**已通过**；仅 `PASS_TO_PASS` 中 `tests/test_build_linkcheck.py::test_defaults_json` 失败，报错为外链 `http://www.sphinx-doc.org/en/1.7/intro.html` 实时返回 **`502 Server Error: Bad Gateway`**。
  - **统计口径说明**：`E 组` 保留官方原始成绩 **`55.0% (11/20)`**，单列 Flake 修正估计 **`60.0% (12/20)`**（待后续独立复跑确认后再正式采用）。

---

## 4. `TokenBudget` 超额消耗与全链路模型计费覆盖审计

### 4.1 全部 140 次运行的 `TokenBudget` 超额审计（上限 `500,000`）

- **全量一致性核验**：140 次运行共产生 **2,400 次** 主循环 `TraceHook` `llm_call` Span、**2,400 条** SQLite `AssistantMessage`；140/140 的 `SessionInfo.usage.total_tokens` 与 `TraceHook` 汇总值及 `meta.jsonl` **误差为 0**。
- **超额触发统计**：
  - 达到或超过 `500,000` Token 的运行共 **33 次**（32 次终态为 `token_budget_exhausted`，1 次 `exp1_a_baseline / django-11790` 恰好在第 32 步跨线并以 `forced_final` 结束于 `503,039`）。
  - **跨线后主循环额外 LLM 调用次数：`0` 次**（预算拦截逻辑生效，未出现跨线后继续跑多轮主循环的情况）。
  - **单次跨线超额量分布（`total_tokens - 500,000`）**：
    - 最小值：`+820`（`exp1_e / sphinx-8551`, `500,820`）
    - 中位数：`+11,171`（`exp1_b / sphinx-9229`, `511,171`）
    - 均值：`+10,863`
    - 最大值：`+25,635`（`exp1_f / sphinx-9230`, `525,635`，当轮单次 LLM 调用消耗 `27,436`）
  - **超额成因**：当前 [processor.py](file:///e:/学习/Coding%20Agent/app/domain/runtime/processor.py#L140-L148) 仅在调用 LLM 前检查 `self.token_budget.exhausted`（即已消耗 `>= 500,000`），**未做调用前输入 Token 预估（`remaining < estimated_prompt_tokens`）**，因此最后一次跨线调用最高可超额约 1 个上下文窗口（实测最高 `+5.1%`）。

### 4.2 源码级 LLM 调用与计费覆盖盲区审计

递归排查 `app/` 下全部 `llm.complete(` 调用点与 `CodingAgent(` 实例化点，共发现 **2 处真实计费/预算漏口** 和 **1 处需注意的边界**：

| 审计项 | 源码位置 | 现状 | 风险与实验一实测影响 | 第四阶段修复要求 |
| :--- | :--- | :--- | :--- | :--- |
| **漏口 1（高危）：`_force_final_response` 绕过预算与追踪** | `app/domain/runtime/processor.py:680` | 直接调用 `self.llm.complete(...)`，**未调用 `token_budget.record()`、未发 `before_llm/after_llm` Hook、未累加到 `AssistantMessage` 计费** | 实验一 140 次运行中触发了 **18 次 `forced_final`**（占比 12.9%，含 1 次已达 `503,039` 的 `exp1_a/django-11790`），这 18 次收尾 LLM 调用**完全漏计**于 Token 账单与 `TokenBudget` | 必须改为经统一计费入口（若 `token_budget.exhausted` 直接走纯本地 `_fallback_summary`，否则扣减 `TokenBudget` 并上报 `TraceHook`） |
| **漏口 2（高危）：`TaskTool` 子 Agent 未共享父级 `TokenBudget`** | `app/domain/tool/definitions.py:91` | `CodingAgent(subagent_config, ...)` 未透传父级 `token_budget` | 实验一未启用 `task` 工具故未受影响；但实验二接入独立 Verifier 若经此路径将导致父子各占 500K，破坏同预算公平性 | 第四阶段必须在编排层与 `TaskTool` 中强制共享同一 `TokenBudget` 实例，并统一汇总父+子 Trace 的 Token 与 Cost |
| **边界 3（低危/已确认）**：上下文压缩与 Provider 重试 | `app/session_compaction.py` / `app/domain/provider/__init__.py` | `session_compaction.py` 纯规则执行（**0 次 LLM 调用**）；Provider 瞬态 429/5xx 失败不返回 `usage`，最终成功响应的 `usage` 正常入账 | 无漏计 | 维持现有实现；若未来引入 LLM 摘要压缩须接入 `TokenBudget` |

---

## 5. Verifier 可检出性分析与第四阶段设计建议

结合 14 份失败案例与首版补丁预算分布，得出以下 **5 条直接落地的第四阶段架构建议**：

1. **采用“多条件受控触发”并严格限次（单题最多主动审查 1 次、反馈修复 1 次）**
   - 如果只在 Builder 返回 `mode == "final"` 时调用 Verifier，13 份真实错误补丁（来自 6 道唯一题目）中仅能覆盖 **3 例**；
   - 建议采用以下 5 项统一触发条件（共享同一 Verifier，每题最多主动审查 1 次、定向修复 1 次防止验证循环）：
     1. **正常提交**：Builder 准备结束且存在非空 diff；
     2. **调试停滞**：修改后连续 6 轮 `bash` 且缺乏有效进展；
     3. **连续盲改**：连续 6 个编辑步骤未执行验证（覆盖 `django-12774 (G)` 类连续盲改）；
     4. **预算预留**：预计下一次调用后剩余不足 `100K` Token；
     5. **步数预留**：剩余可执行步数接近修复所需下限。

2. **固化 Verifier 5 项硬检查清单与失败证据保留（Failure Evidence Preservation）**
   - **需求一致性**：逐字对照原始 Issue 中的期望输出示例（如 `sphinx-10435` 的 LaTeX `%` 换行符）与实际运行结果；
   - **独立边界测试**：专门构造 Builder 易遗漏的负向/独立对象输入（如 `django-12774` 多字段联合约束、`sphinx-10466` 独立实例化不同 `uid` 对象）；
   - **回归验证**：优先运行仓库既有测试套件（`./tests/runtests.py` / `pytest`），禁止对测试命令做掩盖退出码的 `| tail` / `| head` 管道截断；
   - **历史失败证据复核（核心亮点）**：系统自动保存曾经失败的有效断言（如 `sphinx-10466 (F)` 第 7 步），新测试通过不能直接覆盖历史失败证据；代码修改后强制重跑原始失败用例，并由独立 Verifier 判别原始测试是否合理（防止弱化测试，也避免将错误测试永久固化）；
   - **修复完整性**：核查跨文件/跨模块协同遗漏（如 `sphinx-8551` 的 `docfields -> domain` 上下文传播）。
   - Verifier 坚持独立上下文与只读隔离（宿主机侧生成 diff 注入，禁止修改业务代码、禁止访问官方隐藏测试与标准答案）。

3. **统一结构化 Verifier 裁决与离线四指标落盘**
   - 强制 Verifier 输出结构化 JSON：`verdict`（`PASS` / `FAIL` / `UNCERTAIN`）、`failure_type`（`missing_edge_case` / `spec_mismatch` / `regression` / `incomplete_fix` / `runtime_crash` / `wrong_localization`）、`evidence`、`failed_test`、`suggestion`；
   - **无证据不 `FAIL`**：仅当 Verifier 提供了可复现失败命令/断言或明确的源码行级规格冲突时才打回 Builder 修复，降低误拒率（避免误杀正确补丁）；
   - **离线评测快照**：在进入 Verifier 前自动落盘 `candidate_r1.diff`（候选补丁快照），配合 Verifier 的 `verdict` 与最终 `final.diff` 一起离线跑 WSL2 隐藏测试，精确算出**错误检出率、误拒率、修复转化率、净增益** 4 项指标。

4. **预算硬约束升级（保障实验二 V1～V4 绝对同预算公平）**
   - 修复 `_force_final_response` 漏计与 `TaskTool` / Verifier 共享 `TokenBudget`；
   - 在调用 LLM 前增加预估检查（`remaining < preflight_estimated_tokens` 时提前软停，将超额幅度从最高 `+25.6K` 收敛到接近 `0`）；
   - 实验二 `V1`（原始 V4）、`V2`（V4 + 主 Agent 自我反思）、`V3`（V4 + 独立 Verifier 仅判不修/记录风险）、`V4`（V4 + 独立 Verifier + 反馈修复）共享同一 `max_total_tokens = 500,000` 池（包含 Builder、反思、Verifier 及反馈修复全部调用）。

5. **外部网络 Flake 防护（针对 `sphinx-8475` 类用例）**
   - 在 Mode 1B 容器内（`--network none`），Verifier 与 Builder 编写任何涉及外链的测试必须使用 `unittest.mock` 隔离外网；在离线汇总实验二报表时，对官方容器 `PASS_TO_PASS` 偶发外部 HTTP 502/DNS 错误单独审计标注，不污染 Verifier 检出率/误拒率指标。
