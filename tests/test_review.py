from types import SimpleNamespace
from unittest.mock import Mock

import click
import pytest
from click.testing import CliRunner


@pytest.mark.parametrize("action", ["skip", "reject", "quit"])
def test_review_leaves_supplier_and_bill_untouched_without_approval(monkeypatch, httpx_mock, action):
    from src import fix_bills, interactive_resolve, queue, reference_data_loader, xero_client
    from src.commands import review
    from src.validators import bills
    from src.validators.base import Issue, Severity

    bill = {"Status": "DRAFT", "InvoiceID": "test-invoice", "LineItems": [{}]}
    issue = Issue("MISSING_SUPPLIER", Severity.FLAG, "Supplier required")
    resolve_patch = Mock()
    push_fix = Mock()
    monkeypatch.setattr(queue, "list_pending", lambda: [{"id": "test-invoice", "ref": "TEST-1"}])
    monkeypatch.setattr(queue, "reject", Mock())
    monkeypatch.setattr(xero_client, "get", lambda *args, **kwargs: {"Invoices": [bill]})
    monkeypatch.setattr(reference_data_loader, "load_reference_data", lambda: object())
    monkeypatch.setattr(bills, "validate_bills", lambda *args: [SimpleNamespace(issues=[issue])])
    monkeypatch.setattr(fix_bills, "apply_fixes", lambda *args: {"_inferred_supplier_name": "Example supplier"})
    monkeypatch.setattr(interactive_resolve, "resolve_patch_gaps", resolve_patch)
    monkeypatch.setattr(fix_bills, "push_fix", push_fix)

    cli = click.Group()
    review.register(cli, lambda: {"auto_correct": {"MISSING_SUPPLIER": {"enabled": True}}})
    result = CliRunner().invoke(cli, ["review"], input=f"{action}\n")

    assert result.exit_code == 0, result.exception
    resolve_patch.assert_not_called()
    push_fix.assert_not_called()
    assert httpx_mock.get_requests() == []
