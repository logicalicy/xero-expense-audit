"""Natural-language patch editor — interprets free-text edit instructions into Xero bill patch deltas."""

from __future__ import annotations

import json
import re


def merge_patch(base: dict, delta: dict) -> dict:
    """Deep-merge delta into base. LineItems merged by index.

    Poka-yoke: top-level keys with None/'' in delta are dropped when base
    has a truthy value. Auto-fix strategies never emit empty to clear a
    field, so an empty delta value can only be the LLM misinterpreting
    the instruction — never a legitimate clear.
    """
    result = dict(base)
    for key, val in delta.items():
        if key == "LineItems" and "LineItems" in result:
            base_lines = list(result["LineItems"])
            delta_lines = val if isinstance(val, list) else []
            merged = []
            for i in range(max(len(base_lines), len(delta_lines))):
                if i < len(base_lines) and i < len(delta_lines):
                    merged.append({**base_lines[i], **delta_lines[i]})
                elif i < len(base_lines):
                    merged.append(base_lines[i])
                else:
                    merged.append(delta_lines[i])
            result["LineItems"] = merged
        else:
            if val in (None, "") and result.get(key):
                continue
            result[key] = val
    return result


def apply_instruction(bill: dict, patch: dict, instruction: str) -> dict:
    """Interpret a natural-language edit instruction and return the updated patch."""
    if re.fullmatch(
        r"(?:clear|remove)\s+(?:the\s+)?(?:(?:bill|invoice)\s+)?reference[.!]?",
        instruction.strip(),
        flags=re.IGNORECASE,
    ):
        return {**patch, "Reference": ""}

    from .ai_handler import complete_prompt
    from .fix_bills import _extract_json

    current_patch_str = json.dumps(patch, indent=2, default=str)
    bill_summary = json.dumps({
        "Contact": bill.get("Contact", {}).get("Name"),
        "LineItems": [
            {
                "Description": l.get("Description"),
                "AccountCode": l.get("AccountCode"),
                "TaxType": l.get("TaxType"),
            }
            for l in bill.get("LineItems", [])
        ],
        "DueDate": bill.get("DueDate"),
        "Reference": bill.get("Reference"),
    }, indent=2, default=str)

    response_text = complete_prompt(
        max_tokens=512,
        instructions="""You are a Xero bill patch editor. The current patch already contains auto-computed corrections. The user is REFINING that patch — return ONLY the fields the user explicitly asked to change, as a JSON dict (a delta patch).
Xero field names: Contact (dict with ContactID+Name), LineItems (list of dicts with Description, AccountCode, TaxType, Quantity, UnitAmount), DueDate, Reference.
For line item fields use {"LineItems": [{"Description": "..."}]} — index 0 is the first line item.
Hard rules:
- Do NOT include fields the user did not mention. Other patch fields must be preserved as-is.
- Do NOT null, empty-string, or "clear" any existing patch field. If the user wants to clear something, they say so explicitly; otherwise leave it alone.
- Return valid JSON only. No prose, no explanation.""",
        prompt=f"Current patch:\n{current_patch_str}\n\nBill context:\n{bill_summary}\n\nInstruction: {instruction}",
    )
    raw = _extract_json(response_text)
    delta = json.loads(raw)
    return merge_patch(patch, delta)
