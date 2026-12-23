"""gh-init must leave the new GitHub repo with a `main` branch.

GitHub makes the first branch pushed to an empty repo its default, so a repo
created without `main` ends up with a working branch as its default.
"""

import os
import subprocess
from pathlib import Path

import pytest

GH_INIT = (
    Path(__file__).resolve().parents[1] / "dot_local" / "bin" / "executable_gh-init"
)

# Stands in for `gh repo create --private --source .`: an empty repo plus the remote.
FAKE_GH = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
git init -q --bare "$FAKE_REMOTE" && git remote add origin "$FAKE_REMOTE"
"""


@pytest.fixture
def box(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "gh": FAKE_GH,
        "chezmoi": "#!/bin/sh\necho /nonexistent\n",
    }.items():
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    config = tmp_path / "gitconfig"
    # A machine whose git does NOT default to main.
    config.write_text(
        "[user]\n\tname = T\n\temail = t@t.test\n[init]\n\tdefaultBranch = master\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "PATH": f"{bindir}:{env['PATH']}",
        "GIT_CONFIG_GLOBAL": str(config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "FAKE_REMOTE": str(tmp_path / "remote.git"),
        "FAKE_LOG": str(tmp_path / "gh.log"),
    }
    work = tmp_path / "work"
    work.mkdir()

    def run(*cmd, check=True):
        return subprocess.run(
            cmd,
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=check,
            stdin=subprocess.DEVNULL,
        )

    run.work = work
    run.log = tmp_path / "gh.log"
    run.remote = tmp_path / "remote.git"
    return run


def remote_branches(run):
    out = run("git", "ls-remote", "--heads", str(run.remote)).stdout
    return [line.split("\t")[1] for line in out.splitlines()]


@pytest.mark.parametrize("already_git", [False, True])
def test_new_repo_gets_main(box, already_git):
    if already_git:
        box("git", "init", "-q")
    res = box("bash", str(GH_INIT), check=False)
    assert res.returncode == 0, res.stderr
    assert remote_branches(box) == ["refs/heads/main"]
    assert box("git", "branch", "--show-current").stdout.strip() == "main"


def test_existing_files_are_left_for_the_user_to_commit(box):
    box("git", "init", "-q")
    (box.work / "staged.txt").write_text("a")
    (box.work / "untracked.txt").write_text("b")
    box("git", "add", "staged.txt")
    box("bash", str(GH_INIT))
    assert box("git", "ls-tree", "-r", "--name-only", "origin/main").stdout == ""
    assert box("git", "status", "--porcelain").stdout.splitlines() == [
        "A  staged.txt",
        "?? untracked.txt",
    ]


def test_existing_main_is_pushed_unchanged(box):
    box("git", "init", "-q", "-b", "main")
    box("git", "commit", "-q", "--allow-empty", "-m", "mine")
    head = box("git", "rev-parse", "HEAD").stdout
    box("git", "switch", "-q", "-c", "feature")
    box("bash", str(GH_INIT))
    assert remote_branches(box) == ["refs/heads/main"]
    assert box("git", "rev-parse", "origin/main").stdout == head


def test_commits_without_main_refuse_before_creating_the_repo(box):
    box("git", "init", "-q", "-b", "master")
    box("git", "commit", "-q", "--allow-empty", "-m", "mine")
    res = box("bash", str(GH_INIT), check=False)
    assert res.returncode != 0
    assert "git branch -m main" in res.stderr
    assert not box.log.exists()
