"""Fix commands — interactive bill correction and auto-fix loops."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, UTC

import click
from rich.console import Console

from ..constants import DRAFT, SUBMITTED

console = Console()


def _offer_submit(invoice_id: str, bill: dict, dry_run: bool) -> None:
    """Offer to advance a clean/fixed DRAFT bill to SUBMITTED so it leaves the queue."""
    if bill.get("Status") != DRAFT:
        return
    try:
        total = float(bill.get("Total") or 0)
    except (TypeError, ValueError):
        total = 0.0
    if total == 0.0:
        console.print("  [red]⚠ Bill total is £0.00 — not submitting until amount is set.[/red]")
        return
    if dry_run:
        console.print("  [dim]Dry run — would offer to submit for approval.[/dim]")
        return
    answer = click.prompt(
        "  Submit for approval? Moves bill out of DRAFT so it won't reappear [y/n]",
        default="y",
    ).strip().lower()
    if answer in ("y", "yes", ""):
        from ..xero_client import post
        try:
            post(f"Invoices/{invoice_id}", {"InvoiceID": invoice_id, "Status": SUBMITTED})
            console.print("  [green]✓ Submitted for approval.[/green]")
        except Exception as exc:
            console.print(f"  [yellow]Could not submit: {exc}[/yellow]")


def _pick_bill_interactively(
    days: int = int(os.environ.get("AUDIT_LOOKBACK_DAYS", 90))
) -> str | None:
    """Fetch recent DRAFT bills and let the user pick one."""
    from ..xero_client import get as xero_get

    console.print(f"\n[bold]Fetching recent bills (last {days} days)...[/bold]")
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
    xero_date = since.replace("-", ",")
    try:
        data = xero_get(
            "Invoices",
            params={
                "where": f'Type=="ACCPAY" AND Date>=DateTime({xero_date}) AND Status=="{DRAFT}"',
                "order": "Date DESC",
                "page": 1,
                "unitdp": 4,
            },
        )
    except Exception as exc:
        console.print(f"[red]Failed to fetch bills: {exc}[/red]")
        return None

    bills = data.get("Invoices", [])
    if not bills:
        console.print("[yellow]No recent bills found.[/yellow]")
        return None

    from rich.table import Table
    table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 1))
    table.add_column("#", style="dim", width=4)
    table.add_column("Date", width=12)
    table.add_column("Supplier", min_width=20)
    table.add_column("Amount", justify="right", width=14)
    table.add_column("Status", width=20)
    table.add_column("ID", style="dim", width=10)

    for idx, b in enumerate(bills, 1):
        date_raw = b.get("Date", "")
        date_str = "—"
        if date_raw:
            import re
            m = re.match(r"/Date\((\d+)", date_raw)
            if m:
                from datetime import timezone
                date_str = datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        supplier = b.get("Contact", {}).get("Name", "—")[:32]
        currency = b.get("CurrencyCode", "")
        total = b.get("Total", "")
        status = b.get("Status", "")
        bid = b.get("InvoiceID", "")
        table.add_row(str(idx), date_str, supplier, f"{currency} {total}", status, bid[:8] + "…")

    console.print(table)
    console.print()

    while True:
        raw = click.prompt(f"Pick a bill [1-{len(bills)}] or 'q' to quit", default="q").strip()
        if raw.lower() == "q":
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(bills):
            return bills[int(raw) - 1]["InvoiceID"]
        console.print(f"[yellow]Enter a number between 1 and {len(bills)}, or 'q'.[/yellow]")


def register(cli: click.Group, load_audit_config) -> None:
    """Register fix commands on the CLI group."""

    @cli.command("fix-next-bill")
    @click.option(
        "--days",
        default=int(os.environ.get("AUDIT_LOOKBACK_DAYS", 90)),
        show_default=True,
        help="Lookback window (days) to find DRAFT bills.",
    )
    @click.option("--dry-run", is_flag=True, help="Show what would be fixed without writing to Xero.")
    @click.option("--verbose", "-v", is_flag=True, help="Show strategy debug output.")
    @click.option(
        "--with-fx-evidence/--no-fx-evidence",
        default=None,
        help="Override the configured ECB attachment and FX history note setting.",
    )
    @click.pass_context
    def fix_next_bill(ctx: click.Context, days: int, dry_run: bool, verbose: bool, with_fx_evidence: bool | None):
        """Pick the oldest DRAFT bill and run fix-bill on it. Loops until you say stop."""
        from ..xero_client import get as xero_get
        import re as _re, datetime as _dt

        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        xero_date = since.replace("-", ",")

        processed: set[str] = set()

        while True:
            try:
                data = xero_get(
                    "Invoices",
                    params={
                        "where": f'Type=="ACCPAY" AND Date>=DateTime({xero_date}) AND Status=="{DRAFT}"',
                        "order": "Date ASC",
                        "page": 1,
                        "unitdp": 4,
                    },
                )
            except Exception as exc:
                console.print(f"[red]Failed to fetch bills: {exc}[/red]")
                return

            bills = [b for b in data.get("Invoices", []) if b["InvoiceID"] not in processed]
            if not bills:
                console.print(f"[green]✅ No more DRAFT bills to fix.[/green]")
                return

            next_bill = bills[0]
            invoice_id = next_bill["InvoiceID"]
            supplier = next_bill.get("Contact", {}).get("Name", "—")
            date_raw = next_bill.get("Date", "")
            date_str = "—"
            m = _re.match(r"/Date\((\d+)", date_raw)
            if m:
                date_str = _dt.datetime.fromtimestamp(int(m.group(1)) / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%d")

            xero_url = f"https://go.xero.com/AccountsPayable/Edit.aspx?InvoiceID={invoice_id}"
            console.print(f"\n  Next bill: [cyan]{supplier}[/cyan]  {date_str}  [dim]{invoice_id[:8]}…[/dim]")
            console.print(f"  [dim]{xero_url}[/dim]")
            ctx.invoke(fix_bill, invoice_id=invoice_id, days=days, dry_run=dry_run, verbose=verbose, with_fx_evidence=with_fx_evidence)
            processed.add(invoice_id)

            cont = click.prompt("\n  Continue to next bill? [y/n]", default="y").strip().lower()
            if cont not in ("y", "yes", ""):
                console.print("  Done.")
                return

    @cli.command("fix-bill")
    @click.argument("invoice_id", required=False, default=None)
    @click.option(
        "--days",
        default=int(os.environ.get("AUDIT_LOOKBACK_DAYS", 90)),
        show_default=True,
        help="Lookback window (days) to find bills for the picker.",
    )
    @click.option("--dry-run", is_flag=True, help="Show what would be fixed without writing to Xero.")
    @click.option("--verbose", "-v", is_flag=True, help="Show strategy debug output.")
    @click.option(
        "--with-fx-evidence/--no-fx-evidence",
        default=None,
        help="Override the configured ECB attachment and FX history note setting.",
    )
    def fix_bill(invoice_id: str | None, days: int, dry_run: bool, verbose: bool, with_fx_evidence: bool | None):
        """Fetch a bill, validate it, and apply all available auto-corrections.

        INVOICE_ID: Xero InvoiceID (from the URL: ?InvoiceID=...).
        If omitted, shows an interactive picker of recent bills.
        """
        if verbose:
            logging.basicConfig(level=logging.INFO, format="  [dim]%(name)s: %(message)s[/dim]")

        from ..xero_client import get
        from ..reference_data_loader import load_reference_data
        from ..validators.bills import validate_bills
        from ..fix_bills import apply_fixes, push_fix
        from ..currency import BASE_CURRENCY

        config = load_audit_config()
        if with_fx_evidence is None:
            with_fx_evidence = config.get("fx", {}).get("include_evidence", True)

        if not invoice_id:
            invoice_id = _pick_bill_interactively(days=days)
            if not invoice_id:
                return

        console.print(f"\n[bold]Fetching bill {invoice_id[:8]}...[/bold]")
        data = get(f"Invoices/{invoice_id}", params={"unitdp": 4})
        invoices = data.get("Invoices", [])
        if not invoices:
            console.print(f"[red]Bill not found: {invoice_id}[/red]")
            return
        bill = invoices[0]

        supplier = bill.get("Contact", {}).get("Name", "—")
        total = bill.get("Total", "")
        currency = bill.get("CurrencyCode", BASE_CURRENCY)
        status = bill.get("Status", "")
        amount_label = f"{currency} {total}"
        if bill.get("HasAttachments") and currency == BASE_CURRENCY:
            amount_label += " [dim](as entered — may be corrected after FX check)[/dim]"
        console.print(f"  Supplier: [cyan]{supplier}[/cyan]  Amount: {amount_label}  Status: {status}")

        console.print("  Loading reference data...")
        ref = load_reference_data()

        console.print("  Validating...")
        results = validate_bills([bill], ref)
        if not results:
            console.print("[green]✅ No issues found — bill looks clean.[/green]")
            _offer_submit(invoice_id, bill, dry_run)
            return

        result = results[0]
        console.print(f"\n  Issues found ({len(result.issues)}):")
        for issue in result.issues:
            console.print(f"    [yellow]•[/yellow] {issue.code}: {issue.message}")

        console.print("\n  Computing auto-corrections...")
        patch = apply_fixes(bill, result.issues, ref, config)

        # The FX strategy has verified the amount in the base currency.
        if patch.get("_fx_verified"):
            result.issues = [i for i in result.issues if i.code != "FOREIGN_CURRENCY_AMOUNT"]
            patch.pop("_fx_verified")
            real_patch = {k: v for k, v in patch.items() if not k.startswith("_")}
            if not result.issues and not real_patch:
                console.print(f"[green]✅ Bill amount verified in {BASE_CURRENCY}. No other issues found.[/green]")
                _offer_submit(invoice_id, bill, dry_run)
                return
            if real_patch:
                console.print(f"  [dim](FX: {BASE_CURRENCY} amount verified. Correcting tax type.)[/dim]")
            elif not result.issues:
                console.print(f"  [dim](FX: {BASE_CURRENCY} amount verified.)[/dim]")

        from ..interactive_resolve import resolve_patch_gaps
        patch = resolve_patch_gaps(bill, patch, ref, config, supplier, dry_run, console)

        if not patch:
            console.print("[yellow]  No auto-corrections available for these issues.[/yellow]")
            return

        def _fmt(val: object) -> str:
            """Human-readable value for display."""
            import re, datetime
            if isinstance(val, str):
                m = re.match(r"/Date\((\d+)([+-]\d{4})?\)/", val)
                if m:
                    ts = int(m.group(1)) / 1000
                    return datetime.datetime.fromtimestamp(ts, datetime.UTC).strftime("%Y-%m-%d")
            if isinstance(val, dict):
                def _strip(d: object) -> object:
                    if isinstance(d, dict):
                        return {k: _strip(v) for k, v in d.items()
                                if v not in ("", [], {}, None)}
                    if isinstance(d, list):
                        return [_strip(i) for i in d if i not in ("", [], {}, None)]
                    return d
                cleaned = _strip(val)
                return str(cleaned)
            return repr(val)

        if dry_run:
            console.print("\n[dim]Dry run — nothing written to Xero.[/dim]")
            return

        def _show_patch(p: dict) -> None:
            console.print("\n  Corrections to apply:")
            if "_fx_note" in p:
                console.print(f"    [cyan]FX:[/cyan] {p['_fx_note']}")
            if with_fx_evidence and "_post_write_note" in p:
                console.print(f"    [cyan]Xero history note:[/cyan] {p['_post_write_note']}")
            if with_fx_evidence and "_post_write_csv" in p:
                csv_filename = p["_post_write_csv"][0]
                console.print(f"    [cyan]ECB evidence attachment:[/cyan] {csv_filename}")
            for field, value in p.items():
                if field.startswith("_"):
                    continue
                if field == "LineItems":
                    for i, line in enumerate(value):
                        for k, v in line.items():
                            orig = bill.get("LineItems", [{}])[i].get(k, "") if i < len(bill.get("LineItems", [])) else ""
                            if v != orig:
                                console.print(f"    [green]LineItems[{i}].{k}:[/green] {_fmt(orig)} → {_fmt(v)}")
                else:
                    orig = bill.get(field, "")
                    console.print(f"    [green]{field}:[/green] {_fmt(orig)} → {_fmt(value)}")

        from ..patch_editor import apply_instruction as _apply_instruction

        _show_patch(patch)

        console.print("\n  [bold]Proceed?[/bold] Press [green]y[/green] to apply, [red]n[/red] to abort, or describe a change:")
        while True:
            user_input = click.prompt("  >", default="y", prompt_suffix=" ").strip()

            if user_input.lower() in ("y", "yes", ""):
                ok = push_fix(invoice_id, patch, bill, with_fx_evidence=with_fx_evidence)
                if ok:
                    console.print(f"[green]✅ Bill {invoice_id[:8]} updated in Xero.[/green]")
                    console.print(f"  → https://go.xero.com/AccountsPayable/Edit.aspx?InvoiceID={invoice_id}")
                    _offer_submit(invoice_id, bill, dry_run)
                else:
                    console.print("[red]✗ Write to Xero failed — check logs.[/red]")
                break

            elif user_input.lower() in ("n", "no", "abort", "cancel"):
                console.print("  Aborted.")
                break

            else:
                console.print("  [dim]Applying change...[/dim]")
                try:
                    patch = _apply_instruction(bill, patch, user_input)
                    _show_patch(patch)
                    console.print("\n  Anything else, or [green]y[/green] to apply / [red]n[/red] to abort:")
                except Exception as e:
                    console.print(f"  [red]Couldn't parse that instruction: {e}[/red] — try again or type y/n.")
