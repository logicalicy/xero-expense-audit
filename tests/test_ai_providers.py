import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import anthropic
import click
import pypdf
import pytest
from click.testing import CliRunner

from src.validators.base import ValidationResult


OPENAI_URL = "https://api.openai.com/v1/responses"


@pytest.fixture(autouse=True)
def isolated_credentials(monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "XERO_AUDIT_AI_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(anthropic, "Anthropic", Mock(side_effect=AssertionError("Unexpected Anthropic call")))


def openai_output(text):
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ],
    }


def triage():
    from src.ai_handler import get_ai_suggestions

    return get_ai_suggestions(ValidationResult("Bill", "invoice-1", "BILL-1"), {}, [])


@pytest.mark.parametrize(
    ("anthropic_key", "openai_key", "override", "provider"),
    [
        (False, True, None, "openai"),
        (True, False, None, "anthropic"),
        (True, True, None, "anthropic"),
        (True, True, "openai", "openai"),
        (True, True, "anthropic", "anthropic"),
    ],
)
def test_triage_uses_selected_provider(
    monkeypatch, httpx_mock, anthropic_key, openai_key, override, provider,
):
    if anthropic_key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test")
    if openai_key:
        monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    if override:
        monkeypatch.setenv("XERO_AUDIT_AI_PROVIDER", override)

    expected = {"suggestions": [{"field": "AccountCode", "suggested_value": "420"}]}
    response_text = json.dumps(expected)
    if provider == "openai":
        httpx_mock.add_response(url=OPENAI_URL, method="POST", json=openai_output(response_text))
    else:
        anthropic_client = MagicMock()
        create_message = anthropic_client.return_value.__enter__.return_value.messages.create
        create_message.return_value = SimpleNamespace(content=[SimpleNamespace(text=response_text)])
        monkeypatch.setattr(anthropic, "Anthropic", anthropic_client)

    assert triage() == expected
    if provider == "openai":
        request = httpx_mock.get_request()
        payload = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer openai-test"
        assert payload["model"] == "gpt-5.4-mini"
        assert payload["store"] is False
        assert payload["max_output_tokens"] == 512
        assert "BILL-1" in payload["input"]
    else:
        anthropic_client.assert_called_once_with(api_key="anthropic-test")
        create_message.assert_called_once()
        payload = create_message.call_args.kwargs
        assert payload["model"] == "claude-haiku-4-5"
        assert "BILL-1" in payload["messages"][0]["content"]
        assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("override", "message"),
    [(None, "OPENAI_API_KEY or ANTHROPIC_API_KEY"),
     ("openai", "OPENAI_API_KEY"),
     ("invalid", "XERO_AUDIT_AI_PROVIDER")],
)
def test_triage_rejects_invalid_provider_settings(monkeypatch, httpx_mock, override, message):
    if override:
        monkeypatch.setenv("XERO_AUDIT_AI_PROVIDER", override)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test")

    with pytest.raises(RuntimeError, match=message):
        triage()

    assert httpx_mock.get_requests() == []


def test_run_no_ai_queues_flagged_record_without_a_provider_key(monkeypatch, httpx_mock):
    from src import queue, reference_data_loader, xero_client
    from src.commands import run
    from src.validators import bills

    flagged = ValidationResult("Bill", "invoice-1", "BILL-1")
    ref = SimpleNamespace(accounts={}, tax_rates={})
    queued = []
    monkeypatch.setattr(reference_data_loader, "load_reference_data", lambda: ref)
    monkeypatch.setattr(xero_client, "paginate", lambda *args, **kwargs: [{"InvoiceID": "invoice-1"}])
    monkeypatch.setattr(bills, "validate_bills", lambda *args: [flagged])
    monkeypatch.setattr(queue, "enqueue", lambda result, suggestions: queued.append((result, suggestions)))

    cli = click.Group()
    run.register(cli, dict)
    result = CliRunner().invoke(cli, ["run", "--no-ai"])

    assert result.exit_code == 0, result.exception
    assert queued == [(flagged, {})]
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("content_type", ["image/png; charset=binary", "application/pdf"])
def test_currency_extraction_uses_openai_for_receipt_image_or_pdf_text(
    monkeypatch, httpx_mock, content_type,
):
    from src.currency import extract_currency_and_amount

    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    page = SimpleNamespace(extract_text=lambda: "Total: USD 12.34")
    monkeypatch.setattr(pypdf, "PdfReader", lambda stream: SimpleNamespace(pages=[page]))
    httpx_mock.add_response(url=OPENAI_URL, method="POST", json=openai_output(
        '{"currency": "USD", "amount": 12.34}',
    ))

    assert extract_currency_and_amount(b"receipt", content_type, "receipt") == {
        "currency": "USD", "amount": 12.34,
    }
    payload = json.loads(httpx_mock.get_request().content)
    assert payload["max_output_tokens"] == 64
    if content_type.startswith("image/"):
        content = payload["input"][0]["content"]
        assert content[0]["type"] == "input_image"
        assert content[0]["image_url"] == "data:image/png;base64,cmVjZWlwdA=="
        assert content[1]["type"] == "input_text"
    else:
        assert payload["input"] == "Invoice text:\nTotal: USD 12.34"


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (200, {"status": "completed", "output": []}, None),
        (401, {"error": {"message": "sensitive upstream data"}}, "OpenAI.*401"),
        (200, {**openai_output('{"suggestions": ['), "status": "incomplete"}, "incomplete"),
        (200, {"status": "completed", "output": [{"type": "message"}]}, "invalid response"),
    ],
)
def test_openai_does_not_fall_back_or_expose_error_body(monkeypatch, httpx_mock, status, body, message):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test")
    monkeypatch.setenv("XERO_AUDIT_AI_PROVIDER", "openai")
    httpx_mock.add_response(url=OPENAI_URL, method="POST", status_code=status, json=body)

    if message is None:
        assert triage() == {"suggestions": []}
    else:
        with pytest.raises(RuntimeError, match=message) as error:
            triage()
        assert "sensitive upstream data" not in str(error.value)

    assert len(httpx_mock.get_requests()) == 1


def test_patch_edit_uses_openai_and_preserves_other_fields(monkeypatch, httpx_mock):
    from src.patch_editor import apply_instruction

    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    httpx_mock.add_response(url=OPENAI_URL, method="POST", json=openai_output(
        '{"LineItems": [{"Description": "Software subscription"}]}',
    ))

    patch = {"Reference": "BILL-1", "LineItems": [{"AccountCode": "420"}]}
    edited = apply_instruction({}, patch, "Describe the first item as a software subscription")

    assert edited == {
        "Reference": "BILL-1",
        "LineItems": [{"AccountCode": "420", "Description": "Software subscription"}],
    }
