import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ai_team.config import Config, RoleConfig, RunConfig
from ai_team.llm import LLMClient


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        model = payload.get("model")
        self.server.requests.append(model)
        if model == "primary":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"primary down")
            return
        body = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": "fallback ok",
                            "tool_calls": [],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LLMFallbackTests(unittest.TestCase):
    def test_primary_500_switches_to_fallback_model(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            role = RoleConfig(
                name="worker",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="x",
                model="primary",
                fallback_model="fallback",
                max_retries=1,
                request_timeout_seconds=10,
            )
            config = Config(
                root=Path("/tmp"),
                config_path=None,
                raw={},
                roles={"worker": role, "judge": role},
                run=RunConfig(workspace=Path("/tmp/ws"), team_dir=Path("/tmp/team")),
            )
            client = LLMClient(config, role)
            response = client.complete([{"role": "user", "content": "hi"}])
            self.assertEqual(response.content, "fallback ok")
            self.assertEqual(response.model, "fallback")
            self.assertEqual(server.requests, ["primary", "fallback"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
