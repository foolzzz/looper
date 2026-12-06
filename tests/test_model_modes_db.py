import pytest

from looper.agents import model_modes
from looper.agents.model_uses import list_uses
from looper.agents.ops import OpError
from tests.db_support import run_db


def test_save_copy_update_and_delete_preserve_global_profiles(monkeypatch):
    async def check(pool):
        before = await list_uses()
        initial = await model_modes.list_modes()
        assert initial["current_key"] == "claude"
        assert not initial["modes"][1]["usable"]
        saved = await model_modes.copy_mode("claude", "My Claude")
        assert saved["usable"]
        key = saved["key"]
        assert (await model_modes.update_mode(key, name="My other Claude"))["key"] == key
        with pytest.raises(OpError) as error:
            await model_modes.delete_mode("claude")
        assert error.value.details["reason"] == "builtin_readonly"
        await model_modes.delete_mode(key)
        assert before == await list_uses()
    run_db(check, monkeypatch)


@pytest.mark.parametrize("name", ["", "a" * 241, "bad\nname", "-flag", "Claude"])
def test_custom_name_validation(monkeypatch, name):
    async def check(pool):
        with pytest.raises(OpError):
            await model_modes.copy_mode("claude", name)
    run_db(check, monkeypatch)


def test_incompatible_presets_are_saved_as_unusable(monkeypatch):
    async def check(pool):
        assignments = dict(model_modes.CLAUDE)
        assignments["worker"] = assignments["explorer"]
        assignments["processor.subscription"] = assignments["explorer"]
        saved = await model_modes.create_mode("Mismatched seats", assignments)
        assert not saved["usable"]
        reasons = {item["use_id"]: item["reasons"] for item in saved["items"]}
        assert "seat_profiles_differ" in reasons["consult"]
        assert "shared_role_layer" in reasons["processor.subscription"]
    run_db(check, monkeypatch)
