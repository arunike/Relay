"""Offline model endpoint for integration tests. Nothing leaves the machine.

Speaks just enough of the Anthropic Messages, OpenAI Chat Completions and
OpenAI Responses streaming formats for each CLI to finish a text-only turn.
Every request body is appended to a log so tests can check which earlier
messages a resumed session actually sent.
"""

import json, sys, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPLY = "Stub reply ✓ 中文 **bold**\n```python\nprint('hi')\n```"


def _texts(body):
    """Flatten every string found in a request so tests can search it."""
    out = []

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(body.get("messages", body.get("input", [])))
    return "\n".join(out)


def _last_user(body):
    msgs = body.get("messages") or body.get("input") or []
    if isinstance(msgs, str):
        return msgs
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            parts = [p.get("text", "") for p in c or [] if isinstance(p, dict)]
            return "\n".join(p for p in parts if p)
    return ""


def reply_for(body):
    # Echo a token from the prompt so each reply is unique and traceable.
    last = _last_user(body)
    tag = next((w for w in last.split() if w.startswith("RLY-")), "RLY-none")
    return REPLY + "\n" + tag


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log_path = None
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, sse=None):
        self.send_response(code)
        if sse is not None:
            payload = "".join(sse).encode()
            self.send_header("Content-Type", "text/event-stream")
        else:
            payload = json.dumps(obj).encode()
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        models = [{"id": m, "object": "model", "type": "model", "display_name": m}
                  for m in ("stub-model", "claude-sonnet-4-5", "gpt-5")]
        self._send(200, {"object": "list", "data": models, "has_more": False})

    def do_HEAD(self):
        self._send(200, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        path = self.path.split("?")[0]
        if self.log_path:
            with self.lock, open(self.log_path, "a") as f:
                f.write(json.dumps({"path": path, "text": _texts(body),
                                    "last_user": _last_user(body)}, ensure_ascii=False) + "\n")
        if path.endswith("/count_tokens"):
            return self._send(200, {"input_tokens": 10})
        text = reply_for(body)
        if path.endswith("/messages"):
            return self.anthropic(body, text)
        if path.endswith("/chat/completions"):
            return self.chat(body, text)
        if path.endswith("/responses"):
            return self.openai_responses(body, text)
        self._send(404, {"error": {"type": "not_found", "message": path}})

    def anthropic(self, body, text):
        mid = "msg_" + uuid.uuid4().hex
        usage = {"input_tokens": 10, "output_tokens": 10}
        message = {"id": mid, "type": "message", "role": "assistant",
                   "model": body.get("model", "stub-model"), "content": [],
                   "stop_reason": None, "stop_sequence": None, "usage": usage}
        if not body.get("stream"):
            message.update(content=[{"type": "text", "text": text}], stop_reason="end_turn")
            return self._send(200, message)
        ev = lambda t, d: f"event: {t}\ndata: {json.dumps(d)}\n\n"
        self._send(200, sse=[
            ev("message_start", {"type": "message_start", "message": message}),
            ev("content_block_start", {"type": "content_block_start", "index": 0,
                                       "content_block": {"type": "text", "text": ""}}),
            ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "text_delta", "text": text}}),
            ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ev("message_delta", {"type": "message_delta",
                                 "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                 "usage": {"output_tokens": 10}}),
            ev("message_stop", {"type": "message_stop"}),
        ])

    def chat(self, body, text):
        cid = "chatcmpl-" + uuid.uuid4().hex
        model = body.get("model", "stub-model")
        usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
        if not body.get("stream"):
            return self._send(200, {"id": cid, "object": "chat.completion", "model": model,
                                    "choices": [{"index": 0, "finish_reason": "stop",
                                                 "message": {"role": "assistant", "content": text}}],
                                    "usage": usage})
        chunk = lambda delta, fin=None, **kw: "data: " + json.dumps(dict(
            id=cid, object="chat.completion.chunk", created=0, model=model,
            choices=[{"index": 0, "delta": delta, "finish_reason": fin}], **kw)) + "\n\n"
        self._send(200, sse=[chunk({"role": "assistant", "content": ""}), chunk({"content": text}),
                             chunk({}, "stop", usage=usage), "data: [DONE]\n\n"])

    def openai_responses(self, body, text):
        rid, iid = "resp_" + uuid.uuid4().hex, "msg_" + uuid.uuid4().hex
        item = {"type": "message", "id": iid, "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}]}
        usage = {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0},
                 "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 0},
                 "total_tokens": 20}
        resp = {"id": rid, "object": "response", "status": "in_progress",
                "model": body.get("model", "stub-model"), "output": []}
        ev = lambda d: f"event: {d['type']}\ndata: {json.dumps(d)}\n\n"
        done = dict(resp, status="completed", output=[item], usage=usage)
        self._send(200, sse=[
            ev({"type": "response.created", "response": resp}),
            ev({"type": "response.output_item.added", "output_index": 0,
                "item": dict(item, status="in_progress", content=[])}),
            ev({"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
                "item_id": iid, "delta": text}),
            ev({"type": "response.output_item.done", "output_index": 0, "item": item}),
            ev({"type": "response.completed", "response": done}),
        ])


def serve(port=0, log_path=None):
    Handler.log_path = log_path
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    s = serve(int(sys.argv[1]) if len(sys.argv) > 1 else 0,
              Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    print(s.server_address[1], flush=True)
    threading.Event().wait()
