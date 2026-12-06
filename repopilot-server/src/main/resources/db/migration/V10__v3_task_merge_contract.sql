-- V10 任务模型合并（contract 阶段）：删表、删列、收紧约束
--
-- 与 V9 的分工：V9 是纯加法（新列 + 回填），旧代码在 V9 之后仍能跑；
-- 本迁移才真正移除 evaluation_jobs / evaluation_job_attempts /
-- evaluation_batches / evaluation_batch_runs 与 evaluation_results.job_id。
--
-- 为什么拆成两步：删列与删表是不可逆的 DDL（MySQL 的 DDL 不进事务，
-- 中途失败会留下"表删了、代码还在"的状态）。先让新列与新语义上线跑通，
-- 再删旧结构，出问题只需回滚代码而不需要恢复数据。
--
-- 本文件手写：tools/gen_ddl_from_dict.py 只生成 CREATE TABLE，
-- 而这里全是 ALTER / DROP。执行完后字典（27 → 23 张表）与真实库一致，
-- SchemaDictionaryIT 逐列逐索引比对。

-- ---------------------------------------------------------------- 1. 结果表
-- 结论自带方案版本快照：重评换过方案之后，历史轮次仍能回答"这条分按哪版算的"。
-- 没有它，报告切回旧轮时只能用实验当前的方案去解释旧结论，那是错的。
ALTER TABLE `evaluation_results`
  ADD COLUMN `evaluation_plan_version_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NULL
    COMMENT '该轮结论使用的方案版本快照；重评换方案后历史轮次仍可复现'
    AFTER `eval_round`;

UPDATE `evaluation_results` er
  JOIN `evaluation_runs` r ON r.`id` = er.`run_id`
   SET er.`evaluation_plan_version_id` = r.`evaluation_plan_version_id`
 WHERE er.`evaluation_plan_version_id` IS NULL;

-- 定位键收紧为 NOT NULL。
--
-- V9 里它们是可空的（expand 阶段旧代码还在写 job_id、不写这三列）；
-- 现在写入路径只有一条——Worker 的 complete 回调——四列都由服务端填，
-- 允许为空只会让"结果行缺定位键"变成一种需要额外排查的可能。
ALTER TABLE `evaluation_results`
  MODIFY COLUMN `run_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL
    COMMENT '所属Run，结果定位键',
  MODIFY COLUMN `evaluation_plan_item_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL
    COMMENT '固定方案项',
  MODIFY COLUMN `eval_round` INT NOT NULL
    COMMENT '评测轮次，首次为1，每次重评递增',
  MODIFY COLUMN `evaluation_plan_version_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL
    COMMENT '该轮结论使用的方案版本快照；重评换方案后历史轮次仍可复现';

ALTER TABLE `evaluation_results`
  ADD KEY `idx_evaluation_results_evaluation_plan_version_id` (`evaluation_plan_version_id`);

-- 轮次从 1 开始。
--
-- 应用层的"最新轮"是 {@code MAX(eval_round)}，允许 0 或负数会让第 1 轮与"第 0 轮"
-- 混在一起：报告按最大轮取数时把第 1 轮当成重复轮丢掉，而且这种错误在代码里
-- 看不出来——它表现为"重评之后分数没变"。CHECK 放在库里，是因为这是数据本身的
-- 语义约束，不是某一条写入路径的校验。
ALTER TABLE `evaluation_results`
  ADD CONSTRAINT `chk_evaluation_results_eval_round` CHECK (`eval_round` >= 1);

-- 删 job_id / job_attempt_id。
--
-- 唯一键 uk_evaluation_results_job_id 与索引 idx_evaluation_results_job_id_job_attempt_id
-- 只包含这两列，MySQL 会随 DROP COLUMN 一并删除，不需要单独 DROP KEY。
ALTER TABLE `evaluation_results`
  DROP COLUMN `job_id`,
  DROP COLUMN `job_attempt_id`;

-- 结果表的表注释也随之更新：它不再是"每个 Job 唯一"。
ALTER TABLE `evaluation_results`
  COMMENT = '每个Run的每个方案项每轮唯一最终自动结论';

-- ------------------------------------------------------------ 2. 标注任务
-- eval_round 收紧为 NOT NULL：每条复核任务都必须说得清"复核的是第几轮"，
-- 允许为空会让"复核了哪批分数"变成推论。
--
-- evaluation_plan_item_id **保持可空**：复核可以在 Run 级发起（"这整个 Run 需要人看"），
-- 此时任务针对的是该轮的主导结论，而不是某个具体算子。收紧成 NOT NULL 会逼调用方
-- 随便挑一个方案项填进去，那比留空更糟——留空是"没指定"，乱填是"给了错的信息"。
ALTER TABLE `annotation_tasks`
  MODIFY COLUMN `eval_round` INT NOT NULL
    COMMENT '评测轮次';

-- 索引 idx_annotation_tasks_run_id_evaluation_job_id 必须**显式删除**。
--
-- 一个常见的错误假设是"删列会连索引一起删"——只有当索引的**全部**列都被删掉时才成立。
-- 这个索引是 (run_id, evaluation_job_id) 两列，删掉后者之后 MySQL 会把它收缩成
-- 只含 run_id 的索引并一并保留。结果就是字典里设计 4 个索引、库里却有 5 个，
-- SchemaDictionaryIT 逐条比对时才会暴露。这里先删索引再删列。
ALTER TABLE `annotation_tasks`
  DROP KEY `idx_annotation_tasks_run_id_evaluation_job_id`;

ALTER TABLE `annotation_tasks`
  DROP COLUMN `evaluation_job_id`;

-- ------------------------------------------------------------------- 3. Run
-- 方案版本快照从"可空"收紧为 NOT NULL：新 Run 在创建事务里就写入，
-- 离线 Run 在进入评测时写入（markEvaluating 的 UPDATE 带这一列）。
ALTER TABLE `evaluation_runs`
  MODIFY COLUMN `evaluation_plan_version_id` CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL
    COMMENT '本Run评测使用的已发布方案版本快照';

-- --------------------------------------------------------------- 4. 删表
-- 先删子后删父：本轮迁移前物理外键已在 V8 移除，顺序不影响成功与否，
-- 但按依赖顺序删便于在失败时一眼看出卡在哪一层。
DROP TABLE IF EXISTS `evaluation_job_attempts`;
DROP TABLE IF EXISTS `evaluation_jobs`;
DROP TABLE IF EXISTS `evaluation_batch_runs`;
DROP TABLE IF EXISTS `evaluation_batches`;
