import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "workspace"
GIT = shutil.which("git") or "git"
# The fixture's members, locked by uv. lib-utils needs core; api needs core, and lib-utils in its
# dev group; auth, whose folder is inside api's, needs api through its extra `api`. A members glob
# matches packages/legacy, and an exclude glob leaves it out.
FOLDERS = {
    "api": "services/api",
    "auth": "services/api/plugins/auth",
    "core": "packages/core",
    "lib-utils": "packages/lib",
}
SOURCES = [f"{folder}/src/module.py" for folder in [*FOLDERS.values(), "packages/legacy"]]


def git(repo, *args):
    result = subprocess.run([GIT, *args], cwd=repo, capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(f"git {' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    return result.stdout


def write(folder, files):
    """Write each file, or delete it if its text is None."""
    for name, text in files.items():
        path = Path(folder, name)
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)


def commit(repo, files, message="Change"):
    """Commit `files`, and return the new commit."""
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def edit(path, old, new):
    text = Path(path).read_text()
    assert old in text
    Path(path).write_text(text.replace(old, new, 1))


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """git that reads none of the user's config, and no GitHub Actions environment."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Alice")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "alice@example.com")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GITHUB_OUTPUT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """The fixture workspace with a source file in each member, committed on `main` and checked out
    on a new branch `change`. It is also the current folder."""
    path = tmp_path / "repo"
    shutil.copytree(FIXTURE, path)
    git(tmp_path, "init", "-q", "-b", "main", str(path))
    commit(path, dict.fromkeys(SOURCES, "VALUE = 1\n") | {"README.md": "# Demo\n"}, "Base")
    git(path, "switch", "-q", "-c", "change")
    monkeypatch.chdir(path)
    return path
