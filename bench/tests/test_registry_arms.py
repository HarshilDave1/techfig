"""Registry coverage for the critic-value and cross-family comparison arms.

These are evaluation-only registry entries: they select public fixtures and
synthetic tasks, and they must not change any production default, service or
config. The point of the test is that each A/B pair differs by exactly one
thing -- the critic stage -- so a measured critic delta is attributable, and
that the mixed arms really do mix front and builder families.
"""

from __future__ import annotations

from bench.stages import load_configs


def _by_id():
    return {c.id: c for c in load_configs()}


def test_mercury_builder_ab_pair_differs_only_by_the_argon_critic():
    configs = _by_id()
    plain = configs["ab-mercury-builder-nocritic"]
    critiqued = configs["ab-mercury-builder-argon-critic"]

    assert set(plain.stages) == {"front", "builder"}
    assert set(critiqued.stages) == {"front", "builder", "critic"}
    for role in ("front", "builder"):
        assert plain.stages[role] == critiqued.stages[role]
    assert plain.stages["builder"].model == "mercury-3"
    assert critiqued.stages["critic"].model == "gemini-4-argon"
    # A critic that shares the builder's family would not measure critic value.
    assert critiqued.stages["critic"].model != critiqued.stages["builder"].model
    assert plain.required_privacy == critiqued.required_privacy == "any"


def test_private_critic_pairs_are_matched_and_stay_private():
    configs = _by_id()
    pairs = (
        ("ab-private-flash-builder-nocritic", "ab-private-flash-builder-critic"),
        ("ab-private-glm-builder-nocritic", "ab-private-glm-builder-critic"),
    )
    for plain_id, critiqued_id in pairs:
        plain, critiqued = configs[plain_id], configs[critiqued_id]
        assert set(plain.stages) == {"front", "builder"}
        assert set(critiqued.stages) == {"front", "builder", "critic"}
        for role in ("front", "builder"):
            assert plain.stages[role] == critiqued.stages[role]
        assert critiqued.stages["critic"].model != critiqued.stages["builder"].model
        for role, stage in critiqued.stages.items():
            assert stage.privacy == "private", role
            for item in stage.chain():
                assert item.privacy == "private", (role, item.model)


def test_mixed_front_builder_arms_select_different_families():
    configs = _by_id()
    for config_id in (
        "mix-argon-front-mercury-builder",
        "mix-mercury-front-argon-builder",
        "mix-glm-front-deepseek-builder",
        "mix-deepseek-front-glm-builder",
    ):
        config = configs[config_id]
        front = config.stages["front"].model
        builder = config.stages["builder"].model
        assert front and builder and front != builder, (config_id, front, builder)
        if config.required_privacy == "private":
            for role, stage in config.stages.items():
                for item in stage.chain():
                    assert item.privacy == "private", (config_id, role, item.model)
