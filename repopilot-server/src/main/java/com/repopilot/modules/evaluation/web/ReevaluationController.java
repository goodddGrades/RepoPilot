package com.repopilot.modules.evaluation.web;

import com.fasterxml.jackson.databind.JsonNode;
import com.repopilot.common.api.ApiResponse;
import com.repopilot.common.web.Responses;
import com.repopilot.modules.evaluation.dto.ReevaluationDtos;
import com.repopilot.modules.evaluation.service.ReevaluationService;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 重评入口。
 *
 * <p>路径与旧的 {@code /experiments/{id}/evaluation-batches} 并列在实验下，
 * 但不再是"新建一个批次"：它只是把选中的 Run 推进到下一轮。
 * 幂等键沿用 {@code Idempotency-Key} 约定。
 */
@RestController
@RequestMapping("/api/v1")
public class ReevaluationController {

    private final ReevaluationService reevaluations;

    public ReevaluationController(ReevaluationService reevaluations) {
        this.reevaluations = reevaluations;
    }

    @PostMapping("/experiments/{experimentId}/reevaluations")
    public ResponseEntity<ApiResponse<ReevaluationDtos.ReevaluationView>> reevaluate(
            @PathVariable String experimentId,
            @RequestBody(required = false) JsonNode body,
            @RequestHeader(value = "Idempotency-Key", required = false) String idemKey) {
        return Responses.of(reevaluations.reevaluate(experimentId, body, idemKey));
    }
}
