"""The save reminder fires once per interval, not on every later turn.

With the default interval of 5 it used to fire on turn 5 and then on every turn
after it until the next save: one edc session got it on 12 turns in a row.
"""

import pytest

from app.web.dashboard.route_modules.hooks import _save_reminder_due


@pytest.mark.parametrize(
    ("since", "interval", "due"),
    [
        (0, 5, False),
        (4, 5, False),
        (5, 5, True),
        (6, 5, False),
        (9, 5, False),
        (10, 5, True),
        (21, 5, False),
        (3, 1, True),
        (5, 0, False),
        (5, -1, False),
    ],
)
def test_save_reminder_due(since: int, interval: int, due: bool) -> None:
    assert _save_reminder_due(since, interval) is due
