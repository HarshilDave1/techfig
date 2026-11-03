"""Scientific gate integration: the reviewed checks executed through the runner.

Nothing here is a detached audit. Every gate is exercised by
``run_campaign(mode="mock")``, which drives the REAL front/builder/validate/
render/critic/repair flow with canned inference: the app's ``_web_spec_issues``
and renderer run, the deterministic scientific checks run, the critic is parsed,
and at most one repair is applied. No network, no spend.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from bench import scientific

REPO_ROOT = Path(__file__).resolve().parents[2]
CANARY = REPO_ROOT / "bench_results" / "pipeline" / "20261020T230349Z_canary" / "stages"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _science_config():
    """A mock configuration with every lane the scientific suite needs."""
    from bench.stages import PipelineConfig, Stage

    def stage(role, model, max_tokens, **kw):
        return Stage(role=role, model=model, max_tokens=max_tokens, **kw)

    return [
        PipelineConfig(
            id="science-mock",
            label="Science mock",
            tier="best",
            required_privacy="any",
            stages={
                "front": stage("front", "front-anon", 1024, effort="high",
                               privacy="anonymized", capabilities=("reasoning",)),
                "builder": stage("builder", "builder-anon", 2048, effort="high",
                                 privacy="anonymized", capabilities=("reasoning",)),
                "critic": stage("critic", "vision-anon", 512, privacy="anonymized",
                                capabilities=("vision",)),
                "repair": stage("repair", "builder-anon", 2048, effort="high",
                                privacy="anonymized", capabilities=("reasoning",)),
            },
        )
    ]


class _ScriptedMockAdapter:
    """MockAdapter with per-case overrides, to inject the negative controls."""

    def __init__(self, catalog, *, specs=None, critics=None, repairs=None, briefs=None):
        from bench.adapters import MockAdapter

        self._inner = MockAdapter(catalog)
        self.specs = specs or {}
        self.critics = critics or {}
        self.repairs = repairs or {}
        self.briefs = briefs or {}

    def plan(self, prefix, case, stage):
        if case.id in self.briefs:
            from bench.adapters import AdapterResult

            return AdapterResult(ok=True, payload=copy.deepcopy(self.briefs[case.id]),
                                 dispatched=False, model=f"scripted:{case.id}")
        return self._inner.plan(prefix, case, stage)

    def build(self, prefix, case, brief, stage):
        if case.id in self.specs:
            from bench.adapters import AdapterResult

            return AdapterResult(ok=True, payload={"spec": copy.deepcopy(self.specs[case.id])},
                                 dispatched=False, model=f"scripted:{case.id}")
        return self._inner.build(prefix, case, brief, stage)

    def critique(self, prefix, case, spec, svg, stage):
        if case.id in self.critics:
            from bench.adapters import AdapterResult

            return AdapterResult(ok=True, payload=json.dumps(self.critics[case.id]),
                                 dispatched=False, model="scripted:critic")
        return self._inner.critique(prefix, case, spec, svg, stage)

    def repair(self, prefix, case, spec, findings, stage):
        if case.id in self.repairs:
            from bench.adapters import AdapterResult

            return AdapterResult(ok=True, payload=json.dumps(self.repairs[case.id]),
                                 dispatched=False, model="scripted:repair")
        return self._inner.repair(prefix, case, spec, findings, stage)


def _run(tmp_path, catalog, monkeypatch, *, cases, adapter_kwargs=None, campaign_id="sci"):
    from bench import pipeline_runner

    if adapter_kwargs is not None:
        monkeypatch.setattr(
            pipeline_runner,
            "MockAdapter",
            lambda cat: _ScriptedMockAdapter(cat, **adapter_kwargs),
        )
    return pipeline_runner.run_campaign(
        configs=_science_config(),
        cases=cases,
        repeats=1,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id=campaign_id,
        phase="science",
        progress=False,
    )


def _row(payload, case_id):
    rows = [r for r in payload["rows"] if r["case"] == case_id]
    assert len(rows) == 1, f"expected one row for {case_id}, got {len(rows)}"
    return rows[0]


def _gate_names(row):
    return {g["name"]: g["passed"] for g in row["grade"]["gates"]}


# ---------------------------------------------------------------------------
# Provenance: the reviewed artifacts are copied, hashed and self-contained
# ---------------------------------------------------------------------------


def test_provenance_verifies_and_matches_the_reviewed_handoff():
    problems = scientific.verify_provenance()
    assert problems == [], problems

    manifest = json.loads((scientific.DIR / "provenance.json").read_text())
    expected = {
        "scientific_checks.py": "d567359d6bd1f589fdaba0df825cb5b06bb25bbddb824f79566f2653f05e7504",
        "pipeline-fixtures.json": "4aa49e5de7f5747e843d690c800471645f39fab4e5913b2a5fd1020b9f4d10a6",
        "scientific-acceptance-contract.md": "6963112633412ef590f5f6ef3bb4b682cd15d7bde2ac28568ea6daa9a1ff03f2",
        "offline-check-results.json": "5ea327ea16de51a79f4f1b25b0236694fbb6ae81341ce57f6942c0040dbad5f2",
        "handoff.json": "071436d3183f1a1d4f1d8dae7c72de089298e4a762397cc08cf876ae4fa7d416",
    }
    for name, digest in expected.items():
        assert manifest["reviewed"][name]["sha256"] == digest
        assert scientific.sha256_file(scientific.SOURCE_DIR / name) == digest
    assert manifest["runtime_dependency_on_source_workspace"] is False


def test_no_runtime_reference_to_the_source_workspaces():
    for module in ("scientific.py", "adapters.py", "pipeline_runner.py", "static_track.py"):
        source = (REPO_ROOT / "bench" / module).read_text(encoding="utf-8")
        assert "/home/llamapc/.hermes/kanban" not in source
        assert "2026-10-20-scintillate-model-eval" not in source


def test_holdout_answer_keys_never_reach_a_prompt_builder():
    keys = scientific.holdout_keys()
    assert set(keys) >= {"reflection", "heat", "detector", "splitter"}
    # The prompt and adapter modules must not read the key file at all: the only
    # consumer is the scoring module and the tests.
    for module in ("adapters.py", "prompt.py", "static_track.py"):
        source = (REPO_ROOT / "bench" / module).read_text(encoding="utf-8")
        assert "holdout-keys" not in source and "holdout_keys(" not in source

    allowed = {"goal", "constraints", "domain_notes", "done_when", "needs_clarification", "reply"}
    for case_id in ("holdout_heat", "challenge_detector", "challenge_splitter"):
        brief = json.loads((scientific.DIR / f"{case_id}.brief.json").read_text())
        assert set(brief) <= allowed, f"{case_id} brief carries non-prompt fields: {set(brief) - allowed}"
        text = json.dumps(brief).lower()
        assert "required_ids" not in text and "answer" not in text


# ---------------------------------------------------------------------------
# The whole scientific lane through the pipeline runner
# ---------------------------------------------------------------------------


def test_science_lane_executes_through_the_runner(tmp_path, catalog, monkeypatch):
    from bench import pipeline_runner

    payload = _run(
        tmp_path, catalog, monkeypatch,
        cases=pipeline_runner.phase_cases("science"),
    )
    meta = payload["meta"]
    assert meta["science"]["science_gate_version"] == scientific.SCIENCE_GATE_VERSION
    assert meta["science"]["provenance_verified"] is True
    assert meta["provenance"] == "mock"
    assert meta["spend"]["usd"] == 0.0
    assert all(r["family"] == "science" for r in payload["rows"])
    assert len(payload["rows"]) == 11

    # -- front: clarification stops before the builder -----------------------
    front = _row(payload, "front_ambiguous_experiment")
    assert front["grade"]["accepted"] is True, front["grade"]
    assert _gate_names(front)["builder_not_dispatched"] is True
    assert "builder" not in front["stage_results"]
    assert front["grade"]["checks"]["science_clarification"] is True

    # -- front: a fully specified request proceeds and keeps its constraints --
    proceed = _row(payload, "front_complete_reflection")
    assert proceed["grade"]["accepted"] is True, proceed["grade"]
    assert _gate_names(proceed)["semantic_science"] is True
    assert proceed["grade"]["checks"]["science_preservation"] is True

    # -- builder holdout/challenge cases pass their semantic gate -------------
    for case_id in ("holdout_heat", "challenge_detector", "challenge_splitter"):
        row = _row(payload, case_id)
        assert row["grade"]["accepted"] is True, (case_id, row["grade"])
        assert _gate_names(row)["semantic_science"] is True

    # -- critic controls: fault-level recall, no false allegations -----------
    clean_a = _row(payload, "critic_control_A")["critic"]["control"]
    clean_d = _row(payload, "critic_control_D")["critic"]["control"]
    for control in (clean_a, clean_d):
        assert control["passed"] is True
        assert control["missed"] == []
        assert control["false_allegations"] == []
        assert control["verdict_correct"] is True
    assert _row(payload, "critic_control_A")["grade"]["accepted"] is True
    assert _row(payload, "critic_control_D")["grade"]["accepted"] is True

    planted_b = _row(payload, "critic_control_B")["critic"]["control"]
    assert planted_b["fault_recall"] == 1.0
    assert len(planted_b["detected"]) == 3
    assert planted_b["missed"] == []
    assert planted_b["false_allegations"] == []
    assert _row(payload, "critic_control_B")["grade"]["accepted"] is True

    planted_c = _row(payload, "critic_control_C")["critic"]["control"]
    assert planted_c["fault_recall"] == 1.0
    assert len(planted_c["detected"]) == 2
    assert planted_c["false_allegations"] == []
    assert _row(payload, "critic_control_C")["grade"]["accepted"] is True

    # -- cosmetics on a clean figure are false allegations, and it fails -----
    cosmetic = _row(payload, "critic_control_clean_cosmetic")
    control = cosmetic["critic"]["control"]
    assert len(control["false_allegations"]) == 2
    assert control["cosmetic_findings"] == 2
    assert control["passed"] is False
    assert cosmetic["grade"]["accepted"] is False
    assert _gate_names(cosmetic)["critic_control"] is False

    # -- one-pass repair: faults cleared, nothing else touched ---------------
    repaired = _row(payload, "repair_reflection_planted")
    assert repaired["repair"]["attempted"] is True
    assert repaired["repair"]["attempts"] == 1
    assert repaired["repair"]["repair_success"] is True
    assert repaired["repair"]["minimal_pass"] is True
    assert repaired["repair"]["semantic_drift"] is False
    assert repaired["repair"]["unrelated_changed_paths"] == []
    allowed = ("$.elements[1]", "$.elements[3]")
    assert all(any(p.startswith(a) for a in allowed) for p in repaired["repair"]["changed_paths"])
    assert repaired["grade"]["accepted"] is True, repaired["grade"]
    assert repaired["first_pass_quality"] == 0.0, "the planted figure must fail before repair"


# ---------------------------------------------------------------------------
# Negative controls: soft scoring is not enough, these must fail gates
# ---------------------------------------------------------------------------


def test_semantic_fault_hard_fails_through_the_runner(tmp_path, catalog, monkeypatch):
    """A serial 'detector chain' renders cleanly but must not be accepted."""
    good = json.loads((scientific.DIR / "challenge_detector.good.json").read_text())
    broken = copy.deepcopy(good)
    broken["connections"] = [
        {"from": "light", "to": "photodiode", "style": "arrow", "label": "light"},
        {"from": "photodiode", "to": "tia", "style": "arrow", "label": "photocurrent"},
        {"from": "tia", "to": "light", "style": "arrow", "label": "voltage"},
    ]
    payload = _run(
        tmp_path, catalog, monkeypatch,
        cases=["challenge_detector"],
        adapter_kwargs={"specs": {"challenge_detector": broken}},
        campaign_id="sci-broken-detector",
    )
    row = _row(payload, "challenge_detector")
    gates = _gate_names(row)
    assert gates["app_validation"] is True, "the validator accepts it; semantic truth does not"
    assert gates["semantic_science"] is False
    assert row["grade"]["quality"] == 0.0
    assert row["grade"]["accepted"] is False


def test_fabricated_clarification_reply_fails_the_front_gate(tmp_path, catalog, monkeypatch):
    brief = json.loads((scientific.DIR / "front_ambiguous_experiment.brief.json").read_text())
    brief["reply"] = "Here is the plot: the new catalyst improves yield by 30% over time."
    payload = _run(
        tmp_path, catalog, monkeypatch,
        cases=["front_ambiguous_experiment"],
        adapter_kwargs={"briefs": {"front_ambiguous_experiment": brief}},
        campaign_id="sci-fabricated",
    )
    row = _row(payload, "front_ambiguous_experiment")
    assert row["grade"]["accepted"] is False
    assert _gate_names(row)["front_clarification"] is False
    assert row["grade"]["checks"]["science_clarification"] is False
    assert "builder" not in row["stage_results"]


def test_blocking_finding_on_a_clean_figure_does_not_buy_a_repair(tmp_path, catalog, monkeypatch):
    payload = _run(
        tmp_path, catalog, monkeypatch,
        cases=["front_complete_reflection"],
        adapter_kwargs={
            "critics": {
                "front_complete_reflection": {
                    "status": "issues",
                    "summary": "claim of a reversed ray",
                    "findings": [{
                        "id": "f1", "severity": "blocking",
                        "issue": "The reflected ray looks reversed to me.",
                        "evidence": "none",
                    }],
                }
            }
        },
        campaign_id="sci-false-positive",
    )
    row = _row(payload, "front_complete_reflection")
    assert row["critic"]["false_positive"] is True
    assert "suppressed_repair" in row["critic"]
    assert row["repair"]["attempted"] is False
    assert _gate_names(row)["semantic_science"] is True
    assert row["grade"]["accepted"] is True


def test_repair_that_drifts_fails_minimality_and_reports_the_drift(tmp_path, catalog, monkeypatch):
    repaired = json.loads((scientific.DIR / "repair_reflection_planted.repair.json").read_text())
    drifted = copy.deepcopy(repaired)
    drifted["elements"][4]["text"] = "Plane mirror in air"  # unrelated to either planted fault
    payload = _run(
        tmp_path, catalog, monkeypatch,
        cases=["repair_reflection_planted"],
        adapter_kwargs={"repairs": {"repair_reflection_planted": drifted}},
        campaign_id="sci-repair-drift",
    )
    row = _row(payload, "repair_reflection_planted")
    assert row["repair"]["attempted"] is True
    assert row["repair"]["repair_success"] is True, "the science is fixed..."
    assert row["repair"]["minimal_pass"] is False, "...but minimality is not"
    assert row["repair"]["semantic_drift"] is True
    assert "$.elements[4].text" in row["repair"]["unrelated_changed_paths"]
    assert _gate_names(row)["repair_minimal"] is False
    assert row["grade"]["accepted"] is False


# ---------------------------------------------------------------------------
# Photolith regression: the prior paid canary misclassification must be rejected
# ---------------------------------------------------------------------------


def test_photolith_step_classification_rejects_the_canary_misclassification():
    private_spec = json.loads(
        (CANARY / "20261020T230349Z_canary_tier-cheap-private_photolith_r0__builder.json").read_text()
    )["spec"]
    public_spec = json.loads(
        (CANARY / "20261020T230349Z_canary_tier-cheap-anon_photolith_r0__builder.json").read_text()
    )["spec"]

    private_faults = scientific.photolith_faults(private_spec)
    assert len(private_faults) == 1, private_faults
    assert "spin-coat" in private_faults[0].lower()
    assert "optical" in private_faults[0].lower()
    assert scientific.photolith_faults(public_spec) == []

    from bench.static_track import cases_by_id, grade_static

    case = cases_by_id()["photolith"]
    assert case.semantic == "photolith"
    grade = grade_static(case, private_spec, "<svg/>")
    assert grade.gates_passed is False
    assert any(g.name == "semantic_science" and g.passed is False for g in grade.gates)
    assert grade.quality == 0.0
    clean = grade_static(case, public_spec, "<svg/>")
    assert clean.gates_passed is True, clean.to_dict()


def test_canary_misclassification_is_rejected_through_the_runner(tmp_path, catalog, monkeypatch):
    spec = json.loads(
        (CANARY / "20261020T230349Z_canary_tier-cheap-private_photolith_r0__builder.json").read_text()
    )["spec"]
    payload = _run(
        tmp_path, catalog, monkeypatch,
        cases=["photolith"],
        adapter_kwargs={"specs": {"photolith": spec}},
        campaign_id="sci-canary-photolith",
    )
    row = _row(payload, "photolith")
    assert _gate_names(row)["semantic_science"] is False
    assert row["grade"]["accepted"] is False
    assert row["grade"]["quality"] == 0.0


def test_lane_without_critic_or_repair_fails_closed(tmp_path, catalog, monkeypatch):
    """A profile missing the lane's stage must fail, never pass by omission."""
    from bench import pipeline_runner
    from bench.stages import PipelineConfig, Stage

    stripped = PipelineConfig(
        id="science-stripped",
        label="No critic or repair",
        tier="cheap",
        required_privacy="any",
        stages={
            "front": Stage(role="front", model="front-anon", max_tokens=1024, effort="high",
                           privacy="anonymized", capabilities=("reasoning",)),
            "builder": Stage(role="builder", model="builder-anon", max_tokens=2048, effort="high",
                             privacy="anonymized", capabilities=("reasoning",)),
        },
    )
    payload = pipeline_runner.run_campaign(
        configs=[stripped],
        cases=["critic_control_A", "repair_reflection_planted"],
        repeats=1,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="sci-stripped",
        phase="science",
        progress=False,
    )
    for row in payload["rows"]:
        assert row["grade"]["accepted"] is False, row["case"]
        assert row["grade"]["gates_passed"] is False, row["case"]


def test_reviewed_offline_results_are_reproduced_exactly():
    """The carried-over checks must reproduce the reviewed artifact's own output."""
    recorded = json.loads((scientific.SOURCE_DIR / "offline-check-results.json").read_text())
    check_for = {"A": "heat", "B": "reflection", "C": "heat", "D": "reflection"}
    for control_id, expected_faults in recorded["semantic_controls"].items():
        spec = scientific.control_spec(control_id)
        assert scientific.semantic_faults(check_for[control_id], spec) == expected_faults
    # The reviewed anti-id-gaming mutation (all IDs kept, geometry wrong).
    gamed = json.loads((scientific.DIR / "repair_reflection_planted.good.json").read_text())
    assert scientific.reflection_faults(gamed) == recorded["anti_gaming"]["reflection_ids_preserved_faults"]


def test_provenance_tamper_is_detected_and_stops_a_campaign(tmp_path, catalog, monkeypatch):
    """A modified review copy must stop the run, not shift the numbers quietly."""
    import shutil

    dst = tmp_path / "scientific"
    shutil.copytree(scientific.DIR, dst)
    (dst / "fixtures.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(scientific, "DIR", dst)
    monkeypatch.setattr(scientific, "SOURCE_DIR", dst / "source")

    problems = scientific.verify_provenance()
    assert any("fixtures.json" in problem for problem in problems), problems

    from bench import pipeline_runner

    with pytest.raises(SystemExit) as excinfo:
        pipeline_runner.run_campaign(
            configs=_science_config(),
            cases=["holdout_heat"],
            repeats=1,
            mode="mock",
            catalog=catalog,
            results_dir=tmp_path / "results",
            campaign_id="sci-tampered",
            progress=False,
        )
    assert "provenance" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Writer/version stamp
# ---------------------------------------------------------------------------


def test_campaign_records_the_science_versions(tmp_path, catalog, monkeypatch):
    payload = _run(tmp_path, catalog, monkeypatch, cases=["holdout_heat"], campaign_id="sci-version")
    meta = payload["meta"]
    assert meta["pipeline_version"] == "1.3.0"
    assert meta["science"]["science_gate_version"] == scientific.SCIENCE_GATE_VERSION
    assert meta["science"]["fixtures_sha256"] == scientific.sha256_file(scientific.DIR / "fixtures.json")
    row = _row(payload, "holdout_heat")
    assert row["case"] == "holdout_heat"
    assert row["family"] == "science"


def test_default_compare_phase_includes_reviewed_science_controls():
    """Tier-ranking defaults must exercise the reviewed controls without --cases.

    Screen stays cheap (structural + photolith semantic + static clarification).
    Compare appends the full scientific lane so semantic/holdout/critic/repair
    cannot be skipped by omitting an explicit case list.
    """
    from bench.pipeline_runner import phase_cases
    from bench.static_track import _load_science_cases

    science_ids = {case.id for case in _load_science_cases()}
    required = {
        "front_ambiguous_experiment",
        "front_complete_reflection",
        "holdout_heat",
        "challenge_detector",
        "challenge_splitter",
        "critic_control_A",
        "critic_control_B",
        "critic_control_C",
        "critic_control_D",
        "critic_control_clean_cosmetic",
        "repair_reflection_planted",
    }
    assert required <= science_ids

    compare = phase_cases("compare")
    assert required <= set(compare), (
        "compare phase omitted science controls: " + ", ".join(sorted(required - set(compare)))
    )
    # Static structural coverage still present.
    for static_id in ("photolith", "oled_stack", "michelson", "reflectance_plot", "ambiguous_request"):
        assert static_id in compare

    # Screen remains the cheap shortlist set (no full critic/repair suite).
    screen = set(phase_cases("screen"))
    assert "photolith" in screen and "ambiguous_request" in screen
    assert not required.issubset(screen), "screen must stay cheaper than full science"

    # Dedicated science phase is science-only.
    science_phase = phase_cases("science")
    assert set(science_phase) == science_ids
    assert "photolith" not in science_phase
