"""白板化模型轉接層測試：OpenAI-compatible 串流、視覺轉換、環境變數金鑰隔離與本機權限邊界。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import ConfigManager
from app.db import Database
from app.main import create_app
from app.services.ai_runtime import convert_messages_to_openai


class _MockOpenAIState:
    def __init__(self) -> None:
        self.last_auth: str = ""
        self.last_body: dict[str, Any] = {}
        self.stream_chunks: list[str] = ["你", "好，", "這是測試。"]


def _start_mock_openai_server(state: _MockOpenAIState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                state.last_auth = self.headers.get("Authorization", "")
                payload = json.dumps({"data": [{"id": "mock-decision-1"}, {"id": "mock-vision-1"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/v1/chat/completions":
                state.last_auth = self.headers.get("Authorization", "")
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                state.last_body = json.loads(raw.decode("utf-8"))
                if state.last_body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for piece in state.stream_chunks:
                        evt = {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                        self.wfile.write(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    out = {
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "".join(state.stream_chunks)},
                                "finish_reason": "stop",
                            }
                        ]
                    }
                    payload = json.dumps(out, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1"


def test_convert_messages_to_openai_vision_toggle():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "describe", "images": ["QUJD"]},
    ]
    with_img = convert_messages_to_openai(msgs, allow_images=True)
    assert isinstance(with_img[1]["content"], list)
    assert with_img[1]["content"][1]["type"] == "image_url"
    assert with_img[1]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"

    no_img = convert_messages_to_openai(msgs, allow_images=False)
    assert no_img[1]["content"] == "describe"


def test_openai_compat_health_chat_stream_and_secret_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mock_state = _MockOpenAIState()
    server, base_url = _start_mock_openai_server(mock_state)
    secret_val = "sk-test-env-only-never-leak"
    monkeypatch.setenv("PARA_TEST_LLM_KEY", secret_val)

    data_dir = tmp_path / "data"
    media_root = tmp_path / "library"
    data_dir.mkdir()
    media_root.mkdir()

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "ai_provider": "openai_compat",
            "ai_openai_base_url": base_url,
            "ai_openai_api_key_env": "PARA_TEST_LLM_KEY",
            "ai_openai_model": "mock-decision-1",
            "ai_openai_vision": True,
        }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    client = TestClient(app, client=("127.0.0.1", 50000))

    try:
        assert client.post("/api/auth/setup", json={"password": "AdapterPass123!"}).status_code == 200

        # /api/settings 與 /api/ai/status 僅回傳布林 api_key_configured，絕不洩漏環境變數密鑰
        s_resp = client.get("/api/settings")
        assert s_resp.status_code == 200
        assert secret_val not in s_resp.text
        s_json = s_resp.json()
        assert s_json["ai_provider"] == "openai_compat"
        assert s_json["ai_openai_api_key_configured"] is True
        assert s_json["ai_openai_model"] == "mock-decision-1"
        assert s_json["ai_installed_models"] == ["mock-decision-1"]

        st_resp = client.get("/api/ai/status?health=1")
        assert st_resp.status_code == 200
        assert secret_val not in st_resp.text
        h = st_resp.json()["health"]
        assert h["provider"] == "openai_compat"
        assert h["reachable"] is True
        assert h["model_installed"] is True
        assert h["api_key_configured"] is True
        assert mock_state.last_auth == f"Bearer {secret_val}"

        # 非串流 chat()
        chat_res = app.state.ai_tagger.runtime.chat(
            {"model": "mock-decision-1", "messages": [{"role": "user", "content": "hi"}]}
        )
        assert chat_res["message"]["content"] == "你好，這是測試。"
        assert mock_state.last_body["model"] == "mock-decision-1"

        # 串流 stream_story_alchemy()（含 SSE [DONE]）
        events = list(
            app.state.ai_tagger.stream_story_alchemy(
                messages=[{"role": "user", "content": "測試一下"}],
                system_prompt="簡短回覆",
            )
        )
        deltas = "".join(e["text"] for e in events if e.get("type") == "delta")
        assert deltas == "你好，這是測試。"
        assert any(e.get("type") == "done" for e in events)
        assert mock_state.last_body["stream"] is True

        # 復讀煞車同樣保護 openai_compat 串流（period=3 需達 7 次重複）
        mock_state.stream_chunks = ["重複句" * 8]
        rep_events = list(
            app.state.ai_tagger.stream_story_alchemy(
                messages=[{"role": "user", "content": "測試復讀"}],
                system_prompt="簡短回覆",
            )
        )
        assert any(e.get("type") == "replace" for e in rep_events)

        # doctor.py --json 不洩漏金鑰值且回報正確後端
        import doctor

        rep = doctor.run_doctor()
        assert "ai_provider" in rep
        assert secret_val not in json.dumps(rep)

        # 參數校驗：拒絕明文密鑰寫入 ai_openai_api_key_env、拒絕無效 ai_provider
        assert client.patch("/api/settings", json={"ai_provider": "unknown_backend"}).status_code == 400
        assert client.patch("/api/settings", json={"ai_openai_api_key_env": "sk-raw-secret"}).status_code == 400
        assert client.patch("/api/settings", json={"ai_openai_base_url": "ftp://bad"}).status_code == 400
    finally:
        server.shutdown()
        server.server_close()
        db.close()
