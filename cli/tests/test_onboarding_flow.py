"""Onboarding-flow fixes: team manifest, inspect errors, JSON datetimes,
sources list summary, uninitialized status, non-GitHub URLs."""
import json
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from knowledge_studio import linked_sources as sources
from knowledge_studio.cli import app
from knowledge_studio.output import emit_json, json_default

runner = CliRunner()


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), *args], stderr=subprocess.PIPE
    ).decode().strip()


def commit(repo):
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


def make_repo(path, files):
    path.mkdir(parents=True)
    git(path, "init", "-q")
    for relative, text in files.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    commit(path)
    return path


# ── team init manifest ───────────────────────────────────────────────

def test_team_init_writes_manifest_with_onboarding_contract(tmp_path):
    target = tmp_path / "team-kb"
    result = runner.invoke(app, [
        "team", "init", str(target), "--name", "TYUT 实验室",
        "--repository", "tyut/team-knowledge",
        "--clone-url", "https://codeup.aliyun.com/tyut/team-knowledge.git",
        "--feishu-url", "https://my.feishu.cn/wiki/example",
        "--admin", "管理员甲", "--admin", "管理员乙",
        "--acceptance-query", "团队部署规范",
        "--no-git", "--no-set-default",
    ])
    assert result.exit_code == 0, result.output
    manifest = yaml.safe_load((target / "settings/library.yaml").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1 and manifest["layout"] == "oks"
    assert manifest["kind"] == "team"
    assert manifest["repository"] == "tyut/team-knowledge"
    assert manifest["team"] == {
        "name": "TYUT 实验室",
        "clone_url": "https://codeup.aliyun.com/tyut/team-knowledge.git",
        "host": "codeup",  # inferred from clone URL
        "default_branch": "main",
        "feishu_url": "https://my.feishu.cn/wiki/example",
        "admins": ["管理员甲", "管理员乙"],
    }
    onboarding = manifest["onboarding"]
    assert onboarding["personal_kb_path"] and onboarding["clone_dir"].endswith("team-kb")
    assert onboarding["hook"] == "ask" and onboarding["team_recall_inject"] is False
    assert onboarding["acceptance_query"] == "团队部署规范"
    assert manifest["review"]["reviewers"] == ["管理员甲", "管理员乙"]
    assert "human_reviewed_at" in manifest["review"]["policy"]


def test_team_init_default_repository_placeholder_and_rerun_preserves(tmp_path):
    target = tmp_path / "my-team"
    args = ["team", "init", str(target), "--no-git", "--no-set-default"]
    assert runner.invoke(app, args).exit_code == 0
    manifest_path = target / "settings/library.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert manifest["repository"] == "local/my-team"  # inspect-able placeholder
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8").replace("local/my-team", "tyut/real"),
        encoding="utf-8")
    assert runner.invoke(app, [*args, "--upgrade"]).exit_code == 0
    assert "tyut/real" in manifest_path.read_text(encoding="utf-8")


def test_team_init_rejects_bad_repository_and_host(tmp_path):
    for extra in (["--repository", "no-slash"], ["--host", "gitee"]):
        result = runner.invoke(app, ["team", "init", str(tmp_path / "t"),
                                     "--no-git", "--no-set-default", *extra])
        assert result.exit_code != 0


def test_team_init_output_passes_sources_inspect_after_commit(tmp_path):
    """The original hard blocker: official team init failed official inspect."""
    target = tmp_path / "team-kb"
    result = runner.invoke(app, ["team", "init", str(target),
                                 "--repository", "tyut/team-knowledge",
                                 "--no-set-default"])
    assert result.exit_code == 0, result.output
    commit(target)
    inspected = sources.inspect_library(target)
    assert inspected["repository"] == "tyut/team-knowledge"
    assert inspected["manifest"]["onboarding"]["hook"] == "ask"


# ── inspect error messages ───────────────────────────────────────────

def test_inspect_no_manifest_no_origin_says_what_is_missing(tmp_path):
    repo = make_repo(tmp_path / "team", {"wiki/a.md": "# A\n"})
    with pytest.raises(ValueError, match="no committed settings/library.yaml"):
        sources.inspect_library(repo)


def test_inspect_manifest_without_repository(tmp_path):
    repo = make_repo(tmp_path / "team", {
        "settings/library.yaml": "schema_version: 1\nlayout: oks\n",
        "wiki/a.md": "# A\n",
    })
    with pytest.raises(ValueError, match="no valid 'repository: owner/name'"):
        sources.inspect_library(repo)


def test_inspect_non_github_origin(tmp_path):
    repo = make_repo(tmp_path / "team", {"wiki/a.md": "# A\n"})
    git(repo, "remote", "add", "origin",
        "https://codeup.aliyun.com/tyut/team-knowledge.git")
    with pytest.raises(ValueError, match="not a GitHub remote \\(codeup.aliyun.com\\)"):
        sources.inspect_library(repo)


def test_inspect_missing_path_and_non_git_and_no_commit(tmp_path):
    with pytest.raises(ValueError, match="path does not exist"):
        sources.inspect_library(tmp_path / "nope")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="not a Git repository"):
        sources.inspect_library(plain)
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    with pytest.raises(ValueError, match="no commits yet"):
        sources.inspect_library(empty)


# ── JSON datetime serialization ──────────────────────────────────────

def test_json_default_handles_yaml_timestamps(capsys):
    emit_json({"at": datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
               "day": date(2026, 12, 30), "path": Path("/tmp/x")})
    data = json.loads(capsys.readouterr().out)
    assert data == {"at": "2026-12-30T10:00:00+00:00", "day": "2026-12-30",
                    "path": "/tmp/x"}
    with pytest.raises(TypeError):
        json_default(object())


def test_recall_json_and_compact_survive_unquoted_timestamp(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki" / "computing" / "concepts"
    wiki.mkdir(parents=True)
    (wiki / "deploy.md").write_text(
        "---\ntitle: 团队部署规范\ntype: concept\narea: computing\n"
        "status: active\nimportance: 0.8\nconfidence: 0.9\n"
        "created: 2026-01-15T00:00:00+00:00\n"
        "human_reviewed_at: 2026-12-30T10:00:00+08:00\n"  # unquoted YAML timestamp
        "tags: deploy\npinned: false\narchived: false\naccess_count: 0\n"
        "---\n\n团队部署规范正文 deploy guide.\n", encoding="utf-8")
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    for extra in ([], ["--compact"]):
        result = runner.invoke(app, ["recall", "deploy", "--format", "json", *extra])
        assert result.exit_code == 0, result.output
        json.loads(result.output)  # must be valid JSON, not a traceback


# ── sources list summary + non-GitHub URL ────────────────────────────

@pytest.fixture
def codeup_linked(tmp_path):
    root = tmp_path / "personal"
    root.mkdir()
    repo = make_repo(tmp_path / "team", {
        "settings/library.yaml": yaml.safe_dump({
            "schema_version": 1, "layout": "oks", "kind": "team",
            "repository": "tyut/team-knowledge",
            "team": {"name": "TYUT",
                     "clone_url": "https://codeup.aliyun.com/tyut/team-knowledge.git",
                     "host": "codeup"},
        }),
        "wiki/deploy.md": (
            "---\ntitle: 团队部署规范\ntype: concept\nstatus: active\n"
            "human_reviewed_at: '2026-12-30T10:00:00+08:00'\n---\n\n"
            "SECRET_BODY_MARKER deploy 部署正文\n"),
    })
    sources.link(root, "team", repo, "tyut/team-knowledge")
    return root, repo


def test_catalog_summary_omits_body_full_keeps_it(codeup_linked):
    root, _ = codeup_linked
    summary = sources.catalog(root, summary=True)["sources"][0]
    entry = summary["entries"][0]
    assert "body" not in entry and entry["body_chars"] > 0
    full = sources.catalog(root)["sources"][0]["entries"][0]
    assert "SECRET_BODY_MARKER" in full["body"]


def test_non_github_library_gets_no_fake_github_url(codeup_linked):
    root, _ = codeup_linked
    source = sources.catalog(root, summary=True)["sources"][0]
    assert source["host"] == "codeup"
    assert source["clone_url"].startswith("https://codeup.aliyun.com/")
    assert source["entries"][0]["url"] is None


def test_sources_list_cli_defaults_to_summary(codeup_linked, monkeypatch):
    root, _ = codeup_linked
    monkeypatch.setenv("OKS_ROOT", str(root))
    result = runner.invoke(app, ["sources", "list"])
    assert result.exit_code == 0, result.output
    assert "SECRET_BODY_MARKER" not in result.output
    result = runner.invoke(app, ["sources", "list", "--full"])
    assert result.exit_code == 0, result.output
    assert "SECRET_BODY_MARKER" in result.output


# ── status uninitialized ─────────────────────────────────────────────

def test_status_uninitialized_says_so_with_next_step(tmp_path, monkeypatch):
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1
    assert "未初始化" in result.output and "oks init" in result.output
    assert "Wiki pages" not in result.output


# ── hook team injection switch ───────────────────────────────────────

def _run_hook(root, prompt="deploy guide please"):
    import os
    import sys
    script = Path(__file__).resolve().parents[2] / "assets/hooks/user-prompt-recall.py"
    env = {**os.environ, "OKS_ROOT": str(root), "OKS_HOOK_OUTPUT": "json",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    done = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps({"prompt": prompt, "session_id": "t", "cwd": str(root)}),
        capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_hook_team_inject_off_by_default_on_when_enabled(codeup_linked):
    root, _ = codeup_linked
    (root / "wiki").mkdir(exist_ok=True)
    settings = root / "settings"
    settings.mkdir(exist_ok=True)
    (settings / "recall.yaml").write_text("recall:\n  team_inject: false\n", encoding="utf-8")
    assert "团队知识（已人审）" not in _run_hook(root)
    (settings / "recall.yaml").write_text("recall:\n  team_inject: true\n", encoding="utf-8")
    out = _run_hook(root)
    assert "团队知识（已人审）" in out and "team:team@" in out


# ── skills-install custom host ───────────────────────────────────────

def test_skills_install_custom_skills_dir(tmp_path):
    skills_dir = tmp_path / "muse-home" / "skills"
    result = runner.invoke(app, ["skills-install", "--global", "--editor", "custom",
                                 "--skills-dir", str(skills_dir)])
    assert result.exit_code == 0, result.output
    assert (skills_dir / "oh-my-oks" / "SKILL.md").is_file()
    # preserved without --force, and custom without a dir is an error
    result = runner.invoke(app, ["skills-install", "--global", "--editor", "custom",
                                 "--skills-dir", str(skills_dir)])
    assert json.loads(result.output)["status"] == "preserved"
    result = runner.invoke(app, ["skills-install", "--global", "--editor", "custom"])
    assert result.exit_code != 0


# ── doctor ───────────────────────────────────────────────────────────

def test_doctor_reports_uninitialized_and_initialized(tmp_path, monkeypatch):
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    result = runner.invoke(app, ["doctor", "--format", "json"])
    assert result.exit_code == 1
    report = json.loads(result.output)
    kb = next(c for c in report["checks"] if c["name"] == "knowledge_base")
    assert kb["state"] == "error" and "oks init" in kb["fix"]
    (tmp_path / "wiki").mkdir()
    result = runner.invoke(app, ["doctor", "--format", "json"])
    report = json.loads(result.output)
    names = {c["name"] for c in report["checks"]}
    assert {"python", "git", "config", "knowledge_base", "team_sources", "hook"} <= names
    assert next(c for c in report["checks"] if c["name"] == "knowledge_base")["state"] == "ok"
