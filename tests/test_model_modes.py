from looper.agents import model_modes
from looper.agents.model_uses import REGISTRY
from looper.agents.profile_registry import builtin_profile


def test_claude_mode_matches_builtin_profiles():
    assert model_modes.CLAUDE == {
        use.id: None if use.no_default else builtin_profile(use.role.value).id
        for use in REGISTRY if use.follows is None
    }


def test_deepseek_mode_has_one_assignment_per_settable_use():
    assert model_modes.DEEPSEEK.keys() == model_modes.CLAUDE.keys()
    assert set(model_modes.DEEPSEEK.values()) == {"dsh/deepseek-v4-pro", "dsh/deepseek-flash"}
    assert model_modes.DEEPSEEK["worker"] == model_modes.DEEPSEEK["reviewer"]
