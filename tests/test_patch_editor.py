"""Unit tests for merge_patch — locks the null-guard poka-yoke in place."""

from __future__ import annotations

import pytest

from src.patch_editor import apply_instruction, merge_patch


def test_null_delta_preserves_base_value():
    """Delta with DueDate: None must NOT clobber a truthy base DueDate."""
    base = {"DueDate": "/Date(1774828800000+0000)/", "Reference": "INV-1"}
    delta = {"DueDate": None}
    result = merge_patch(base, delta)
    assert result["DueDate"] == "/Date(1774828800000+0000)/"
    assert result["Reference"] == "INV-1"


def test_empty_string_delta_preserves_base_value():
    """Same poka-yoke for empty-string clears."""
    base = {"Reference": "INV-1"}
    delta = {"Reference": ""}
    assert merge_patch(base, delta)["Reference"] == "INV-1"


def test_null_delta_on_missing_base_key_passes_through():
    """If base has no value, delta None is allowed (no-op for display, harmless)."""
    base = {}
    delta = {"DueDate": None}
    assert merge_patch(base, delta) == {"DueDate": None}


def test_new_top_level_key_merged():
    """Delta can still introduce new fields."""
    base = {"Reference": "INV-1"}
    delta = {"DueDate": "/Date(123)/"}
    result = merge_patch(base, delta)
    assert result == {"Reference": "INV-1", "DueDate": "/Date(123)/"}


def test_line_items_index_merge_intact():
    """LineItems still merge by index, delta overrides base fields per line."""
    base = {"LineItems": [{"Description": "old", "AccountCode": "100"}]}
    delta = {"LineItems": [{"Description": "new"}]}
    result = merge_patch(base, delta)
    assert result["LineItems"] == [{"Description": "new", "AccountCode": "100"}]


@pytest.mark.parametrize("instruction", ["clear reference", "Remove the bill reference."])
def test_explicitly_clear_a_pending_reference_edit(monkeypatch, instruction):
    def response(**kwargs):
        return '{"Reference": ""}'

    monkeypatch.setattr("src.ai_handler.complete_prompt", response)
    patch = {"Reference": "INV-1", "DueDate": "2026-01-01"}

    assert apply_instruction({}, patch, instruction) == {"Reference": "", "DueDate": "2026-01-01"}
