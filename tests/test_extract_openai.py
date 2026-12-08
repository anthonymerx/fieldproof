"""Exercise the HTTP, CLI and review paths with authored Chat Completions replies."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from fieldproof.cli import app
from fieldproof.document.loader import load_pdf
from fieldproof.extract import ExtractionError, OpenAIExtractor
from fieldproof.schemas import Invoice
from fieldproof.server.app import app as server_app

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def endpoint():
    data = json.loads((EXAMPLES / "fixtures/invoice.json").read_text())["data"]
    message = {"role": "assistant", "content": json.dumps(data)}
    reply = {
        "model": "recorded-invoice",
        "choices": [{"finish_reason": "stop", "message": message}],
    }
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/", reply, requests
        finally:
            server.shutdown()
            thread.join()


def test_cli_checks_claims_and_submits_strict_schema(endpoint, tmp_path, monkeypatch):
    url, _, requests = endpoint
    monkeypatch.setenv("FIELDPROOF_OPENAI_API_KEY", "test-only")
    out = tmp_path / "result.json"
    result = CliRunner().invoke(
        app,
        [
            "extract",
            str(EXAMPLES / "invoice.pdf"),
            "--provider",
            "openai",
            "--model",
            "invoice",
            "--base-url",
            url,
            "--max-tokens",
            "4096",
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    path, auth, body = requests[0]
    assert path == "/v1/chat/completions" and auth == "Bearer test-only"
    assert body["model"] == "invoice" and body["max_completion_tokens"] == 4096
    assert "=== Page 1 ===" in body["messages"][1]["content"]
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    schema = fmt["json_schema"]["schema"]
    for obj in [schema, *schema["$defs"].values()]:
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == set(obj["properties"])

    saved = json.loads(out.read_bytes())
    assert saved["provider"] == "openai" and saved["model"] == "recorded-invoice"
    statuses = {field["path"]: field["status"] for field in saved["report"]["fields"]}
    assert statuses["vendor_name"] == "verified" and statuses["po_number"] == "unsupported"


def test_review_server_uses_configured_endpoint(endpoint, monkeypatch):
    url, _, requests = endpoint
    monkeypatch.setenv("FIELDPROOF_OPENAI_BASE_URL", url)
    monkeypatch.setenv("FIELDPROOF_OPENAI_MODEL", "invoice")
    monkeypatch.delenv("FIELDPROOF_OPENAI_API_KEY", raising=False)
    with TestClient(server_app) as client:
        doc = client.post(
            "/api/documents",
            files={
                "file": (
                    "invoice.pdf",
                    (EXAMPLES / "invoice.pdf").read_bytes(),
                    "application/pdf",
                )
            },
        ).json()["id"]
        try:
            result = client.post(
                f"/api/documents/{doc}/extract", data={"schema": "invoice", "provider": "openai"}
            )
            assert result.status_code == 200, result.text
            assert result.json()["provider"] == "openai"
            assert requests[0][1] is None
        finally:
            client.delete(f"/api/documents/{doc}")


@pytest.mark.parametrize(
    ("choice", "error"),
    [
        ({"finish_reason": "length"}, "cut off"),
        ({"finish_reason": "stop", "message": {"refusal": "declined"}}, "declined"),
        ({"finish_reason": "stop", "message": {"content": '{"a":1,"a":2}'}}, "duplicate"),
        ({"finish_reason": "stop", "message": {"content": '{"unreviewed":5}'}}, "schema"),
        ({"finish_reason": "stop", "message": {"content": "bad"}}, "valid JSON"),
    ],
)
def test_invalid_or_incomplete_reply(endpoint, choice, error):
    url, reply, _ = endpoint
    reply["choices"] = [choice]
    with pytest.raises(ExtractionError, match=error):
        OpenAIExtractor(url, "invoice").extract(load_pdf(EXAMPLES / "invoice.pdf"), Invoice)
