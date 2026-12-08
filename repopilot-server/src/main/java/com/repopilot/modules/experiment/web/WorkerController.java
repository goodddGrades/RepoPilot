package com.repopilot.modules.experiment.web;

import com.repopilot.common.api.ApiResponse;
import com.repopilot.common.web.Responses;
import com.repopilot.modules.experiment.dto.WorkerDtos;
import com.repopilot.modules.experiment.service.WorkService;
import com.repopilot.modules.trace.dto.ArtifactDtos;
import com.repopilot.modules.trace.service.ArtifactService;
import org.springframework.http.HttpHeaders;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RequestPart;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.multipart.MultipartFile;

import java.io.IOException;

/**
 * Worker 协议入口（{@code /internal/v1}）。
 *
 * <p>鉴权在 {@link WorkerAuthFilter} 中完成；Controller 只做参数解包。
 * 所有写接口都要求 {@code leaseToken}，它既是身份也是 fencing 令牌。
 */
@RestController
@RequestMapping("/internal/v1")
public class WorkerController {

    private final WorkService workService;
    private final ArtifactService artifactService;

    public WorkerController(WorkService workService, ArtifactService artifactService) {
        this.workService = workService;
        this.artifactService = artifactService;
    }

    @PostMapping("/work/claim")
    public ResponseEntity<ApiResponse<WorkerDtos.ClaimResult>> claim(
            @RequestBody WorkerDtos.ClaimRequest request) {
        return Responses.ok(workService.claim(request));
    }

    /**
     * 按 ID 抢占（V2 重构 Step 1）：消息带什么 ID 就抢什么。
     *
     * <p>200 返回可执行任务；409 {@code NOT_CLAIMABLE} 表示已被别人领走、
     * 状态/退避未就绪或能力不匹配——对消费者是同一种处置（ACK 丢弃，等巡逻重投）。
     * 保留 {@link #claim} 作为扫库降级通道，切换由 Worker 侧开关控制。
     */
    @PostMapping("/work/claim-one")
    public ResponseEntity<ApiResponse<WorkerDtos.WorkItem>> claimOne(
            @RequestBody WorkerDtos.ClaimOneRequest request) {
        return Responses.ok(workService.claimOne(request));
    }

    @PostMapping("/run-attempts/{id}/heartbeat")
    public ResponseEntity<ApiResponse<WorkerDtos.HeartbeatResult>> heartbeat(
            @PathVariable String id, @RequestBody WorkerDtos.HeartbeatRequest request) {
        return Responses.ok(workService.heartbeat(id, request));
    }

    @PostMapping("/run-attempts/{id}/events")
    public ResponseEntity<ApiResponse<WorkerDtos.EventsResult>> events(
            @PathVariable String id, @RequestBody WorkerDtos.EventsRequest request) {
        return Responses.ok(workService.appendEvents(id, request));
    }

    @PostMapping("/run-attempts/{id}/complete")
    public ResponseEntity<ApiResponse<WorkerDtos.CompleteResult>> complete(
            @PathVariable String id, @RequestBody WorkerDtos.CompleteRequest request) {
        return Responses.ok(workService.complete(id, request));
    }

    @PostMapping("/run-attempts/{id}/fail")
    public ResponseEntity<ApiResponse<WorkerDtos.FailResult>> fail(
            @PathVariable String id, @RequestBody WorkerDtos.FailRequest request) {
        return Responses.ok(workService.fail(id, request));
    }

    @PostMapping("/artifacts")
    public ResponseEntity<ApiResponse<WorkerDtos.ArtifactView>> upload(
            @RequestParam String runId,
            @RequestParam String attemptId,
            @RequestParam String leaseToken,
            @RequestParam(required = false) String artifactType,
            @RequestPart("file") MultipartFile file) throws IOException {
        return Responses.created(workService.uploadArtifact(runId, attemptId, leaseToken,
                artifactType, file.getContentType(), file.getBytes()));
    }

    /**
     * 回拉上传过的输出制品（{@code WORKER_UPLOAD_ARTIFACT=true} 时必需）。
     *
     * <p>纯评测（离线首评 / 重评 / 换算子）不跑 Agent，输入全在快照里；而大输出模式
     * 下快照里只有 {@code outputArtifactId}。代码修复题要靠 {@code output.patch} 评分，
     * 取不到正文就只能误判成"没改代码"。
     *
     * <p>返回原始字节而不是 JSON 信封：这是文件正文，包一层 base64 只会让 Worker 多解码一次。
     */
    @GetMapping("/artifacts/{id}")
    public ResponseEntity<byte[]> downloadArtifact(@PathVariable String id,
                                                   @RequestParam(required = false) String runId) {
        ArtifactDtos.Download download = artifactService.downloadForWorker(id, runId);
        return ResponseEntity.ok()
                .header(HttpHeaders.CONTENT_TYPE, download.contentType())
                .header("X-Content-Sha256", download.sha256())
                .body(download.content());
    }
}
