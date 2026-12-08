"""Structured document extraction through an OpenAI-compatible chat endpoint."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from fieldproof.document.model import Document
from fieldproof.extract.base import (
    ExtractionError,
    ExtractionResult,
    read_extraction_json,
    validate_data,
)
from fieldproof.extract.prompt import SYSTEM_PROMPT, document_prompt

T = TypeVar("T", bound=BaseModel)


def _strict_schema(node: dict[str, Any]) -> None:
    """Require every property on the wire. Optional fields already accept null."""
    node.pop("default", None)
    if node.get("type") == "object":
        if node.get("additionalProperties", False) is not False:
            raise ExtractionError("strict structured output requires objects with named fields")
        node["additionalProperties"] = False
        node["required"] = list(node.get("properties", {}))
    for key in ("properties", "$defs"):
        for child in node.get(key, {}).values():
            _strict_schema(child)
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        for child in node.get(key, []):
            _strict_schema(child)
    if isinstance(node.get("items"), dict):
        _strict_schema(node["items"])


@dataclass
class OpenAIExtractor:
    base_url: str
    model: str
    api_key: str | None = field(default=None, repr=False)
    max_tokens: int = 16000

    def extract(self, document: Document, schema: type[T]) -> ExtractionResult:
        try:
            url = httpx.URL(self.base_url)
        except httpx.InvalidURL as exc:
            raise ExtractionError("invalid OpenAI-compatible base URL") from exc
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ExtractionError(
                "base URL must be an HTTP(S) API root without credentials, query or fragment"
            )
        if not self.model.strip() or self.max_tokens < 1:
            raise ExtractionError("supply a model name and a positive output token limit")

        wire_schema = schema.model_json_schema()
        _strict_schema(wire_schema)
        body = {
            "model": self.model,
            "max_completion_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": document_prompt(document)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema.__name__, "strict": True, "schema": wire_schema},
            },
        }
        try:
            with httpx.Client(timeout=300, trust_env=False) as client:
                response = client.post(
                    url.copy_with(path=url.path.rstrip("/") + "/chat/completions"),
                    json=body,
                    headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                )
        except httpx.RequestError as exc:
            raise ExtractionError(
                f"could not reach the chat endpoint ({type(exc).__name__})"
            ) from exc
        if not response.is_success:
            raise ExtractionError(
                f"chat endpoint returned HTTP {response.status_code}; check the URL, credentials, "
                "model name and support for strict JSON Schema"
            )
        reply = read_extraction_json(response.content, "chat response")
        choices = reply.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ExtractionError("expected one choice in the chat response")
        choice = choices[0]
        reason = choice.get("finish_reason")
        if reason == "length":
            raise ExtractionError("chat reply was cut off; increase --max-tokens")
        if reason != "stop":
            raise ExtractionError("chat extraction stopped without a complete answer")
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("refusal"):
            raise ExtractionError("chat endpoint declined or returned no assistant message")
        content = message.get("content")
        if not isinstance(content, str):
            raise ExtractionError("expected JSON text in the assistant message")
        payload = read_extraction_json(content, "chat reply")
        reported_model = reply.get("model")
        return ExtractionResult(
            schema_name=schema.__name__,
            data=validate_data(payload, schema, "chat reply"),
            provider="openai",
            model=reported_model
            if isinstance(reported_model, str) and reported_model
            else self.model,
        )
