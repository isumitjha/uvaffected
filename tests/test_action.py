"""The composite action's script, run with bash as a GitHub runner would run it."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import GIT, commit, git

ROOT = Path(__file__).parent.parent
ACTION = (ROOT / "action.yml").read_text()
WORKFLOWS = {path.name: path.read_text() for path in (ROOT / ".github" / "workflows").glob("*.yml")}
FILES = {"action.yml": ACTION} | WORKFLOWS
ZERO = "0" * 40


def scripts(text):
    """The `run:` scripts in a workflow or action file, by step id (or line number)."""
    found, lines, step = {}, text.splitlines(), ""
    for number, line in enumerate(lines):
        if re.match(r"\s*- ", line):
            step = str(number)
        if match := re.match(r"\s*-? ?id: (\S+)$", line):
            step = match[1]
        if match := re.match(r"(\s*)run: \|$", line):
            indent = len(match[1]) + 2
            body = []
            for next_line in lines[number + 1 :]:
                if next_line.strip() and not next_line.startswith(" " * indent):
                    break
                body.append(next_line[indent:])
            found[step] = "\n".join(body).strip() + "\n"
        elif match := re.match(r"\s*(?:- )?run: (.+)$", line):
            found[step] = match[1] + "\n"
    return found


@pytest.mark.parametrize("text", FILES.values(), ids=FILES.keys())
def test_scripts_never_contain_expressions(text):
    """Inputs and event data reach scripts as environment variables: an expression in a script
    would paste its value into the code, and a crafted value could run commands."""
    found = scripts(text)
    assert found
    assert [step for step, script in found.items() if "${{" in script] == []


@pytest.mark.parametrize("text", FILES.values(), ids=FILES.keys())
def test_actions_are_pinned_to_a_full_commit_with_its_version(text):
    for action, comment in re.findall(r"uses: (\S+)(.*)", text):
        if action.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", action), action
        assert re.fullmatch(r" # v\d+\.\d+\.\d+", comment), action


SCRIPT = scripts(ACTION)["uvaffected"]


def outputs(path):
    return (
        dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}
    )


@pytest.fixture
def runner(tmp_path):
    """A GitHub runner's environment for the action's step, with Python and git on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    (bin_dir / "git").symlink_to(GIT)
    return {
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_ACTION_PATH": str(ROOT),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "RUNNER_TOOL_CACHE": str(tmp_path / "toolcache"),
    }


def step(runner, cwd, base):
    """Run the action's step with `base` as its input, as the runner does (`bash --noprofile
    --norc -eo pipefail`)."""
    return subprocess.run(
        [shutil.which("bash") or "bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", SCRIPT],
        env=runner | {"UVAFFECTED_BASE": base},
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_affected_members_become_outputs(repo, runner, tmp_path):
    base = git(repo, "rev-parse", "main").strip()
    commit(repo, {"packages/lib/src/module.py": "VALUE = 2\n"})
    result = step(runner, repo / "services", base)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "api\nlib-utils\n"
    found = outputs(tmp_path / "output")
    assert found["members"] == '["api", "lib-utils"]'
    assert found["count"] == "2"
    assert json.loads(found["matrix"]) == {
        "include": [
            {"member": "api", "path": "services/api"},
            {"member": "lib-utils", "path": "packages/lib"},
        ]
    }


@pytest.mark.parametrize("base", ["", ZERO])
def test_without_a_base_every_member_is_listed(repo, runner, tmp_path, base):
    result = step(runner, repo, base)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "::notice title=uvaffected::no commit to compare with, so every member is listed",
        "api",
        "auth",
        "core",
        "lib-utils",
    ]
    assert outputs(tmp_path / "output")["count"] == "4"


@pytest.mark.parametrize(
    "base", ["--output=/tmp/x", "-p", "$(touch pwned)", "main;touch pwned", "x\n::error::pwned"]
)
def test_a_crafted_base_is_neither_an_option_nor_code(repo, runner, tmp_path, base):
    result = step(runner, repo, base)
    assert result.returncode == 2
    assert result.stderr.startswith("uvaffected: ")
    assert [line for line in (result.stdout + result.stderr).splitlines() if "::" in line[:2]] == []
    assert ("refusing --base" in result.stderr) == base.startswith("-")
    assert not list(tmp_path.rglob("pwned"))
    assert outputs(tmp_path / "output") == {}


def test_a_shallow_checkout_says_how_to_get_the_history(repo, runner, tmp_path):
    commit(repo, {"packages/lib/src/module.py": "VALUE = 2\n"})
    base = git(repo, "rev-parse", "main").strip()
    git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), "shallow")
    result = step(runner, tmp_path / "shallow", base)
    assert result.returncode == 2
    assert "this clone is shallow" in result.stderr
    assert "`fetch-depth: 0` in actions/checkout" in result.stderr


def test_python_comes_from_the_tool_cache_when_path_has_none_recent_enough(repo, runner, tmp_path):
    old = Path(runner["PATH"]) / "python3"
    old.unlink()
    old.write_text("#!/bin/sh\nexit 1\n")  # what the version check sees from Python 3.12
    old.chmod(0o755)
    result = step(runner, repo, "")
    assert result.returncode == 2
    assert result.stdout == (
        "::error title=uvaffected::found no Python 3.13 or later on PATH or in the runner's tool "
        "cache\n"
    )
    cached = tmp_path / "toolcache" / "Python" / "3.13.9" / "x64" / "bin"
    cached.mkdir(parents=True)
    (cached / "python3").symlink_to(sys.executable)
    result = step(runner, repo, "")
    assert result.returncode == 0, result.stderr
    assert outputs(tmp_path / "output")["count"] == "4"
