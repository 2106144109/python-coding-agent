# SWE-bench Mode 1B (Docker Testbed Sandbox) Ablation Report (n=20)

## 1. 主消融对比表（Main Ablation Comparison）

| Variant | Resolved (Pass@1) | Patch Rate | Apply Rate | Avg Steps | Avg Tokens | Tool Err Rate | P95 Latency | CodeRAG Calls | Prune/Compact | Total Cost ($) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `v4_harness_1b` | **80.0%** (16/20) | 80.0% (16/20) | 100.0% (16/16) | 16.40 | 200466 | 9.6% | 145.5s | 5 | 3/0 | $1.1239 |
| `ablation_bare_baseline_1b` | **55.0%** (11/20) | 70.0% (14/20) | 100.0% (14/14) | 17.65 | 191862 | 14.5% | 117.3s | 0 | 0/0 | $1.0618 |

## 2. Failure Taxonomy 失败归因分布

| Variant | `resolved` | `test_failed` | `doom_loop_blocked` | `max_turns_exhausted` |
| :--- | :---: | :---: | :---: | :---: |
| `v4_harness_1b` | 16 | 0 | 1 | 3 |
| `ablation_bare_baseline_1b` | 11 | 3 | 0 | 6 |

## 3. 工具调用分布（验证消融开关隔离）

- **`v4_harness_1b`**: `bash`=172, `read_file`=87, `grep`=59, `edit`=28, `code_search`=5, `revert_patch`=2, `glob`=1, `multiedit`=1
- **`ablation_bare_baseline_1b`**: `bash`=237, `read_file`=68, `grep`=34, `edit`=17, `glob`=1, `multiedit`=1

## 4. 逐题结果与 Win/Loss 差异矩阵

- **`v4_harness_1b` vs `ablation_bare_baseline_1b`**: Win=5 (`django__django-11790`, `django__django-12209`, `sphinx-doc__sphinx-10323`, `sphinx-doc__sphinx-10435`, `sphinx-doc__sphinx-8551`) | Loss=0 (none)

| Instance ID | `v4_harness_1b` | `ablation_bare_baseline_1b` |
| :--- | :---: | :---: |
| `django__django-11790` | ✅ `resolved` (7s/35307t) | ❌ `max_turns_exhausted` (32s/294372t) |
| `django__django-11848` | ✅ `resolved` (9s/50177t) | ✅ `resolved` (6s/20163t) |
| `django__django-11880` | ✅ `resolved` (8s/39394t) | ✅ `resolved` (8s/29146t) |
| `django__django-11885` | ❌ `max_turns_exhausted` (32s/524679t) | ❌ `max_turns_exhausted` (32s/393506t) |
| `django__django-11999` | ✅ `resolved` (7s/30226t) | ✅ `resolved` (6s/20677t) |
| `django__django-12039` | ✅ `resolved` (5s/25820t) | ✅ `resolved` (5s/21627t) |
| `django__django-12209` | ✅ `resolved` (29s/373810t) | ❌ `max_turns_exhausted` (32s/283820t) |
| `django__django-12406` | ❌ `max_turns_exhausted` (32s/560939t) | ❌ `test_failed` (26s/324764t) |
| `django__django-12774` | ✅ `resolved` (13s/82210t) | ✅ `resolved` (8s/37702t) |
| `django__django-9296` | ✅ `resolved` (7s/34790t) | ✅ `resolved` (4s/15149t) |
| `sphinx-doc__sphinx-10323` | ✅ `resolved` (14s/135588t) | ❌ `max_turns_exhausted` (32s/356479t) |
| `sphinx-doc__sphinx-10435` | ✅ `resolved` (32s/360868t) | ❌ `test_failed` (32s/364648t) |
| `sphinx-doc__sphinx-10466` | ✅ `resolved` (7s/50557t) | ✅ `resolved` (7s/47569t) |
| `sphinx-doc__sphinx-8475` | ✅ `resolved` (19s/199814t) | ✅ `resolved` (7s/24319t) |
| `sphinx-doc__sphinx-8551` | ✅ `resolved` (30s/568921t) | ❌ `test_failed` (32s/472478t) |
| `sphinx-doc__sphinx-9229` | ❌ `doom_loop_blocked` (23s/354259t) | ❌ `max_turns_exhausted` (32s/617257t) |
| `sphinx-doc__sphinx-9230` | ❌ `max_turns_exhausted` (32s/420745t) | ❌ `max_turns_exhausted` (32s/413513t) |
| `sphinx-doc__sphinx-9281` | ✅ `resolved` (7s/32738t) | ✅ `resolved` (6s/20447t) |
| `sphinx-doc__sphinx-9320` | ✅ `resolved` (10s/101590t) | ✅ `resolved` (10s/61122t) |
| `sphinx-doc__sphinx-9367` | ✅ `resolved` (5s/26883t) | ✅ `resolved` (4s/18489t) |
