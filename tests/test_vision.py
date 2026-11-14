"""Computer-vision regression tests against a committed reference screenshot.

`tests/fixtures/reference_dashboard.png` is a real Playwright capture of a
hand-written light dashboard (topbar, left rail, 4 stat cards, 12-bar chart,
5-row table, footer).  The request text used alongside it in the reference-driven
demo is deliberately vague, so these assertions are what guarantee that a
*reference image* still becomes actionable structure rather than decoration.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from helix.observe import vision
from helix.synthesis.engine import dispatch

FIXTURE = Path(__file__).parent / "fixtures" / "reference_dashboard.png"


@pytest.fixture(scope="module")
def features() -> dict:
    return vision.analyse_image(FIXTURE.read_bytes())


@pytest.fixture(scope="module")
def interpreted(features) -> dict:
    """What the deterministic engine turns the measurements into."""
    return dispatch("reference.interpret", {"features": features})


def best(features: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for region in features["regions"]:
        key = region["hypothesis"]
        out[key] = max(out.get(key, 0.0), region["confidence"])
    return out


def test_mode_and_accent(features):
    assert features["mode"] == "light"
    # the source design's accent is #7c3aed; k-means must land near it
    assert vision.colour_distance(features["accent"], "#7c3aed") < 40, features["accent"]


@pytest.mark.parametrize("hypothesis,floor", [
    ("sidebar", 0.55),
    ("navbar", 0.70),
    ("stat_cards", 0.80),
    ("chart", 0.80),
    ("table", 0.70),
    ("footer", 0.60),
])
def test_expected_regions_detected(features, hypothesis, floor):
    found = best(features)
    assert hypothesis in found, f"{hypothesis} missing; detected: {sorted(found)}"
    assert found[hypothesis] >= floor, f"{hypothesis} confidence {found[hypothesis]:.2f} < {floor}"


def test_no_junk_text_blocks(features):
    """Generic 'text_block' noise used to swamp the real regions."""
    blocks = [r for r in features["regions"] if r["hypothesis"] == "text_block"]
    assert len(blocks) <= 2, [b["bbox"] for b in blocks]


def test_sidebar_is_a_tall_left_rail(features):
    side = next(r for r in features["regions"] if r["hypothesis"] == "sidebar")
    x0, y0, x1, y1 = side["bbox"]
    assert x0 < features["width"] * 0.1
    assert (x1 - x0) < features["width"] * 0.4
    assert (y1 - y0) > features["height"] * 0.5
    assert side["area"] == "left"


def test_every_region_carries_evidence(features):
    for region in features["regions"]:
        assert region["evidence"], f"{region['hypothesis']} has no evidence string"
        assert len(region["bbox"]) == 4


def test_interpretation_produces_actionable_components(interpreted):
    types = {c["type"] for c in interpreted["components"]}
    assert {"sidebar", "navbar", "stat_cards", "chart", "table"} <= types, sorted(types)
    assert interpreted["layout"] == "sidebar+topbar"
    assert interpreted["mode"] == "light"
    for comp in interpreted["components"]:
        assert comp["region"] in ("top", "left", "right", "main", "bottom")
        assert 0.0 < comp["confidence"] <= 1.0


def test_perceptual_similarity_is_self_consistent():
    data = FIXTURE.read_bytes()
    same = vision.perceptual_similarity(data, data)
    assert same["ssim"] > 0.99
    assert same["palette_score"] > 0.95
    assert same["aspect_ratio_delta"] == pytest.approx(0.0, abs=0.001)


def test_contrast_ratio_matches_wcag_reference_values():
    assert vision.contrast_ratio_hex("#000000", "#ffffff") == pytest.approx(21.0, abs=0.01)
    assert vision.contrast_ratio_hex("#ffffff", "#ffffff") == pytest.approx(1.0, abs=0.01)
    assert vision.contrast_ratio_hex("#767676", "#ffffff") == pytest.approx(4.54, abs=0.05)
