"""Metamorphic gates: relabelling must not change a scientific verdict.

Zero network, zero inference. Every case here is derived from the frozen
fixtures by an equivalence-preserving rewrite (rename an id, add annotation
text) or a physics-changing one (rotate the mirror, add a bypass), so a pass or
a failure says something about the gate rather than about a model.
"""

from __future__ import annotations

import copy
import json

import pytest

from bench import scientific

DIR = scientific.DIR


def _fixture(name: str):
    return json.loads((DIR / name).read_text(encoding="utf-8"))


def _rename_ids(spec):
    out = copy.deepcopy(spec)
    mapping = {}
    for element in out.get("elements", []):
        if isinstance(element.get("id"), str):
            mapping[element["id"]] = "renamed_" + element["id"]
            element["id"] = mapping[element["id"]]
    for connection in out.get("connections", []):
        for key in ("from", "to"):
            if connection.get(key) in mapping:
                connection[key] = mapping[connection[key]]
    return out


REFLECTION = _fixture("front_complete_reflection.good.json")
DETECTOR = _fixture("challenge_detector.good.json")
SPLITTER = _fixture("challenge_splitter.good.json")
HEAT = _fixture("holdout_heat.good.json")

TITLE = {"id": "title", "type": "text", "text": "Public synthetic diagram", "x": 0, "y": -100}


# ---------------------------------------------------------------------------
# Renaming only: same physics, different ids -> must still pass
# ---------------------------------------------------------------------------


def test_reviewed_good_fixtures_are_clean():
    assert scientific.semantic_faults("reflection", REFLECTION) == []
    assert scientific.semantic_faults("detector", DETECTOR) == []
    assert scientific.semantic_faults("splitter", SPLITTER) == []
    assert scientific.semantic_faults("heat", HEAT) == []


def test_renaming_an_id_that_the_request_names_is_a_real_spec_violation():
    """Detector and splitter briefs ask for specific ids; renaming breaks the ask."""
    assert scientific.semantic_faults("detector", _rename_ids(DETECTOR))
    assert scientific.semantic_faults("splitter", _rename_ids(SPLITTER))


def test_heat_is_resolved_by_temperature_so_a_consistent_rename_passes():
    assert scientific.semantic_faults("heat", _rename_ids(HEAT)) == []


def test_reflection_with_opaque_ids_is_resolved_from_the_primitives():
    spec = copy.deepcopy(REFLECTION)
    for index, element in enumerate(spec["elements"]):
        element["id"] = "e%d" % index
    assert scientific.semantic_faults("reflection", spec) == []


# ---------------------------------------------------------------------------
# Physics changes: renaming cannot launder a wrong drawing
# ---------------------------------------------------------------------------


def _rotate_mirror(spec):
    """Tilt the mirror line, whatever it is called."""
    out = copy.deepcopy(spec)
    for element in out["elements"]:
        if element.get("type") == "line" and abs(
            float(element["x2"]) - float(element["x1"])
        ) < 1e-9:
            element["x1"], element["y1"], element["x2"], element["y2"] = 0, -210, 72, 197
            return out
    raise AssertionError("fixture has no vertical mirror line")


def test_wrong_geometry_after_rename_still_fails():
    faults = scientific.semantic_faults("reflection", _rotate_mirror(_rename_ids(REFLECTION)))
    assert faults, "a rotated mirror was accepted just because the ids changed"
    assert any("mirror" in fault for fault in faults), faults


def test_wrong_geometry_with_opaque_ids_still_fails():
    spec = copy.deepcopy(REFLECTION)
    for index, element in enumerate(spec["elements"]):
        element["id"] = "e%d" % index
    assert scientific.semantic_faults("reflection", _rotate_mirror(spec))


def test_preserved_ids_with_wrong_geometry_still_fail_anti_id_gaming():
    """The reviewed mutant: every id kept, the normal is parallel to the mirror."""
    mutant = _fixture("repair_reflection_planted.good.json")
    assert scientific.reflection_faults(mutant) == [
        "normal is not perpendicular to mirror",
        "incident and reflected outer endpoints are not in the same mirror half-space",
    ]


def test_reflection_reversed_rays_are_still_two_separate_faults():
    reversed_pair = _fixture("controls/B.json")
    assert scientific.reflection_faults(reversed_pair) == [
        "missing required element: normal",
        "incident arrow is reversed: head is not the shared incidence point",
        "reflected arrow is reversed: tail is not the shared incidence point",
    ]


# ---------------------------------------------------------------------------
# Annotation text: a title is not a component
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "check,spec",
    [
        ("detector", DETECTOR),
        ("splitter", SPLITTER),
        ("heat", HEAT),
    ],
)
def test_annotation_text_only_still_passes(check, spec):
    titled = copy.deepcopy(spec)
    titled["elements"].append(copy.deepcopy(TITLE))
    assert scientific.semantic_faults(check, titled) == []


def test_detector_still_rejects_an_extra_component_bypass_or_reversal():
    extra = copy.deepcopy(DETECTOR)
    extra["elements"].append(
        {"id": "amp2", "type": "box", "x": 0, "y": 200, "w": 60, "h": 40, "text": "Second amp"}
    )
    assert scientific.semantic_faults("detector", extra)

    bypass = copy.deepcopy(DETECTOR)
    bypass["connections"].append(
        {"from": "light", "to": "adc", "style": "arrow", "label": "bypass"}
    )
    assert scientific.semantic_faults("detector", bypass)

    reversed_edge = copy.deepcopy(DETECTOR)
    reversed_edge["connections"][1]["from"], reversed_edge["connections"][1]["to"] = (
        "tia",
        "photodiode",
    )
    assert scientific.semantic_faults("detector", reversed_edge)


def test_detector_box_with_annotation_id_does_not_impersonate_a_stage():
    """A text element with id ``light`` is not the light box."""
    spoof = copy.deepcopy(DETECTOR)
    spoof["elements"][0] = {"id": "light", "type": "text", "x": -420, "y": 0, "text": "Light in"}
    assert scientific.semantic_faults("detector", spoof)


def test_splitter_still_rejects_a_serial_chain_and_duplicate_labels():
    serial = copy.deepcopy(SPLITTER)
    serial["connections"] = [
        {"from": "source", "to": "splitter", "label": "input beam"},
        {"from": "splitter", "to": "detector_a", "label": "50% of input power"},
        {"from": "detector_a", "to": "detector_b", "label": "50% of input power"},
    ]
    assert scientific.semantic_faults("splitter", serial)

    duplicate = copy.deepcopy(SPLITTER)
    duplicate["elements"].append(
        {"id": "note", "type": "text", "x": 0, "y": 250, "text": "50% of input power"}
    )
    faults = scientific.semantic_faults("splitter", duplicate)
    assert any("redundancy" in fault for fault in faults), faults


def test_heat_still_rejects_a_reversed_or_extra_arrow():
    reversed_arrow = copy.deepcopy(HEAT)
    reversed_arrow["connections"][0]["from"], reversed_arrow["connections"][0]["to"] = (
        "cold",
        "hot",
    )
    assert scientific.semantic_faults("heat", reversed_arrow)

    external_work = copy.deepcopy(HEAT)
    external_work["connections"].append(
        {"from": "cold", "to": "hot", "style": "arrow", "label": "work"}
    )
    assert scientific.semantic_faults("heat", external_work)


# ---------------------------------------------------------------------------
# Model-invalid specs are faults, never exceptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        {"elements": [{"id": "a", "type": "line", "x1": "oops", "y1": 0, "x2": 1, "y2": 1}]},
        {"elements": [{"id": "mirror", "type": "line"}]},
        {"elements": "not-a-list", "connections": []},
        {"elements": [], "connections": {}},
        {"elements": [], "connections": []},
        "not-a-spec",
        None,
    ],
)
def test_malformed_specs_fail_as_model_faults_without_raising(spec):
    faults = scientific.semantic_faults("reflection", spec)
    assert faults, spec


def test_missing_angle_labels_are_model_faults_not_scorer_crashes():
    without_theta_i = copy.deepcopy(REFLECTION)
    without_theta_i["elements"] = [
        e for e in without_theta_i["elements"] if e.get("id") != "theta_i"
    ]
    faults = scientific.semantic_faults("reflection", without_theta_i)
    assert faults == ["missing required element: theta_i"]

    without_theta_r = copy.deepcopy(REFLECTION)
    without_theta_r["elements"] = [
        e for e in without_theta_r["elements"] if e.get("id") != "theta_r"
    ]
    assert scientific.semantic_faults("reflection", without_theta_r) == [
        "missing required element: theta_r"
    ]


def test_missing_temperature_labels_are_model_faults():
    spec = copy.deepcopy(HEAT)
    spec["elements"][0]["text"] = "Hot body"
    faults = scientific.semantic_faults("heat", spec)
    assert faults and any("273" in fault or "hot" in fault.lower() for fault in faults), faults


def test_a_crashing_scorer_is_a_harness_fault_not_a_model_verdict(monkeypatch):
    def _boom(spec):
        raise ZeroDivisionError("scorer bug")

    monkeypatch.setitem(scientific.CHECKS, "reflection", _boom)
    with pytest.raises(scientific.GateHarnessFault) as excinfo:
        scientific.semantic_faults("reflection", REFLECTION)
    assert "reflection" in str(excinfo.value)
    assert "ZeroDivisionError" in str(excinfo.value)
