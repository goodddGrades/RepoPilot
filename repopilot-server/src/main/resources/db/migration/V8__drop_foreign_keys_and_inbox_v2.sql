-- V8：向大厂规范收口——去掉物理外键，删除废弃的 inbox_events
--
-- ******** 这一步是不可逆的方向性变更，读完整段注释再改 ********
--
-- 一、为什么去掉物理外键
--
-- V1~V7 用 47 条物理外键做引用完整性。真实收益很有限，代价却是持续的：
--
--   1. **隐式锁升级**：InnoDB 在子表插入时对父行加共享锁。高并发下
--      "子表插入 + 父表更新"交叉进行，会把普通的行锁竞争升级成死锁。
--      本项目已经为此付出代价：appendEvents / claim 路径都要包 DeadlockRetry，
--      而其中相当一部分死锁来自外键的父行 S 锁，不是业务逻辑的错。
--   2. **运维被绑住**：改父表主键、分区、批量归档都要先拆外键；
--      DDL 变更窗口被外键依赖顺序锁死。
--   3. **它保证不了业务正确性**：外键只能保证"被引用的行存在"，
--      保证不了"这个 Run 属于这个实验"、"这个 Job 的算子项来自同一个方案版本"。
--      这类跨列约束本来就必须在应用层判，物理外键只能兜住一半。
--
-- 二、代价必须被写下来，不能只说好处
--
--   去掉之后，"引用了不存在的父行"不会再被数据库拦下。补偿手段有三条：
--
--   a. **关联字段与索引全部保留**（本迁移只 DROP FOREIGN KEY，不动任何列、
--      不动任何索引）。查询性能与唯一性防重完全不变；唯一索引仍在，
--      重复登记的 1062 仍会抛。
--   b. **应用层显式校验**：写入子记录前校验父实体存在与状态允许，
--      见 ExperimentService / EvaluationBatchService / EvaluationJobService /
--      WorkService 的 requireXxx。校验失败返回业务错误，不是 500。
--   c. **SchemaDictionaryIT 反向断言**：断言整库**没有任何物理外键**。
--      这条比"断言 47 条外键都在"更有价值——它防止有人"顺手加回来"，
--      而那会让隐式锁与运维束缚悄悄复活。
--
-- 三、为什么连 inbox_events 一起删
--
-- inbox_events 的作用是消息去重。V2 Step 1 起消费者不再写它，去重改由
-- claim-one 的条件更新承担：同一消息投递两次，第二次 UPDATE 影响 0 行、
-- 返回 409，副作用不会发生第二次。留在库里的表只会让人误以为去重还在靠它。
--
-- 四、为什么不手改 V1~V7
--
-- 已发布迁移是不可变历史。新增迁移是 Flyway 的增量兼容前提；
-- 改动历史脚本会让已升级过的库和新库走出两套结构，而这种分叉通常
-- 要等到生产上某个查询报错才被发现。

-- ---------------------------------------------------------------- 1. 删 inbox
--
-- 先删表再删外键：inbox_events 没有被任何表引用（它只引用自己意义上的
-- aggregate_id，没有外键），所以顺序其实无关，但先把"确定要消失的东西"
-- 处理完，后面那一大段 DROP FOREIGN KEY 出错时更容易定位。
DROP TABLE IF EXISTS `inbox_events`;

-- ---------------------------------------------------------------- 2. 去物理外键
--
-- 顺序按表名排列，便于与 information_schema 的查询结果逐行对照。
-- 每条都写 CONSTRAINT 名（而不是靠 IF EXISTS 之类的动态 SQL）：
-- 迁移要能被 review，也要在失败时明确指出是哪一条。

ALTER TABLE `agent_versions` DROP FOREIGN KEY `fk_agent_versions_agent_id`;

ALTER TABLE `annotation_records` DROP FOREIGN KEY `fk_annotation_records_annotation_task_id`;

ALTER TABLE `annotation_tasks` DROP FOREIGN KEY `fk_annotation_tasks_run_id`;
ALTER TABLE `annotation_tasks` DROP FOREIGN KEY `fk_annotation_tasks_run_id_evaluation_job_id`;

ALTER TABLE `artifacts` DROP FOREIGN KEY `fk_artifacts_run_id`;

ALTER TABLE `dataset_cases` DROP FOREIGN KEY `fk_dataset_cases_dataset_version_id`;

ALTER TABLE `dataset_versions` DROP FOREIGN KEY `fk_dataset_versions_dataset_id`;

ALTER TABLE `evaluation_batch_runs` DROP FOREIGN KEY `fk_evaluation_batch_runs_batch_id_experiment_id`;
ALTER TABLE `evaluation_batch_runs` DROP FOREIGN KEY `fk_evaluation_batch_runs_run_id_experiment_id`;

ALTER TABLE `evaluation_batches` DROP FOREIGN KEY `fk_evaluation_batches_evaluation_plan_version_id`;
ALTER TABLE `evaluation_batches` DROP FOREIGN KEY `fk_evaluation_batches_experiment_id`;
ALTER TABLE `evaluation_batches` DROP FOREIGN KEY `fk_evaluation_batches_parent_batch_id_experiment_id`;

ALTER TABLE `evaluation_job_attempts` DROP FOREIGN KEY `fk_evaluation_job_attempts_job_id`;

ALTER TABLE `evaluation_jobs` DROP FOREIGN KEY `fk_evaluation_jobs_batch_id`;
ALTER TABLE `evaluation_jobs` DROP FOREIGN KEY `fk_evaluation_jobs_batch_id_evaluation_plan_version_id`;
ALTER TABLE `evaluation_jobs` DROP FOREIGN KEY `fk_evaluation_jobs_batch_id_run_id`;
ALTER TABLE `evaluation_jobs` DROP FOREIGN KEY `fk_evaluation_jobs_evaluation_plan_version_id_evaluation_dd5897`;
ALTER TABLE `evaluation_jobs` DROP FOREIGN KEY `fk_evaluation_jobs_id_active_attempt_id`;
ALTER TABLE `evaluation_jobs` DROP FOREIGN KEY `fk_evaluation_jobs_run_id`;

ALTER TABLE `evaluation_plan_items` DROP FOREIGN KEY `fk_evaluation_plan_items_evaluator_definition_id`;
ALTER TABLE `evaluation_plan_items` DROP FOREIGN KEY `fk_evaluation_plan_items_plan_version_id`;

ALTER TABLE `evaluation_plan_versions` DROP FOREIGN KEY `fk_evaluation_plan_versions_plan_id`;

ALTER TABLE `evaluation_results` DROP FOREIGN KEY `fk_evaluation_results_job_id`;
ALTER TABLE `evaluation_results` DROP FOREIGN KEY `fk_evaluation_results_job_id_job_attempt_id`;

ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_dataset_case_id`;
ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_experiment_id`;
ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_experiment_id_experiment_target_id`;
ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_id_accepted_attempt_id`;
ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_id_active_attempt_id`;
ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_import_batch_id`;
ALTER TABLE `evaluation_runs` DROP FOREIGN KEY `fk_evaluation_runs_output_artifact_id`;

ALTER TABLE `experiment_targets` DROP FOREIGN KEY `fk_experiment_targets_agent_version_id`;
ALTER TABLE `experiment_targets` DROP FOREIGN KEY `fk_experiment_targets_experiment_id`;

ALTER TABLE `experiments` DROP FOREIGN KEY `fk_experiments_dataset_version_id`;
ALTER TABLE `experiments` DROP FOREIGN KEY `fk_experiments_evaluation_plan_version_id`;

ALTER TABLE `import_batches` DROP FOREIGN KEY `fk_import_batches_dataset_version_id`;
ALTER TABLE `import_batches` DROP FOREIGN KEY `fk_import_batches_experiment_id`;
ALTER TABLE `import_batches` DROP FOREIGN KEY `fk_import_batches_file_artifact_id`;

ALTER TABLE `import_errors` DROP FOREIGN KEY `fk_import_errors_batch_id`;

ALTER TABLE `import_records` DROP FOREIGN KEY `fk_import_records_batch_id`;
ALTER TABLE `import_records` DROP FOREIGN KEY `fk_import_records_dataset_case_id`;
ALTER TABLE `import_records` DROP FOREIGN KEY `fk_import_records_run_id`;

ALTER TABLE `run_attempts` DROP FOREIGN KEY `fk_run_attempts_output_artifact_id`;
ALTER TABLE `run_attempts` DROP FOREIGN KEY `fk_run_attempts_run_id`;

ALTER TABLE `trace_events` DROP FOREIGN KEY `fk_trace_events_artifact_id`;
ALTER TABLE `trace_events` DROP FOREIGN KEY `fk_trace_events_run_id`;
ALTER TABLE `trace_events` DROP FOREIGN KEY `fk_trace_events_run_id_run_attempt_id`;
