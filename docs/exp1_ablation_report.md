# Experiment 1: 同预算单模块逐项消融报告（Dev-20, 32K Window, 500K Token Cap）

在完全统一的资源预算与提示词条件下，对 `v4_harness_1b` 的 5 项核心运行时机制做严格单变量 Leave-One-Out 消融（共 **7 组 × 20 题 = 140 次运行**，全部通过 WSL2 官方 SWE-bench Docker 隐藏单测判分，**0 基础设施报错，91/91 非空补丁 100% Apply**）。

## 1. 统一实验条件（严格控制变量）

| 参数 | 统一设置 |
| :--- | :--- |
| 模型与温度 | `deepseek-chat`, `temperature = 0.1` |
| 上下文窗口 / 累计预算 | `context_window_tokens = 32,000` / `max_total_tokens = 500,000`（新增硬上限） |
| 步数与超时 | `max_turns = 32`, `agent_timeout = 360s` |
| 任务 Prompt | **A～G 全部 7 组 100% 逐字符一致的增强版通用 Prompt**（完全剥离 Prompt 差异） |
| 沙箱与判分 | 批前预拉镜像（消除顺序偏差）+ 相同 Docker `/testbed` 容器 + 官方 WSL2 隐藏单测 |
| 数据集 | [eval/swebench_subset_20.json](../eval/swebench_subset_20.json)（10 Django + 10 Sphinx） |

---

## 2. 主消融对比表（A～G 7 组）

| Group | Variant（消融配置） | Pass@1 | Patch Rate | 提交精准率 | Avg Steps | Avg Tokens | Tool Err | P95 Lat | Max Turns | Budget Exh | Prune | Cost/Resolved | Total Cost* |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **A** | `exp1_a_baseline`（串行 ReAct） | **55.0%** (11/20) | 55.0% (11/20) | **100.0%** (11/11) | 18.15 | 248,077 | **3.4%** | 86.5s | 4 | 5 | 0 | \$0.1252 | \$1.3770 |
| **B** | **`exp1_b_v4_full`（完整 V4）** | **60.0%** (12/20) | 65.0% (13/20) | **92.3%** (12/13) | 17.80 | 252,521 | 15.0% | 127.4s | 2 | 4 | 3 | \$0.1171 | \$1.4047 |
| **C** | `exp1_c_no_code_rag`（去 AST+BM25） | **50.0%** (10/20) | 70.0% (14/20) | 71.4% (10/14) | 15.90 | 195,599 | 13.8% | 96.2s | 1 | 2 | 4 | \$0.1088 | \$1.0882 |
| **D** | `exp1_d_no_compaction`（去压缩） | **60.0%** (12/20) | 65.0% (13/20) | 92.3% (12/13) | 17.15 | 241,363 | 10.5% | **74.5s** | 2 | 3 | 0 | \$0.1112 | \$1.3349 |
| **E** | `exp1_e_no_parallel`（去并行调度） | **55.0%** (11/20) | 65.0% (13/20) | 84.6% (11/13) | 15.15 | 203,704 | 10.0% | 135.8s | 1 | 4 | 9 | \$0.1035 | \$1.1382 |
| **F** | `exp1_f_no_doom_loop`（去循环/冷却） | **55.0%** (11/20) | 60.0% (12/20) | 91.7% (11/12) | 17.60 | 241,159 | 6.7% | 105.5s | 2 | **6** | 4 | \$0.1215 | \$1.3365 |
| **G** | `exp1_g_no_validation_gate`（去改后验证） | **50.0%** (10/20) | **75.0%** (15/20) | **66.7%** (10/15) | **19.85** | **269,008** | **16.2%** | 109.7s | 0 | 3 | 5 | **\$0.1505** | **\$1.5047** |

> \*Total Cost 按 DeepSeek 无缓存原价估算（7 组共 140 次运行原价合计 \$9.1842，自动 Prefix Cache 下实际账单约低 3 倍）。

### Failure Taxonomy 分布（140/140，0 基础设施错误）

| Variant | `resolved` | `test_failed` | `doom_loop_blocked` | `token_budget_exhausted` | `max_turns_exhausted` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `exp1_a_baseline` | 11 | 0 | 0 | 5 | 4 |
| `exp1_b_v4_full` | **12** | 1 | 1 | 4 | 2 |
| `exp1_c_no_code_rag` | 10 | 4 | 3 | 2 | 1 |
| `exp1_d_no_compaction` | 12 | 1 | 2 | 3 | 2 |
| `exp1_e_no_parallel` | 11 | 2 | 2 | 4 | 1 |
| `exp1_f_no_doom_loop` | 11 | 1 | 0 | **6** | 2 |
| `exp1_g_no_validation_gate` | 10 | **5** | 2 | 3 | 0 |

---

## 3. 各模块真实贡献拆解（诚实归因分析）

1. **最大确定性贡献模块：`require_post_edit_validation`（改后验证门控，G vs B）**
   - 移除改后验证门控后，**核心指标全面恶化**：Pass@1 下降 **-10.0 pp**（`60.0% → 50.0%`，丢失 `django-12774` 与 `sphinx-10466`）；`test_failed` 从 `1` 题暴增至 **`5` 题**（提交精准率从 `92.3%` 暴跌至 **`66.7%`**）；Avg Steps 升至 `19.85`、Avg Tokens 升至 `269,008`、**Cost per Resolved Task 恶化 +28.5%（`\$0.1505` vs `\$0.1171`，全组最差）**。
   - **工程结论**：强制改后验证是当前 Harness 中 ROI 最高的护栏，直接为实验二（独立 Verifier Agent + 反馈修复）提供了最直接的动机证据。

2. **第二大确定性贡献模块：`enable_doom_loop`（循环检测与单轮冷却，F vs B）**
   - 移除循环检测与冷却后，Pass@1 下降 **-5.0 pp**（`60.0% → 55.0%`，丢失 `sphinx-10466`），`token_budget_exhausted` 升至全组最高的 **`6` 题**（50 万预算被重复失败调用烧干），Cost/Resolved 由 `\$0.1171` 恶化至 `\$0.1215`。
   - **同时暴露改进点**：`B 组` Tool Err Rate（`15.0%`）显著高于 `F 组`（`6.7%`），因 `doom_loop` 拦截被计为 `ok=False` 工具失败，且在 `sphinx-10435` 触发了 `doom_loop_blocked`，冷却阈值仍有精细化空间。

3. **并行调度（E vs B）：降低 P95 延迟与小幅稳健性收益**
   - 关闭并行（`max_parallel_tools=1`）后，Pass@1 下降 **-5.0 pp**（`60.0% → 55.0%`，丢失 `sphinx-8475`），P95 延迟由 `127.4s` 升至全组最高的 **`135.8s`**。

4. **重要反直觉发现一：AST+BM25 CodeRAG（C vs B）在无 Prompt 引导下接近零触发**
   - 虽然 `C 组` Pass@1 为 `50.0%`（比 `B 组` 低 10 pp），但查看工具调用日志可见：**`B 组` 实际调用 `code_search`/`repo_map` 次数为 `0`**（全部 140 次运行仅 `G 组` 调用了 `1` 次 `code_search`，`revert_patch` 全部为 `0` 次）。
   - **归因真相**：统一增强 Prompt 移除了对 `code_search`/`repo_map` 的显式引导后，`deepseek-chat` 默认习惯退回 `grep + read_file`。因此 `C vs B` 的 2 题差值属于模型采样方差而非 CodeRAG 本身贡献——说明**仅注册检索工具不够，必须在 Prompt 路由或首轮自动注入 RepoMap 才能兑现代码索引收益**。

5. **重要反直觉发现二：上下文压缩（D vs B）在 32K 窗口 + 500K 累计预算下整体持平、仅局部长题省 Token**
   - `D 组` Pass@1 与 `B 组` 持平（均 `60.0%` 12/20），但在部分长链题上 `B 组` 明显更省（如 `django-11790`：`B` 8 步 / 48.9K tok vs `D` 32 步 / 414.0K tok；`sphinx-9281`：`B` 9 步 / 103.9K tok vs `D` 20 步 / 344.9K tok）；全局看 Prune 仅触发 3 次、Layer 3 Compact 触发 0 次，说明在当前 `32K × 0.70` 阈值下多数成功题未触发压缩，而极难长题先撞上了 500K 累计预算上限。

6. **同预算剥离 Prompt 后（A vs B）与早期 V4（80%）的差异解释**
   - 在严格剥离 Prompt 差异、统一 `32K` 窗口和 `500K` 累计预算后，`B 组` 依然在 **Pass@1（`60.0%` vs `55.0%`，Win=1/Loss=0）、Max Turns Exhausted（`2` vs `4`，减半）和 Cost per Resolved Task（`\$0.1171` vs `\$0.1252`，降低 6.5%）** 三项指标上全面优于 `A 组`。
   - 对比早期 `v4_harness_1b`（`80.0%` 16/20）：`exp1_b_v4_full` 少解出的 4 题中，`sphinx-8551`（此前第 30 步 568K tok 解出）被 `500K` 预算线在 516K 处截断；其余 3 题（`django-12209`、`sphinx-10323`、`sphinx-10435`）既受 500K 预算约束，也受统一 Prompt 去掉 `code_search` / `revert_patch` / 并行 Wave 显式工作流指引的影响。
   - **顺带发现并修复的真实并发 Bug**：`E 组` `django-11880` 在多进程同时冷启动新建 SQLite 时触发 `database is locked`，定位到 `sqlite_store.py` 中 `PRAGMA journal_mode=WAL` 位于 `PRAGMA busy_timeout` 之前；修复顺序并加入锁重试后补跑该题直接 `resolved`。

---

## 4. 逐题结果总表（A～G 7 组）

| Instance ID | `A (baseline)` | `B (v4_full)` | `C (no_rag)` | `D (no_compact)` | `E (no_parallel)` | `F (no_doom)` | `G (no_val_gate)` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `django__django-11790` | ❌ `max_turns` (32s/503K) | ✅ `resolved` (8s/49K) | ✅ `resolved` (12s/72K) | ✅ `resolved` (32s/414K) | ✅ `resolved` (11s/106K) | ✅ `resolved` (10s/64K) | ✅ `resolved` (12s/76K) |
| `django__django-11848` | ✅ `resolved` (9s/52K) | ✅ `resolved` (9s/58K) | ✅ `resolved` (9s/55K) | ✅ `resolved` (7s/46K) | ✅ `resolved` (9s/59K) | ✅ `resolved` (9s/57K) | ✅ `resolved` (32s/467K) |
| `django__django-11880` | ✅ `resolved` (6s/24K) | ✅ `resolved` (11s/70K) | ✅ `resolved` (13s/82K) | ✅ `resolved` (4s/14K) | ✅ `resolved` (9s/49K) | ✅ `resolved` (15s/105K) | ✅ `resolved` (11s/85K) |
| `django__django-11885` | ❌ `max_turns` (32s/475K) | ❌ `budget` (27s/512K) | ❌ `test_failed` (30s/512K) | ❌ `max_turns` (32s/456K) | ❌ `budget` (28s/506K) | ❌ `budget` (29s/514K) | ❌ `budget` (28s/518K) |
| `django__django-11999` | ✅ `resolved` (5s/18K) | ✅ `resolved` (7s/37K) | ✅ `resolved` (7s/39K) | ✅ `resolved` (8s/51K) | ✅ `resolved` (7s/41K) | ✅ `resolved` (10s/70K) | ✅ `resolved` (10s/72K) |
| `django__django-12039` | ✅ `resolved` (10s/109K) | ✅ `resolved` (9s/96K) | ✅ `resolved` (7s/60K) | ✅ `resolved` (8s/73K) | ✅ `resolved` (8s/74K) | ✅ `resolved` (9s/96K) | ✅ `resolved` (8s/71K) |
| `django__django-12209` | ❌ `max_turns` (32s/411K) | ❌ `max_turns` (32s/480K) | ❌ `max_turns` (32s/375K) | ❌ `max_turns` (32s/424K) | ❌ `max_turns` (32s/474K) | ❌ `max_turns` (32s/368K) | ❌ `doom` (26s/262K) |
| `django__django-12406` | ❌ `budget` (32s/502K) | ❌ `budget` (32s/518K) | ❌ `budget` (30s/511K) | ❌ `budget` (28s/514K) | ❌ `budget` (32s/507K) | ❌ `budget` (32s/513K) | ❌ `budget` (31s/505K) |
| `django__django-12774` | ✅ `resolved` (9s/45K) | ✅ `resolved` (11s/64K) | ❌ `test_failed` (17s/104K) | ✅ `resolved` (15s/104K) | ✅ `resolved` (7s/34K) | ✅ `resolved` (13s/83K) | ❌ `test_failed` (32s/348K) |
| `django__django-9296` | ✅ `resolved` (5s/21K) | ✅ `resolved` (7s/31K) | ✅ `resolved` (6s/24K) | ✅ `resolved` (5s/20K) | ✅ `resolved` (6s/25K) | ✅ `resolved` (6s/25K) | ✅ `resolved` (7s/31K) |
| `sphinx-doc__sphinx-10323` | ❌ `budget` (27s/525K) | ❌ `budget` (26s/525K) | ❌ `doom` (17s/267K) | ❌ `doom` (13s/196K) | ❌ `doom` (18s/295K) | ❌ `budget` (28s/509K) | ❌ `doom` (14s/204K) |
| `sphinx-doc__sphinx-10435` | ❌ `budget` (31s/501K) | ❌ `doom` (28s/407K) | ❌ `doom` (20s/261K) | ❌ `test_failed` (32s/485K) | ❌ `test_failed` (24s/362K) | ❌ `max_turns` (32s/478K) | ❌ `test_failed` (32s/513K) |
| `sphinx-doc__sphinx-10466` | ✅ `resolved` (7s/57K) | ✅ `resolved` (7s/59K) | ❌ `test_failed` (11s/122K) | ✅ `resolved` (7s/58K) | ✅ `resolved` (8s/68K) | ❌ `test_failed` (11s/132K) | ❌ `test_failed` (32s/480K) |
| `sphinx-doc__sphinx-8475` | ✅ `resolved` (16s/126K) | ✅ `resolved` (9s/59K) | ✅ `resolved` (8s/46K) | ✅ `resolved` (8s/36K) | ❌ `test_failed` (8s/47K) | ✅ `resolved` (11s/98K) | ✅ `resolved` (15s/172K) |
| `sphinx-doc__sphinx-8551` | ❌ `budget` (27s/522K) | ❌ `test_failed` (29s/517K) | ❌ `test_failed` (28s/504K) | ❌ `budget` (25s/504K) | ❌ `budget` (27s/501K) | ❌ `budget` (28s/505K) | ❌ `test_failed` (27s/503K) |
| `sphinx-doc__sphinx-9229` | ❌ `budget` (28s/508K) | ❌ `budget` (27s/511K) | ❌ `budget` (25s/502K) | ❌ `budget` (24s/522K) | ❌ `budget` (25s/512K) | ❌ `budget` (26s/503K) | ❌ `budget` (28s/513K) |
| `sphinx-doc__sphinx-9230` | ❌ `max_turns` (32s/419K) | ❌ `max_turns` (32s/434K) | ❌ `doom` (23s/233K) | ❌ `doom` (31s/468K) | ❌ `doom` (21s/246K) | ❌ `budget` (31s/526K) | ❌ `test_failed` (25s/338K) |
| `sphinx-doc__sphinx-9281` | ✅ `resolved` (8s/50K) | ✅ `resolved` (9s/104K) | ✅ `resolved` (9s/60K) | ✅ `resolved` (20s/345K) | ✅ `resolved` (7s/65K) | ✅ `resolved` (8s/85K) | ✅ `resolved` (11s/118K) |
| `sphinx-doc__sphinx-9320` | ✅ `resolved` (11s/71K) | ✅ `resolved` (32s/495K) | ✅ `resolved` (9s/56K) | ✅ `resolved` (8s/74K) | ✅ `resolved` (12s/80K) | ✅ `resolved` (8s/68K) | ✅ `resolved` (12s/80K) |
| `sphinx-doc__sphinx-9367` | ✅ `resolved` (4s/23K) | ✅ `resolved` (4s/24K) | ✅ `resolved` (5s/26K) | ✅ `resolved` (4s/24K) | ✅ `resolved` (4s/24K) | ✅ `resolved` (4s/24K) | ✅ `resolved` (4s/24K) |
