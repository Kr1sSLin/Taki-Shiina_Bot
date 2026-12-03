# 重构期退役与历史偏差测试映射表（`INV-05` 审计台账）

本文件按《TKS 全仓架构演进与靶向重构 PRD》§2.1 `INV-05` 要求维护，逐条登记重构各阶段经需求方评审确认的退役、迁移或历史口径对齐测试用例。

| 登记分期 | 测试文件与原用例标识 | 涉及代码 / 提交背景 | 处置方式 | 对齐依据与评审结论 |
| :---: | :--- | :--- | :--- | :--- |
| **Phase 0** | `Taki_Shiina_Bot/tests/test_memory_stage_b.py` → `MemoryStageDemoTests.test_independent_turns_reinforce_and_permissions_preserve_scores`（L600, L603） | 提交 `2848be8` 已将 `services/memory_policy.py:initial_weight()` 定案更新为“稳定事实、临时状态和计划的明确自述首次均从 `0.6` 正式起步”，并同步更新了 `MemoryStageBTests`；原位于仓外 `scripts/tests/test_memory_stage_demo.py` 的演示测试未随 `2848be8` 同步，于基线收拢提交 `7d43926` 并入 `Taki_Shiina_Bot/tests/test_memory_stage_b.py` 时暴露旧 `0.3` 起步分断言冲突 | **按现行产品契约对齐断言**（保留完整五轮强化与权限启停测试链路，将 `temporary_scores` 从 `[0.3, 0.4, 0.5, 0.6, 0.7]` 对齐为 `[0.6, 0.7, 0.8, 0.9, 1.0]`，`restored_score` 从 `0.7` 对齐为 `1.0`） | 2026-12-03 经需求方按 `INV-05` 明确确认批准 |
