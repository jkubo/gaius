"""`gaius agy-scope`: may an agy session in these folders get memory? By the settings that `gaius retire` reads."""
import pytest

from gaius import _core, context_policy, health, hook_observer, retire
from gaius.parsers import RetireSettingsError, check_retire_settings
from tests.test_opencode_facts import _isolate, configure  # noqa: F401  fixtures

CLEAR = "retire:\n  exclude_dirs:\n    agy: [{lab}]\n"


@pytest.fixture
def lab(tmp_path):
    folder = tmp_path / "lab"
    folder.mkdir(exist_ok=True)
    return folder


def ask(*folders):
    return retire.cmd_agy_scope(["--session", "--", *map(str, folders)])


def test_a_session_is_left_out_when_one_of_its_folders_is(tmp_path, lab, monkeypatch, capsys):
    configure(tmp_path, monkeypatch, CLEAR.format(lab=lab))
    (tmp_path / "link").symlink_to(lab)
    assert [ask(*f) for f in (["/work"], [f"{lab}-notes"], [lab], [f"{lab}/run"], [tmp_path / "link/run"], ["/work", lab])] == [0, 0, 3, 3, 3, 3]
    assert [ask(), ask("work"), ask("")] == [4, 4, 4]       # the session does not say where it works
    capsys.readouterr()
    assert retire.cmd_agy_scope([]) == 0 and "1 folder(s) left out" in capsys.readouterr().out
    assert _core.COMMANDS["agy-scope"] is retire.cmd_agy_scope


@pytest.mark.parametrize("text", [None, "retire: [\n", "retire:\n  exclude_dirs: {}\n", "retire:\n  exclude_dir:\n    agy: []\n",
                                  "retire:\n  exclude_dirs:\n    opencode: []\n", "retire:\n  exclude_dirs:\n    agy: [/gone/typo]\n",
                                  "retire:\n  exclude_dirs:\n    agy:\n"])
def test_settings_that_are_not_clear_let_nobody_in(tmp_path, monkeypatch, capsys, text):
    configure(tmp_path, monkeypatch, text)
    assert ask("/work") == retire.cmd_agy_scope([]) == 4
    said = capsys.readouterr().out
    assert said.count("agy gets no memory: ") == said.count("\n") == 2 and "config.yaml" in said


def test_the_setting_does_not_disturb_the_other_agents(tmp_path, lab, monkeypatch):
    configure(tmp_path, monkeypatch, CLEAR.format(lab=lab) + "    opencode: []\n")
    check_retire_settings()
    configure(tmp_path, monkeypatch, "retire:\n  exclude_dirs:\n    opencode: []\n")
    check_retire_settings()         # and agy's own list may be missing there
    configure(tmp_path, monkeypatch, "retire:\n  exclude_dirs:\n    agi: []\n    opencode: []\n")
    with pytest.raises(RetireSettingsError):
        check_retire_settings()


def test_agy_is_a_harness_wherever_deliveries_are_counted():
    assert "agy" in hook_observer.HARNESSES and "agy" in health._HARNESSES
    env = {"GAIUS_HOOK_ACTIVE": "1", "GAIUS_HOOK_HARNESS": "agy"}
    assert context_policy.resolve(None, env, prompt=True) == "classic"
    assert context_policy.resolve(None, {**env, "GAIUS_CONTEXT_POLICY": "adaptive"}, prompt=True) == "agy"
    assert context_policy.resolve(None, {**env, "GAIUS_CONTEXT_POLICY": "adaptive", "GAIUS_HOOK_HARNESS": "other"}, prompt=True) == "classic"
