from mlm.pipeline.download import _duration_tolerance, _pick_search_entry


def _e(vid, title, duration=None, uploader="Someone"):
    return {"url": f"https://www.youtube.com/watch?v={vid}", "title": title,
            "duration": duration, "uploader": uploader}


def test_tolerance_floor_and_relative():
    assert _duration_tolerance(120, 15) == 15
    assert _duration_tolerance(600, 15) == 60


def test_rejects_wrong_length_versions():
    entries = [
        _e("mv", "Artist Song", 300),          # music video with a long intro
        _e("ext", "Artist Song", 420),         # extended mix
        _e("ok", "Artist - Song (Audio)", 205),
    ]
    url, _ = _pick_search_entry("Artist Song", entries, 200, 20)
    assert url.endswith("ok")


def test_all_out_of_tolerance_returns_none():
    entries = [_e("a", "Artist Song", 400), _e("b", "Artist Song", 90)]
    assert _pick_search_entry("Artist Song", entries, 200, 20) is None


def test_prefers_closest_length_among_equal_titles():
    entries = [_e("far", "Artist Song", 215), _e("near", "Artist Song", 201)]
    url, _ = _pick_search_entry("Artist Song", entries, 200, 20)
    assert url.endswith("near")


def test_unknown_length_kept_but_ranked_last():
    entries = [_e("unk", "Artist Song", None), _e("known", "Artist Song", 210)]
    url, _ = _pick_search_entry("Artist Song", entries, 200, 20)
    assert url.endswith("known")
    url, _ = _pick_search_entry("Artist Song", [entries[0]], 200, 20)
    assert url.endswith("unk")


def test_no_expected_duration_keeps_old_behaviour():
    entries = [_e("a", "Artist Song", 999), _e("t", "Artist Song", 10, uploader="Artist - Topic")]
    url, _ = _pick_search_entry("Artist Song", entries, None, None)
    assert url.endswith("t")
