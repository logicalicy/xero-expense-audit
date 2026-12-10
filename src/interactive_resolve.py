"""Interactive resolution for patch gaps that auto-fix strategies cannot fill.

Two gaps:
  1. Missing AccountCode on a line item with no supplier default.
  2. _inferred_supplier_name set by AI but no fuzzy-match against existing
     contacts (user must pick existing or create new).

Shared by `fix-bill` (single-bill) and `review` (queue batch).
"""

from __future__ import annotations

import click
from rich.console import Console

from .reference_data_loader import ReferenceData


def _has_account_gap(bill: dict, patch: dict) -> bool:
    patch_lines = patch.get("LineItems") or []
    orig_lines = bill.get("LineItems") or []
    for i, orig in enumerate(orig_lines):
        pl = patch_lines[i] if i < len(patch_lines) else {}
        if not pl.get("AccountCode") and not orig.get("AccountCode"):
            return True
    return False


def _pick_account_code(
    ref: ReferenceData,
    supplier: str,
    console: Console,
) -> str | None:
    accounts_sorted = sorted(
        [a for a in ref.accounts.values() if a.get("Type") in ("EXPENSE", "OVERHEADS", "DIRECTCOSTS")],
        key=lambda a: a.get("Code", ""),
    )
    PAGE = 15
    page_start = 0
    console.print(f"\n  [yellow]No default account code for {supplier}.[/yellow]")
    console.print("  [dim]Enter # or code to pick · Enter to see more · s to skip[/dim]")
    while True:
        page = accounts_sorted[page_start:page_start + PAGE]
        for i, acct in enumerate(page, page_start + 1):
            console.print(f"    [{i}] {acct['Code']} — {acct['Name']}")
        has_more = page_start + PAGE < len(accounts_sorted)
        prompt_hint = "more/code/#/s" if has_more else "code/#/s"
        choice = click.prompt(f"  [{prompt_hint}]", default="", show_default=False).strip()
        if choice == "" and has_more:
            page_start += PAGE
            continue
        if choice.lower() == "s" or (choice == "" and not has_more):
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(accounts_sorted):
            return accounts_sorted[int(choice) - 1]["Code"]
        if choice in ref.accounts:
            return choice
        console.print(f"  [yellow]'{choice}' not recognised — try again.[/yellow]")


def _apply_account_to_lines(bill: dict, patch: dict, account_code: str) -> dict:
    lines = list(patch.get("LineItems", [{}] * len(bill.get("LineItems", []))))
    while len(lines) < len(bill.get("LineItems", [])):
        lines.append({})
    for i, orig_line in enumerate(bill.get("LineItems", [])):
        if not lines[i].get("AccountCode") and not orig_line.get("AccountCode"):
            lines[i] = {**lines[i], "AccountCode": account_code}
    patch["LineItems"] = lines
    return patch


def _apply_defaults_to_lines(
    bill: dict,
    patch: dict,
    default_account_code: str,
    resolved_tax_type: str,
) -> dict:
    if not (default_account_code or resolved_tax_type):
        return patch
    patched_lines = list(patch.get("LineItems", []))
    orig_lines = bill.get("LineItems", [])
    while len(patched_lines) < len(orig_lines):
        patched_lines.append({})
    for i, orig in enumerate(orig_lines):
        merged = dict(patched_lines[i])
        if default_account_code and not merged.get("AccountCode") and not orig.get("AccountCode"):
            merged["AccountCode"] = default_account_code
        if resolved_tax_type and not merged.get("TaxType") and not orig.get("TaxType"):
            merged["TaxType"] = resolved_tax_type
        patched_lines[i] = merged
    patch["LineItems"] = patched_lines
    return patch


def resolve_account_gap(
    bill: dict,
    patch: dict,
    ref: ReferenceData,
    supplier: str,
    dry_run: bool,
    console: Console,
) -> dict:
    """Prompt for AccountCode when a line item has none and there is no supplier default.

    Caller must invoke only when bill has a Contact (otherwise supplier creation
    via `resolve_inferred_supplier` should run first and fill the default).
    Saves chosen code as the contact's PurchasesDefaultAccountCode unless dry_run.
    """
    if not _has_account_gap(bill, patch):
        return patch
    chosen_code = _pick_account_code(ref, supplier, console)
    if not chosen_code:
        return patch
    patch = _apply_account_to_lines(bill, patch, chosen_code)
    contact_id = bill.get("Contact", {}).get("ContactID")
    if contact_id and not dry_run:
        save_default = click.prompt(
            f"  Save {chosen_code} as default account for {supplier}? [y/n]",
            default="y",
        ).strip().lower()
        if save_default in ("y", "yes", ""):
            from .xero_client import post
            try:
                post("Contacts", {"Contacts": [{"ContactID": contact_id, "PurchasesDefaultAccountCode": chosen_code}]})
                console.print(f"  [green]✓ {supplier} default account → {chosen_code}[/green]")
            except Exception as exc:
                console.print(f"  [yellow]Could not update contact: {exc}[/yellow]")
    return patch


def resolve_inferred_supplier(
    bill: dict,
    patch: dict,
    ref: ReferenceData,
    config: dict,
    dry_run: bool,
    console: Console,
) -> dict:
    """Consume `_inferred_supplier_name` — let user pick an existing contact or create one.

    On create, applies `new_contact_defaults` (account name + tax type) to bill
    line items that have no AccountCode/TaxType. Removes `_inferred_supplier_name`
    from the patch on completion.
    """
    if "_inferred_supplier_name" not in patch:
        return patch
    raw_name = patch.pop("_inferred_supplier_name")
    inferred_name = raw_name.strip()
    console.print(f"\n  [yellow]Supplier not found.[/yellow] AI inferred name from receipt: [cyan]{inferred_name}[/cyan]")
    console.print("  Existing suppliers:")
    suppliers = sorted(ref.suppliers.values(), key=lambda s: s.get("Name", "").lower())
    for i, s in enumerate(suppliers, 1):
        console.print(f"    [{i}] {s['Name']}")
    create_idx = len(suppliers) + 1
    console.print(f"    [{create_idx}] Create new contact: \"{inferred_name}\"")
    choice = click.prompt("  Select supplier", default=str(create_idx))

    if choice.isdigit() and 1 <= int(choice) <= len(suppliers):
        contact = suppliers[int(choice) - 1]
        patch["Contact"] = {"ContactID": contact["ContactID"], "Name": contact["Name"]}
        console.print(f"  Selected: [green]{contact['Name']}[/green]")
        return patch

    if choice != str(create_idx) and choice != "n":
        console.print("  Skipping supplier assignment.")
        return patch

    nc_defaults = config.get("new_contact_defaults", {})
    default_account_name = nc_defaults.get("purchases_account_name", "")
    default_tax_type = nc_defaults.get("purchases_tax_type", "")

    default_account_code = ""
    if default_account_name:
        for code, acct in ref.accounts.items():
            if acct.get("Name", "").lower() == default_account_name.lower():
                default_account_code = code
                break

    resolved_tax_type = ""
    if default_tax_type:
        for name in ref.tax_rates:
            if name.lower() == default_tax_type.lower():
                resolved_tax_type = ref.tax_rates[name].get("TaxType", "")
                break

    confirmed_name = click.prompt("  Contact name", default=inferred_name)
    account_number = click.prompt("  Account number (optional)", default="", show_default=False)
    new_contact_payload: dict = {"Name": confirmed_name}
    if account_number.strip():
        new_contact_payload["AccountNumber"] = account_number.strip()
    if default_account_code:
        new_contact_payload["PurchasesDefaultAccountCode"] = default_account_code
    if resolved_tax_type:
        new_contact_payload["PurchasesDefaultTaxType"] = resolved_tax_type
    parts = [f"[green]{confirmed_name}[/green]"]
    if default_account_code:
        parts.append(f"account={default_account_code} ({default_account_name})")
    if resolved_tax_type:
        parts.append(f"tax={resolved_tax_type}")

    if dry_run:
        console.print(f"  [dim]Dry run — would create contact: {' · '.join(parts)}[/dim]")
        patch["Contact"] = {"ContactID": "DRY-RUN", "Name": confirmed_name}
    else:
        from .xero_client import post
        new_contact = post("Contacts", {"Contacts": [new_contact_payload]})
        created = new_contact.get("Contacts", [{}])[0]
        patch["Contact"] = {"ContactID": created["ContactID"], "Name": created["Name"]}
        console.print(f"  Created new contact: {' · '.join(parts)}")

    return _apply_defaults_to_lines(bill, patch, default_account_code, resolved_tax_type)


def resolve_patch_gaps(
    bill: dict,
    patch: dict,
    ref: ReferenceData,
    config: dict,
    supplier_display_name: str,
    dry_run: bool,
    console: Console,
) -> dict:
    """Run supplier resolution first (may fill AccountCode via new_contact_defaults),
    then prompt for AccountCode if a gap remains.

    Order differs from the original fix_bill.py blocks: there, the account picker
    ran first guarded by `supplier_still_missing` (which skipped when supplier
    unresolved). Running supplier first removes the guard and avoids prompting
    for an account that new_contact_defaults would have filled anyway.
    """
    patch = resolve_inferred_supplier(bill, patch, ref, config, dry_run, console)
    supplier_now = (patch.get("Contact") or bill.get("Contact", {})).get("Name") or supplier_display_name
    patch = resolve_account_gap(bill, patch, ref, supplier_now, dry_run, console)
    return patch


def patch_has_unresolvable_gap(bill: dict, patch: dict) -> str | None:
    """Return a human-readable reason if patch would still be rejected by Xero,
    else None. Used by review to block approve when user skipped resolution.
    """
    if "_inferred_supplier_name" in patch:
        return "supplier unresolved (run fix-bill or re-approve to pick/create)"
    contact = patch.get("Contact") or bill.get("Contact") or {}
    if not contact.get("ContactID"):
        return "bill has no supplier contact"
    if _has_account_gap(bill, patch):
        return "line item missing AccountCode"
    return None
