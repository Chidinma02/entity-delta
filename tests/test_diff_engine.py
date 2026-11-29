import json
from datetime import UTC, datetime

from db.diff_engine import Diff, diff_states, to_jsonl


def test_diff_added_removed_unchanged():
    old = [("technology", "jQuery"), ("technology", "Nginx"), ("sdk", "Sentry")]
    new = [("technology", "jQuery"), ("technology", "React"), ("sdk", "Sentry")]
    d = diff_states(old, new)
    assert d.added == (("technology", "React"),)
    assert d.removed == (("technology", "Nginx"),)
    assert d.unchanged == (("sdk", "Sentry"), ("technology", "jQuery"))
    assert not d.empty


def test_diff_identical_is_empty():
    keys = [("sdk", "A"), ("sdk", "B")]
    assert diff_states(keys, list(reversed(keys))).empty


def test_diff_from_nothing_and_to_nothing():
    assert diff_states([], [("t", "x")]).added == (("t", "x"),)
    assert diff_states([("t", "x")], []).removed == (("t", "x"),)
    assert diff_states([], []) == Diff((), (), ())


def test_diff_type_is_part_of_key():
    d = diff_states([("technology", "Stripe")], [("sdk", "Stripe")])
    assert d.added == (("sdk", "Stripe"),) and d.removed == (("technology", "Stripe"),)


def test_to_jsonl_one_object_per_line():
    rows = [
        {"id": 1, "detected_at": datetime(2026, 1, 1, tzinfo=UTC), "entity": "x"},
        {"id": 2, "detected_at": datetime(2026, 1, 1, 1, tzinfo=UTC), "entity": "y"},
    ]
    lines = list(to_jsonl(rows))
    assert len(lines) == 2 and all(l.endswith("\n") for l in lines)
    assert json.loads(lines[0])["detected_at"].startswith("2026-01-01")
