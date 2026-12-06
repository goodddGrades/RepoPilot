-- V9 任务模型合并（expand 阶段）：为「一题一任务」预置评测轮次与方案版本快照
--
-- 本迁移**只做加法**：不删表、不删列、不改旧列的可空性。
-- 原因：V3 的合并动作（删 evaluation_jobs / evaluation_job_attempts /
-- evaluation_batches / evaluation_batch_runs，把 job_id 换成 run_id+方案项+轮次）
-- 必须与后端代码、Worker、报告查询同时切换，否则中间态没有可运行的语义。
-- 拆成 expand / contract 两段之后，expand 这个提交点上旧代码照常跑、
-- 旧集成测试照常全绿，出问题可以只回滚这一条迁移而不牵连业务代码。
--
-- 本文件手写而不由 tools/gen_ddl_from_dict.py 生成：生成器只产出 CREATE TABLE，
-- 而这里全是 ALTER。字典已同步成“含新列”的状态，SchemaDictionaryIT 用真实库校验。

-- ---------------------------------------------------------------- 1. Run
-- 旧模型里“这个 Run 用哪版评测方案”挂在 evaluation_batches.evaluation_plan_version_id 上，
-- 批次一删就没有载体了。方案版本必须成为 Run 自己的快照：否则历史任务会随实验
-- 方案升级而漂移——重评时按新方案解释旧输出，结论不可复现。
ALTER TABLE `evaluation_runs`
  ADD COLUMN `evaluation_plan_version_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NULL
    COMMENT '本Run评测使用的已发布方案版本快照；expand 阶段可空，contract 阶段收紧为NOT NULL'
    AFTER `dataset_case_id`;

-- 评测轮次：首次评测为 1，每次重评 +1。
--
-- 这是 V3 保留“重评”能力的方式。旧模型用“新批次”表达重评，批次删掉之后
-- 改用轮次：结果表以 (run, 方案项, 轮次) 唯一定位，历史轮次的结论不被覆盖，
-- 报告默认展示最新轮、可切回旧轮对比“改 Judge prompt 前后分数怎么变”。
ALTER TABLE `evaluation_runs`
  ADD COLUMN `eval_round` INT NOT NULL DEFAULT 1
    COMMENT '评测轮次，首次为1，每次重评递增'
    AFTER `evaluation_plan_version_id`;

-- 历史 Run 回填：方案版本取所属实验的方案版本。
--
-- 旧模型里 INITIAL 批次记录的 evaluation_plan_version_id 就来自
-- experiments.evaluation_plan_version_id（见 ExperimentService 启动事务），
-- 所以直接从实验表回填与旧语义等价，不需要绕批次。
UPDATE `evaluation_runs` r
  JOIN `experiments` e ON e.`id` = r.`experiment_id`
   SET r.`evaluation_plan_version_id` = e.`evaluation_plan_version_id`
 WHERE r.`evaluation_plan_version_id` IS NULL;

-- 逻辑关联列必须有前缀索引：删掉物理外键之后，这条索引是反查与 JOIN 的唯一性能保障。
ALTER TABLE `evaluation_runs`
  ADD KEY `idx_evaluation_runs_evaluation_plan_version_id` (`evaluation_plan_version_id`);

-- 轮次必须为正整数。用 CHECK 而不是只靠应用层：轮次是报告分组的维度，
-- 出现 0 或负数会让“最新轮”的排序悄悄错位。
ALTER TABLE `evaluation_runs`
  ADD CONSTRAINT `ck_evaluation_runs_8` CHECK (`eval_round` >= 1);

-- ------------------------------------------------------- 2. evaluation_results
-- 结果表当前只能经 job_id 反查 Run（evaluation_results 没有 run_id / 方案项列）。
-- 一题一任务之后 Job 不再存在，结果必须能直接按 (run, 方案项, 轮次) 定位。
ALTER TABLE `evaluation_results`
  ADD COLUMN `run_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NULL
    COMMENT '所属Run；contract 阶段替代 job_id 成为定位键'
    AFTER `job_attempt_id`;

ALTER TABLE `evaluation_results`
  ADD COLUMN `evaluation_plan_item_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NULL
    COMMENT '固定方案项'
    AFTER `run_id`;

ALTER TABLE `evaluation_results`
  ADD COLUMN `eval_round` INT NULL
    COMMENT '评测轮次；contract 阶段收紧为NOT NULL'
    AFTER `evaluation_plan_item_id`;

-- 产生该结论的 Run 尝试。刻意不声明逻辑关联、不建索引：
-- 它只有一个用途——排障时回答“这条结论是哪一次尝试算出来的”，
-- 从来不作为查询条件，为它多维护一条索引不划算。
ALTER TABLE `evaluation_results`
  ADD COLUMN `run_attempt_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NULL
    COMMENT '产生该结论的Run尝试，审计指针（不建逻辑关联）'
    AFTER `eval_round`;

-- 历史结果回填。
--
-- 轮次取 evaluation_batches.batch_no：它在一个实验内从 1 开始单调递增，
-- 且 INITIAL 批次必然是 1（生成列唯一键保证每实验只有一个 INITIAL）。
-- 所以 batch_no 与“第几次评测”天然同构，不需要额外推算。
UPDATE `evaluation_results` er
  JOIN `evaluation_jobs` j ON j.`id` = er.`job_id`
  JOIN `evaluation_batches` b ON b.`id` = j.`batch_id`
  LEFT JOIN `evaluation_runs` r ON r.`id` = j.`run_id`
   SET er.`run_id` = j.`run_id`,
       er.`evaluation_plan_item_id` = j.`evaluation_plan_item_id`,
       er.`eval_round` = b.`batch_no`,
       er.`run_attempt_id` = r.`accepted_attempt_id`;

-- 新定位键。
--
-- 唯一键含轮次而不是 (run, 方案项)：重评必然对同一对 (run, 方案项) 产生第二份结论，
-- 不含轮次的唯一键会把重评堵死。反过来，含轮次就能同时做到
-- “同一轮每个方案项只有一份结论”与“跨轮保留历史”。
ALTER TABLE `evaluation_results`
  ADD UNIQUE KEY `uk_evaluation_results_run_id_evaluation_plan_item_id_eval_round`
    (`run_id`, `evaluation_plan_item_id`, `eval_round`);

-- 报告按 Run 取“全部轮次”是主查询路径。
ALTER TABLE `evaluation_results`
  ADD KEY `idx_evaluation_results_run_id_eval_round` (`run_id`, `eval_round`);

-- 逻辑关联列的前缀索引（方案项）。
ALTER TABLE `evaluation_results`
  ADD KEY `idx_evaluation_results_evaluation_plan_item_id` (`evaluation_plan_item_id`);

-- ------------------------------------------------------------ 3. annotation_tasks
-- 标注任务原来绑定到单个 Job（evaluation_job_id）。Job 消失后，
-- 用 (run, 方案项, 轮次) 表达“针对哪个 Run 的哪个算子的哪一轮结论”，
-- 语义比 job_id 更稳定：重评产生新轮次时，旧标注仍然指向它当时复核的那一轮。
ALTER TABLE `annotation_tasks`
  ADD COLUMN `evaluation_plan_item_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NULL
    COMMENT '可针对单个方案项；contract 阶段替代 evaluation_job_id'
    AFTER `run_id`;

ALTER TABLE `annotation_tasks`
  ADD COLUMN `eval_round` INT NULL
    COMMENT '评测轮次'
    AFTER `evaluation_plan_item_id`;

UPDATE `annotation_tasks` t
  JOIN `evaluation_jobs` j ON j.`id` = t.`evaluation_job_id`
  JOIN `evaluation_batches` b ON b.`id` = j.`batch_id`
   SET t.`evaluation_plan_item_id` = j.`evaluation_plan_item_id`,
       t.`eval_round` = b.`batch_no`
 WHERE t.`evaluation_job_id` IS NOT NULL;

ALTER TABLE `annotation_tasks`
  ADD KEY `idx_annotation_tasks_run_id_evaluation_plan_item_id` (`run_id`, `evaluation_plan_item_id`);

ALTER TABLE `annotation_tasks`
  ADD KEY `idx_annotation_tasks_evaluation_plan_item_id` (`evaluation_plan_item_id`);
