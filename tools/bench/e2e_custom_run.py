"""端到端实验：CUSTOM Runner + 真实 claude CLI + repopilot-bench 题库。

做的事情和网页上点一遍完全一样，只是走 HTTP：
创建 Agent(CUSTOM) -> 导入 2 道题 -> 发布数据集 -> 评测方案(test.command/pytest.repo)
-> 建实验 -> 开始 -> 等 Worker 领任务。

用法：python tools/bench/e2e_custom_run.py [--base http://127.0.0.1:18080]
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

BASE = "http://127.0.0.1:18080"
ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "examples" / "bench-cases.jsonl"
WANTED = ("bench-semver-range", "bench-path-matcher")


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
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"POST {path} -> {exc.code}\n{detail}") from None


def data(response: dict) -> dict:
    payload = response.get("data")
    return payload if isinstance(payload, dict) else {}


def main() -> int:
    args = [item for item in sys.argv[1:] if not item.startswith("--")]
    wanted_keys = tuple(args) if args else WANTED
    suffix = uuid.uuid4().hex[:8]
    wanted = [line for line in CASES.read_text(encoding="utf-8").splitlines()
              if json.loads(line)["caseKey"] in wanted_keys]
    if len(wanted) != len(wanted_keys):
        raise SystemExit("题库文件里找不到预期的 caseKey，先跑 tools/bench/export_cases.py")
    print(f"[1/8] 导入 {len(wanted)} 道题：{', '.join(wanted_keys)}")

    evaluator = next(item for item in
                     data(call("GET", "/api/v1/evaluators?page=1&pageSize=100"))["items"]
                     if item["evaluatorKey"] == "test.command")
    print(f"      算子 test.command = {evaluator['id']}")

    agent = data(call("POST", "/api/v1/agents", {
        "code": f"cli-agent-{suffix}", "name": "真实 CLI Agent", "agentType": "CODING"}))
    version = data(call("POST", f"/api/v1/agents/{agent['id']}/versions", {
        "runnerType": "CUSTOM", "config": {"model": "cli-default"}}))
    call("POST", f"/api/v1/agent-versions/{version['id']}/publish", {})
    print(f"[2/8] AgentVersion {version['id']} (CUSTOM) 已发布")

    dataset = data(call("POST", "/api/v1/datasets", {
        "code": f"cli-ds-{suffix}", "name": "SWE-bench 轻量题库"}))
    dataset_version = data(call("POST", f"/api/v1/datasets/{dataset['id']}/versions",
                                {"description": "bench-cases"}))
    receipt = data(upload(f"/api/v1/dataset-versions/{dataset_version['id']}/cases:import",
                          "bench-cases.jsonl", ("\n".join(wanted) + "\n").encode(),
                          f"import-{suffix}"))
    call("POST", f"/api/v1/dataset-versions/{dataset_version['id']}/publish", {})
    print(f"[3/8] 数据集 {dataset_version['id']} 已发布，导入 {len(wanted)} 条")

    plan = data(call("POST", "/api/v1/evaluation-plans", {
        "code": f"cli-plan-{suffix}", "name": "代码修复评测"}))
    plan_version = data(call("POST", f"/api/v1/evaluation-plans/{plan['id']}/versions", {
        "config": {"threshold": 0.5},
        "items": [{"evaluatorDefinitionId": evaluator["id"], "executionOrder": 1,
                   "required": True, "config": {"commandKey": "pytest.repo"}}]}))
    call("POST", f"/api/v1/evaluation-plan-versions/{plan_version['id']}/publish", {})
    print(f"[4/8] 评测方案 {plan_version['id']} 已发布（pytest.repo）")

    experiment = data(call("POST", "/api/v1/experiments", {
        "name": f"真实 CLI 修复-{suffix}", "mode": "ONLINE",
        "datasetVersionId": dataset_version["id"],
        "evaluationPlanVersionId": plan_version["id"],
        "config": {"budget": {"maxCostUsd": 5.0}},
        "targets": [{"targetKey": "cli", "displayName": "claude CLI",
                     "agentVersionId": version["id"], "repeatCount": 1}]}))
    print(f"[5/8] 实验 {experiment['id']} 已创建")

    call("POST", f"/api/v1/experiments/{experiment['id']}/start", {}, key=f"start-{suffix}")
    print("[6/8] 实验已开始（Run 已入队）")

    runs = data(call("GET", f"/api/v1/experiments/{experiment['id']}/runs?page=1&pageSize=20"))
    print(f"[7/8] Run 数量：{runs.get('total', len(runs.get('items', [])))}")
    for item in runs.get("items", []):
        print(f"      {item['id']}  case={item.get('caseKey')}  status={item.get('status')}")

    (ROOT / "tmp" / "e2e" / "experiment.json").write_text(
        json.dumps({"experimentId": experiment["id"]}, ensure_ascii=False), encoding="utf-8")
    print("[8/8] 已开始；接下来由 Worker 领取执行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
