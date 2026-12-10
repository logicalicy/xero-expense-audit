"""Review command — interactively review queued items."""

from __future__ import annotations

import click
from rich.console import Console
from rich import print as rprint

from ..constants import TERMINAL_STATUSES

console = Console()


def _issue_label(issue, bill: dict, patch: dict, auto_correct_cfg: dict) -> str:
    """Compute per-issue status from actual patch state, not just rule.enabled."""
    rule = auto_correct_cfg.get(issue.code)
    if not rule or not rule.get("enabled"):
        return "[yellow](manual fix needed)[/yellow]"
    patch_lines = patch.get("LineItems") or []
    orig_lines = bill.get("LineItems") or []

    def _line_field_missing(field: str) -> bool:
        for i, orig in enumerate(orig_lines):
            pl = patch_lines[i] if i < len(patch_lines) else {}
            if not (pl.get(field) or orig.get(field)):
                return True
        return False

    code = issue.code
    if code == "MISSING_SUPPLIER":
        if (patch.get("Contact") or {}).get("ContactID"):
            return "[dim](auto-fixed)[/dim]"
        if "_inferred_supplier_name" in patch:
            return "[yellow](needs choice on approve — supplier)[/yellow]"
        return "[yellow](manual fix needed)[/yellow]"
    if code == "MISSING_ACCOUNT_CODE":
        if _line_field_missing("AccountCode"):
            return "[yellow](needs choice on approve — account)[/yellow]"
        return "[dim](auto-fixed)[/dim]"
    if code == "MISSING_DESCRIPTION":
        return "[yellow](manual fix needed)[/yellow]" if _line_field_missing("Description") else "[dim](auto-fixed)[/dim]"
    if code == "MISSING_TAX_RATE":
        return "[yellow](manual fix needed)[/yellow]" if _line_field_missing("TaxType") else "[dim](auto-fixed)[/dim]"
    if code == "MISSING_DUE_DATE":
        return "[dim](auto-fixed)[/dim]" if patch.get("DueDate") or bill.get("DueDate") else "[yellow](manual fix needed)[/yellow]"
    if code in ("FOREIGN_CURRENCY_AMOUNT", "ZERO_AMOUNT"):
        if patch.get("_fx_verified") or patch.get("_fx_note"):
            return "[dim](auto-fixed)[/dim]"
        return "[yellow](manual fix needed)[/yellow]"
    return "[dim](auto-fix available)[/dim]"


def register(cli: click.Group, load_audit_config) -> None:
    @cli.command()
    @click.option("--dry-run", is_flag=True, help="Show what would happen without writing to Xero")
    @click.option(
        "--with-fx-evidence/--no-fx-evidence",
        default=None,
        help="Override the configured ECB attachment and FX history note setting.",
    )
    def review(dry_run: bool, with_fx_evidence: bool | None):
        """Review flagged bills: apply fixes and authorise for payment, or reject.

        Approve = auto-correct any fixable issues + set Status: AUTHORISED in Xero.
        Reject  = leave the bill untouched in Xero, mark as rejected in the queue.
        Skip    = defer to next review session.
        """
        from ..queue import list_pending, approve, reject
        from ..fix_bills import apply_fixes, push_fix
        from ..reference_data_loader import load_reference_data
        from ..xero_client import get as xero_get
        from ..interactive_resolve import resolve_patch_gaps, patch_has_unresolvable_gap

        pending = list_pending()
        if not pending:
            console.print("[green]\u2705 Nothing in the queue.[/green]")
            return

        audit_cfg = load_audit_config()
        if with_fx_evidence is None:
            with_fx_evidence = audit_cfg.get("fx", {}).get("include_evidence", True)
        auto_correct_cfg = audit_cfg.get("auto_correct", {})

        console.print(f"[bold]{len(pending)} bill(s) pending review.[/bold]")
        if dry_run:
            console.print("[dim]Dry run \u2014 nothing will be written to Xero.[/dim]")
        console.print()

        ref = None
        approved_count = rejected_count = skipped_count = 0

        for item in pending:
            try:
                bill_data = xero_get(f"Invoices/{item['id']}", params={"unitdp": 4})
                bill = bill_data.get("Invoices", [{}])[0] if bill_data.get("Invoices") else {}
            except Exception:
                console.print(f"[yellow]  \u2717 Could not fetch bill {item['id']} from Xero \u2014 removing from queue (likely deleted/voided).[/yellow]")
                reject(item["id"])
                skipped_count += 1
                continue

            bill_status = bill.get("Status", "")
            if bill_status in TERMINAL_STATUSES:
                console.print(f"  [dim]Bill {item['id'][:8]} is {bill_status} \u2014 removing from queue.[/dim]")
                approve(item["id"])
                skipped_count += 1
                continue

            supplier = bill.get("Contact", {}).get("Name", "\u2014")
            total = bill.get("Total", "")
            currency = bill.get("CurrencyCode", "")
            status = bill.get("Status", "")
            xero_url = f"https://go.xero.com/AccountsPayable/Edit.aspx?InvoiceID={item['id']}"

            console.rule(f"[cyan]{item['ref']}[/cyan]")
            console.print(f"  Supplier: [cyan]{supplier}[/cyan]  Amount: {currency} {total}  Xero status: {status}")
            console.print(f"  [dim]{xero_url}[/dim]")

            if ref is None:
                ref = load_reference_data()
            from ..validators.bills import validate_bills as _validate
            live_results = _validate([bill], ref)
            if not live_results:
                console.print("  [green]\u2705 No issues remaining \u2014 removing from queue.[/green]")
                approve(item["id"])
                skipped_count += 1
                continue
            issues = live_results[0].issues

            has_fixable = any(auto_correct_cfg.get(i.code, {}).get("enabled") for i in issues)
            patch = {}
            if has_fixable:
                patch = apply_fixes(bill, issues, ref, audit_cfg)

            console.print(f"\n  Issues ({len(issues)}):")
            for issue in issues:
                rprint(f"    [yellow]\u2022[/yellow] {issue.code}: {issue.message} {_issue_label(issue, bill, patch, auto_correct_cfg)}")

            def _show_fixes(p: dict) -> None:
                if not p:
                    return
                console.print("\n  [bold]Fixes that will be applied on approve:[/bold]")
                for field, value in p.items():
                    if field.startswith("_"):
                        continue
                    if field == "LineItems":
                        for idx, line in enumerate(value):
                            for k, v in line.items():
                                orig = bill.get("LineItems", [{}])[idx].get(k, "") if idx < len(bill.get("LineItems", [])) else ""
                                if v != orig:
                                    console.print(f"    [green]LineItems[{idx}].{k}:[/green] {orig!r} \u2192 {v!r}")
                    else:
                        orig = bill.get(field, "")
                        console.print(f"    [green]{field}:[/green] {orig!r} \u2192 {value!r}")

            _show_fixes(patch)

            issues_outstanding = [
                i for i in issues
                if "(manual fix needed)" in _issue_label(i, bill, patch, auto_correct_cfg)
            ]
            if issues_outstanding:
                console.print(f"\n  [yellow]\u26a0 {len(issues_outstanding)} issue(s) cannot be auto-fixed \u2014 bill will be authorised with them outstanding.[/yellow]")

            contact_id = bill.get("Contact", {}).get("ContactID")
            if contact_id:
                try:
                    from ..xero_client import get as _xero_get
                    contact_data = _xero_get(f"Contacts/{contact_id}")
                    contact = contact_data.get("Contacts", [{}])[0]
                    default_account = contact.get("PurchasesDefaultAccountCode", "")
                    default_tax = contact.get("PurchasesDefaultTaxType", "")

                    for idx, line in enumerate(bill.get("LineItems", [])):
                        patch_line = (patch.get("LineItems") or [{}] * (idx + 1))[idx] if idx < len(patch.get("LineItems") or []) else {}
                        effective_account = patch_line.get("AccountCode") or line.get("AccountCode", "")
                        effective_tax = patch_line.get("TaxType") or line.get("TaxType", "")

                        if default_account and effective_account and effective_account != default_account:
                            console.print(
                                f"\n  [yellow]\u26a0 Account code mismatch (line {idx}):[/yellow] "
                                f"bill has [bold]{effective_account}[/bold] \u00b7 {supplier} default is [bold]{default_account}[/bold]"
                            )
                            fix_choice = click.prompt(
                                f"  Use default ({default_account}), keep ({effective_account}), or enter a code",
                                default=effective_account,
                            ).strip()
                            if fix_choice != effective_account:
                                lines = list(patch.get("LineItems") or [{}] * len(bill.get("LineItems", [])))
                                while len(lines) <= idx:
                                    lines.append({})
                                lines[idx] = {**lines[idx], "AccountCode": fix_choice}
                                patch["LineItems"] = lines
                                console.print(f"  [green]\u2713 Account code \u2192 {fix_choice}[/green]")

                        if default_tax and effective_tax and effective_tax != default_tax:
                            console.print(
                                f"\n  [yellow]\u26a0 Tax type mismatch (line {idx}):[/yellow] "
                                f"bill has [bold]{effective_tax}[/bold] \u00b7 {supplier} default is [bold]{default_tax}[/bold]"
                            )
                            fix_choice = click.prompt(
                                f"  Use default ({default_tax}), keep ({effective_tax}), or enter a type",
                                default=effective_tax,
                            ).strip()
                            if fix_choice != effective_tax:
                                lines = list(patch.get("LineItems") or [{}] * len(bill.get("LineItems", [])))
                                while len(lines) <= idx:
                                    lines.append({})
                                lines[idx] = {**lines[idx], "TaxType": fix_choice}
                                patch["LineItems"] = lines
                                console.print(f"  [green]\u2713 Tax type \u2192 {fix_choice}[/green]")
                except Exception:
                    pass

            console.print()
            from ..patch_editor import apply_instruction as _apply_instruction
            while True:
                choice = click.prompt(
                    "  Action",
                    type=click.Choice(["approve", "reject", "skip", "edit", "quit"]),
                    default="skip",
                )
                if choice != "edit":
                    break
                instruction = click.prompt("  Describe the change", default="").strip()
                if not instruction:
                    continue
                console.print("  [dim]Applying change...[/dim]")
                try:
                    patch = _apply_instruction(bill, patch, instruction)
                    _show_fixes(patch)
                except Exception as e:
                    console.print(f"  [red]Couldn't parse that instruction: {e}[/red]")

            if choice == "approve":
                if bill.get("Status") == "AUTHORISED":
                    console.print("  [yellow]Bill is already AUTHORISED in Xero \u2014 marking approved in queue only.[/yellow]")
                    if not dry_run:
                        approve(item["id"])
                    approved_count += 1
                    continue

                if has_fixable:
                    patch = resolve_patch_gaps(bill, patch, ref, audit_cfg, supplier, dry_run, console)
                gap_reason = patch_has_unresolvable_gap(bill, patch)
                if gap_reason:
                    console.print(f"  [red]\u2717 Cannot approve \u2014 {gap_reason}.[/red]")
                    console.print(f"  [dim]Run: uv run audit.py fix-bill {item['id']}[/dim]")
                    skipped_count += 1
                    continue

                final_patch = {**patch, "Status": "AUTHORISED"}

                if dry_run:
                    console.print(f"  [dim]Dry run \u2014 would apply fixes and set Status: AUTHORISED.[/dim]")
                    approved_count += 1
                else:
                    ok = push_fix(item["id"], final_patch, bill, with_fx_evidence=with_fx_evidence)
                    if ok:
                        approve(item["id"])
                        fix_summary = ", ".join(k for k in patch if k != "Status") or "none"
                        console.print(f"  [green]\u2713 Approved and authorised. Fixes applied: {fix_summary}[/green]")
                        approved_count += 1
                    else:
                        console.print("  [red]\u2717 Failed to update Xero \u2014 bill left unchanged. Check logs.[/red]")

            elif choice == "reject":
                if not dry_run:
                    reject(item["id"])
                console.print("  [red]\u2717 Rejected \u2014 bill left untouched in Xero.[/red]")
                rejected_count += 1

            elif choice == "skip":
                skipped_count += 1

            elif choice == "quit":
                console.print("[dim]  Exiting review.[/dim]")
                break

        console.print(f"\n[bold]Review complete.[/bold] Approved: {approved_count}  Rejected: {rejected_count}  Skipped: {skipped_count}")
