package com.repopilot.common.reliability.mapper;

import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Select;

/**
 * 消息链路的<b>只读观测查询</b>（TASK-013-E）。
 *
 * <p><b>为什么不把这些方法加进各表的 Mapper</b>：它们跨越多张表
 * （outbox × runs × attempts），语义上属于"链路观测"而不是"某张表的读写"。
 * 放在独立 Mapper 里，运维想找"这条指标从哪来"时只需要看一个文件。
 *
 * <p><b>这些查询全部只读</b>：观测路径绝不能修改业务数据。
 * 一个会写库的"监控"比没有监控更糟——它会在排障时改变被排障的对象。
 *
 * <p><b>刻意不新建表</b>：所有指标都能从既有表算出。
 * 新表会带来迁移、字典同步、生成器一致性三处负担，
 * 而这些数字本来就在库里，存一份只是把"真相"复制到第二处并承担它漂移的风险。
 */
@Mapper
public interface ReliabilityMetricsMapper {

    /**
     * 待处理任务积压：处于 QUEUED、等待 Worker 领取的 Run 数。
     *
     * <p><b>为什么它比"队列深度"更能说明问题</b>：RabbitMQ 队列深度是<b>消息</b>数，
     * 而任务是否真的堆积取决于数据库里有多少 Run 在等。
     * 消息可能被误入 DLQ（队列深度 0 但任务积压），也可能消息重投多次（队列深度高但任务没变多）。
     * 两者必须分别看。
     */
    @Select("""
            SELECT COUNT(*) FROM evaluation_runs WHERE status = 'QUEUED'
            """)
    long countQueuedRuns();

    /**
     * 最老的待处理 Run 已经等了多久（秒）。
     *
     * <p><b>用 {@code created_at} 而不是 {@code updated_at}</b>：
     * {@code updated_at} 会被领取、心跳、状态推进反复刷新，
     * 一个卡住两小时的 Run 可能刚被心跳刷新过——那正是最需要被发现的。
     */
    @Select("""
            SELECT COALESCE(
                     TIMESTAMPDIFF(MICROSECOND,
                       MIN(created_at),
                       NOW(3)) / 1000000.0,
                     0)
              FROM evaluation_runs
             WHERE status = 'QUEUED'
            """)
    double oldestQueuedRunAgeSeconds();

    /**
     * 租约已过期但状态仍是 RUNNING 的执行 Attempt 数。
     *
     * <p><b>这个数持续大于 0 就是告警信号</b>：说明有 Worker 拿了任务就失联了
     * （进程被杀、网络断开、机器宕机），租约到期后没人来收尸。
     * 后台的租约回收器会把它们重置为可重试，但回收之前它们一直占着任务。
     *
     * <p>注意它统计的是"**尚未被回收**"的数量：回收是异步的，
     * 所以这个数下降得慢并不代表回收器坏了。
     */
    @Select("""
            SELECT COUNT(*)
              FROM run_attempts
             WHERE status = 'RUNNING'
               AND lease_until < NOW(3)
            """)
    long countExpiredRunningAttempts();

    /**
     * 消息端到端延迟：从发布者确认发出，到任务<b>第一次被领取</b>，过去了多少秒。
     *
     * <p><b>口径为什么变了（V2 Step 4）</b>：原实现关联 {@code inbox_events}，
     * 量的是"发布确认 → 消费者登记"。Inbox 删除后这条路没了，但问题本身还在：
     * 我们仍然想知道"一条消息确认发出之后，隔了多久才真的有人开始干活"。
     * 新的落点是 {@code run_attempts.started_at}（Run）与
     * {@code evaluation_job_attempts.started_at}（评测 Job）——这比"登记"更贴近
     * 用户感知：登记成功不代表有人执行，开始执行才是。
     *
     * <p><b>关联方式</b>：{@code OutboxWriter} 写库时用同一个 ULID 作为
     * {@code outbox_events.id} 与信封 eventId，而 {@code aggregate_id} 就是
     * 该事件指向的主体（{@code run.ready} → runId，{@code evaluation.ready} → jobId）。
     *
     * <p><b>为什么要用相关子查询取 MIN(started_at)</b>：一个 Run 可能有多次 Attempt
     * （重试），直接 JOIN 会让同一事件出现多行，把样本量悄悄放大、均值失真。
     * 取最早一次开始时间，等于"这个消息第一次被响应是什么时候"。
     * 顺带好处是只扫最近 100 条事件，每个事件一次索引查找，不做全表聚合。
     *
     * <p><b>为什么过滤掉负值</b>：重放的消息，其 Attempt 记录是<b>首次</b>执行时写的，
     * 所以 {@code started_at} 可能早于 {@code published_at}。这属于正常现象，
     * 不是"负延迟"，混进平均值会把它拉成负数，看起来像时钟错乱。
     */
    @Select("""
            SELECT COALESCE(AVG(lag_seconds), 0)
              FROM (SELECT TIMESTAMPDIFF(MICROSECOND, o.published_at,
                                  (SELECT MIN(a.started_at)
                                     FROM run_attempts a
                                    WHERE a.run_id = o.aggregate_id)) / 1000000.0
                              AS lag_seconds
                      FROM (SELECT aggregate_id, published_at
                              FROM outbox_events
                             WHERE status = 'PUBLISHED'
                               AND published_at IS NOT NULL
                               AND event_type = 'run.ready'
                             ORDER BY published_at DESC
                             LIMIT 100) o
                    UNION ALL
                    SELECT TIMESTAMPDIFF(MICROSECOND, o.published_at,
                                  (SELECT MIN(a.started_at)
                                     FROM evaluation_job_attempts a
                                    WHERE a.job_id = o.aggregate_id)) / 1000000.0
                      FROM (SELECT aggregate_id, published_at
                              FROM outbox_events
                             WHERE status = 'PUBLISHED'
                               AND published_at IS NOT NULL
                               AND event_type = 'evaluation.ready'
                             ORDER BY published_at DESC
                             LIMIT 100) o) d
             WHERE lag_seconds >= 0
            """)
    double averageDeliveryLatencySeconds();

    /**
     * 消息端到端延迟的最坏值（最近 100 条已发布事件内）。
     *
     * <p>与平均值并存的原因：平均值会把"绝大多数 1 秒、偶尔 1 小时"这种情况
     * 压成看起来正常的数字，而<b>那一条卡住的消息正是要查的那个</b>。
     */
    @Select("""
            SELECT COALESCE(MAX(lag_seconds), 0)
              FROM (SELECT TIMESTAMPDIFF(MICROSECOND, o.published_at,
                                  (SELECT MIN(a.started_at)
                                     FROM run_attempts a
                                    WHERE a.run_id = o.aggregate_id)) / 1000000.0
                              AS lag_seconds
                      FROM (SELECT aggregate_id, published_at
                              FROM outbox_events
                             WHERE status = 'PUBLISHED'
                               AND published_at IS NOT NULL
                               AND event_type = 'run.ready'
                             ORDER BY published_at DESC
                             LIMIT 100) o
                    UNION ALL
                    SELECT TIMESTAMPDIFF(MICROSECOND, o.published_at,
                                  (SELECT MIN(a.started_at)
                                     FROM evaluation_job_attempts a
                                    WHERE a.job_id = o.aggregate_id)) / 1000000.0
                      FROM (SELECT aggregate_id, published_at
                              FROM outbox_events
                             WHERE status = 'PUBLISHED'
                               AND published_at IS NOT NULL
                               AND event_type = 'evaluation.ready'
                             ORDER BY published_at DESC
                             LIMIT 100) o) d
             WHERE lag_seconds >= 0
            """)
    double maxDeliveryLatencySeconds();
}
