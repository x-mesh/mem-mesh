from types import SimpleNamespace

import pytest

from scripts.eval_incident_recall import (
    body,
    combine_heading_ids,
    copy_snapshot,
    experiment,
    measure,
)


def test_heading_trial_preserves_primary_order_on_ties_and_deduplicates():
    assert combine_heading_ids(["a", "b"], []) == ["a", "b"]
    assert combine_heading_ids(["a", "b"], ["c", "b"]) == ["a", "b", "c"]


@pytest.mark.parametrize("intro", ["[FINAL LINE — end your reply]", "## Task Capsule"])
def test_only_known_delivery_headers_ignored(intro):
    assert (
        body(f"Q: {intro}\nprivate label\nA: [Summary] actual cause")
        == "[Summary] actual cause"
    )
    for content in (
        "Q: normal question\nA: answer",
        f"Q: {intro}\nno answer",
        f"Q: {intro}\nA: ",
    ):
        assert body(content) == content


def test_reranking_uses_body_not_header_and_protects_identifier():
    rows = [
        SimpleNamespace(id="a", content="Q: ## Task Capsule\n터미널 교체\nA: 무관"),
        SimpleNamespace(id="b", content="터미널 교체"),
    ]
    assert experiment("터미널 교체", rows) == rows[::-1]
    assert experiment("sampleResult.ts", rows) == rows
    assert experiment("무관한 단어", []) == []


def test_missing_gold_is_not_a_judgment_of_answerability():
    row = SimpleNamespace(id="b", content="private")
    for rows in ([], [row]):
        result = measure(rows, "a")
        assert result["target_rank"] is None
        assert result["returned"] == len(rows)
        assert (
            result["answerable_alternative"]
            == result["unsupported_return"]
            == "unjudged"
        )
        assert "private" not in str(result)
    assert measure([row], "b")["target_rank"] == 1


def test_standalone_snapshot_only(tmp_path):
    original, work = tmp_path / "source.db", tmp_path / "work.db"
    original.write_bytes(b"snapshot")
    copy_snapshot(original, work)
    work.write_bytes(b"changed")
    assert original.read_bytes() == b"snapshot"
    (tmp_path / "source.db-wal").touch()
    with pytest.raises(ValueError, match="standalone"):
        copy_snapshot(original, work)
