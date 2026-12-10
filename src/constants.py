"""Shared constants for the Xero expense audit tool."""

# Xero invoice/bill statuses.
DRAFT = "DRAFT"
SUBMITTED = "SUBMITTED"
AUTHORISED = "AUTHORISED"
PAID = "PAID"
VOIDED = "VOIDED"
DELETED = "DELETED"

# Statuses indicating a bill is no longer actionable.
TERMINAL_STATUSES = frozenset({AUTHORISED, PAID, VOIDED, DELETED})
