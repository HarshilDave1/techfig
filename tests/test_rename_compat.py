"""The rename's compatibility contract: legacy ``techfig`` keeps working.

Three promises are tested here, because the release depends on all three:

1. ``import techfig`` succeeds and warns (DeprecationWarning, not silence).
2. ``techfig.*`` submodules are the *same module objects* as ``scintillate.*``,
   so monkeypatching through either name is visible to the other.
3. Pre-rename surface still behaves: the ``techfig`` CLI, ```` ```techfig ````
   explainer fences, and ``TECHFIG_*`` environment variables.

The import-time warning is asserted from a subprocess: a fresh interpreter is
the only place a first import is guaranteed, and pytest's own warning capture
makes an in-process reload an unreliable witness.
"""
import json
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )


def test_import_techfig_warns_and_reexports():
    res = _run(
        "-W",
        "always::DeprecationWarning",
        "-c",
        "import techfig, scintillate; print(techfig.__version__, scintillate.__version__)",
    )
    assert res.returncode == 0, res.stderr
    assert "renamed to 'scintillate'" in res.stderr
    legacy_version, real_version = res.stdout.split()
    assert legacy_version == real_version


def test_import_techfig_with_warnings_as_errors():
    """Proves the warning is a DeprecationWarning, not just a printed notice."""
    res = _run("-W", "error::DeprecationWarning", "-c", "import techfig")
    assert res.returncode != 0
    assert "scintillate" in res.stderr


def test_submodules_are_aliased_not_copied():
    import scintillate.engines.figures as real
    import techfig.engines.figures as legacy

    assert legacy is real
    assert sys.modules["techfig.engines.figures"] is sys.modules["scintillate.engines.figures"]
    # The real module keeps its own identity; the alias must not rename it.
    assert real.__name__ == "scintillate.engines.figures"
    assert legacy.__name__ == "scintillate.engines.figures"

    from techfig.engines.figures import create_chart

    assert create_chart is real.create_chart


def test_monkeypatch_through_legacy_name_hits_the_real_module():
    import scintillate.engines.jev_client as real
    import techfig.engines.jev_client as legacy

    assert legacy is real
    original = real.post_review
    legacy.post_review = "patched-via-legacy"
    try:
        assert real.post_review == "patched-via-legacy"
    finally:
        real.post_review = original


def test_techfig_cli_entry_point_still_runs():
    res = _run("-m", "techfig.cli", "styles")
    assert res.returncode == 0, res.stderr
    assert "Available style presets:" in res.stdout
    assert "deprecated" in res.stderr.lower()


def test_scintillate_cli_entry_point_is_renamed():
    res = _run("-m", "scintillate.cli", "--help")
    assert res.returncode == 0, res.stderr
    assert "Scintillate" in res.stdout


def test_explainer_still_accepts_legacy_techfig_fence(tmp_path):
    """Documents written before the rename keep compiling."""
    from scintillate.engines.explain import render_explainer

    spec = {
        "canvas": {"width": 300, "height": 200},
        "elements": [{"type": "box", "id": "b1", "x": 100, "y": 100, "w": 50, "h": 50}],
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    md = "# Legacy doc\n\n```techfig\nfile: spec.json\n```\n\nCaption: legacy fence.\n"

    html = render_explainer(md, base_dir=str(tmp_path))

    assert re.search(r"<figure", html), "legacy ```techfig fence produced no figure"
    assert "<figcaption>legacy fence.</figcaption>" in html


def test_env_reads_new_name_first(monkeypatch):
    from scintillate.utils.env import get_env

    monkeypatch.setenv("SCINTILLATE_ROUTE_POLICY", "/new.json")
    monkeypatch.setenv("TECHFIG_ROUTE_POLICY", "/old.json")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert get_env("ROUTE_POLICY") == "/new.json"
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]


def test_env_falls_back_to_legacy_name_with_warning(monkeypatch):
    from scintillate.utils.env import get_env

    monkeypatch.delenv("SCINTILLATE_ROUTE_POLICY", raising=False)
    monkeypatch.setenv("TECHFIG_ROUTE_POLICY", "/old.json")
    with pytest.warns(DeprecationWarning, match="SCINTILLATE_ROUTE_POLICY"):
        assert get_env("ROUTE_POLICY") == "/old.json"


def test_env_default_when_unset(monkeypatch):
    from scintillate.utils.env import get_env

    monkeypatch.delenv("SCINTILLATE_ROUTE_POLICY", raising=False)
    monkeypatch.delenv("TECHFIG_ROUTE_POLICY", raising=False)
    assert get_env("ROUTE_POLICY") is None
    assert get_env("ROUTE_POLICY", "/default.json") == "/default.json"
