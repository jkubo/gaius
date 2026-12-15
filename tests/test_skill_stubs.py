"""`gaius commands` wired-copy semantics — symlink safety + `paths:`-stripped frontmatter.

Two coupled invariants (both learned the hard way, 2026-07-25):
  1. A wired SKILL.md carrying `paths:` is demoted to file-glob-conditional by Claude
     Code and vanishes from the always-available Skill list — so the stub must drop it.
  2. The wired copy is sometimes a SYMLINK back to the source skill file. Writing
     through it would rewrite the source (frontmatter stripped) — silent data loss.
"""
from gaius import _core
from gaius._core import _stub_content, _strip_frontmatter_key, cmd_commands
from gaius.skills import _agy_stub_content, _is_ingredient_skill, _quote_yaml_colon_scalars, _same_inode

SKILL_SRC = """---
name: demo
description: Demo skill — picker text that must survive.
trigger: "demo work"
paths:
  - "manifests/demo/*.yaml"
  - "playbooks/*.yml"
gate: reference
---

# Session Mode: Demo

Body line.
"""


def _write_skill(skills_dir, name, text):
    skills_dir.mkdir(parents=True, exist_ok=True)
    p = skills_dir / f"{name}.md"
    p.write_text(text)
    return p


def test_strip_frontmatter_key_drops_key_and_its_list():
    out = _strip_frontmatter_key(SKILL_SRC, "paths")
    assert "paths:" not in out
    assert "manifests/demo/*.yaml" not in out
    # sibling keys and body survive, in order
    assert "description: Demo skill" in out
    assert "gate: reference" in out
    assert out.count("---") == 2
    assert out.endswith("Body line.\n")


def test_strip_frontmatter_key_noop_without_frontmatter():
    text = "# No frontmatter\n\npaths: not-in-frontmatter\n"
    assert _strip_frontmatter_key(text, "paths") == text


def test_stub_content_keeps_description_drops_paths():
    stub = _stub_content({"full_text": SKILL_SRC})
    assert "description: Demo skill" in stub   # picker text preserved
    assert "paths:" not in stub                # else CC demotes to conditional
    assert stub.endswith("\n")


def test_cmd_commands_replaces_symlink_without_clobbering_source(tmp_path, monkeypatch, capsys):
    skills_dir = tmp_path / "skills"
    src = _write_skill(skills_dir, "demo", SKILL_SRC)
    wired_dir = tmp_path / "claude" / "skills"
    stub = wired_dir / "demo" / "SKILL.md"
    stub.parent.mkdir(parents=True)
    stub.symlink_to(src)                       # the drifted wiring

    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")

    cmd_commands(["--all"])

    assert src.read_text() == SKILL_SRC        # source untouched — the whole point
    assert not stub.is_symlink()               # link replaced by a regular file
    assert "paths:" not in stub.read_text()
    assert "description: Demo skill" in stub.read_text()
    assert "relinked" in capsys.readouterr().out


def test_cmd_commands_dry_run_leaves_symlink_intact(tmp_path, monkeypatch, capsys):
    skills_dir = tmp_path / "skills"
    src = _write_skill(skills_dir, "demo", SKILL_SRC)
    wired_dir = tmp_path / "claude" / "skills"
    stub = wired_dir / "demo" / "SKILL.md"
    stub.parent.mkdir(parents=True)
    stub.symlink_to(src)

    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")

    cmd_commands(["--all", "--dry-run"])

    assert stub.is_symlink()
    assert src.read_text() == SKILL_SRC
    assert "relink" in capsys.readouterr().out


def test_cmd_commands_is_idempotent_on_regular_stub(tmp_path, monkeypatch, capsys):
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "demo", SKILL_SRC)
    wired_dir = tmp_path / "claude" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")

    cmd_commands(["--all"])                    # create
    capsys.readouterr()
    cmd_commands(["--all"])                    # second run must not rewrite
    assert "1 unchanged" in capsys.readouterr().out


def test_cmd_commands_skips_hidden_skills(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "shown", SKILL_SRC)
    _write_skill(skills_dir, "quiet", SKILL_SRC.replace("name: demo", "name: quiet\nhidden: true"))
    wired_dir = tmp_path / "claude" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")

    cmd_commands(["--all"])

    assert (wired_dir / "shown" / "SKILL.md").exists()
    assert not (wired_dir / "quiet").exists()


def test_cmd_commands_skips_ingredient_skills(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "shown", SKILL_SRC)
    _write_skill(
        skills_dir,
        "module",
        SKILL_SRC.replace("name: demo", "name: module\nkind: ingredient"),
    )
    wired_dir = tmp_path / "claude" / "skills"
    codex_dir = tmp_path / "codex" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "CODEX_SKILLS_DIR", codex_dir)
    monkeypatch.setattr(_core, "CODEX_COMPAT_SKILLS_DIR", tmp_path / "codex-compat" / "skills")
    monkeypatch.setattr(_core, "CODEX_SKILL_SHIMS_DIR", tmp_path / "agent-memory" / "skills-codex")

    cmd_commands(["--all", "--codex"])

    assert (wired_dir / "shown" / "SKILL.md").exists()
    assert (codex_dir / "shown").is_symlink()
    assert not (codex_dir / "shown" / "SKILL.md").is_symlink()
    assert not (wired_dir / "module").exists()
    assert not (codex_dir / "module").exists()


def test_cmd_commands_skips_ingredient_with_unparsed_frontmatter(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "shown", SKILL_SRC)
    malformed = SKILL_SRC.replace(
        "description: Demo skill — picker text that must survive.",
        "description: Ingredient: malformed but historically present.",
    ).replace("name: demo", "name: module\nkind: ingredient")
    _write_skill(skills_dir, "module", malformed)
    wired_dir = tmp_path / "claude" / "skills"
    codex_dir = tmp_path / "codex" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "CODEX_SKILLS_DIR", codex_dir)
    monkeypatch.setattr(_core, "CODEX_COMPAT_SKILLS_DIR", tmp_path / "codex-compat" / "skills")
    monkeypatch.setattr(_core, "CODEX_SKILL_SHIMS_DIR", tmp_path / "agent-memory" / "skills-codex")

    assert _is_ingredient_skill({"fm": {}, "full_text": malformed})
    cmd_commands(["--all", "--codex"])

    assert (wired_dir / "shown" / "SKILL.md").exists()
    assert (codex_dir / "shown").is_symlink()
    assert not (codex_dir / "shown" / "SKILL.md").is_symlink()
    assert not (wired_dir / "module").exists()
    assert not (codex_dir / "module").exists()


def test_cmd_commands_codex_wires_source_hardlink(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    src = _write_skill(skills_dir, "demo", SKILL_SRC)
    wired_dir = tmp_path / "claude" / "skills"
    codex_dir = tmp_path / "codex" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "CODEX_SKILLS_DIR", codex_dir)
    monkeypatch.setattr(_core, "CODEX_COMPAT_SKILLS_DIR", tmp_path / "codex-compat" / "skills")
    monkeypatch.setattr(_core, "CODEX_SKILL_SHIMS_DIR", tmp_path / "agent-memory" / "skills-codex")

    cmd_commands(["--all", "--codex"])

    codex_skill = codex_dir / "demo"
    codex_stub = codex_skill / "SKILL.md"
    codex_metadata = codex_skill / "agents" / "openai.yaml"
    assert codex_skill.is_symlink()
    assert not codex_stub.is_symlink()
    assert codex_metadata.exists()
    assert 'display_name: "Demo"' in codex_metadata.read_text()
    assert 'default_prompt: "Use $demo for this task."' in codex_metadata.read_text()
    assert _same_inode(codex_stub, src)
    assert not (_core.CODEX_SKILL_SHIMS_DIR / "demo" / "SKILL.md").is_symlink()
    assert "paths:" in codex_stub.read_text()
    assert "paths:" not in (wired_dir / "demo" / "SKILL.md").read_text()


def test_cmd_commands_codex_is_idempotent(tmp_path, monkeypatch, capsys):
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "demo", SKILL_SRC)
    wired_dir = tmp_path / "claude" / "skills"
    codex_dir = tmp_path / "codex" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "CODEX_SKILLS_DIR", codex_dir)
    monkeypatch.setattr(_core, "CODEX_COMPAT_SKILLS_DIR", tmp_path / "codex-compat" / "skills")
    monkeypatch.setattr(_core, "CODEX_SKILL_SHIMS_DIR", tmp_path / "agent-memory" / "skills-codex")

    cmd_commands(["--all", "--codex"])
    capsys.readouterr()
    cmd_commands(["--all", "--codex"])

    assert "3 unchanged" in capsys.readouterr().out


def test_cmd_commands_agy_quotes_frontmatter_colons(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    src = SKILL_SRC.replace(
        "description: Demo skill — picker text that must survive.",
        "description: Demo skill: picker text that must survive.",
    )
    _write_skill(skills_dir, "demo", src)
    wired_dir = tmp_path / "claude" / "skills"
    agy_dir = tmp_path / "agy" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "AGY_SKILLS_DIR", agy_dir)

    cmd_commands(["--all", "--agy"])

    assert (agy_dir / "demo" / "SKILL.md").exists()
    assert 'description: "Demo skill: picker text that must survive."' in (
        agy_dir / "demo" / "SKILL.md"
    ).read_text()


def test_quote_yaml_colon_scalars_quotes_description():
    src = SKILL_SRC.replace(
        "description: Demo skill — picker text that must survive.",
        "description: Session mode — contract: keep rigor.",
    )
    out = _quote_yaml_colon_scalars(src)
    assert 'description: "Session mode — contract: keep rigor."' in out
    assert "Body line." in out
    assert "paths:" in out

def test_agy_stub_keeps_body_quotes_colon_description():
    src = SKILL_SRC.replace(
        "description: Demo skill — picker text that must survive.",
        "description: APP gate: never ./deploy.sh.",
    )
    stub = _agy_stub_content({"full_text": src})
    assert 'description: "APP gate: never ./deploy.sh."' in stub
    assert stub.endswith("Body line.\n")

def test_cmd_commands_agy_writes_yaml_safe_file(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    src = SKILL_SRC.replace(
        "description: Demo skill — picker text that must survive.",
        "description: Peer-mode contract: tone unhinged.",
    )
    _write_skill(skills_dir, "demo", src)
    _write_skill(
        skills_dir,
        "module",
        SKILL_SRC.replace("name: demo", "name: module\nkind: ingredient"),
    )
    wired_dir = tmp_path / "claude" / "skills"
    agy_dir = tmp_path / "agy" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "AGY_SKILLS_DIR", agy_dir)

    cmd_commands(["--all", "--agy"])

    agy_stub = agy_dir / "demo" / "SKILL.md"
    assert agy_stub.exists()
    assert not agy_stub.is_symlink()
    assert 'description: "Peer-mode contract: tone unhinged."' in agy_stub.read_text()
    assert "paths:" in agy_stub.read_text()
    assert "paths:" not in (wired_dir / "demo" / "SKILL.md").read_text()
    assert not (agy_dir / "module").exists()
    assert _is_ingredient_skill({"fm": {"kind": "ingredient"}, "full_text": ""})

def test_cmd_commands_agy_is_idempotent(tmp_path, monkeypatch, capsys):
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "demo", SKILL_SRC)
    wired_dir = tmp_path / "claude" / "skills"
    agy_dir = tmp_path / "agy" / "skills"
    monkeypatch.setattr(_core, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(_core, "CLAUDE_SKILLS_DIR", wired_dir)
    monkeypatch.setattr(_core, "CLAUDE_COMMANDS_DIR", tmp_path / "claude" / "commands")
    monkeypatch.setattr(_core, "AGY_SKILLS_DIR", agy_dir)

    cmd_commands(["--all", "--agy"])
    capsys.readouterr()
    cmd_commands(["--all", "--agy"])
    out = capsys.readouterr().out
    assert "unchanged" in out
