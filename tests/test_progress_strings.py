"""Where a progress step's text actually comes from.

The pairing step is an `async_show_progress` step, and Home Assistant renders
a progress step's body from `config.progress.<progress_action>` - it never
renders `config.step.<step_id>.description`. The first version put the
pairing code and the QR in that description, so the dialog showed its title
and a spinner and *nothing else*: no code, no QR, nothing to type into the
app. The flow was working perfectly and was simply unusable.

Nothing caught it. The placeholders were passed correctly, the strings were
valid JSON, every key existed in both locales, and the unit tests asserted on
the flow result rather than on what a human would see. It took running the
real thing in a browser.

HA core does the same thing the fixed version does - see the `google`
integration's `progress.exchange`, which carries a verification URL and a
user code - so this is the supported shape, not a workaround.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

COMPONENT = Path(__file__).parent.parent / "custom_components" / "kota_ha"

# Every file that has to carry the same text. strings.json is the source
# Home Assistant falls back to; the translations are what a user sees.
STRING_FILES = [
    COMPONENT / "strings.json",
    COMPONENT / "translations" / "en.json",
    COMPONENT / "translations" / "pl.json",
]

# The placeholders `async_step_pair` passes to `async_show_progress`. Both
# have to land somewhere a user can see, or pairing cannot be completed.
PAIR_PLACEHOLDERS = ("{code}", "{qr}")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", STRING_FILES, ids=lambda p: p.name)
def test_the_pairing_code_is_in_the_progress_string(path: Path) -> None:
    """The bug, pinned. The code must be in `progress.wait_for_link`."""
    progress = _load(path)["config"]["progress"]["wait_for_link"]

    for placeholder in PAIR_PLACEHOLDERS:
        assert placeholder in progress, (
            f"{path.name}: {placeholder} is missing from "
            f"config.progress.wait_for_link, so the pairing dialog renders a "
            f"spinner with no code to type"
        )


@pytest.mark.parametrize("path", STRING_FILES, ids=lambda p: p.name)
def test_no_placeholder_hides_in_the_step_description(path: Path) -> None:
    """The other half: a progress step's description is never rendered, so
    putting anything a user needs there loses it silently.

    Asserted separately from the test above because the two fail for
    different reasons - this one catches the text being *moved back*, which
    would leave both copies present and the first test still passing.
    """
    pair = _load(path)["config"]["step"]["pair"]

    assert "description" not in pair, (
        f"{path.name}: config.step.pair has a description. Home Assistant "
        f"does not render one for an async_show_progress step - put the text "
        f"in config.progress.wait_for_link instead"
    )


@pytest.mark.parametrize("path", STRING_FILES, ids=lambda p: p.name)
def test_the_step_keeps_its_title(path: Path) -> None:
    """A progress step's *title* does render, and is the one piece of
    `config.step.pair` that survives. Without it the dialog is unlabelled.
    """
    assert _load(path)["config"]["step"]["pair"]["title"]


def test_every_locale_agrees_on_the_placeholders() -> None:
    """A translator who drops `{code}` from one locale breaks pairing for
    exactly the users reading that locale, and for nobody else - the kind of
    thing that reaches production because it works on the reviewer's machine.
    """
    rendered = {
        path.name: {
            placeholder
            for placeholder in PAIR_PLACEHOLDERS
            if placeholder in _load(path)["config"]["progress"]["wait_for_link"]
        }
        for path in STRING_FILES
    }

    assert len(set(map(frozenset, rendered.values()))) == 1, rendered
