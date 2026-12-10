"""AI requests and triage for ambiguous cases in the expense audit."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import anthropic
import httpx
import yaml

from .validators.base import ValidationResult

_config_path = Path(__file__).parent.parent / "config" / "ai.yaml"
with open(_config_path) as _f:
    _ai_cfg = yaml.safe_load(_f)

TEXT_MODEL: str = _ai_cfg.get("text_model", "claude-haiku-4-5")
VISION_MODEL: str = _ai_cfg.get("vision_model", "claude-haiku-4-5")
OPENAI_MODEL: str = _ai_cfg.get("openai_model", "gpt-5.4-mini")
MAX_TOKENS: int = _ai_cfg.get("max_tokens", 512)
MIN_AUTO_CORRECT_CONFIDENCE: float = _ai_cfg.get("min_auto_correct_confidence", 0.7)


def complete_prompt(
    *,
    instructions: str,
    prompt: str,
    max_tokens: int,
    image: tuple[bytes, str] | None = None,
) -> str:
    """Run a text or image prompt with the configured provider and return its text."""
    keys = {
        "anthropic": os.environ.get("ANTHROPIC_API_KEY", "").strip(),
        "openai": os.environ.get("OPENAI_API_KEY", "").strip(),
    }
    provider = os.environ.get("XERO_AUDIT_AI_PROVIDER", "").strip().lower()
    if not provider:
        if not any(keys.values()):
            raise RuntimeError("Set OPENAI_API_KEY or ANTHROPIC_API_KEY to use audit AI.")
        provider = "anthropic" if keys["anthropic"] else "openai"
    if provider not in keys:
        raise RuntimeError("Set XERO_AUDIT_AI_PROVIDER to 'anthropic' or 'openai'.")
    key = keys[provider]
    if not key:
        raise RuntimeError(f"Set {provider.upper()}_API_KEY to use the selected audit AI provider.")

    if image is not None:
        content_bytes, content_type = image
        media_type = content_type.split(";", 1)[0].strip()
        encoded = base64.standard_b64encode(content_bytes).decode("ascii")

    if provider == "openai":
        input_content: str | list[dict[str, Any]] = prompt
        if image is not None:
            input_content = [{"role": "user", "content": [
                {"type": "input_image", "image_url": f"data:{media_type};base64,{encoded}"},
                {"type": "input_text", "text": prompt},
            ]}]
        return _complete_openai(key, instructions, input_content, max_tokens)

    content: str | list[dict[str, Any]] = prompt
    if image is not None:
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": encoded}},
            {"type": "text", "text": prompt},
        ]
    with anthropic.Anthropic(api_key=key) as client:
        response = client.messages.create(
            model=VISION_MODEL if image is not None else TEXT_MODEL,
            max_tokens=max_tokens,
            system=instructions,
            messages=[{"role": "user", "content": content}],
        )
    return response.content[0].text if response.content else ""


def _complete_openai(
    key: str, instructions: str, input_content: str | list[dict[str, Any]], max_tokens: int,
) -> str:
    try:
        response = httpx.post(
            "https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": OPENAI_MODEL,
                "instructions": instructions,
                "input": input_content,
                "max_output_tokens": max_tokens,
                "store": False,
            },
            timeout=60,
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPStatusError as error:
        raise RuntimeError(f"OpenAI request failed (HTTP {error.response.status_code}).") from None
    except httpx.RequestError:
        raise RuntimeError("Could not reach OpenAI.") from None
    except ValueError:
        raise RuntimeError("OpenAI returned invalid JSON.") from None

    if not isinstance(body, dict) or not isinstance(body.get("output"), list):
        raise RuntimeError("OpenAI returned an invalid response.")
    status = body.get("status")
    if status == "incomplete":
        raise RuntimeError("OpenAI returned an incomplete response.")
    if status != "completed":
        raise RuntimeError("OpenAI could not complete the request.")
    try:
        return "".join(
            part["text"]
            for item in body["output"] if item["type"] == "message"
            for part in item["content"] if part["type"] == "output_text"
        )
    except (KeyError, TypeError):
        raise RuntimeError("OpenAI returned an invalid response.") from None


def _build_system_prompt() -> str:
    return f"""You are an expense auditor assistant. You receive a Xero expense record and a list of issues found by deterministic rules.

Your job: suggest corrections for ambiguous issues — wrong account codes, unclear descriptions, mismatched suppliers.

RULES:
- Reply ONLY with a JSON object. No prose, no explanation.
- Structure: {{ "suggestions": [ {{ "field": "AccountCode", "suggested_value": "420", "confidence": 0.85, "reason": "..." }} ] }}
- Confidence: 0.0–1.0. Below {MIN_AUTO_CORRECT_CONFIDENCE} = low confidence, do not suggest.
- Never suggest values you are not confident about.
- If no useful suggestions: return {{ "suggestions": [] }}
"""

SYSTEM_PROMPT = _build_system_prompt()


def get_ai_suggestions(result: ValidationResult, record: dict, chart_of_accounts: list[dict]) -> dict:
    """
    Ask the configured provider for suggestions on a flagged record.
    Returns a dict of field -> suggestion.
    """
    coa_summary = [
        {"code": a["Code"], "name": a["Name"], "type": a["Type"]}
        for a in chart_of_accounts[:100]  # keep context small
    ]

    user_message = json.dumps({
        "record_type": result.record_type,
        "record": {
            "ref": result.record_ref,
            "contact": record.get("Contact", {}).get("Name", ""),
            "total": record.get("Total"),
            "currency": record.get("CurrencyCode", ""),
            "line_items": [
                {
                    "description": l.get("Description", ""),
                    "account_code": l.get("AccountCode", ""),
                    "tax_type": l.get("TaxType", ""),
                    "quantity": l.get("Quantity"),
                    "unit_amount": l.get("UnitAmount"),
                }
                for l in record.get("LineItems", [])
            ],
        },
        "issues": [
            {"code": i.code, "field": i.field, "message": i.message}
            for i in result.issues
        ],
        "available_account_codes": coa_summary,
    }, indent=2)

    raw = complete_prompt(
        instructions=SYSTEM_PROMPT,
        prompt=user_message,
        max_tokens=MAX_TOKENS,
    )

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"suggestions": []}
