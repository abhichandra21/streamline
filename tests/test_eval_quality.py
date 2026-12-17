import pytest

from tools import eval_quality


def test_eval_env_replaces_every_paid_api_key_so_stray_api_calls_fail(monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(key, "real-key")
    monkeypatch.setenv("TOLLFREE_API_KEY", "tollfree-key")
    monkeypatch.setenv("LLM_PROVIDER", "tollfree")

    env = eval_quality._env()

    assert all(env[key] != "real-key" for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"))
    assert env["TOLLFREE_API_KEY"] == "tollfree-key"
    assert env["LLM_PROVIDER"] == "tollfree"


def test_eval_refuses_any_provider_but_tollfree():
    eval_quality._require_tollfree("tollfree")
    with pytest.raises(SystemExit, match="tollfree"):
        eval_quality._require_tollfree("anthropic")


def test_set_changes_only_the_scratch_copy_config(tmp_path):
    (tmp_path / "config.local.yaml").write_text("min_year: 1990\n")

    applied = eval_quality._apply_settings(tmp_path, ["profile_note=No horror, like It", "min_rating=7"])

    assert applied == {"profile_note": "No horror, like It", "min_rating": 7}
    text = (tmp_path / "config.local.yaml").read_text()
    assert "min_year: 1990" in text and "No horror, like It" in text
