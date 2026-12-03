"""Zero-dependency local OpenAI-compatible stub server for offline tests."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
from urllib.parse import urlsplit


_REPLY_CHECK_KEYS = (
    "evidence",
    "subject",
    "negation",
    "time",
    "relationship",
    "major_events",
    "style",
)


class _StubThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class FakeOpenAIServer:
    """Local OpenAI-compatible HTTP server backed solely by the Python stdlib."""

    def __init__(
        self,
        chat_reply: str = "收到了，我知道了。",
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.chat_reply = chat_reply
        self.host = host
        self._requested_port = int(port)
        self._lock = threading.Lock()
        self._requests: list[dict[str, Any]] = []
        self._httpd: _StubThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    @property
    def base_url(self) -> str:
        display_host = "127.0.0.1" if self.host in ("", "0.0.0.0") else self.host
        return f"http://{display_host}:{self.port}/v1"

    @property
    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._requests)

    def clear_requests(self) -> None:
        with self._lock:
            self._requests.clear()

    def _record_request(self, body: dict[str, Any]) -> None:
        with self._lock:
            self._requests.append(body)

    def _build_content(self, body: dict[str, Any]) -> str:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return self.chat_reply

        first_msg = messages[0]
        first_content = first_msg.get("content", "") if isinstance(first_msg, dict) else ""
        if not isinstance(first_content, str):
            first_content = ""

        if "task=reply_check\n" in first_content:
            last_msg = messages[-1]
            last_content = last_msg.get("content", "") if isinstance(last_msg, dict) else ""
            value = json.loads(last_content)
            context = value["context"]
            ids = [ref["fact_id"] for ref in context.get("formal_memories", [])]
            verdict: dict[str, Any] = {
                "checks": dict.fromkeys(_REPLY_CHECK_KEYS, True),
                "approved": True,
                "violations": [],
                "used_memory_ids": ids,
                "claims": [{"text": value["result"]["reply"], "source_ids": ids}] if ids else [],
            }
            if context.get("recent_exchanges") or context.get("previous_exchange"):
                verdict["answer_grounding"] = {"status": "not_applicable", "source_ids": []}
            return json.dumps(verdict, ensure_ascii=False)

        if "task=fact_extraction\n" in first_content:
            return '{"facts": []}'
        if "task=memory_relation_scan\n" in first_content:
            return '{"matches": []}'
        if "task=memory_adjudication\n" in first_content:
            return '{"links": [], "new": []}'
        return self.chat_reply

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/health":
                    self._send_json(200, {"status": "ok"})
                    return
                self._send_json(404, {"error": {"message": f"Not found: {path}"}})

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                if path not in ("/v1/chat/completions", "/chat/completions"):
                    self._send_json(404, {"error": {"message": f"Not found: {path}"}})
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                raw_body = self.rfile.read(length) if length > 0 else b"{}"

                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": {"message": f"Invalid JSON: {exc}"}})
                    return

                if not isinstance(body, dict):
                    self._send_json(400, {"error": {"message": "Request body must be a JSON object"}})
                    return

                owner._record_request(body)

                try:
                    content = owner._build_content(body)
                except (KeyError, TypeError, ValueError) as exc:
                    self._send_json(400, {"error": {"message": f"Invalid task payload: {exc}"}})
                    return

                response = {
                    "id": "chatcmpl-fake-001",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body.get("model", "deepseek-v4-pro"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 6,
                        "total_tokens": 18,
                    },
                }
                self._send_json(200, response)

        return _Handler

    def start(self) -> FakeOpenAIServer:
        if self._httpd is not None:
            return self
        self._httpd = _StubThreadingHTTPServer((self.host, self._requested_port), self._make_handler())
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"fake-openai-{self.port}",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> FakeOpenAIServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def _main() -> None:
    parser = argparse.ArgumentParser(description="Run a local OpenAI-compatible fake server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=0, help="Bind port (default: 0 for ephemeral)")
    parser.add_argument("--chat-reply", default="收到了，我知道了。", help="Default chat completion reply")
    args = parser.parse_args()

    stop_event = threading.Event()
    with FakeOpenAIServer(chat_reply=args.chat_reply, host=args.host, port=args.port) as server:
        print(server.base_url, flush=True)
        try:
            while not stop_event.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    _main()
