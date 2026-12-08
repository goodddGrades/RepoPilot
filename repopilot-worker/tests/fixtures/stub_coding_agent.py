#!/usr/bin/env python
"""桩 Coding Agent CLI。

存在意义：让"真实 Runner 适配器"的测试在 CI 上**可重复、零外部依赖、零费用**。
它模拟一个 Coding Agent CLI 的外部行为（读 stdin、写 JSON 信封、按模式失败），
被测的是 RepoPilot 侧适配器的正确性，不是 CLI 本身。

行为由环境变量 ``STUB_MODE`` 选择：

===============  ==========================================================
ok               正常返回，带 token 与成本
structured        返回带 ```json 代码块的结构化答案
empty             退出码 0 但内容为空
crash             退出码 2，stderr 里含疑似凭据（验证脱敏）
notjson           输出不是 JSON（验证协议错误处理）
unauthenticated   退出码 0、stdout 空、stderr 提示未登录（验证单独识别为"去登录"）
upstream-error    is_error 信封（验证上游错误可重试）
max-turns        轮次耗尽：非 0 退出码 + ``terminal_reason=max_turns``（验证不重试）
max-turns-silent 轮次耗尽但退出码 0、stdout 空、只有 stderr（codebuddy 的真实形态）
denied-write     退出码 0、没改文件、``permission_denials`` 里记着 Edit（验证空补丁诊断）
usage-openai     OpenAI 命名的 usage（验证字段别名兼容）
hang              长时间挂起（验证超时）
child             派生子进程后挂起（验证进程组清理）
coder            在当前目录里改文件（验证代码修复模式与补丁采集）
apply-file       把 STUB_SOURCE_FILE 复制到 STUB_EDIT_FILE（模拟"套用一份已知修复"）
env-probe        输出"这些环境变量在本进程里存不存在"（验证子进程环境被清洗）
codebuddy-array  输出整个会话数组、结果信封在末尾（验证 codebuddy 的 json 形态）
===============  ==========================================================
"""

from __future__ import annotations

import json
import os
import sys
import time

MODE = os.environ.get("STUB_MODE", "ok")


def emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def main() -> int:
    argv = sys.argv[1:]
    stdin_text = sys.stdin.read()

    if "--version" in argv:
        print("stub-coding-agent 9.9.9")
        return 0

    if MODE == "hang":
        time.sleep(300)
        return 0

    if MODE == "child":
        import subprocess
        marker = os.environ.get("STUB_CHILD_MARKER", "survivor.txt")
        # 延迟必须远大于"超时触发 → 进程树 kill 完成"所需的时间。
        # 默认 8 秒：机器有负载时 taskkill 可能要几秒才真正落到孙进程上，
        # 余量不足会让本用例变成"测机器负载"而不是"测进程组清理"。
        # 用例侧会等过这个延迟点再断言，因此余量调大不会削弱断言。
        delay = os.environ.get("STUB_CHILD_DELAY_SECONDS", "8")
        # 用 json.dumps 传路径：Windows 反斜杠不能直接进代码字符串
        code = (f"import time, pathlib; time.sleep({delay}); "
                f"pathlib.Path({json.dumps(marker)}).write_text('alive')")
        subprocess.Popen([sys.executable, "-c", code])
        time.sleep(300)
        return 0

    if MODE == "crash":
        # 故意包含疑似密钥：适配器必须脱敏，不能让它进事件或错误消息
        print("boom: api_key=SECRET-VALUE token=abc123", file=sys.stderr)
        return 2

    if MODE == "notjson":
        print("this is definitely not json")
        return 0

    if MODE == "env-probe":
        # 只报告"在不在"，不打印值：验证宿主注入的身份变量没被继承下来。
        keys = ("CODEBUDDY_CONFIG_DIR", "CODEBUDDY_HOST", "CLIENT_INFO_PLUGIN_NAME",
                "WORKBUDDY_APP_VERSION", "ACC_PRODUCT_CONFIG_PATH",
                "NODE_OPTIONS", "BASH_ENV", "PYTHONPATH", "PATH")
        print(json.dumps({"env": {key: key in os.environ for key in keys}}))
        return 0

    if MODE == "codebuddy-array":
        # codebuddy 的 --output-format json 给的是**整个会话数组**（格式化过多行），
        # 结果信封在末尾的 {"type": "result"}，字段与 claude 的单个对象一致。
        # 把数组当对象解析会误判成 RUNNER_RESPONSE_MALFORMED。
        print(json.dumps([
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "fix add()"}]},
            {"type": "reasoning", "content": "let me look"},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "done"}]},
            {"type": "result", "subtype": "success", "is_error": False, "result": "done",
             "usage": {"input_tokens": 100, "output_tokens": 20,
                       "cache_creation_input_tokens": 0, "cache_read_input_tokens": 40},
             "total_cost_usd": 0.01, "num_turns": 3, "permission_denials": []},
        ], indent=2))
        return 0

    if MODE == "unauthenticated":
        # codebuddy 未登录时就是这个形态：退出码 0、stdout 空、错误只在 stderr。
        # 不单独识别就会归给"输出不是合法 JSON 对象"，用户看不到"去登录"这条指引。
        print("Authentication required. Please use /login command to sign in to your account",
              file=sys.stderr)
        return 0

    if MODE == "upstream-error":
        emit({"is_error": True, "result": "upstream overloaded"})
        return 0

    if MODE == "apply-file":
        # 用于端到端演练：把一份准备好的源文件覆盖进工作区，等价于"Agent 套用了正确修复"。
        # 走文件而不是环境变量，是为了绕开多行内容在命令行/环境里的转义问题。
        source = os.environ["STUB_SOURCE_FILE"]
        target = os.environ["STUB_EDIT_FILE"]
        with open(source, encoding="utf-8") as handle:
            text = handle.read()
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        emit({"is_error": False, "result": f"已按参考实现更新 {target}。",
              "subtype": "success", "num_turns": 3,
              "usage": {"input_tokens": 1200, "output_tokens": 180},
              "total_cost_usd": 0.012})
        return 0

    if MODE == "max-turns":
        # 真实 claude 在撞上 --max-turns 时就是这个形态：退出码 1、
        # is_error=true、terminal_reason=max_turns。改动可能已经写进去了。
        edited = os.environ.get("STUB_EDIT_FILE", "")
        if edited:
            with open(edited, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(os.environ.get("STUB_EDIT_TEXT", ""))
        emit({"is_error": True, "result": None, "subtype": "error_max_turns",
              "terminal_reason": "max_turns", "num_turns": 9,
              "usage": {"input_tokens": 500, "output_tokens": 40},
              "total_cost_usd": 0.03})
        return 1

    if MODE == "max-turns-silent":
        # 真实 codebuddy 撞上 --max-turns 时的形态，比 claude 隐蔽得多：
        # 退出码 **0**、stdout **完全为空**，只在 stderr 留一行。
        # 不单独识别就会一路走到"输出不是合法 JSON"，把"没做完"报成"协议坏了"。
        edited = os.environ.get("STUB_EDIT_FILE", "")
        if edited:
            with open(edited, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(os.environ.get("STUB_EDIT_TEXT", ""))
        print("Max turns (8) exceeded", file=sys.stderr)
        return 0

    if MODE == "denied-write":
        emit({"is_error": False, "result": "我需要修改文件，但被拒绝了。",
              "subtype": "success", "num_turns": 2,
              "permission_denials": [{"tool_name": "Edit", "tool_use_id": "x",
                                      "tool_input": {"file_path": "pkg/core.py"}}],
              "usage": {"input_tokens": 30, "output_tokens": 9}})
        return 0

    if MODE == "usage-openai":
        # 兼容 OpenAI 命名的 CLI：prompt_tokens / completion_tokens / 嵌套的 cached_tokens
        emit({"is_error": False, "result": "done",
              "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                        "total_tokens": 150,
                        "prompt_tokens_details": {"cached_tokens": 64}},
              "cost_usd": 0.004})
        return 0

    if MODE == "empty":
        emit({"is_error": False, "result": "",
              "usage": {"input_tokens": 3, "output_tokens": 0}})
        return 0

    if MODE == "coder":
        # 模拟一个 Coding Agent 的真实动作：在当前工作目录里改文件 / 建文件。
        # 路径与内容都从环境变量来，避免把测试数据硬编码进桩脚本。
        edited = os.environ.get("STUB_EDIT_FILE", "")
        text = os.environ.get("STUB_EDIT_TEXT", "")
        created = os.environ.get("STUB_NEW_FILE", "")
        created_text = os.environ.get("STUB_NEW_TEXT", "")
        if edited:
            with open(edited, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        if created:
            os.makedirs(os.path.dirname(created) or ".", exist_ok=True)
            with open(created, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(created_text)
        emit({"is_error": False, "result": "已修复 add()：改为求和。",
              "usage": {"input_tokens": 21, "output_tokens": 13},
              "stubStdinLength": len(stdin_text)})
        return 0

    base = {
        "is_error": False,
        "modelUsage": {"stub-model": {}},
        "usage": {"input_tokens": 11, "output_tokens": 7},
        "total_cost_usd": 0.0021,
        "stubStdinLength": len(stdin_text),
    }

    if MODE == "structured":
        base["result"] = ('答案是 4。\n\n```json\n'
                          '{"answer": "4", "confidence": 0.9}\n```')
        emit(base)
        return 0

    if MODE == "structured-number":
        # 模型回数字而非字符串：适配器必须归一化，否则输出结构会随模型摇摆
        base["result"] = '391\n\n```json\n{"answer": 391}\n```'
        emit(base)
        return 0

    base["result"] = f"stub answer（收到 {len(stdin_text)} 字符输入）"
    emit(base)
    return 0


if __name__ == "__main__":
    sys.exit(main())