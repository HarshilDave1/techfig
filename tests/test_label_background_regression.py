"""Regression: full-canvas background boxes must not push labels off-frame.

t_3276d001 — a background ``box`` (id "bg", 1200x800 covering the whole
canvas) overlaps every free text label, so ``_park_labels`` parked each label
at the box's right edge (e.g. '700 nm' -540 -> 648, title 0 -> 1021.2) and
``compile_layout`` then grew the canvas to 2941px, masking the misplacement.
Backgrounds are decorative fills, not collisions.
"""
from scintillate.engines.geo_linter import _park_labels, compile_layout

CANVAS = {"width": 1200, "height": 800}

# Faithful offline reconstruction of the run486 live spec: full-canvas
# background box + axis lines/arrow + waveform path + the builder's labels.
def _bg_spectrum_spec():
    wave_points = [[-540.0 + i * 4.9, 0.0] for i in range(221)]  # bounded analytic sine
    return {
        "canvas": dict(CANVAS),
        "elements": [
            {"type": "box", "id": "bg", "x": 0, "y": 0, "w": 1200, "h": 800,
             "color": "#0d1117", "stroke_color": "#0d1117", "fill_opacity": 1.0},
            {"type": "line", "x1": -540, "y1": 0, "x2": 540, "y2": 0},
            {"type": "path", "id": "wave", "arrowhead": "none", "points": wave_points},
            {"type": "line", "x1": -540, "y1": 0, "x2": -540, "y2": 130},
            {"type": "line", "x1": 540, "y1": 0, "x2": 540, "y2": 130},
            {"type": "line", "x1": -540, "y1": 118, "x2": 540, "y2": 118},
            {"type": "arrow", "x1": -540, "y1": 118, "x2": 560, "y2": 118},
            {"type": "text", "x": -540, "y": 150, "text": "700 nm"},
            {"type": "text", "x": 540, "y": 150, "text": "400 nm"},
            {"type": "text", "x": 0, "y": 150,
             "text": "wavelength λ decreases →   frequency increases →"},
            {"type": "text", "x": -540, "y": -140, "text": "long wavelength (red)"},
            {"type": "text", "x": 540, "y": -140, "text": "short wavelength (violet)"},
            {"type": "text", "x": 0, "y": 250,
             "text": "Visible Light Spectrum — electric field amplitude vs. position"},
        ],
        "connections": [],
    }


def _texts(spec):
    return {el["text"]: el for el in spec["elements"] if el.get("type") == "text"}


def test_full_canvas_background_does_not_park_labels():
    """Every label keeps the builder's placement; none ends up outside the bg box."""
    spec = _bg_spectrum_spec()
    placed = {t: el["x"] for t, el in _texts(spec).items()}
    out = compile_layout(spec)
    got = {t: el["x"] for t, el in _texts(out).items()}
    assert got == placed, f"labels were parked by the background box: {placed} -> {got}"
    # a label the parker moved must end up inside the background box (-600..600);
    # builder-placed labels keep their placement untouched either way
    for el in out["elements"]:
        if el.get("type") != "text" or el["x"] == placed[el["text"]]:
            continue
        font = float(el.get("font_size", 14) or 14)
        half_w = max(len(el["text"]) * font * 0.6, 8.0) / 2.0
        assert el["x"] - half_w >= -600 and el["x"] + half_w <= 600, (
            f"label {el['text']!r} parked outside the background box at x={el['x']}"
        )


def test_explicit_background_flag_is_skipped():
    spec = {
        "canvas": {"width": 800, "height": 400},
        "elements": [
            {"type": "box", "id": "panel", "x": 0, "y": 0, "w": 400, "h": 300,
             "background": True},
            {"type": "text", "x": 0, "y": 0, "text": "label", "font_size": 14},
        ],
        "connections": [],
    }
    out = compile_layout(spec)
    text = next(el for el in out["elements"] if el.get("type") == "text")
    assert text["x"] == 0, f"explicit background still parked the label: x={text['x']}"


def test_foreground_overlap_still_parks_and_stays_in_bounds():
    """Genuine foreground semantics preserved: label leaves the box, inside canvas."""
    spec = {
        "canvas": {"width": 800, "height": 400},
        "elements": [
            {"type": "box", "id": "cell", "x": 0, "y": 0, "w": 200, "h": 80},
            {"type": "text", "id": "lbl", "x": 0, "y": 0, "text": "absorber",
             "font_size": 14},
        ],
        "connections": [],
    }
    out = compile_layout(spec)
    text = next(el for el in out["elements"] if el["id"] == "lbl")
    box = next(el for el in out["elements"] if el["id"] == "cell")
    dx, dy = abs(text["x"] - box["x"]), abs(text["y"] - box["y"])
    assert dx > box["w"] / 2 or dy > box["h"] / 2, "label did not leave the box"
    assert abs(text["x"]) + max(len(text["text"]) * 14 * 0.6, 8.0) / 2 <= 400


def test_parking_prefers_left_side_when_right_overflows_canvas():
    """A foreground shape hugging the right edge parks the label on its left."""
    spec = {
        "canvas": {"width": 400, "height": 200},
        "elements": [
            {"type": "box", "id": "edge", "x": 150, "y": 0, "w": 100, "h": 60},
            {"type": "text", "x": 150, "y": 0, "text": "k", "font_size": 14},
        ],
        "connections": [],
    }
    out = compile_layout(spec)
    text = next(el for el in out["elements"] if el.get("type") == "text")
    # right side would be 200 + 12 + 8.4 = 220.4, half_w 8.4 -> 228.8 > 200
    assert text["x"] < 150 - 12, f"label parked right off-canvas: x={text['x']}"
    assert text["x"] + 8.4 <= 200


def test_park_labels_leaves_label_when_neither_side_fits():
    """Oversized label vs narrow canvas: keep builder placement, no off-frame drag."""
    spec = {
        "canvas": {"width": 100, "height": 100},
        "elements": [
            {"type": "box", "id": "tiny", "x": 0, "y": 0, "w": 90, "h": 40},
            {"type": "text", "x": 0, "y": 0, "text": "wide label text", "font_size": 14},
        ],
        "connections": [],
    }
    out = compile_layout(spec)
    text = next(el for el in out["elements"] if el.get("type") == "text")
    assert text["x"] == 0, f"label dragged when neither side fits: x={text['x']}"


def test_park_labels_direct_call_respects_background():
    """_park_labels in place, without compile_layout's canvas growth."""
    spec = _bg_spectrum_spec()
    placed = {t: el["x"] for t, el in _texts(spec).items()}
    _park_labels(spec)
    got = {t: el["x"] for t, el in _texts(spec).items()}
    assert got == placed