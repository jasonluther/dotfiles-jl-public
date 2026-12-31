"""`claude-history-trim` drops old prompts from ~/.claude/history.jsonl and never loses a new one."""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "dot_local/bin/executable_claude-history-trim"
)
DAY = 86400
NOW = 1_800_000_000


def load():
    loader = importlib.machinery.SourceFileLoader("claude_history_trim", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    loader.exec_module(module)
    return module


def entry(text, age_days):
    stamp = int((NOW - age_days * DAY) * 1000)
    return json.dumps({"display": text, "timestamp": stamp}).encode() + b"\n"


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "history.jsonl"
    path.write_bytes(entry("old", 31) + entry("edge", 30) + entry("new", 1))
    path.chmod(0o600)
    return path


def shown(path):
    return [json.loads(line)["display"] for line in path.read_bytes().splitlines()]


def test_drops_only_entries_past_the_limit(history):
    assert load().trim(history, 30, now=NOW, settle=0) == 1
    assert shown(history) == ["edge", "new"]
    assert history.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in history.parent.iterdir()] == ["history.jsonl"]


def test_keeps_lines_it_cannot_date(history):
    odd = b'not json\n{"display": "no time"}\n[1]\n{"timestamp": "x"}\n{"timestamp": true}\n'
    history.write_bytes(odd + entry("old", 99))
    assert load().trim(history, 30, now=NOW, settle=0) == 1
    assert history.read_bytes() == odd


def test_an_unfinished_last_line_is_kept(history):
    partial = entry("old but still being written", 99).rstrip(b"\n")
    history.write_bytes(entry("old", 31) + partial)
    load().trim(history, 30, now=NOW, settle=0)
    assert history.read_bytes() == partial


def test_nothing_old_leaves_the_file_alone(history):
    history.write_bytes(entry("new", 1))
    before = history.stat()
    assert load().trim(history, 30, now=NOW, settle=0) == 0
    after = history.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_dry_run_counts_without_writing(history):
    before = history.read_bytes()
    assert load().trim(history, 30, now=NOW, settle=0, dry_run=True) == 1
    assert history.read_bytes() == before


def test_missing_or_empty_file_is_fine(tmp_path):
    path = tmp_path / "history.jsonl"
    assert load().trim(path, 30, now=NOW, settle=0) == 0
    path.touch()
    assert load().trim(path, 30, now=NOW, settle=0) == 0


def test_a_prompt_typed_during_the_swap_survives(history, monkeypatch):
    """A session that opened the file before the swap writes to the replaced copy."""
    module = load()
    writer = history.open("ab", buffering=0)
    real = os.replace

    def replace_then_write(src, dst):
        real(src, dst)
        writer.write(entry("typed during the swap", 0))

    monkeypatch.setattr(module.os, "replace", replace_then_write)
    module.trim(history, 30, now=NOW, settle=0)
    assert shown(history) == ["edge", "new", "typed during the swap"]


def test_a_prompt_typed_before_the_swap_survives(history, monkeypatch):
    module = load()
    real = os.replace

    def write_then_replace(src, dst):
        with history.open("ab") as late:
            late.write(entry("typed before the swap", 0))
        real(src, dst)

    monkeypatch.setattr(module.os, "replace", write_then_replace)
    module.trim(history, 30, now=NOW, settle=0)
    assert shown(history) == ["edge", "new", "typed before the swap"]


@pytest.mark.parametrize(
    ("settings", "days"),
    [(None, 30), ("{}", 30), ('{"cleanupPeriodDays": 7}', 7)],
)
def test_limit_follows_claudes_own_setting(tmp_path, settings, days):
    if settings is not None:
        (tmp_path / "settings.json").write_text(settings)
    assert load().retention_days([tmp_path / "settings.json"]) == days


@pytest.mark.parametrize(("managed", "user"), [(365, None), (365, 7), (7, 365)])
def test_the_longest_limit_wins(tmp_path, managed, user):
    """Deleting late is recoverable, deleting early is not."""
    files = [tmp_path / "managed.json", tmp_path / "settings.json"]
    files[0].write_text(json.dumps({"cleanupPeriodDays": managed}))
    files[1].write_text(json.dumps({"cleanupPeriodDays": user} if user else {}))
    assert load().retention_days(files) == 365


def test_managed_settings_are_read(tmp_path):
    names = [str(path) for path in load().settings_files(tmp_path)]
    assert str(tmp_path / "settings.json") in names
    assert str(tmp_path / "remote-settings.json") in names
    assert any(name.endswith("/managed-settings.json") for name in names)


def run_command(config, *args):
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        env={
            **os.environ,
            "CLAUDE_CONFIG_DIR": str(config),
            "CLAUDE_CODE_TMPDIR": str(config / "tmp"),  # never the real one
        },
        capture_output=True,
        check=False,
        text=True,
    )


def test_command_uses_the_set_limit_and_dry_run_deletes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "NOW", time.time())
    (tmp_path / "settings.json").write_text('{"cleanupPeriodDays": 7}')
    path = tmp_path / "history.jsonl"
    path.write_bytes(entry("ten days", 10) + entry("new", 1))

    dry = run_command(tmp_path, "--dry-run")
    assert (dry.returncode, shown(path)) == (0, ["ten days", "new"])
    assert "would delete 1 prompts older than 7 days" in dry.stdout

    real = run_command(tmp_path)
    assert (real.returncode, shown(path)) == (0, ["new"])
    assert "deleted 1 prompts older than 7 days" in real.stdout


def test_linux_timer_is_enabled_by_a_deployed_link():
    """Not by the setup script, which can run where user systemd can't be reached."""
    units = SCRIPT.parents[2] / "dot_config/systemd/user"
    link = units / "timers.target.wants/symlink_claude-history-trim.timer"
    assert link.read_text().strip() == "../claude-history-trim.timer"
    assert (units / "claude-history-trim.timer").is_file()


@pytest.mark.parametrize(
    "settings",
    [
        "{broken",
        "[]",
        '{"cleanupPeriodDays": 0}',
        '{"cleanupPeriodDays": "7"}',
        '{"cleanupPeriodDays": true}',
    ],
)
def test_unreadable_limit_deletes_nothing(tmp_path, history, settings):
    (tmp_path / "settings.json").write_text(settings)
    before = history.read_bytes()
    run = run_command(tmp_path)
    assert run.returncode != 0
    assert "cleanupPeriodDays" in run.stderr
    assert history.read_bytes() == before


OLD = "11111111-1111-4111-8111-111111111111"
LIVE = "22222222-2222-4222-8222-222222222222"


def put(path, age_days, now=NOW):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    os.utime(path, (now - age_days * DAY,) * 2)
    return path


@pytest.fixture
def config(tmp_path):
    """One expired session and one long-running one whose early files are old."""
    root = tmp_path / "claude"
    for session, age in ((OLD, 31), (LIVE, 1)):
        put(root / f"projects/-p/{session}.jsonl", age)
        put(root / f"projects/-p/{session}/subagents/agent-a.jsonl", 60)
        put(root / f"file-history/{session}/a@v1", 60)
        put(root / f"session-env/{session}/hook.sh", 60)
        put(tmp_path / f"tmp/-p/{session}/scratchpad/note", 60)
    put(root / "projects/-p/memory/MEMORY.md", 400)
    put(root / "projects/-p/notes.jsonl", 400)
    put(root / "paste-cache/old.txt", 31)
    put(root / "paste-cache/new.txt", 1)
    return root


def files(root):
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def test_an_expired_session_goes_with_everything_saved_for_it(config, tmp_path):
    before = files(tmp_path)
    module = load()
    found = module.expired(config, 30, now=NOW, temp=tmp_path / "tmp")
    assert (len(found.sessions), len(found.pastes)) == (1, 1)
    module.delete(found)
    gone = {name for name in before if OLD in name} | {"claude/paste-cache/old.txt"}
    assert len(gone) == 6
    assert before - files(tmp_path) == gone


@pytest.mark.parametrize(
    "recent",
    [
        f"claude/projects/-p/{OLD}.jsonl",
        f"claude/projects/-p/{OLD}/subagents/agent-b.jsonl",
        f"claude/file-history/{OLD}/b@v1",
        f"tmp/-p/{OLD}/scratchpad/new",
    ],
)
def test_any_recent_file_keeps_the_whole_session(config, tmp_path, recent):
    put(tmp_path / recent, 1)
    found = load().expired(config, 30, now=NOW, temp=tmp_path / "tmp")
    assert found.sessions == []


def test_a_temp_folder_without_a_session_is_left_alone(config, tmp_path):
    other = "33333333-3333-4333-8333-333333333333"
    put(tmp_path / f"tmp/-p/{other}/scratchpad/work", 400)
    found = load().expired(config, 30, now=NOW, temp=tmp_path / "tmp")
    assert not any(other in str(p) for s in found.sessions for p in s.paths)


def test_a_linked_folder_is_unlinked_and_its_target_survives(config, tmp_path):
    target = put(tmp_path / "elsewhere/keep", 400)
    link = config / f"projects/-q/{OLD}"
    link.parent.mkdir()
    link.symlink_to(target.parent)
    os.utime(link, (NOW - 60 * DAY,) * 2, follow_symlinks=False)
    module = load()
    module.delete(module.expired(config, 30, now=NOW, temp=tmp_path / "tmp"))
    assert target.exists()
    assert not link.is_symlink()


def test_no_claude_folders_is_fine(tmp_path):
    found = load().expired(tmp_path / "none", 30, now=NOW, temp=tmp_path / "none")
    assert (found.sessions, found.pastes) == ([], [])


@pytest.mark.parametrize(("age", "swept"), [(None, False), (8, False), (6, True)])
def test_claude_swept_recently(tmp_path, age, swept):
    if age is not None:
        put(tmp_path / ".last-cleanup", age)
    assert load().claude_swept_recently(tmp_path, now=NOW) is swept


@pytest.fixture
def aged(tmp_path):
    """A real-clock config with a session and a prompt 60 days old."""
    now = time.time()
    put(tmp_path / f"projects/-p/{OLD}.jsonl", 60, now)
    stamp = int((now - 60 * DAY) * 1000)
    (tmp_path / "history.jsonl").write_text(json.dumps({"timestamp": stamp}) + "\n")
    return tmp_path


def test_command_leaves_sessions_to_claude_while_its_cleanup_runs(aged):
    put(aged / ".last-cleanup", 1, time.time())
    assert run_command(aged).returncode == 0
    assert (aged / f"projects/-p/{OLD}.jsonl").exists()


def test_command_deletes_sessions_once_claudes_cleanup_stops(aged):
    transcript = aged / f"projects/-p/{OLD}.jsonl"
    scratch = put(
        aged / f"tmp/claude-{os.getuid()}/-p/{OLD}/scratchpad/a", 60, time.time()
    )
    dry = run_command(aged, "--dry-run")
    assert "would delete 1 sessions" in dry.stdout
    assert transcript.exists()
    real = run_command(aged)
    assert (real.returncode, transcript.exists()) == (0, False)
    assert not scratch.exists()
    assert "deleted 1 sessions" in real.stdout


def test_check_reports_what_is_overdue_and_deletes_nothing(aged):
    put(aged / ".last-cleanup", 1, time.time())
    before = files(aged)
    run = run_command(aged, "--check")
    assert run.returncode == 1
    assert run.stdout.strip() == (
        "1 sessions, 0 pastes and 1 prompts kept past 38 days (oldest 60 days)"
    )
    assert files(aged) == before


def test_check_allows_a_week_of_slack(tmp_path):
    put(tmp_path / f"projects/-p/{OLD}.jsonl", 37, time.time())
    put(tmp_path / "paste-cache/a.txt", 37, time.time())
    run = run_command(tmp_path, "--check")
    assert (run.returncode, run.stdout.strip()) == (0, "nothing kept past 38 days")


def test_check_that_cannot_read_the_limit_is_not_a_pass(aged):
    (aged / "settings.json").write_text("{broken")
    assert run_command(aged, "--check").returncode == 2


def test_a_longer_desktop_limit_covers_sessions(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"cleanupPeriodDays": 7, "desktopSessionCleanupPeriodDays": 90}')
    module = load()
    assert module.retention_days([path]) == 7
    assert module.retention_days([path], module.SESSION_KEYS) == 90


def test_check_that_cannot_read_the_files_is_not_a_finding(tmp_path):
    (tmp_path / "history.jsonl").mkdir()
    run = run_command(tmp_path, "--check")
    assert (run.returncode, run.stdout) == (2, "")
    assert "can't check" in run.stderr
