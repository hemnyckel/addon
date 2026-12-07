from app.phases import _history_maxima


def test_interval_preserves_short_peaks_and_unknown_is_not_zero():
    rows = [{"lu": 100, "s": "2.3"}, {"lu": 101, "s": "21.4"}, {"lu": 102, "s": "2.4"},
            {"lu": 106, "s": "unavailable"}, {"lu": 115, "s": "0"}]
    assert _history_maxima(rows, 100, 5, 5) == [21.4, 2.4, None, 0, 0]
