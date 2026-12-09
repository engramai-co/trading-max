"""Dedicated assertion subclasses for strict xfail protocol targets and known defects."""

from __future__ import annotations


class TargetProtocolGap(AssertionError):
    """Raised only when an upcoming Step 1 or Step 2 protocol behavior is not yet implemented."""


class KnownProductionDefect(AssertionError):
    """Raised only when a verified existing production defect (MX-16 / MX-25) is still present."""
