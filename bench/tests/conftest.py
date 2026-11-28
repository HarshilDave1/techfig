"""Shared fixtures for the pipeline-eval test suite.

Everything here is offline: synthetic catalogs, synthetic ledger caps, fake
transports. No test in this suite is allowed to reach the network, so a green
run proves the safety logic rather than proving an API key works.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT.parent / "techfig-web"
for path in (str(REPO_ROOT), str(WEB_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)


def _spec(
    model_id: str,
    *,
    privacy: str = "anonymized",
    input_usd: float | None = 1.0,
    cache_usd: float | None = 0.1,
    output_usd: float | None = 4.0,
    vision: bool = False,
    effort_options: List[str] | None = None,
    max_output: int = 8192,
    e2ee: bool = False,
    offline: bool = False,
) -> Dict[str, Any]:
    caps: Dict[str, Any] = {
        "supportsVision": vision,
        "supportsReasoning": bool(effort_options),
        "supportsReasoningEffort": bool(effort_options),
        "supportsE2EE": e2ee,
        "supportsTeeAttestation": e2ee,
        "supportsWebSearch": False,
        "supportsFunctionCalling": False,
    }
    if effort_options is not None:
        caps["reasoningEffortOptions"] = list(effort_options)
    pricing: Dict[str, Any] = {}
    if input_usd is not None:
        pricing["input"] = {"usd": input_usd}
    if output_usd is not None:
        pricing["output"] = {"usd": output_usd}
    if cache_usd is not None:
        pricing["cache_input"] = {"usd": cache_usd}
    return {
        "id": model_id,
        "object": "model",
        "type": "text",
        "owned_by": "venice.ai",
        "model_spec": {
            "name": model_id,
            "privacy": privacy,
            "offline": offline,
            "pricing": pricing,
            "availableContextTokens": 128000,
            "maxCompletionTokens": max_output,
            "capabilities": caps,
            "description": "",
            "traits": [],
        },
        "context_length": 128000,
    }


@pytest.fixture()
def catalog_payload() -> Dict[str, Any]:
    """A small catalog that exercises every eligibility branch."""
    return {
        "object": "list",
        "type": "text",
        "data": [
            _spec("front-anon", privacy="anonymized", input_usd=1.0, output_usd=4.0,
                  effort_options=["none", "low", "high"]),
            _spec("builder-anon", privacy="anonymized", input_usd=3.0, output_usd=12.0,
                  effort_options=["low", "high"]),
            _spec("vision-anon", privacy="anonymized", input_usd=0.2, output_usd=0.8, vision=True,
                  effort_options=["none"]),
            _spec("private-strong", privacy="private", input_usd=2.0, output_usd=6.0,
                  effort_options=["none", "high", "max"]),
            _spec("private-cheap", privacy="private", input_usd=0.1, output_usd=0.2,
                  effort_options=["none"]),
            _spec("private-vision", privacy="private", input_usd=0.3, output_usd=1.2, vision=True,
                  effort_options=["none", "high"]),
            _spec("private-noeffort", privacy="private", input_usd=1.5, output_usd=5.0),
            _spec("unpriced", privacy="private", input_usd=None, output_usd=None),
            _spec("unknown-privacy", privacy="", input_usd=0.5, output_usd=1.0),
            _spec("e2ee-only", privacy="private", input_usd=0.5, output_usd=1.0, e2ee=True),
            _spec("tiny-output", privacy="private", input_usd=0.5, output_usd=1.0, max_output=512),
        ],
    }


@pytest.fixture()
def catalog(catalog_payload):
    from bench.catalog import Catalog

    return Catalog.from_payload(catalog_payload, source="test-fixture")


@pytest.fixture()
def ledger(tmp_path):
    from bench.ledger import SpendLedger

    return SpendLedger(
        tmp_path / "ledger",
        initial_usd=5.0,
        monthly_usd=10.0,
        initial_month="2026-10",
    )


@pytest.fixture()
def pipeline_configs(catalog):
    """Two configs wired to the synthetic catalog, spanning both privacy cases.

    The shipped registry is validated against the real snapshot in
    ``test_pipeline_safety.py``; these exist so the runner can be exercised
    with a catalog this suite controls.
    """
    from bench.stages import PipelineConfig, Stage

    def stage(role, model, max_tokens, **kw):
        return Stage(role=role, model=model, max_tokens=max_tokens, **kw)

    return [
        PipelineConfig(
            id="mock-best",
            label="Mock best",
            tier="best",
            required_privacy="any",
            stages={
                "front": stage("front", "front-anon", 1024, effort="high",
                               privacy="anonymized", capabilities=("reasoning",)),
                "builder": stage("builder", "builder-anon", 2048, effort="high",
                                 privacy="anonymized", capabilities=("reasoning",),
                                 fallback=(stage("builder", "front-anon", 2048, effort="high",
                                                 privacy="anonymized"),)),
                "critic": stage("critic", "vision-anon", 512, privacy="anonymized",
                                capabilities=("vision",)),
            },
        ),
        PipelineConfig(
            id="mock-private",
            label="Mock private",
            tier="best-private",
            required_privacy="private",
            stages={
                "front": stage("front", "private-strong", 1024, effort="high", privacy="private"),
                "builder": stage("builder", "private-strong", 2048, effort="high", privacy="private"),
                "critic": stage("critic", "private-vision", 512, privacy="private",
                                capabilities=("vision",)),
                "vision": stage("vision", "private-vision", 512, privacy="private",
                                capabilities=("vision",)),
            },
        ),
    ]


@pytest.fixture()
def static_case_dir() -> Path:
    return REPO_ROOT / "bench" / "fixtures" / "static"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
