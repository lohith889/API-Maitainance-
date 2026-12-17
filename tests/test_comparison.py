from driftpilot.comparison import compare


def test_missing_evidence_is_visible():
    result = compare({("internal", "orders"): None}, {("external", "rates"): None})
    assert result.changes == []
    assert result.missing_observations == [("internal", "orders")]
    assert result.missing_baselines == [("external", "rates")]
