"""一个假的 OpenAI 兼容服务，用来在没有 API Key 的情况下验证真实调用链路。

它实现了 POST /v1/chat/completions，行为规则：
    - 小深：只要最后一条不是自己说的，就接话
    - 小智：只在别人（小深）说完之后接一句，其余时候弃权
    - 自发轮（situation 里带「安静」）：小智会主动开个话题
    - 其它角色：返回一句提示，方便你发现配置没对上

启动：
    python tools/fake_openai_server.py --port 8321

然后用 tools/config.fake.json 启动群聊：
    python main.py --config tools/config.fake.json --once "大家好"
"""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DENY = "无需回答"


def decide(system_prompt: str, last_speaker: str, situation: str) -> str:
    """根据角色、"上一条是谁说的"和当前局面决定回不回复。

    正常轮次里能形成「Host → 小深 → 小智」的链式对话；
    自发轮里小智会主动抛话题，用来验证 auto chat 这条链路。
    """
    idle = "安静" in situation
    if "你是「小深」" in system_prompt:
        return DENY if last_speaker == "小深" else "收到，我是小深，这条我接了。"
    if "你是「小智」" in system_prompt:
        if idle:
            return "话说回来，有没有人想过换一种做法？"
        return "我觉得吧，这个结论还得再想想。" if last_speaker == "小深" else DENY
    return "（假服务：没认出我是谁，检查一下系统提示词）"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        self._send(200, {"status": "ok", "hint": "POST /v1/chat/completions"})

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": {"message": f"unknown path {self.path}"}})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send(400, {"error": {"message": f"bad request: {exc}"}})
            return

        messages = payload.get("messages") or []
        system_prompt = next(
            (m.get("content", "") for m in messages if m.get("role") == "system"), ""
        )
        user_content = next(
            (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), ""
        )

        # 顺手校验一下客户端发来的 payload 结构：{"history": [...], "situation": "..."}
        try:
            parsed = json.loads(user_content)
            history = parsed["history"]
            situation = parsed.get("situation", "")
            assert isinstance(history, list) and history
            assert all(
                isinstance(item, dict) and "name" in item and "message" in item
                for item in history
            )
            assert isinstance(situation, str)
        except Exception as exc:  # noqa: BLE001
            self._send(400, {"error": {"message": f"payload 结构不合法: {exc}"}})
            return

        print(
            f"[fake] {len(history)} 条历史，最后一条来自 {history[-1]['name']}，"
            f"局面：{situation[:20] or '（空）'}",
            flush=True,
        )

        self._send(
            200,
            {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": payload.get("model", "fake"),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": decide(system_prompt, history[-1]["name"], situation),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            },
        )

    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        pass  # 关掉默认的访问日志，输出留给 [fake] 那行


def main() -> None:
    parser = argparse.ArgumentParser(description="假的 OpenAI 兼容服务")
    parser.add_argument("--port", type=int, default=8321)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[fake] 假 OpenAI 服务已启动：http://{args.host}:{args.port}/v1", flush=True)
    print("[fake] Ctrl-C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[fake] 已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
