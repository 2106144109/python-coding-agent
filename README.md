# Python Coding Agent & Agent Harness

[![CI](https://github.com/2106144109/python-coding-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/2106144109/python-coding-agent/actions/workflows/ci.yml)

受 `opencode` / Claude Code 启发构建的**生产级 Coding Agent 运行时与评测 Harness**（Python 3.11+）。围绕 **可控编排、安全沙箱、上下文工程、全链路可观测与自动化评测闭环** 五大工程维度设计。

---

## 系统架构

```mermaid
flowchart TD
    Entry["CLI / TUI / FastAPI + SSE + PTY"] --> Loop["SessionProcessor (5-Stage Evidence Gating)"]
    Loop --> Wave["Wave Scheduler (Read-Parallel / Write-Barrier)"]
    Loop --> Hooks["RuntimeHook Layer (ContextBudgetHook + TraceHook)"]
    Loop --> Doom["3-Class DoomLoopDetector (Exact / Oscillation / Error Streak)"]
    Loop --> Multi["Multi-Agent (build / explore / verifier + ProjectMemory)"]

    Wave --> Reg["ToolRegistry + Permission Guard"]
    Reg --> Index["AST Repo Map + BM25 Hybrid Code Search"]
    Reg --> Patch["Patch Pipeline (SHA-256 Optimistic Lock + revert_patch)"]
    Reg --> MCP["Real Repo-Tools MCP Server (Stdio Content-Length JSON-RPC)"]
    Reg --> Sandbox["Docker 6-Layer Hardened Sandbox / Host Executor"]

    Loop --> Store["Dual Storage Backend (SQLite WAL / JSON)"]
    Loop --> LLM["LLMClient (Exponential Backoff Retry + Model Fallback)"]
    Harness["Eval Harness (Concurrent Runner + Failure Taxonomy)"] --> Loop
```

---

## 五大核心工程亮点

### 1. Agent 编排与运行时（Runtime & Multi-Agent）
- **5 阶段 Evidence Gating 状态机**：`localize -> propose_patch -> apply_patch -> validate -> done`，未收集足够定位证据阻止写入，修改代码后经 `Validation Gate` 强制验证才能收口。
- **多工具并行波次调度（Wave Scheduler）**：按工具 `concurrency_safe` 保守声明切分执行波次——连续只读工具并发执行（`ThreadPoolExecutor` 保序回收 + `observed_files` 锁与并集合并防 Lost Update），写/状态工具作为串行屏障；短路时严格维持 1:1 `tool_call_id` 协议不变式。
- **可插拔 `RuntimeHook` 层 & 3 类 `DoomLoopDetector`**：8 个生命周期切点彻底解耦主循环与外围插件；死循环检测覆盖 `A->A->A` 重复、`A->B->A->B` 周期振荡与同工具连续报错，支持根据 `confirm_policy` 与 `sys.stdin.isatty()` 自动切换交互式 `ask` 与无头 `deny` 降级。
- **可控消融特性开关**（`app/config.py` / `app/domain/tool/registry.py`）：支持 `strict_visible_tools`、`disabled_tools`（Schema 隐藏 + `execute()` 硬拦截双隔离）、`enable_evidence_gating`、`enable_context_compaction` 与 `max_parallel_tools`，便于无偏差评测各模块真实收益。
- **Multi-Agent 分工与长期记忆**：`build`（主控）+ `explore`（只读定位）+ `verifier`（独立 diff/测试审查），子 Agent 发现单调回流父 `EvidenceState` 但不越权推进写阶段；内置跨 Session `ProjectMemory`。

### 2. MCP 与安全护栏
- **Docker 6 层安全沙箱**（`app/domain/sandbox/`）：`--network none`、`--memory/--cpus`、`--pids-limit`（防 Fork 炸弹）、`--cap-drop ALL --security-opt no-new-privileges`、`--read-only` + 受限 `/tmp`，超时自动 `docker rm -f`，默认 Fail-Closed 不静默降级宿主机。
- **Patch SHA-256 乐观锁与安全回滚**：`preview_patch` 绑定文件 SHA-256 指纹，`apply_patch` 写前防并发脏写并留存快照，验证失败时支持 `revert_patch` 校验后无损回滚；所有文件写入按原文件主导换行符写回（`_write_text_preserving_eol`），跨平台保持干净 `git diff`。
- **真实 Repo-Tools MCP Server**（`mcp_servers/repo_tools.py`）：标准 Content-Length JSON-RPC 2.0 stdio 服务，暴露 `git_status` / `git_diff` / `git_log` / `run_unittest`（防路径穿越 + `shell=False` 防注入）。

### 3. 上下文工程与代码 RAG（Context Engineering）
- **AST Repo Map + BM25 Hybrid 代码检索**（`app/domain/code_index/`）：Python AST 按类/函数/方法语义切片，代码专用驼峰/下划线分词，`BM25 + AST符号名 + 路径` 三路混合重排，配合分页 `read_file(start_line, end_line)` 精准定位；遍历按源码目录优先于 `tests/` 排序、`os.walk` 目录剪枝（`max_files=1200`）并内置基于 `(文件数, max_mtime_ns)` 指纹的进程内 LRU 缓存。
- **三层渐进式非破坏性上下文压缩**（`app/session_compaction.py`）：
  - **Layer 1**：单条超长输出按 60% 头 + 40% 尾截断落盘（保留结尾 Traceback）。
  - **Layer 2**：`ContextBudgetHook` 命中 70% 水位时倒序扫描剪枝旧工具输出（保护近期窗口 + KV-Cache 滞后阈值 + 原始日志不删）。
  - **Layer 3**：剪枝后仍超 85% 水位时插入非破坏性 `CompactionPart` 锚点，保留原始目标、权威 `EvidenceState`、改动文件与失败尝试记录，并支持多次压缩增量合并。

### 4. 可观测性与自动化评测 Harness
- **全链路 `TraceHook`**（`app/domain/observability/`）：通过 `RuntimeHook` 记录 `run / llm_call / tool_call / error` Span，支持本地 JSONL 零依赖落盘与可选 LangFuse 导出（异常隔离，不影响主循环）。
- **自动化评测与 SWE-bench 消融 Harness**（`eval/` & `scripts/`）：
  - 内置独立隐藏单测评测集（`eval/runner.py`），支持多变体并发消融与自动 Failure Taxonomy 失败归因；
  - 集成 **SWE-bench Verified-mini** 批量预测与分批 Docker 判分管线（共享 bare mirror 缓存、`--resume` 断点续跑、进程树级联超时回收、`TraceHook` 联合报表 `eval/swebench_report.py`）；CI 接入离线 Harness 冒烟门禁。

### 5. 后端存储与容错底座
- **SQLite WAL 持久化**（`app/domain/session/sqlite_store.py`）：`journal_mode=WAL` + `busy_timeout` 实现读写并发无阻塞、$O(1)$ 原子消息追加及按 `evidence_phase / mode` 索引查询。
- **Provider 容错降级**（`app/domain/provider/`）：区分瞬态（429/5xx/超时）与不可重试异常（401/上下文溢出），指数退避 + Jitter 重试并支持 `fallback_models` 自动降级。

---

## SWE-bench Verified-mini 真实模型消融评测（`n=20 × 4`，共 80 次 Run）

在 `MariusHobbhahn/swe-bench-verified-mini` 上使用固定随机种子（`seed=42`）分层抽取 **`20` 题**（`10 django/django@3.1` + `10 sphinx-doc/sphinx`，详见 [eval/swebench_subset_20.json](eval/swebench_subset_20.json)），锁定同一模型 **`deepseek-chat`**（`temperature=0.1`、`max_turns=28`、`context_window_tokens=20000`、`compaction_trigger_ratio=0.65`、`storage_backend=sqlite`），通过 WSL2 官方 SWE-bench Docker 隐藏单测判分：

| Variant（消融配置） | 官方原始 Resolved | 去 Flake 审计后* | Patch Rate | Apply Rate | Avg Steps | Avg Tokens | P95 Latency | 估算原价 Cost** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`v3_light_harness`**（去重门控税，保留并行 + 压缩 + RAG） | **65.0%** (13/20) | **70.0%** (14/20) | 85.0% (17/20) | **100%** (17/17) | 11.20 | **93,428** | 45.9s | **\$0.5218** |
| **`v2_full_harness`**（完整 5 阶段重门控） | **60.0%** (12/20) | **60.0%** (12/20) | 75.0% (15/20) | **100%** (15/15) | 16.95 | 168,836 | 81.4s | \$0.9620 |
| **`ablation_no_code_rag`**（仅禁用 `repo_map` / `code_search`） | **45.0%** (9/20) | **50.0%** (10/20) | 75.0% (15/20) | **100%** (15/15) | 17.45 | 170,777 | 51.8s | \$0.9607 |
| **`ablation_bare_baseline`**（串行单循环裸基线） | **70.0%** (14/20) | **75.0%** (15/20) | **90.0%** (18/20) | **100%** (18/18) | **10.80** | 102,994 | **40.7s** | \$0.5737 |

- **\*Flake 审计说明**：`sphinx-doc__sphinx-8475` 上全部 4 组生成了完全一致的 `1072B` 补丁且均通过目标 `FAIL_TO_PASS` 用例 `test_TooManyRedirects_on_HEAD`；`no_code_rag`、`bare_baseline` 与 `v3_light_harness` 在官方容器 `PASS_TO_PASS` 回归阶段分别因 `test_build_linkcheck.py` 实时外连 `google.com` / `www.w3.org` 发生偶发网络错误（`HTTPSConnectionError` / `NameResolutionError`）被官方脚本标为失败，上表同步披露双口径。
- **\*\*费用按无缓存原价估算**（DeepSeek 自动 Prefix Cache 下实际账单约低 3 倍）。

### 关键工程结论
1. **基于消融数据“做减法”（V2 → V3 迭代）**：`v2` 虽然已交卷精准率达 **80.0%（12/15）**，但强制 5 阶段 `Evidence Gating` 在 20 题中多消耗了 83 次串行调用（平均 +6.15 步），在宿主机缺少旧版测试依赖的模式 1A 下无法获得真实测试反馈闭环，导致 5 题耗尽步数未交卷。去掉强制重门控税后的 **`v3_light_harness`** 相对 `v2` 通过率提升 **+5~+10 pp**（`60% → 65%/70%`），平均步数 **-33.9%**、平均 Token **-44.7%**、P95 延迟 **-43.6%**、成本 **-45.8%**，并对比 `ablation_bare_baseline` 以更低平均 Token（**`-9.3%`**）打平通过率（仅差 `django-12774` 1 题采样差异）。
2. **三层压缩确定性省 Token**：`ContextBudgetHook` 在跑满 28 步的长链路任务上效果显著——`django__django-11885` 累计 Token 相比 `bare_baseline` 降低 **`37.0%`（`v2`） / `38.4%`（`v3`）**，`sphinx-doc__sphinx-9229` 降低 **`18.1%`（`v2`） / `14.1%`（`v3`）**。
3. **工具错误尾差定位**：`TraceHook` 审计显示 `v3` 全组 46 次工具失败中 50%（23 次，含 18 次 `doom_loop` 拦截）集中发生在 `sphinx-9230` 单题（`continue_loop_on_deny: true` 下持续重试），剔除该异常单题后其余 19 题工具错误率为 **`11.0%`**。
4. **跨平台工程可靠性**：80 场真实并发运行 **0 卡死、0 孤儿进程、65/65 非空补丁 100.0% 成功 Apply**。

---

## SWE-bench Verified-mini Mode 1B（容器内真单测闭环：完整 `50/50`，共 100 次 Run）

将工具 `bash` 切入官方 SWE-bench Linux 容器 `/testbed`（`conda activate testbed`、`--network none`、`--memory 2g`、`--cpus 2.0`、`--pids-limit 128`、`max_turns=32`），在 **Dev-20 调优集**与**零代码/零调参的 Held-out-30 严格未见泛化集**上完成完整 **50/50** 基准评测，对比具备 **Wave 并行 + AST/BM25 RAG + 3 层压缩 + 后验测试门控 + 单轮工具冷却 + `edit↔revert_patch` 震荡识别** 的 `v4_harness_1b` 与同容器串行 `ablation_bare_baseline_1b`（[完整 50 题三口径报告](docs/swebench_full50_report.md) | [Dev-20 逐题报告](docs/swebench_mode1b_report.md)）：

| Split | Variant（Mode 1B 消融配置） | Resolved (Pass@1) | Patch Rate | Apply Rate | 提交精准率 | Avg Steps | Tool Err Rate | Bash Calls | Prune | Total Cost* |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Dev-20** | **`v4_harness_1b`**（完整 Harness） | **80.0%** (16/20) | **80.0%** (16/20) | **100%** (16/16) | **100%** (16/16, `0 failed`) | **16.40** | **9.6%** | **172** | 3 (`26,619`t) | \$1.1239 |
| Dev-20 | `ablation_bare_baseline_1b`（裸基线） | 55.0% (11/20) | 70.0% (14/20) | 100% (14/14) | 78.6% (11/14, `3 failed`) | 17.65 | 14.5% | 237 | 0 | \$1.0618 |
| **Held-out-30** | **`v4_harness_1b`**（零调参泛化） | **50.0%** (15/30) | **80.0%** (24/30) | **100%** (24/24) | 62.5% (15/24) | 21.60 | **11.1%** | **368** | 5 (`41,223`t) | \$2.4749 |
| Held-out-30 | `ablation_bare_baseline_1b`（裸基线） | 43.3% (13/30) | 56.7% (17/30) | 100% (17/17) | 76.5% (13/17) | 19.60 | 11.7% | 421 | 0 | \$1.9301 |
| **Full-50** | **`v4_harness_1b`（完整 50/50）** | **62.0%** (31/50) | **80.0%** (40/50) | **100%** (40/40) | **77.5%** (31/40) | 19.52 | **10.6%** | **540** | 8 (`67,842`t) | \$3.5988 |
| Full-50 | `ablation_bare_baseline_1b`（完整 50/50） | **48.0%** (24/50) | 62.0% (31/50) | 100% (31/31) | 77.4% (24/31) | 18.82 | 12.8% | 658 | 0 | \$2.9919 |

- **完整 50 题稳定领先（+14.0 pp，Win=9 / Loss=2）**：在全部 50 题（100 次运行、0 基础设施报错、71/71 非空补丁 100% Apply）上，`v4_harness_1b` 整体反超同环境基线 **+14.0 pp（31/50 vs 24/50）**；按仓库拆分，Django 达到 **72.0% vs 64.0%（+8.0 pp）**，Sphinx 达到 **52.0% vs 32.0%（+20.0 pp）**；`max_turns_exhausted` 耗尽率减半以上（**8 题 vs 17 题，-52.9%**），`bash` 调用量减少 **17.9%**（`540` vs `658`），工具错误率由 `12.8%` 降至 **`10.6%`**。
- **Dev-20 调优与 Held-out-30 泛化双验证**：在 Dev-20 上实现 **80.0% vs 55.0%（Win=5 / Loss=0，`test_failed=0`）**；迁移至完全未见且 Sphinx 难度骤增（基线由 50% 降至 20.0%）的 Held-out-30 上，零改动下仍保持 **+6.7 pp（50.0% vs 43.3%，Win=4 / Loss=2）** 及高难 Sphinx 子集 **+13.3 pp（33.3% vs 20.0%）** 的稳定优势。
- **数据驱动的 6 项工程闭环**：① 预算阈值由 `20K×0.65` 调至 `32K×0.70` 消除早剪失忆；② 修复 `WorkspaceGuard` `"rm "`/`"del "` 子串误杀 `"form "`/`"model "`；③ 豁免 `bash` 的 `error_streak` 封锁并发起单轮 `cooldown_tools`（`sphinx-10323` 在 `seq=11` 被冷却后 `seq=12` 切回 `edit` 并在第 14 步 AC）；④ 检测跨 `patch_id` 的 `edit↔revert_patch` 震荡（`django-12209` `seq=8` 截断空转并在第 29 步 AC）；⑤ 识别管道屏蔽测试报错及强制 `assert` 验证门控（`django-12774` 在 `seq=11` 被拦截补齐边界断言并 AC）；⑥ 在 `swebench_run_mode1b.py` 新增**批前镜像预拉（Pre-Pull）**消除冷拉超时造成的评估顺序偏差。

### 同预算单模块逐项消融（Exp 1：统一 32K 窗口 / 500K 累计预算 / 相同 Prompt，`Dev-20 × 7` 共 140 次 Run）

在完全剥离 Prompt 差异并强制单题 `500K` 累计 Token 硬上限后，对 5 项核心机制做逐项 Leave-One-Out 消融（[完整实验一归因报告](docs/exp1_ablation_report.md)）：

| Group | Variant | Pass@1 | 提交精准率 | Avg Tokens | P95 Lat | Max Turns | Budget Exh | Cost/Resolved |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **A** | `exp1_a_baseline`（串行 ReAct） | 55.0% (11/20) | 100.0% | 248,077 | 86.5s | 4 | 5 | \$0.1252 |
| **B** | **`exp1_b_v4_full`（完整 V4）** | **60.0%** (12/20) | **92.3%** | 252,521 | 127.4s | **2** | 4 | **\$0.1171** |
| **C** | `exp1_c_no_code_rag`（去 AST+BM25） | 50.0% (10/20) | 71.4% | 195,599 | 96.2s | 1 | 2 | \$0.1088 |
| **D** | `exp1_d_no_compaction`（去压缩） | 60.0% (12/20) | 92.3% | 241,363 | 74.5s | 2 | 3 | \$0.1112 |
| **E** | `exp1_e_no_parallel`（去并行调度） | 55.0% (11/20) | 84.6% | 203,704 | 135.8s | 1 | 4 | \$0.1035 |
| **F** | `exp1_f_no_doom_loop`（去循环/冷却） | 55.0% (11/20) | 91.7% | 241,159 | 105.5s | 2 | **6** | \$0.1215 |
| **G** | `exp1_g_no_validation_gate`（去改后验证） | 50.0% (10/20) | **66.7%** | **269,008** | 109.7s | 0 | 3 | **\$0.1505** |

- **核心归因**：① **改后验证门控（G）**是确定性最高的核心收益模块（移除后 Pass@1 `-10 pp`、`test_failed` 由 1 暴增至 5、单题解题成本暴涨 `+28.5%`）；② **循环检测与冷却（F）**有效防止失控烧干预算（移除后 Pass@1 `-5 pp`、`token_budget_exhausted` 达全组最高 6 题）；③ 剥离 Prompt 对 `code_search` 的显式引导后，模型实际调用 `code_search` 为 `0` 次，揭示了“仅挂检索工具不够、需结合显式工作流路由”的真实工程结论。

### 固定推理预算下的独立 Verifier、失败证据保留与三态安全回滚（Exp 2 + Phase 6/7）

在实验一基础上补齐 **统一预算池与原子调用前预留**（`TokenBudget` + `BudgetReservation`，覆盖 `primary / subagent:verifier / repair / forced_final` 全角色）、**候选补丁版本快照与失败证据保留（Failure Evidence Preservation）**、**独立只读 Verifier（隔离上下文 + 隔离工作区 + 5 类受控触发）** 与 **三态安全回滚门控**，并在相同 `500K` Token / `40` 步上限下完成对照评测：

- **Exp 2 完整基准（140 次 Run，0 基础设施报错）**：
  - **Dev-20（`V1～V4 × 20 = 80` 次，[报告](docs/exp2_dev20_report.md)）**：`V1=60.0% (12/20)`、`V2=60.0% (12/20)`、`V3=55.0% (11/20, EDR 100% 3/3, FRR 0% 0/11)`、`V4=60.0% (12/20, 2 次回滚, 0 退化)`。
  - **Held-out-30 严格未见盲测（`V1/V4 × 30 = 60` 次，[报告](docs/exp2_heldout30_report.md)）**：`V1 = V4 = 46.7% (14/30)`；`V4` 工具错误率由 `15.7%` 降至 **`11.7%`**、`max_turns_exhausted` 由 `3` 降至 **`1`**；独立 Verifier 全 43 次调用 **`EDR = 85.7% (6/7)`**（Held-out-30 为 **`100.0% 3/3`**）、**`FRR = 13.9% (5/36)`**，**全量 140 次运行实现严格 `0` 退化**，预算峰值超额由 `+25,635`（`+5.1%`）压降至 `+2,083`（`+0.4%`，**>12× 收敛**）。
  - **第三阶段离线失败归因**（[报告](docs/exp3_failure_analysis.md)）：定位 `sphinx-10466` 弱化自测现象并驱动设计“失败证据保留”机制。
- **Phase 6 三态安全回滚优化**（[报告](docs/exp6_rollback_improvement.md)）：针对 Held-out-30 上 `RCR = 0% (0/3)` 暴露的回滚误判，落地四分类（`core_defect_repro` / `regression_suite` / `exploratory_probe` / `env_or_invalid_command`）、三态决策（`ACCEPT` / `REJECT` / `UNCERTAIN`）、引号感知输出管道剥离（修复 `| grep` 反转与 `expected failures=1` 子串误判）、`changed_files` traceback/模块硬护栏、`extract_failure_summary` 关键行保留以及 Verifier `observed_passing_suites` 交接；完成 9 例历史修复离线回放及 `django-12193` `v2` 官方隐藏测试独立核验。
- **Phase 7 提示词加固与 6 题受控复测**（[报告](docs/exp7_phase7_verify6_report.md)）：在 Verifier 提示词中增加 `Spec-Change vs. Regression` 与 `Root-Cause vs. Caller Workaround` 规则，并将 `observed_passing_suites` 提前注入修复提示词；在 Held-out-30 此前触发 `FAIL`/修复的 6 题上实测取得 **`4/6 (66.7%)`** Pass@1（较 Phase 5 同 6 题 `3/6` 提升，**`0` 退化**，2 例 `FAIL` 均经三态门控 `UNCERTAIN` 安全保留原通过补丁，花费 \$0.4829；本轮 `0/0 TP` 尚未形成正向 RCR 样本）。

---

## 快速开始

```powershell
# 1. 安装依赖
pip install -e .
Copy-Item .env.example .env
Copy-Item coding-agent.json.example coding-agent.json

# 2. 运行 CLI / 交互对话 / 本地 HTTP+SSE 服务
coding-agent run --mode build "Locate and fix the pagination bug."
coding-agent run --mode plan "Review the repository architecture."
coding-agent chat --session my-chat
coding-agent serve --host 127.0.0.1 --port 8000
```

## 验证与评测

```powershell
# 全量单元测试（147 单测）
python -m unittest discover -s tests -v

# Provider-free E2E 回归
python scripts/run_e2e_regression.py

# 自动化评测 Harness（离线验证 / 真实模型消融实验）
python eval/runner.py --mode mock
python eval/runner.py --mode live --variants baseline v2_full_harness --workers 3

# SWE-bench Verified-mini Mode 1A & Mode 1B 批量预测与 WSL2 Docker 判分报表
python scripts/swebench_make_predictions.py --offline --config eval/swebench_configs/v3_light_harness.json --instance-list-file eval/swebench_subset_20.json --model-name v3_light_harness --out eval/results/swebench/phase1_n20/v3_light_harness.predictions.jsonl --workers 4 --resume
python scripts/swebench_run_mode1b.py --instance-list-file eval/swebench_subset_20.json --out-dir eval/results/swebench/mode1b_n20_v3 --variants v4_harness_1b ablation_bare_baseline_1b --batch-size 5 --workers 3 --grade-workers 2
python eval/swebench_report.py --run-dir eval/results/swebench/phase1_n20 --variants v3_light_harness v2_full_harness ablation_no_code_rag ablation_bare_baseline
```
