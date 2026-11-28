"""Deterministic geometric scoring and auto-correction.

This module provides tools to score a JSON diagram spec on geometric precision
(alignment, uniformity, grid adherence) and apply automatic corrections.
"""

from typing import Dict, Any, List
from dataclasses import dataclass
import copy


@dataclass
class LintReport:
    """Detailed geometric linting report and score."""
    score: float                # 0.0 - 1.0 (1.0 = perfect alignment)
    alignment_issues: List[str] # Detailed messages about detected issues
    grid_issues: List[str]      # Issues with grid conformance
    overlap_issues: List[str]   # Elements colliding unintentionally
    
    @property
    def total_issues(self) -> int:
        return len(self.alignment_issues) + len(self.grid_issues) + len(self.overlap_issues)


# Element types that represent a physical, movable shape. This is the single
# whitelist the geometry linter and the action space both use; keep it in
# lockstep with the DIAGRAM_SCHEMA element `type` enum
# (scintillate/engines/sketch_interpreter.py).
SHAPE_TYPES = frozenset({"box", "circle", "diamond", "ellipse", "triangle"})

# Every element type the DIAGRAM_SCHEMA enum allows. A type outside this set is
# a typo or a novel type the linter cannot reason about — such elements are
# silently skipped by bbox/overlap logic, which must never be mistaken for a
# clean layout.
DIAGRAM_ELEMENT_TYPES = frozenset({
    "box", "circle", "diamond", "ellipse", "triangle",
    "text", "textblock", "line", "arrow", "path", "polygon", "pen",
    "compound", "image", "callout", "legend", "plot", "readout",
})

# Valid DIAGRAM_SCHEMA types that carry no movable shape bbox.
NON_SHAPE_TYPES = DIAGRAM_ELEMENT_TYPES - SHAPE_TYPES


def extract_shapes(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return all elements that represent physical shapes."""
    return [el for el in spec.get("elements", []) if el.get("type") in SHAPE_TYPES]


def unsupported_elements(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Elements whose ``type`` is neither a shape nor a known DIAGRAM_SCHEMA type.

    These are the elements that silently fall out of the shape whitelist: a
    typo (``"boxx"``), a novel type (``"hexagon"``), or a missing ``type``.
    Callers use this to turn "zero shapes found" from a silent no-op into an
    explicit, reported condition.

    Returns a deterministic list of ``{"el_index": int, "type": Any}``.
    """
    out: List[Dict[str, Any]] = []
    for idx, el in enumerate(spec.get("elements", [])):
        if not isinstance(el, dict):
            continue
        t = el.get("type")
        if t not in SHAPE_TYPES and t not in NON_SHAPE_TYPES:
            out.append({"el_index": idx, "type": t})
    return out


def _is_numeric(val: Any) -> bool:
    return isinstance(val, (int, float))

def snap_to_grid(spec: Dict[str, Any], grid_size: float = 20.0) -> Dict[str, Any]:
    """Auto-correct a spec by snapping coordinates and sizes to a grid.
    
    Returns a deep copy of the spec with snapped values.
    Text elements are NOT snapped — they have sub-pixel offsets that are
    intentional for label positioning, and snapping them to the same grid
    point creates label collisions.
    """
    new_spec = copy.deepcopy(spec)
    
    def snap(val):
        if not _is_numeric(val):
            return val
        return round(float(val) / grid_size) * grid_size

    keys_to_snap = ["x", "y", "w", "h", "r", "rx", "ry", "x1", "y1", "x2", "y2", "anchor_x", "anchor_y", "curve"]

    for el in new_spec.get("elements", []):
        if el.get("type") == "text":
            continue  # don't snap text labels
        for k in keys_to_snap:
            if k in el and _is_numeric(el[k]):
                el[k] = snap(el[k])
        # Snap path / polygon / pen point coordinates too
        if el.get("type") in ("path", "polygon", "pen") and isinstance(el.get("points"), list):
            new_points = []
            for p in el["points"]:
                if isinstance(p, (list, tuple)):
                    new_points.append([snap(v) if i < 2 and _is_numeric(v) else v for i, v in enumerate(p)])
                else:
                    new_points.append(p)
            el["points"] = new_points

    return new_spec


def _shape_bbox(el: Dict[str, Any]) -> tuple:
    """Return (left, top, right, bottom) bbox for a shape element.

    Coordinates are center-based (x, y = center of the shape), matching the
    SVGBuilder convention. Returns None-like sentinel (inf bbox) for elements
    we cannot size, so they are ignored by overlap checks.
    """
    t = el.get("type")
    if t == "circle":
        r = float(el.get("r", 0))
        x, y = float(el.get("x", 0)), float(el.get("y", 0))
        return (x - r, y - r, x + r, y + r)
    if t == "ellipse":
        rx = float(el.get("rx", 0))
        ry = float(el.get("ry", 0))
        x, y = float(el.get("x", 0)), float(el.get("y", 0))
        return (x - rx, y - ry, x + rx, y + ry)
    if t in ("box", "diamond", "triangle"):
        w = float(el.get("w", 0))
        h = float(el.get("h", 0))
        x, y = float(el.get("x", 0)), float(el.get("y", 0))
        return (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
    # text / line / unknown -> no reliable bbox for overlap purposes
    return None


def _bboxes_overlap(b1: tuple, b2: tuple) -> bool:
    """Strict AABB overlap test (touching edges do NOT count as overlap)."""
    if b1 is None or b2 is None:
        return False
    return (b1[0] < b2[2] and b2[0] < b1[2] and
            b1[1] < b2[3] and b2[1] < b1[3])


def align_rows_and_cols(spec: Dict[str, Any], tolerance: float = 30.0) -> Dict[str, Any]:
    """Force elements that are almost aligned by Y (rows) or X (columns) to align exactly.

    Groups elements whose X or Y differ by <= tolerance, and averages them,
    setting all elements in the group to the exact same value.

    Safety: a group is only aligned if doing so does NOT create any new
    overlaps between its members. Elements that would be pulled into an
    overlap (e.g. a deliberately-offset diagonal/staircase whose steps are
    within tolerance on both axes) are left untouched. This prevents the
    resolver from destroying good intentional layouts.
    """
    new_spec = copy.deepcopy(spec)
    elements = new_spec.get("elements", [])

    if not elements:
        return new_spec

    # Precompute bboxes for overlap checking. Bboxes are recomputed after each
    # axis pass since coordinates may have changed.
    def bboxes():
        return {id(el): _shape_bbox(el) for el in elements}

    def would_create_overlap(group, axis: str, new_val: float) -> bool:
        """Check if setting `axis` to `new_val` on every member of `group`
        would cause any pair in the group to overlap that did not before."""
        # Build candidate bboxes with the proposed coordinate applied.
        cand = {}
        cur = bboxes()
        for el in group:
            bb = cur.get(id(el))
            if bb is None:
                continue
            # Replace the two coords on `axis` with the new centered value.
            # axis is 'x' or 'y'; bbox layout is (left, top, right, bottom).
            if axis == "x":
                w = bb[2] - bb[0]
                cand[id(el)] = (new_val - w / 2, bb[1], new_val + w / 2, bb[3])
            else:
                h = bb[3] - bb[1]
                cand[id(el)] = (bb[0], new_val - h / 2, bb[2], new_val + h / 2)
        # Compare every pair: a new overlap that was NOT present before counts.
        ids = [id(el) for el in group if id(el) in cand]
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = cand[ids[i]], cand[ids[j]]
                if _bboxes_overlap(a, b):
                    # Was this overlap already present in the current layout?
                    if not _bboxes_overlap(cur[ids[i]], cur[ids[j]]):
                        return True
        return False

    def align_axis(axis: str):
        # find groups of elements that share roughly the same coordinate along 'axis'
        # sort elements by the coordinate
        # Skip text elements — force-aligning them creates label collisions
        perp = "y" if axis == "x" else "x"
        els = [e for e in elements if axis in e and _is_numeric(e[axis]) and e.get("type") != "text"]
        if not els:
            return

        els.sort(key=lambda e: float(e[axis]))

        groups = []
        current_group = [els[0]]

        for e in els[1:]:
            # Close on the target axis AND close on perpendicular axis => diagonal,
            # not a genuine row/column. Start a new group to avoid collapsing it.
            close_axis = float(e[axis]) - float(current_group[-1][axis]) <= tolerance
            prev = current_group[-1]
            close_perp = (
                perp in e and perp in prev
                and _is_numeric(e[perp]) and _is_numeric(prev[perp])
                and abs(float(e[perp]) - float(prev[perp])) <= tolerance
            )
            if close_axis and not close_perp:
                current_group.append(e)
            else:
                groups.append(current_group)
                current_group = [e]
        groups.append(current_group)

        # average and apply -- but only if it does not create new overlaps
        for group in groups:
            if len(group) > 1:
                avg = sum(float(e[axis]) for e in group) / len(group)
                avg = round(avg, 2)
                if would_create_overlap(group, axis, avg):
                    # Aligning this group would destroy a good layout: skip it.
                    continue
                for e in group:
                    e[axis] = avg

    align_axis("x")
    align_axis("y")
    
    # Also align line endpoints
    def align_lines(axis1: str, axis2: str, target: str):
        # E.g. x1 and x2 matching nearby shape x's
        pass  # Simplified for now, just snapping elements

    return new_spec


def fix_text_overlaps(spec: Dict[str, Any], default_font_size: float = 14.0) -> Dict[str, Any]:
    """De-collide text labels that overlap each other.
    
    Phase 1: Groups text elements within 5px of each other and stacks them
    vertically with line spacing.
    Phase 2: Greedy pairwise de-collision — pushes any overlapping text
    bboxes down by one line height, repeating until clear.
    
    This is the deterministic fix for the most common LLM-generated spec
    problem: multi-line labels emitted as separate text elements at
    identical or near-identical coordinates.
    
    Returns a deep copy of the spec with adjusted text coordinates.
    """
    new_spec = copy.deepcopy(spec)
    elements = new_spec.get("elements", [])
    if not elements:
        return new_spec

    text_indices = [i for i, el in enumerate(elements) if el.get("type") == "text"]
    if not text_indices:
        return new_spec

    line_height = default_font_size * 1.4

    # Phase 1: cluster and stack
    CLUSTER_TOL = 5.0
    clustered: list[list[int]] = []
    assigned: set[int] = set()

    for idx, i in enumerate(text_indices):
        if i in assigned:
            continue
        el = elements[i]
        cluster = [i]
        assigned.add(i)
        x1, y1 = float(el.get("x", 0)), float(el.get("y", 0))
        for j in text_indices[idx + 1:]:
            if j in assigned:
                continue
            el2 = elements[j]
            x2, y2 = float(el2.get("x", 0)), float(el2.get("y", 0))
            if abs(x1 - x2) <= CLUSTER_TOL and abs(y1 - y2) <= CLUSTER_TOL:
                cluster.append(j)
                assigned.add(j)
        clustered.append(cluster)

    for cluster in clustered:
        if len(cluster) <= 1:
            continue
        cluster.sort()
        base_x = float(elements[cluster[0]].get("x", 0))
        base_y = float(elements[cluster[0]].get("y", 0))
        for line_idx, el_idx in enumerate(cluster):
            elements[el_idx]["y"] = base_y + line_idx * line_height
            elements[el_idx]["x"] = base_x

    # Phase 2: greedy pairwise de-collision
    def _text_bbox(el):
        x = float(el.get("x", 0))
        y = float(el.get("y", 0))
        text = el.get("text", "")
        fs = float(el.get("font_size", default_font_size))
        w = max(len(text) * fs * 0.6, 1.0)
        h = fs
        return x, y, w, h

    def _overlap(a, b, padding=2.0):
        ax, ay, aw, ah = a
        bx, by, bw, bh = b
        return not (
            ax + aw / 2 + padding <= bx - bw / 2
            or bx + bw / 2 + padding <= ax - aw / 2
            or ay + ah / 2 + padding <= by - bh / 2
            or by + bh / 2 + padding <= ay - ah / 2
        )

    MAX_ITERS = 20
    for _ in range(MAX_ITERS):
        moved = False
        text_els = [(i, elements[i]) for i in range(len(elements)) if elements[i].get("type") == "text"]
        for a in range(len(text_els)):
            for b in range(a + 1, len(text_els)):
                i_a, el_a = text_els[a]
                i_b, el_b = text_els[b]
                if _overlap(_text_bbox(el_a), _text_bbox(el_b)):
                    ay = float(el_a.get("y", 0))
                    by = float(el_b.get("y", 0))
                    if ay <= by:
                        elements[i_b]["y"] = by + line_height
                    else:
                        elements[i_a]["y"] = ay + line_height
                    moved = True
                    break
            if moved:
                break
        if not moved:
            break

    return new_spec


def lint_spec(spec: Dict[str, Any], grid_size: float = 20.0, align_tolerance: float = 30.0) -> LintReport:
    """Analyze a spec and return a score and diagnostic issues."""
    shapes = extract_shapes(spec)
    all_els = spec.get("elements", [])
    
    align_issues = []
    grid_issues = []
    overlap_issues = []
    
    # Check grid snapping
    keys_to_check = ["x", "y", "w", "h", "x1", "y1", "x2", "y2", "r", "rx", "ry", "anchor_x", "anchor_y", "curve"]
    total_checks = 0
    failed_grid_checks = 0

    for el in all_els:
        type_str = el.get("type", "unknown")
        el_id = el.get("id", f"{type_str}_no_id")

        for k in keys_to_check:
            if k in el and _is_numeric(el[k]):
                total_checks += 1
                val = float(el[k])
                # Use epsilon-based check to avoid floating point precision issues with modulo
                snapped = round(val / grid_size) * grid_size
                dist = abs(val - snapped)
                if dist > 1e-5:
                    failed_grid_checks += 1
                    if dist > 2:  # Only complain if visibly off-grid
                        grid_issues.append(f"Element '{el_id}' {k}={val} is not aligned to {grid_size}px grid")

        # Check path points
        if type_str == "path" and isinstance(el.get("points"), list):
            for idx, p in enumerate(el["points"]):
                if not isinstance(p, (list, tuple)) or len(p) < 2:
                    continue
                for axis_idx, axis_name in enumerate(("px", "py")):
                    v = p[axis_idx]
                    if _is_numeric(v):
                        total_checks += 1
                        val = float(v)
                        snapped = round(val / grid_size) * grid_size
                        dist = abs(val - snapped)
                        if dist > 1e-5:
                            failed_grid_checks += 1
                            if dist > 2:
                                grid_issues.append(
                                    f"Path '{el_id}' point[{idx}] {axis_name}={val} is not aligned to {grid_size}px grid"
                                )
                        
    # Check alignment (almost aligned but not quite)
    for axis in ["x", "y"]:
        pts = [(float(e[axis]), e.get("id", "")) for e in shapes if axis in e and _is_numeric(e[axis])]
        pts.sort()
        for i in range(len(pts)-1):
            val1, id1 = pts[i]
            val2, id2 = pts[i+1]
            diff = val2 - val1
            if 0.5 < diff <= align_tolerance:
                align_issues.append(f"Elements '{id1}' and '{id2}' are misaligned in {axis.upper()} by {diff:.1f}px")
                
    # Check overlaps between shapes (and text)
    bboxes = []
    text_bboxes = []  # track text-text overlaps separately for higher penalty
    for el in all_els:
        el_type = el.get("type", "")
        el_id = el.get("id", f"{el_type}_no_id_{id(el)}")
        if el_type == "line":
            continue
        if "x" not in el or "y" not in el:
            continue
        try:
            x = float(el["x"])
            y = float(el["y"])
            if el_type in ("box", "diamond", "triangle"):
                w = float(el.get("w", 100))
                h = float(el.get("h", 60))
            elif el_type == "circle":
                r = float(el.get("r", 40))
                w = h = r * 2
            elif el_type == "ellipse":
                rx = float(el.get("rx", 50))
                ry = float(el.get("ry", 30))
                w = rx * 2
                h = ry * 2
            elif el_type == "text":
                text = el.get("text", "")
                font_size = float(el.get("font_size", 14))
                w = len(text) * font_size * 0.6
                h = font_size
            else:
                continue
            entry = (el_id, x - w / 2, y - h / 2, x + w / 2, y + h / 2, el_type)
            bboxes.append(entry)
            if el_type == "text":
                text_bboxes.append(entry)
        except (ValueError, TypeError):
            continue

    text_overlap_count = 0
    for i in range(len(bboxes)):
        for j in range(i + 1, len(bboxes)):
            id1, xmin1, ymin1, xmax1, ymax1, type1 = bboxes[i]
            id2, xmin2, ymin2, xmax2, ymax2, type2 = bboxes[j]
            if not (xmax1 <= xmin2 or xmax2 <= xmin1 or ymax1 <= ymin2 or ymax2 <= ymin1):
                if type1 == "text" and type2 == "text":
                    text_overlap_count += 1
                    overlap_issues.append(f"Text labels '{id1}' and '{id2}' overlap (unreadable)")
                else:
                    overlap_issues.append(f"Elements '{id1}' and '{id2}' overlap")

    # Calculate score
    # Start with 1.0. Deduct for each category of issue.
    # Text-text overlaps are heavily penalized — they make labels unreadable.
    penalty = 0.0

    if total_checks > 0:
        grid_fail_ratio = failed_grid_checks / total_checks
        penalty += min(0.4, grid_fail_ratio)

    penalty += min(0.4, len(align_issues) * 0.1)
    penalty += min(0.2, (len(overlap_issues) - text_overlap_count) * 0.05)  # shape overlaps
    penalty += min(0.5, text_overlap_count * 0.15)  # text-text overlaps: up to 0.5 penalty
    
    score = max(0.0, 1.0 - penalty)
    
    return LintReport(
        score=score,
        alignment_issues=align_issues,
        grid_issues=grid_issues,
        overlap_issues=overlap_issues
    )

def score_geometry(spec: Dict[str, Any]) -> float:
    """Shortcut function to return just the 0-1 geometric score."""
    return lint_spec(spec).score


def _element_bbox(el: Dict[str, Any]) -> tuple | None:
    """Axis-aligned bbox (left, top, right, bottom) in center-origin coords."""
    t = el.get("type")
    try:
        if t == "circle":
            r = float(el.get("r", 0))
            x, y = float(el.get("x", 0)), float(el.get("y", 0))
            return (x - r, y - r, x + r, y + r)
        if t == "ellipse":
            rx = float(el.get("rx", 0))
            ry = float(el.get("ry", 0))
            x, y = float(el.get("x", 0)), float(el.get("y", 0))
            return (x - rx, y - ry, x + rx, y + ry)
        if t in ("box", "diamond", "triangle", "image", "plot", "legend", "textblock"):
            w = float(el.get("w", 0))
            h = float(el.get("h", 0))
            x, y = float(el.get("x", 0)), float(el.get("y", 0))
            return (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
        if t == "text":
            text = str(el.get("text", ""))
            font = float(el.get("font_size", 14))
            w = len(text) * font * 0.6
            h = font
            x, y = float(el.get("x", 0)), float(el.get("y", 0))
            return (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
        if t in ("line", "arrow"):
            x1, y1 = float(el.get("x1", 0)), float(el.get("y1", 0))
            x2, y2 = float(el.get("x2", 0)), float(el.get("y2", 0))
            return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
        if t in ("path", "polygon", "pen") and isinstance(el.get("points"), list):
            xs, ys = [], []
            for p in el["points"]:
                if isinstance(p, (list, tuple)) and len(p) >= 2 and _is_numeric(p[0]) and _is_numeric(p[1]):
                    xs.append(float(p[0]))
                    ys.append(float(p[1]))
            if xs:
                return (min(xs), min(ys), max(xs), max(ys))
        if t == "callout":
            x, y = float(el.get("x", 0)), float(el.get("y", 0))
            ax = float(el.get("anchor_x", x))
            ay = float(el.get("anchor_y", y))
            text = str(el.get("text", ""))
            font = float(el.get("font_size", 14))
            w = max(len(text) * font * 0.6, 8.0)
            h = font
            return (min(x - w / 2, ax), min(y - h / 2, ay), max(x + w / 2, ax), max(y + h / 2, ay))
    except (TypeError, ValueError, KeyError):
        return None
    return None


def content_bbox(spec: Dict[str, Any]) -> tuple | None:
    """Union bbox of all sizable elements, or None if empty."""
    boxes = [_element_bbox(el) for el in spec.get("elements", [])]
    boxes = [b for b in boxes if b is not None]
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def compile_layout(spec: Dict[str, Any], margin: float = 40.0) -> Dict[str, Any]:
    """Deterministic post-LLM pass: park labels, then grow canvas so content fits.

    Does not move shapes. Width/height become at least
    ``2 * max(|extent|) + 2 * margin`` on each axis.
    """
    new_spec = copy.deepcopy(spec)
    _park_labels(new_spec)
    canvas = dict(new_spec.get("canvas") or {})
    width = float(canvas.get("width", 1200) or 1200)
    height = float(canvas.get("height", 800) or 800)
    bbox = content_bbox(new_spec)
    if bbox is not None:
        left, top, right, bottom = bbox
        half_w = max(abs(left), abs(right)) + float(margin)
        half_h = max(abs(top), abs(bottom)) + float(margin)
        width = max(width, 2.0 * half_w)
        height = max(height, 2.0 * half_h)
    canvas["width"] = int(round(width))
    canvas["height"] = int(round(height))
    new_spec["canvas"] = canvas
    return new_spec


_LABEL_TYPES = {"text", "callout"}


_BACKGROUND_ROLES = {"background", "backdrop", "decor", "decoration"}


def _is_background_shape(el: Dict[str, Any], canvas_w: float, canvas_h: float) -> bool:
    """True for full-canvas backdrop/decorative fills that must not trigger parking.

    A background box covers the whole frame, so every label "overlaps" it and
    parking against its right edge pushes labels off-canvas. An element is
    background when explicitly marked (``background: true``, or ``role``/``layer``
    naming the background), or when it is a filled area (box/ellipse/circle)
    covering most of both canvas dimensions.
    """
    if el.get("background") is True:
        return True
    if str(el.get("role", "")).lower() in _BACKGROUND_ROLES:
        return True
    if str(el.get("layer", "")).lower() in _BACKGROUND_ROLES:
        return True
    if el.get("type") not in ("box", "ellipse", "circle"):
        return False
    bbox = _element_bbox(el)
    if bbox is None:
        return False
    covers_w = (bbox[2] - bbox[0]) >= 0.75 * canvas_w
    covers_h = (bbox[3] - bbox[1]) >= 0.75 * canvas_h
    return covers_w and covers_h


def _park_labels(spec: Dict[str, Any], gutter: float = 12.0) -> None:
    """Move free text/callout labels out of overlapping shape AABBs (in place).

    Background/decorative shapes are excluded from collision detection, and
    parking never moves a label outside the canvas bounds: if the right side of
    the hit shape does not fit, the left side is tried; if neither fits, the
    label keeps the builder's placement (the canvas will grow around it).
    """
    elements = spec.get("elements") or []
    canvas = dict(spec.get("canvas") or {})
    canvas_w = float(canvas.get("width", 1200) or 1200)
    canvas_h = float(canvas.get("height", 800) or 800)
    max_c = canvas_w / 2.0
    shapes = [
        el for el in elements
        if el.get("type") not in _LABEL_TYPES
        and not _is_background_shape(el, canvas_w, canvas_h)
    ]
    labels = [el for el in elements if el.get("type") in _LABEL_TYPES]
    for label in labels:
        if "x" not in label or "y" not in label:
            continue
        orig_x = label["x"]
        text = str(label.get("text", ""))
        font = float(label.get("font_size", 14) or 14)
        half_w = max(len(text) * font * 0.6, 8.0) / 2.0
        for _ in range(8):
            lb = _element_bbox(label)
            if lb is None:
                break
            hit = None
            for shape in shapes:
                sb = _element_bbox(shape)
                if sb is not None and _bboxes_overlap(lb, sb):
                    hit = sb
                    break
            if hit is None:
                break
            right = hit[2] + float(gutter) + half_w
            left = hit[0] - float(gutter) - half_w
            fits_right = (right - half_w >= -max_c) and (right + half_w <= max_c)
            fits_left = (left - half_w >= -max_c) and (left + half_w <= max_c)
            if fits_right:
                label["x"] = right
            elif fits_left:
                label["x"] = left
            else:
                # Neither side fits inside the canvas: keep the builder's placement
                # instead of dragging the label off-frame.
                label["x"] = orig_x
                break
