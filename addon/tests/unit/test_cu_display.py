# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later

from decimal import Decimal

import pytest

from blender_master.core.ui.costs import format_cu


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (12, "12"),
        (12.5, "12.5"),
        ("0.1234567890123456789", "0.123"),
        ("1.2345", "1.235"),
        ("0.0004", "0"),
        ("0.0005", "0.001"),
        ("1234.5678", "1,234.568"),
        ("9999.9999", "10,000"),
        (10_000, "10K"),
        (12_345, "12.3K"),
        (12_350, "12.4K"),
        (999_499, "999K"),
        (999_500, "1M"),
        (1_234_567, "1.23M"),
        (999_500_000, "1B"),
        (1_234_567_890, "1.23B"),
        (1_234_567_890_123, "1.23T"),
        (1_000_000_000_000_000, "1000T"),
    ],
)
def test_web_generation_indicator_format(value, expected):
    assert format_cu(value) == expected
    assert format_cu(Decimal(str(value))) == expected


@pytest.mark.parametrize(
    ("loop_steps", "flagged", "phrase"),
    [
        (0, False, None),
        (1, True, "covers one loop pass"),
        (3, True, "covers one loop pass"),
        (None, True, "could not be checked"),
    ],
)
def test_workflow_quote_notice_flags_loops_without_blocking(loop_steps, flagged, phrase):
    from blender_master.core.ui.costs import workflow_loop_warning, workflow_quote_notice

    notice = workflow_quote_notice(loop_steps)
    assert notice["loop_steps"] == loop_steps
    assert notice["quote_may_understate"] is flagged
    warning = workflow_loop_warning(loop_steps)
    assert notice["cost_warning"] == warning
    if flagged:
        assert phrase in warning and "charge can be higher" in warning
    else:
        assert warning is None


@pytest.mark.parametrize(
    ("cost", "threshold", "confirms"),
    [
        ("200", 200, False),  # at the threshold: no dialog
        ("200.0000000000000000001", 200, True),
        ("250.5", 200, True),
        ("0.1234567890123456789", 200, False),
        (Decimal("201"), 200, True),
        ("0", 0, True),  # 0 asks before every Generate
        ("0.1234567890123456789", 0, True),
        ("5", 4, True),
        ("4", 4, False),
    ],
)
def test_confirms_spend_compares_the_exact_quote_with_the_threshold(cost, threshold, confirms):
    from blender_master.core.ui.costs import confirms_spend

    assert confirms_spend(cost, threshold) is confirms


def test_spend_confirmation_names_the_model_and_the_unrounded_price():
    from blender_master.core.ui.costs import CONFIRM_ABOVE_DEFAULT, spend_confirmation

    assert CONFIRM_ABOVE_DEFAULT == 500
    assert spend_confirmation("Shared image", "0.1234567890123456789") == (
        "Generate with Shared image?",
        "Exact price: 0.1234567890123456789 CU",
    )
