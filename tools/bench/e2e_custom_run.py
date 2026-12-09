"""端到端实验：CUSTOM Runner + 真实 CLI + repopilot-bench 内置题库。

和网页上点一遍完全一样，只是走 HTTP：

    Agent(CUSTOM) → 内置题库（8 题，已存在就复用）→ 评测方案（3 项，已存在就复用）
    → 建实验 → 开始 → **等 Worker 按消息里的 id 领取并跑完**

两个刻意的设计：

* **资源复用**：题库与评测方案按 ``code`` 找，存在且内容对得上就直接用。
  每跑一次就新建一份数据集，会让"同一份题库"在列表里长出十几条同名记录，
  分不清哪次实验用的是哪版。
* **不手动戳 Worker**：任务由服务端在入队时发布 ``run.ready``，Worker 消费后
  用消息里的 ``runId`` 走 ``claim-one`` 抢任务。脚本只负责等待与汇报；
  它一旦开始"帮 Worker 领任务"，验的就不再是那条真实链路了。

用法：
    python tools/bench/e2e_custom_run.py              # 准备资源 → 建实验 → 等结果
    python tools/bench/e2e_custom_run.py --no-wait    # 只建实验，不等
    python tools/bench/e2e_custom_run.py --prepare    # 只准备题库/方案/Agent

环境变量：
    E2E_BASE            服务端地址（默认 http://127.0.0.1:18080）
    E2E_WORKER_BASE     Worker 地址（默认 http://127.0.0.1:18000）
    E2E_TARGET_NAME     实验里显示的目标名（默认"本地 CLI"）
    E2E_JUDGE_MODEL     LLM 评审用的模型（默认 deepseek-v4-pro）
    E2E_TIMEOUT_MINUTES 等待上限（默认 90）
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:18080").rstrip("/")
WORKER = os.environ.get("E2E_WORKER_BASE", "http://127.0.0.1:18000").rstrip("/")
ROOT = Path(__file__).resolve().parents[2]
CASES_FILE = ROOT / "examples" / "bench-cases.jsonl"

DATASET_CODE = "bench"
DATASET_NAME = "repopilot-bench（内置题库）"
PLAN_CODE = "bench-eval"
PLAN_NAME = "代码修复三项评测（静态 / pytest / LLM）"
AGENT_CODE = "cli-agent"
AGENT_NAME = "真实 CLI Agent"

JUDGE_MODEL = os.environ.get("E2E_JUDGE_MODEL", "deepseek-v4-pro")
TIMEOUT_MINUTES = float(os.environ.get("E2E_TIMEOUT_MINUTES", "90"))

TERMINAL = ("COMPLETED", "FAILED", "CANCELLED", "ABANDONED", "TIMED_OUT")


# ---------------------------------------------------------------------- HTTP


def call(method: str, path: str, body: dict | None = None, *, key: str | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    request.add_header("Idempotency-Key", key or uuid.uuid4().hex)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"{method} {path} -> {exc.code}\n{detail}") from None


def upload(path: str, filename: str, payload: bytes, key: str) -> dict:
    boundary = "----repopilot" + uuid.uuid4().hex
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        b"Content-Type: application/x-ndjson\r\n\r\n",
        payload,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    request = urllib.request.Request(BASE + path, data=body, method="POST")
    request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    request.add_header("Idempotency-Key", key)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"POST {path} -> {exc.code}\n{detail}") from None


def data(response: dict) -> dict:
    payload = response.get("data")
    return payload if isinstance(payload, dict) else {}


def paged(path: str) -> list[dict]:
    """把分页接口取全。设计上限 50 页，够用且能在写错接口时提前停下。"""
    items: list[dict] = []
    for page in range(1, 51):
        joiner = "&" if "?" in path else "?"
        payload = data(call("GET", f"{path}{joiner}page={page}&pageSize=100"))
        batch = payload.get("items") or []
        items.extend(batch)
        if not batch or len(items) >= int(payload.get("total") or 0):
            break
    return items


def worker_status() -> dict:
    request = urllib.request.Request(WORKER + "/worker/status")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"连不上 Worker（{WORKER}）：{exc.reason}；"
                         "先把它起起来，或用 E2E_WORKER_BASE 指定地址") from exc


# ---------------------------------------------------------------------- 资源


def ensure_agent() -> str:
    """复用同名 Agent，缺已发布版本时补一个。"""
    agent = next((item for item in paged("/api/v1/agents") if item.get("code") == AGENT_CODE), None)
    if agent is None:
        agent = data(call("POST", "/api/v1/agents", {
            "code": AGENT_CODE, "name": AGENT_NAME, "agentType": "CODING"}))
        print(f"      新建 Agent {agent['id']}（{AGENT_CODE}）")

    versions = paged(f"/api/v1/agents/{agent['id']}/versions")
    published = [item for item in versions if item.get("status") == "PUBLISHED"]
    if published:
        chosen = max(published, key=lambda item: item.get("version") or 0)
        print(f"      复用 AgentVersion {chosen['id']}（v{chosen.get('version')}）")
        return chosen["id"]

    version = data(call("POST", f"/api/v1/agents/{agent['id']}/versions", {
        "runnerType": "CUSTOM", "config": {"model": "cli-default"}}))
    call("POST", f"/api/v1/agent-versions/{version['id']}/publish", {})
    print(f"      新建 AgentVersion {version['id']}（已发布）")
    return version["id"]


def _case_lines() -> list[bytes]:
    lines = [line for line in CASES_FILE.read_bytes().splitlines() if line.strip()]
    if not lines:
        raise SystemExit(f"题库文件是空的：{CASES_FILE}；先跑 tools/bench/export_cases.py")
    return lines


def ensure_dataset() -> str:
    """复用内置题库；样本数对不上（题库更新过）才建新版本。"""
    lines = _case_lines()
    expected = len(lines)

    dataset = next((item for item in paged("/api/v1/datasets")
                    if item.get("code") == DATASET_CODE), None)
    if dataset is None:
        dataset = data(call("POST", "/api/v1/datasets", {
            "code": DATASET_CODE, "name": DATASET_NAME}))
        print(f"      新建数据集 {dataset['id']}（{DATASET_CODE}）")

    versions = paged(f"/api/v1/datasets/{dataset['id']}/versions")
    for version in sorted((item for item in versions if item.get("status") == "PUBLISHED"),
                          key=lambda item: item.get("version") or 0, reverse=True):
        cases = paged(f"/api/v1/dataset-versions/{version['id']}/cases")
        if len(cases) == expected:
            print(f"      复用数据集版本 {version['id']}"
                  f"（v{version.get('version')}，{expected} 条样本）")
            return version["id"]

    version = data(call("POST", f"/api/v1/datasets/{dataset['id']}/versions",
                        {"description": "repopilot-bench 全量题库"}))
    payload = b"\n".join(lines) + b"\n"
    receipt = data(upload(f"/api/v1/dataset-versions/{version['id']}/cases:import",
                          "bench-cases.jsonl", payload, f"import-{version['id']}"))
    call("POST", f"/api/v1/dataset-versions/{version['id']}/publish", {})
    print(f"      新建数据集版本 {version['id']}，导入 {receipt.get('importedCount', expected)} 条")
    return version["id"]


def _plan_items() -> list[dict]:
    """三项评测：静态校验 → 跑测试 → 模型评审。

    顺序不是随意的：静态最便宜，先跑它能把"补丁坏了"和"补丁能用但改错了"
    分开；模型评审最贵，放在最后，但它评的是补丁内容，不依赖前面两项的结论
    （三者各自独立出结论，谁失败都不影响别人出结论）。
    """
    catalog = {item["evaluatorKey"]: item for item in paged("/api/v1/evaluators")}
    missing = [key for key in ("static.check", "test.command", "judge.rubric")
               if key not in catalog]
    if missing:
        raise SystemExit(
            f"服务端算子目录里缺 {missing}：seed/evaluators.json 是启动时导入的，"
            "改完要重启服务端。")

    return [
        {"evaluatorDefinitionId": catalog["static.check"]["id"], "executionOrder": 1,
         "required": True, "config": {"timeoutSeconds": 120}},
        {"evaluatorDefinitionId": catalog["test.command"]["id"], "executionOrder": 2,
         "required": True, "config": {"commandKey": "pytest.repo"}},
        {"evaluatorDefinitionId": catalog["judge.rubric"]["id"], "executionOrder": 3,
         # 评审不是必需项：模型不可用时应该看到"这一项没跑"，
         # 而不是整条 Run 因为评审挂了而判技术失败。
         "required": False,
         "config": {"rubricKey": "code.repair.v1", "outputPath": "patch",
                    "questionPath": "input.question", "model": JUDGE_MODEL,
                    "temperature": 0.0, "maxTokens": 1024}},
    ]


def _same_items(items: list[dict], wanted: list[dict]) -> bool:
    if len(items) != len(wanted):
        return False
    by_order = {item.get("executionOrder"): item for item in items}
    for target in wanted:
        actual = by_order.get(target["executionOrder"])
        if actual is None:
            return False
        if actual.get("config", {}).get("commandKey") != target["config"].get("commandKey"):
            return False
        if actual.get("config", {}).get("rubricKey") != target["config"].get("rubricKey"):
            return False
    return True


def ensure_plan() -> str:
    """复用三项方案；条目对不上才发新版本（已发布版本不可改）。"""
    wanted = _plan_items()
    plan = next((item for item in paged("/api/v1/evaluation-plans")
                 if item.get("code") == PLAN_CODE), None)
    if plan is None:
        plan = data(call("POST", "/api/v1/evaluation-plans", {
            "code": PLAN_CODE, "name": PLAN_NAME}))
        print(f"      新建评测方案 {plan['id']}（{PLAN_CODE}）")

    versions = paged(f"/api/v1/evaluation-plans/{plan['id']}/versions")
    for version in sorted((item for item in versions if item.get("status") == "PUBLISHED"),
                          key=lambda item: item.get("version") or 0, reverse=True):
        detail = data(call("GET", f"/api/v1/evaluation-plan-versions/{version['id']}"))
        if _same_items(detail.get("items") or [], wanted):
            print(f"      复用评测方案版本 {version['id']}"
                  f"（v{version.get('version')}，3 项）")
            return version["id"]

    version = data(call("POST", f"/api/v1/evaluation-plans/{plan['id']}/versions", {
        "config": {"threshold": 0.5}, "items": wanted}))
    call("POST", f"/api/v1/evaluation-plan-versions/{version['id']}/publish", {})
    print(f"      新建评测方案版本 {version['id']}（静态 / pytest / LLM 三项，已发布）")
    return version["id"]


# ---------------------------------------------------------------------- 结果


def summarize(run_id: str, status: str | None = None) -> str:
    """一条 Run 的结论：状态、每一项评测的 verdict/score、失败码。

    ``/api/v1/runs/{id}`` 返回的是 ``{run, output, usage, evaluationRounds, attempts}``：
    状态在 ``run.status``，分数在 ``evaluationRounds[].items[]``。
    只读顶层会得到一行"COMPLETED"，看不出过没过。
    """
    payload = data(call("GET", f"/api/v1/runs/{run_id}"))
    run = payload.get("run") or {}
    parts = [str(status or run.get("status") or "-")]
    if run.get("taskOutcome"):
        parts.append(str(run["taskOutcome"]))

    rounds = payload.get("evaluationRounds") or []
    items = [item for rnd in rounds for item in (rnd.get("items") or [])]
    for item in sorted(items, key=lambda row: row.get("executionOrder") or 0):
        score = "-" if item.get("score") is None else f"{item['score']:g}"
        parts.append(f"{item.get('evaluatorKey')}={item.get('verdict')}({score})")

    for attempt in payload.get("attempts") or []:
        if attempt.get("errorCode"):
            parts.append(f"{attempt['errorCode']}: {str(attempt.get('errorMessage'))[:120]}")
    return "  |  ".join(parts)


def print_reasons(run_id: str) -> None:
    """把每项评测的理由单独打出来：分数一眼能看，理由要说清为什么。"""
    payload = data(call("GET", f"/api/v1/runs/{run_id}"))
    for rnd in payload.get("evaluationRounds") or []:
        for item in sorted(rnd.get("items") or [],
                           key=lambda row: row.get("executionOrder") or 0):
            reason = str(item.get("reason") or "").replace("\n", " ")
            print(f"          · {item.get('evaluatorKey'):<14} {reason[:150]}")


def wait_until_done(experiment_id: str) -> list[dict]:
    """等所有 Run 到终态。**不领任务**：领取由 Worker 按消息里的 id 自己完成。"""
    deadline = time.monotonic() + TIMEOUT_MINUTES * 60
    last_line = ""
    runs: list[dict] = []
    while time.monotonic() < deadline:
        runs = paged(f"/api/v1/experiments/{experiment_id}/runs")
        counts: dict[str, int] = {}
        for item in runs:
            counts[item.get("status") or "?"] = counts.get(item.get("status") or "?", 0) + 1
        line = "  ".join(f"{key}={value}" for key, value in sorted(counts.items()))
        pending = [item for item in runs if item.get("status") not in TERMINAL]
        if line != last_line:
            print(f"      {line}{'' if not pending else f'  剩余 {len(pending)}'}")
            last_line = line
        if not pending:
            return runs
        time.sleep(5)
    print(f"      超过 {TIMEOUT_MINUTES:g} 分钟仍未收敛，先停下（Run 仍在库里，可继续观察）")
    return runs


# ---------------------------------------------------------------------- 主流程


def main() -> int:
    flags = {item for item in sys.argv[1:] if item.startswith("--")}
    no_wait = "--no-wait" in flags
    prepare_only = "--prepare" in flags
    suffix = uuid.uuid4().hex[:8]

    status = worker_status()
    capabilities = status.get("capabilities") or []
    consumer = status.get("consumer") or {}
    print(f"[1/8] Worker {status.get('workerId')} 能力={capabilities}")
    print(f"      runner={status.get('runner')} "
          f"executable={(status.get('runnerDetail') or {}).get('executable')}")
    if not consumer.get("connected"):
        raise SystemExit(
            "Worker 没有连 RabbitMQ：这条链路要求「服务端发 run.ready → Worker 按消息里的 "
            "runId 走 claim-one」。请用 WORKER_RABBITMQ_ENABLED=true 重启 Worker。")
    print(f"      消息通道已连接 queue={consumer.get('queue')}")

    version_id = ensure_agent()
    dataset_version_id = ensure_dataset()
    plan_version_id = ensure_plan()
    print(f"[2/8] 资源就绪：agentVersion={version_id} datasetVersion={dataset_version_id} "
          f"planVersion={plan_version_id}")
    if prepare_only:
        return 0

    experiment = data(call("POST", "/api/v1/experiments", {
        "name": f"真实 CLI 修复-{suffix}", "mode": "ONLINE",
        "datasetVersionId": dataset_version_id,
        "evaluationPlanVersionId": plan_version_id,
        "config": {"budget": {"maxCostUsd": 5.0}},
        "targets": [{"targetKey": "cli",
                     "displayName": os.environ.get("E2E_TARGET_NAME", "本地 CLI"),
                     "agentVersionId": version_id, "repeatCount": 1}]}))
    print(f"[3/8] 实验 {experiment['id']} 已创建")

    call("POST", f"/api/v1/experiments/{experiment['id']}/start", {}, key=f"start-{suffix}")
    runs = paged(f"/api/v1/experiments/{experiment['id']}/runs")
    print(f"[4/8] 已开始，入队 {len(runs)} 条 Run")
    for item in runs:
        print(f"      {item['id']}  {item.get('caseKey')}")

    (ROOT / "tmp" / "e2e" / "experiment.json").write_text(
        json.dumps({"experimentId": experiment["id"]}, ensure_ascii=False), encoding="utf-8")

    if no_wait:
        print("[5/8] --no-wait：实验已开始，等 Worker 自己领")
        return 0

    print("[5/8] 等待 Worker 按消息里的 runId 领取并执行（不手动触发）")
    runs = wait_until_done(experiment["id"])

    print("[6/8] 结论")
    for item in runs:
        print(f"      {item.get('caseKey'):<22} {summarize(item['id'], item.get('status'))}")

    print("[7/8] 各项理由")
    for item in runs:
        print(f"      {item.get('caseKey')}")
        print_reasons(item["id"])

    done = [item for item in runs if item.get("status") == "COMPLETED"]
    print(f"[8/8] {len(done)}/{len(runs)} 条 Run 正常收口")
    return 0 if len(done) == len(runs) else 2


if __name__ == "__main__":
    sys.exit(main())
