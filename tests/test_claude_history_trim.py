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
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(config)},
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
