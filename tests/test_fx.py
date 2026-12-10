from types import SimpleNamespace
from unittest.mock import Mock, call

import click
import pytest
from click.testing import CliRunner

from src import currency, fix_bills, interactive_resolve, queue, reference_data_loader, xero_client
from src.commands import fix_bill, review, run
from src.reference_data_loader import ReferenceData
from src.validators import bills
from src.validators.base import Issue, Severity, ValidationResult


@pytest.mark.parametrize(
    ("fx_config", "expected_line_amount_type"),
    [
        ({}, None),
        ({"fx": {"force_no_tax": False}}, None),
        ({"fx": {"force_no_tax": True}}, "NoTax"),
    ],
    ids=["default", "preserve-tax-type", "force-no-tax"],
)
@pytest.mark.parametrize("already_converted", [False, True])
def test_fx_tax_override_applies_to_conversion_and_tax_correction(
    monkeypatch, httpx_mock, fx_config, expected_line_amount_type, already_converted,
):
    invoice_id = "example-invoice"
    unit_amount = 80 if already_converted else 100
    bill = {
        "InvoiceID": invoice_id,
        "Total": unit_amount,
        "Date": "2025-04-01",
        "LineAmountTypes": "Exclusive",
        "LineItems": [{"UnitAmount": unit_amount, "TaxType": "INPUT2", "TaxAmount": 16}],
    }
    monkeypatch.setattr(fix_bills, "_config", fx_config)
    monkeypatch.setattr(fix_bills, "get", Mock(return_value={"Attachments": [{"FileName": "receipt.pdf"}]}))
    monkeypatch.setattr(xero_client, "get_bytes", Mock(return_value=(b"receipt", "application/pdf")))
    monkeypatch.setattr(currency, "BASE_CURRENCY", "GBP")
    monkeypatch.setattr(currency, "extract_currency_and_amount", Mock(return_value={"currency": "USD", "amount": 100}))
    monkeypatch.setattr(currency, "get_ecb_rate_and_csv", Mock(return_value=(0.8, "2025-04-01", b"evidence")))

    patch = fix_bills.correct_currency_from_attachment(bill, ReferenceData())

    assert patch.get("LineAmountTypes") == expected_line_amount_type
    assert patch["LineItems"] == [{"UnitAmount": 80, "TaxType": "NONE"}]
    assert patch.get("_fx_verified", False) == already_converted
    assert ("_post_write_csv" in patch) != already_converted
    assert ("_post_write_note" in patch) != already_converted
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("config", "override", "expect_evidence", "write_successful"),
    [
        ({}, None, True, True),
        ({"fx": {"include_evidence": True}}, None, True, True),
        ({"fx": {"include_evidence": False}}, None, False, True),
        ({"fx": {"include_evidence": True}}, False, False, True),
        ({"fx": {"include_evidence": False}}, True, True, True),
        ({}, None, False, False),
    ],
    ids=["default", "configured-on", "configured-off", "opt-out", "opt-in", "failed-write"],
)
def test_fx_evidence_follows_configuration_after_successful_write(
    monkeypatch, httpx_mock, config, override, expect_evidence, write_successful,
):
    xero = Mock()
    if not write_successful:
        xero.post.side_effect = ValueError("bill update rejected")
    monkeypatch.setattr(fix_bills, "_config", config)
    monkeypatch.setattr(fix_bills, "post", xero.post)
    monkeypatch.setattr(fix_bills, "put_bytes", xero.put_bytes)
    bill = {"LineItems": [{"LineItemID": "example-line"}]}
    patch = {
        "LineItems": [{"UnitAmount": 80}],
        "_post_write_csv": ("rate.csv", b"evidence"),
        "_post_write_note": "Example FX note",
    }

    result = fix_bills.push_fix("example-invoice", patch, bill, with_fx_evidence=override)

    expected_calls = [
        call.post("Invoices/example-invoice", {
            "InvoiceID": "example-invoice",
            "Type": "ACCPAY",
            "Contact": {},
            "LineItems": [{"LineItemID": "example-line", "UnitAmount": 80}],
        }),
    ]
    if expect_evidence:
        expected_calls.extend([
            call.put_bytes("Invoices/example-invoice/Attachments/rate.csv", b"evidence", "text/csv", "rate.csv"),
            call.post("Invoices/example-invoice/History", {"HistoryRecords": [{"Details": "Example FX note"}]}),
        ])
    assert result == write_successful
    assert xero.mock_calls == expected_calls
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("command", "arguments", "user_input"),
    [
        ("review", [], "approve\n"),
        ("fix-bill", ["example-invoice"], "y\n"),
        ("fix-next-bill", [], "y\nn\n"),
    ],
)
@pytest.mark.parametrize(
    ("fx_config", "options", "expect_evidence"),
    [
        ({}, [], True),
        ({"include_evidence": False}, [], False),
        ({"include_evidence": False}, ["--with-fx-evidence"], True),
        ({"include_evidence": True}, ["--no-fx-evidence"], False),
    ],
    ids=["default", "configured-off", "opt-in", "opt-out"],
)
def test_fx_evidence_cli_override(
    monkeypatch, httpx_mock, command, arguments, user_input, fx_config, options, expect_evidence,
):
    invoice_id = "example-invoice"
    bill = {
        "InvoiceID": invoice_id,
        "Status": "DRAFT",
        "Contact": {"ContactID": "example-contact"},
        "LineItems": [{"AccountCode": "400"}],
    }
    issue = Issue("FOREIGN_CURRENCY_AMOUNT", Severity.FLAG, "Example FX amount")
    monkeypatch.setattr(queue, "list_pending", Mock(return_value=[{"id": invoice_id, "ref": "EXAMPLE-1"}]))
    monkeypatch.setattr(queue, "approve", Mock())
    monkeypatch.setattr(reference_data_loader, "load_reference_data", Mock(return_value=ReferenceData()))
    monkeypatch.setattr(
        xero_client, "get", lambda endpoint, **_: {"Contacts": [{}]} if endpoint.startswith("Contacts/") else {"Invoices": [bill]},
    )
    monkeypatch.setattr(bills, "validate_bills", Mock(return_value=[SimpleNamespace(issues=[issue])]))
    monkeypatch.setattr(fix_bills, "apply_fixes", Mock(return_value={"LineItems": [{"UnitAmount": 80}]}))
    monkeypatch.setattr(interactive_resolve, "resolve_patch_gaps", lambda _bill, patch, *_: patch)
    monkeypatch.setattr(fix_bill, "_offer_submit", Mock())
    push_fix = Mock(return_value=True)
    monkeypatch.setattr(fix_bills, "push_fix", push_fix)

    cli = click.Group()

    def load_config():
        return {
            "auto_correct": {issue.code: {"enabled": True}},
            "fx": fx_config,
        }

    review.register(cli, load_config)
    fix_bill.register(cli, load_config)
    result = CliRunner().invoke(cli, [command, *options, *arguments], input=user_input)

    assert result.exit_code == 0, result.exception
    push_fix.assert_called_once()
    assert push_fix.call_args.kwargs["with_fx_evidence"] == expect_evidence
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("fx_config", "expect_evidence"),
    [
        ({}, True),
        ({"include_evidence": True}, True),
        ({"include_evidence": False}, False),
    ],
    ids=["default", "configured-on", "configured-off"],
)
def test_run_auto_correct_passes_fx_evidence_setting(monkeypatch, httpx_mock, fx_config, expect_evidence):
    invoice_id = "example-invoice"
    bill = {"InvoiceID": invoice_id}
    issue = Issue("FOREIGN_CURRENCY_AMOUNT", Severity.FLAG, "Example FX amount")
    flagged = ValidationResult("Bill", invoice_id, "EXAMPLE-1", [issue])
    bill_patch = {"LineItems": [{"UnitAmount": 80}]}
    monkeypatch.setattr(reference_data_loader, "load_reference_data", Mock(return_value=ReferenceData()))
    monkeypatch.setattr(xero_client, "paginate", Mock(return_value=[bill]))
    monkeypatch.setattr(bills, "validate_bills", Mock(return_value=[flagged]))
    monkeypatch.setattr(queue, "enqueue", Mock())
    monkeypatch.setattr(fix_bills, "apply_fixes", Mock(return_value=bill_patch))
    push_fix = Mock(return_value=True)
    monkeypatch.setattr(fix_bills, "push_fix", push_fix)

    cli = click.Group()
    run.register(cli, lambda: {"fx": fx_config})
    result = CliRunner().invoke(cli, ["run", "--no-ai", "--auto-correct"])

    assert result.exit_code == 0, result.exception
    push_fix.assert_called_once_with(invoice_id, bill_patch, bill, with_fx_evidence=expect_evidence)
    assert httpx_mock.get_requests() == []
