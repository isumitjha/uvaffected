import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

import pytest
from conftest import FIXTURE, FOLDERS, GIT, commit, edit, git, write

from uvaffected.cli import main

ALL = sorted(FOLDERS)
CHANGE = "VALUE = 2\n"


def uvaffected(capsys, *args):
    try:
        code = main([str(arg) for arg in args])
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


def touch(repo, *names):
    """Commit a change to each file: a comment added to it, or a new file."""
    return commit(
        repo,
        {
            name: ((repo / name).read_text() if (repo / name).exists() else "") + "# changed\n"
            for name in names
        },
    )


def affected(capsys, base="main"):
    code, out, err = uvaffected(capsys, "--base", base)
    assert code == 0, err
    return out.split()


@pytest.mark.parametrize(
    ("changed", "members"),
    [
        # A leaf, in a folder inside another member's folder: it belongs to the inner member.
        ("services/api/plugins/auth/src/module.py", ["auth"]),
        # auth needs api through an extra.
        ("services/api/src/module.py", ["api", "auth"]),
        # A shared library: everything depends on core, directly or through other members.
        ("packages/core/src/module.py", ALL),
        # api has lib-utils in its dev group: api's tests are affected, auth, which needs api,
        # is not.
        ("packages/lib/src/module.py", ["api", "lib-utils"]),
        ("packages/lib/pyproject.toml", ["api", "lib-utils"]),
    ],
)
def test_a_change_affects_its_member_and_the_members_that_depend_on_it(
    repo, capsys, changed, members
):
    touch(repo, changed)
    assert affected(capsys) == members


@pytest.mark.parametrize("changed", ["pyproject.toml", ".python-version", "uv.toml"])
def test_shared_files_at_the_root_affect_every_member(repo, capsys, changed):
    touch(repo, changed)
    assert affected(capsys) == ALL


def test_only_the_root_files_are_shared(repo, capsys):
    touch(repo, *(f"services/api/plugins/auth/{name}" for name in ("uv.lock", ".python-version")))
    assert affected(capsys) == ["auth"]


@pytest.mark.parametrize(
    ("old", "new", "members"),
    [
        # lib-utils needs six, and api has lib-utils in its dev group; auth and core do not need it.
        (
            'name = "six"\nversion = "1.17.0"',
            'name = "six"\nversion = "1.17.1"',
            ["api", "lib-utils"],
        ),
        ('requires-python = ">=3.13"', 'requires-python = ">=3.14"', ALL),
        ("revision = 5", "revision = 6", []),
    ],
)
def test_a_lock_change_affects_the_members_whose_dependencies_changed(
    repo, capsys, old, new, members
):
    edit(repo / "uv.lock", old, new)
    commit(repo, {})
    code, out, err = uvaffected(capsys, "--base", "main", "--json")
    assert (code, err) == (0, "")
    found = json.loads(out)
    assert [member["name"] for member in found["members"]] == members
    assert found["unmatched"] == []


@pytest.mark.parametrize("before", [None, "version = ", "version = 2\n"])
def test_a_lock_that_cannot_be_read_at_the_merge_base_affects_every_member(repo, capsys, before):
    lock = (repo / "uv.lock").read_text()
    base = commit(repo, {"uv.lock": before}, "Before")
    commit(repo, {"uv.lock": lock})
    assert affected(capsys, base) == ALL


def test_a_lock_change_in_a_workspace_in_a_folder_of_the_repository(tmp_path, capsys, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo / "python")
    git(tmp_path, "init", "-q", "-b", "main", "repo")
    commit(repo, {})
    edit(repo / "python" / "uv.lock", 'version = "1.17.0"', 'version = "1.17.1"')
    commit(repo, {})
    monkeypatch.chdir(repo / "python")
    assert affected(capsys, "HEAD~1") == ["api", "lib-utils"]


def test_a_rule_for_the_lock_still_decides(repo, capsys):
    base = rules(repo, '[tool.uvaffected.paths]\n"uv.lock" = "all"\n')
    edit(repo / "uv.lock", "revision = 5", "revision = 6")
    commit(repo, {})
    assert affected(capsys, base) == ALL


@pytest.mark.parametrize(
    ("changed", "members"),
    [
        (["packages/core/tests/test_core.py"], ["core"]),
        (["packages/core/tests/data/sample.json"], ["core"]),
        (["packages/core/tests/test_core.py", "packages/core/src/module.py"], ALL),
        (["services/api/tests/test_api.py"], ["api"]),  # not auth, which needs api
        (["services/api/plugins/auth/tests/test_auth.py"], ["auth"]),
        (["packages/core/src/tests.py"], ALL),
    ],
)
def test_a_change_to_a_members_tests_leaves_out_its_dependents(repo, capsys, changed, members):
    touch(repo, *changed)
    assert affected(capsys) == members


@pytest.mark.parametrize(
    ("tests", "changed", "members"),
    [
        ("[]", "packages/core/tests/test_core.py", ALL),
        ('["**/test_*.py"]', "packages/core/src/test_core.py", ["core"]),
        ('["**/test_*.py"]', "packages/core/tests/helpers.py", ALL),
    ],
)
def test_the_tests_can_be_configured(repo, capsys, tests, changed, members):
    base = rules(repo, f"[tool.uvaffected]\ntests = {tests}\n")
    touch(repo, changed)
    assert affected(capsys, base) == members


def test_a_file_moved_between_members_affects_both(repo, capsys):
    git(repo, "mv", "services/api/plugins/auth/src/module.py", "packages/lib/src/moved.py")
    git(repo, "commit", "-q", "-m", "Move")
    # git would see a rename and name only the new path; the old one is in auth.
    assert git(repo, "diff", "--name-only", "main", "HEAD") == "packages/lib/src/moved.py\n"
    assert affected(capsys) == ["api", "auth", "lib-utils"]


def test_a_deleted_file_affects_its_member(repo, capsys):
    commit(repo, {"services/api/plugins/auth/src/module.py": None})
    assert affected(capsys) == ["auth"]


def test_packages_from_an_index_are_links_in_the_chain(repo, capsys):
    # auth needs bridge, a package from an index that needs lib-utils.
    auth = 'source = { virtual = "services/api/plugins/auth" }\n'
    edit(repo / "uv.lock", auth, auth + 'dependencies = [\n    { name = "bridge" },\n]\n')
    bridge = 'name = "bridge"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    lock = (
        repo / "uv.lock"
    ).read_text() + f'\n[[package]]\n{bridge}dependencies = [{{ name = "lib-utils" }}]\n'
    base = commit(repo, {"uv.lock": lock}, "Setup")
    touch(repo, "packages/lib/src/module.py")
    assert affected(capsys, base) == ["api", "auth", "lib-utils"]


def test_changes_since_the_merge_base_only(repo, capsys):
    commit(repo, {"services/api/plugins/auth/src/module.py": CHANGE})
    git(repo, "switch", "-q", "main")
    commit(repo, {"packages/core/src/module.py": CHANGE}, "Later on main")
    git(repo, "switch", "-q", "change")
    assert affected(capsys) == ["auth"]


def test_files_outside_every_member_affect_nothing_and_are_reported(repo, capsys):
    commit(repo, {"README.md": "# Changed\n", "packages/legacy/src/module.py": CHANGE})
    code, out, err = uvaffected(capsys, "--base", "main")
    assert (code, out) == (0, "")
    # packages/legacy matches the members glob, but also the exclude glob.
    assert err == (
        "uvaffected: no member or rule covers 2 changed files: README.md, "
        "packages/legacy/src/module.py\n"
    )


def test_many_unmatched_files_are_cut_short(repo, capsys):
    commit(repo, {f"docs/{n}.md": "" for n in range(7)})
    _, _, err = uvaffected(capsys, "--base", "main")
    assert err.endswith("docs/3.md, docs/4.md and 2 more\n")
    assert "docs/5.md" not in err


def test_no_change_is_an_empty_list(repo, capsys):
    assert uvaffected(capsys, "--base", "main") == (0, "", "")
    code, out, _ = uvaffected(capsys, "--base", "HEAD", "--json")
    assert code == 0
    assert json.loads(out)["members"] == []


def rules(repo, text):
    """Add `text` to the root pyproject.toml in a commit of its own, which is returned."""
    return commit(repo, {"pyproject.toml": (repo / "pyproject.toml").read_text() + text}, "Rules")


RULES = """
[tool.uvaffected.paths]
"scripts/**" = "all"
"proto/*.proto" = ["Lib_Utils"]
"docs/**" = []
"**/*.md" = []
".python-version" = []
"""


@pytest.mark.parametrize(
    ("changed", "members", "unmatched"),
    [
        ("scripts/release.sh", ALL, []),
        ("proto/user.proto", ["api", "lib-utils"], []),  # api has lib-utils in its dev group
        ("proto/nested/user.proto", [], ["proto/nested/user.proto"]),  # `*` stays in a folder
        ("docs/guide/index.html", [], []),
        ("packages/core/README.md", [], []),  # a rule decides instead of the member
        (".python-version", [], []),  # a default rule, replaced
        ("uv.toml", ALL, []),  # a default rule, kept
    ],
)
def test_rules_map_files_to_members(repo, capsys, changed, members, unmatched):
    base = rules(repo, RULES)
    touch(repo, changed)
    code, out, err = uvaffected(capsys, "--base", base, "--json")
    assert code == 0, err
    found = json.loads(out)
    assert [member["name"] for member in found["members"]] == members
    assert found["unmatched"] == unmatched


def test_rules_add_up(repo, capsys):
    base = rules(repo, '[tool.uvaffected.paths]\n"proto/**" = ["auth"]\n"**/*.proto" = ["core"]\n')
    commit(repo, {"proto/a.proto": "", "proto/b.txt": ""})
    assert affected(capsys, base) == ALL


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[tool.uvaffected.paths]\n"x" = ["web"]\n', 'paths] "x" names web, which is not a'),
        ('[tool.uvaffected.paths]\n"x" = "api"\n', 'paths] "x" must be "all" or a list'),
        ('[tool.uvaffected.paths]\n"x" = [1]\n', 'paths] "x" must be "all" or a list'),
        ("[tool.uvaffected]\npaths = 1\n", "[tool.uvaffected.paths] must be a table of globs"),
        ("[tool.uvaffected]\npath = {}\n", "[tool.uvaffected] has unknown settings: path"),
        ('[tool.uvaffected]\ntests = "tests/**"\n', "[tool.uvaffected] tests must be a list"),
    ],
)
def test_invalid_rules_are_refused(repo, capsys, text, message):
    rules(repo, text)
    code, out, err = uvaffected(capsys, "--base", "main")
    assert (code, out) == (2, "")
    assert message in err


def test_json_lists_members_with_their_folders(repo, capsys):
    base = git(repo, "rev-parse", "main").strip()
    commit(repo, {"services/api/src/module.py": CHANGE, "notes.txt": ""})
    code, out, err = uvaffected(capsys, "--base", "main", "--json")
    assert code == 0
    assert json.loads(out) == {
        "base": base,
        "members": [
            {"name": "api", "path": "services/api", "why": "services/api/src/module.py changed"},
            {"name": "auth", "path": "services/api/plugins/auth", "why": "depends on api"},
        ],
        "unmatched": ["notes.txt"],
    }
    assert err == "uvaffected: no member or rule covers 1 changed file: notes.txt\n"


def why(capsys, base="main"):
    code, out, err = uvaffected(capsys, "--base", base, "--why")
    assert code == 0, err
    return out.splitlines()


def test_why_names_the_change_or_the_member_each_member_depends_on(repo, capsys):
    commit(repo, {"packages/core/src/module.py": CHANGE, "packages/lib/src/module.py": CHANGE})
    assert why(capsys) == [
        "api: depends on core",
        "auth: depends on api",
        "core: packages/core/src/module.py changed",
        "lib-utils: packages/lib/src/module.py changed",
    ]
    commit(repo, {"packages/lib/src/module.py": "VALUE = 3\n"})
    assert why(capsys, "HEAD~1") == [
        "api: has lib-utils in a dependency group",
        "lib-utils: packages/lib/src/module.py changed",
    ]


def test_why_names_rules_tests_and_the_lock(repo, capsys):
    base = rules(repo, '[tool.uvaffected.paths]\n"proto/**" = ["Lib_Utils"]\n')
    edit(repo / "uv.lock", 'name = "six"\nversion = "1.17.0"', 'name = "six"\nversion = "1.17.1"')
    touch(repo, "proto/user.proto", "packages/core/tests/test_core.py")
    assert why(capsys, base) == [
        "api: its locked dependencies changed in uv.lock",
        "core: packages/core/tests/test_core.py changed, in its tests",
        'lib-utils: proto/user.proto matches "proto/**"',
    ]


def test_why_follows_packages_from_an_index_and_escapes_file_names(repo, capsys):
    auth = 'source = { virtual = "services/api/plugins/auth" }\n'
    edit(repo / "uv.lock", auth, auth + 'dependencies = [\n    { name = "bridge" },\n]\n')
    bridge = 'name = "bridge"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    lock = (
        repo / "uv.lock"
    ).read_text() + f'\n[[package]]\n{bridge}dependencies = [{{ name = "lib-utils" }}]\n'
    base = commit(repo, {"uv.lock": lock}, "Setup")
    commit(repo, {"packages/lib/src/a\n::error::b\x1b[31m.py": ""})
    assert why(capsys, base) == [
        "api: has lib-utils in a dependency group",
        "auth: depends on bridge, which depends on lib-utils",
        "lib-utils: packages/lib/src/a\\n::error::b\\x1b[31m.py changed",
    ]
    code, out, _ = uvaffected(capsys, "--base", base, "--json")
    assert code == 0
    assert "\x1b" not in out
    found = json.loads(out)["members"][-1]
    assert found["why"] == "packages/lib/src/a\n::error::b\x1b[31m.py changed"


def test_why_with_all(repo, capsys):
    code, out, _ = uvaffected(capsys, "--all", "--why")
    assert (code, out.splitlines()) == (0, [f"{name}: listed with --all" for name in ALL])


def test_all_lists_every_member_without_git(tmp_path, capsys, monkeypatch):
    shutil.copytree(FIXTURE, tmp_path / "workspace")
    monkeypatch.chdir(tmp_path / "workspace")
    assert uvaffected(capsys, "--all") == (0, "\n".join(ALL) + "\n", "")


def test_runs_from_a_folder_inside_the_workspace(repo, capsys, monkeypatch):
    commit(repo, {"packages/lib/src/module.py": CHANGE})
    monkeypatch.chdir(repo / "services" / "api" / "src")
    assert affected(capsys) == ["api", "lib-utils"]


def root_project(workspace):
    """Make the workspace root a project, which makes it a member too."""
    pyproject = workspace / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "monorepo"\nversion = "0.1.0"\n\n' + pyproject.read_text()
    )
    edit(workspace / "uv.lock", '    "lib-utils",\n', '    "lib-utils",\n    "monorepo",\n')
    lock = (workspace / "uv.lock").read_text()
    entry = '\n[[package]]\nname = "monorepo"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
    (workspace / "uv.lock").write_text(lock + entry)


@pytest.mark.parametrize(
    ("changed", "members"),
    [
        ("README.md", ["monorepo"]),
        ("tests/test_all.py", ["monorepo"]),  # the root project's own tests
        ("packages/legacy/src/module.py", ["monorepo"]),
        ("services/api/plugins/auth/src/module.py", ["auth"]),
        ("pyproject.toml", [*ALL, "monorepo"]),
        ("uv.lock", []),  # compared, not given to the root project
    ],
)
def test_a_root_project_holds_every_file_outside_the_other_members(repo, capsys, changed, members):
    root_project(repo)
    base = commit(repo, {}, "Root project")
    touch(repo, changed)
    assert affected(capsys, base) == members


def test_a_workspace_in_a_folder_of_the_repository(tmp_path, capsys, monkeypatch):
    repo, workspace = tmp_path / "repo", tmp_path / "repo" / "python"
    shutil.copytree(FIXTURE, workspace)
    root_project(workspace)
    rule = '\n[tool.uvaffected.paths]\n"../docs/**" = ["auth"]\n'
    write(workspace, {"pyproject.toml": (workspace / "pyproject.toml").read_text() + rule})
    git(tmp_path, "init", "-q", "-b", "main", "repo")
    git(repo, "config", "diff.relative", "true")
    files = ["python/packages/lib/src/module.py", "README.md", "docs/index.md"]
    commit(repo, dict.fromkeys(files, ""))
    commit(repo, dict.fromkeys(files, "# changed\n"))
    monkeypatch.chdir(workspace)
    code, out, err = uvaffected(capsys, "--base", "HEAD~1", "--json")
    assert code == 0, err
    found = json.loads(out)
    assert [member["name"] for member in found["members"]] == ["api", "auth", "lib-utils"]
    # The root project holds what is in the workspace's folder, not the rest of the repository.
    assert found["unmatched"] == ["../README.md"]


def test_github_matrix_writes_the_outputs(repo, capsys, tmp_path, monkeypatch):
    output = tmp_path / "github_output"
    output.write_text("earlier=1\n")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    commit(repo, {"services/api/src/module.py": CHANGE})
    code, out, err = uvaffected(capsys, "--base", "main", "--github-matrix")
    assert (code, out, err) == (0, "api\nauth\n", "")
    matrix = {"include": [{"member": name, "path": FOLDERS[name]} for name in ("api", "auth")]}
    assert output.read_text().splitlines() == [
        "earlier=1",
        'members=["api", "auth"]',
        f"matrix={json.dumps(matrix)}",
        "count=2",
    ]


def test_github_matrix_with_no_member(repo, capsys, tmp_path, monkeypatch):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert uvaffected(capsys, "--base", "main", "--github-matrix") == (0, "", "")
    assert output.read_text() == 'members=[]\nmatrix={"include": []}\ncount=0\n'


def test_github_matrix_needs_github_output(repo, capsys):
    code, out, err = uvaffected(capsys, "--base", "main", "--github-matrix")
    assert (code, out) == (2, "")
    assert "GITHUB_OUTPUT" in err


def test_control_characters_in_names_reach_neither_the_outputs_nor_the_terminal(
    repo, capsys, tmp_path, monkeypatch
):
    folder = "packages/x\ncount=99\n::error::y\x1b[2J"
    toml_folder = folder.replace("\n", "\\n").replace("\x1b", "\\u001b")
    edit(repo / "uv.lock", '    "core",\n', '    "core",\n    "evil",\n')
    lock = (repo / "uv.lock").read_text()
    lock += f'\n[[package]]\nname = "evil"\nversion = "0.1.0"\nsource = {{ virtual = "{toml_folder}" }}\n'
    write(repo, {"uv.lock": lock})
    base = commit(repo, {f"{folder}/pyproject.toml": '[project]\nname = "evil"\n'}, "Setup")
    commit(repo, {f"{folder}/src/a.py": "", "docs/a\n::error::b\x1b[31m.md": ""})
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    code, out, err = uvaffected(capsys, "--base", base, "--github-matrix")
    assert (code, out) == (0, "evil\n"), err
    lines = output.read_text().splitlines()
    assert [line.split("=", 1)[0] for line in lines] == ["members", "matrix", "count"]
    matrix = json.loads(lines[1].split("=", 1)[1])
    assert matrix == {"include": [{"member": "evil", "path": folder}]}
    assert "\x1b" not in output.read_text()
    assert err == (
        "uvaffected: no member or rule covers 1 changed file: docs/a\\n::error::b\\x1b[31m.md\n"
    )


def test_base_refs_that_look_like_options_are_refused(repo, capsys):
    for base in ("--output=/tmp/x", "-p", ""):
        code, out, err = uvaffected(capsys, f"--base={base}")
        assert (code, out) == (2, "")
        assert f"refusing --base {base!r}: give a commit or a branch" in err


def test_a_base_that_is_not_a_commit(repo, capsys):
    code, _, err = uvaffected(capsys, "--base", "origin/main")
    assert code == 2
    assert err == "uvaffected: origin/main is not a commit in this repository\n"


@pytest.mark.parametrize(
    ("clone", "message"),
    [
        ([], "origin/main is not a commit in this repository"),
        (["--no-single-branch"], "origin/main and HEAD have no commit in common"),
    ],
)
def test_a_shallow_clone_says_how_to_get_the_history(repo, capsys, monkeypatch, clone, message):
    commit(repo, {"services/api/src/module.py": CHANGE})
    shallow = repo.parent / "shallow"
    git(repo.parent, "clone", "-q", "--depth", "1", *clone, repo.as_uri(), str(shallow))
    monkeypatch.chdir(shallow)
    code, _, err = uvaffected(capsys, "--base", "origin/main")
    assert code == 2
    assert err == (
        f"uvaffected: {message}; this clone is shallow, so it may not have that history: fetch "
        "it, for example with `fetch-depth: 0` in actions/checkout\n"
    )


def test_outside_a_git_repository(tmp_path, capsys, monkeypatch):
    shutil.copytree(FIXTURE, tmp_path / "workspace")
    monkeypatch.chdir(tmp_path / "workspace")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    code, _, err = uvaffected(capsys, "--base", "main")
    assert code == 2
    assert "not a git repository" in err


def test_git_from_a_relative_path_entry_is_never_run(repo, capsys, monkeypatch):
    planted = repo / "bin"
    write(planted, {"git": "#!/bin/sh\ntouch planted-git-ran\n"})
    (planted / "git").chmod(0o755)
    monkeypatch.setenv("PATH", "bin")
    code, _, err = uvaffected(capsys, "--base", "main")
    assert (code, err) == (2, "uvaffected: git was not found on PATH\n")
    assert not (repo / "planted-git-ran").exists()


def test_no_workspace(tmp_path, capsys, monkeypatch):
    write(tmp_path, {"pyproject.toml": '[project]\nname = "single"\n'})
    monkeypatch.chdir(tmp_path)
    code, _, err = uvaffected(capsys, "--all")
    assert code == 2
    assert "found no pyproject.toml with [tool.uv.workspace]" in err


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"packages/new/pyproject.toml": '[project]\nname = "new"\n'}, "members (new); run"),
        ({"services/api/plugins/auth/pyproject.toml": None}, "members (auth); run"),
        ({"packages/lib/pyproject.toml": '[project]\nname = "lib"\n'}, "(lib, lib-utils); run"),
        ({"uv.lock": None}, "the workspace has no uv.lock; run `uv lock`"),
        ({"uv.lock": "version = 2\n"}, "uv.lock has version 2, which uvaffected cannot read"),
        ({"uv.lock": "version = "}, "uv.lock is not valid TOML"),
        ({"packages/new/pyproject.toml": "[tool.uv]\n"}, "new/pyproject.toml has no valid project"),
        (
            {"packages/new/pyproject.toml": '[project]\nname = "a\\nb"\n'},
            "new/pyproject.toml has no",
        ),
        (
            {"packages/new/pyproject.toml": '[project]\nname = "a\\u001b[31m"\n'},
            "new/pyproject.toml has no",
        ),
        ({"packages/new/pyproject.toml": '[project]\nname = "core"\n'}, "named core: packages/c"),
    ],
)
def test_a_lock_or_member_that_does_not_fit_is_refused(repo, capsys, files, message):
    write(repo, files)
    code, out, err = uvaffected(capsys, "--all")
    assert (code, out) == (2, "")
    assert message in err


def test_folders_without_a_project_and_unmanaged_projects_are_not_members(repo, capsys):
    tool = '[project]\nname = "tool"\n\n[tool.uv]\nmanaged = false\n'
    write(repo, {"packages/notes/README.md": "", "packages/tool/pyproject.toml": tool})
    assert uvaffected(capsys, "--all")[1].split() == ALL


def test_star_in_an_exclude_glob_also_matches_folders_below(repo, capsys):
    # As in uv, where packages/legacy* also excludes packages/legacy/plugin.
    edit(repo / "pyproject.toml", '"packages/*"', '"packages/**"')
    write(repo, {"packages/legacy/plugin/pyproject.toml": '[project]\nname = "plugin"\n'})
    assert uvaffected(capsys, "--all")[1].split() == ALL


def test_a_member_behind_a_symbolic_link_is_refused(repo, capsys):
    write(repo, {"elsewhere/pyproject.toml": '[project]\nname = "linked"\n'})
    (repo / "packages" / "linked").symlink_to(repo / "elsewhere")
    code, _, err = uvaffected(capsys, "--all")
    assert code == 2
    assert "workspace member packages/linked is a symbolic link or inside one" in err


def test_version_comes_from_the_installed_package(capsys):
    code, out, _ = uvaffected(capsys, "--version")
    assert (code, out) == (0, version("isumitjha-uvaffected") + "\n")


def test_base_or_all_is_required(capsys):
    code, _, err = uvaffected(capsys)
    assert code == 2
    assert "one of the arguments --base --all is required" in err


# `run`


SCRIPT = 'import os, pathlib; pathlib.Path("ran").write_text(os.getcwd())'


def test_run_runs_the_command_in_each_affected_member(repo, capsys):
    commit(repo, {"packages/lib/src/module.py": CHANGE})
    code, out, err = uvaffected(capsys, "run", "--base", "main", "--", sys.executable, "-c", SCRIPT)
    assert (code, out) == (0, "")
    ran = sorted(path.parent.relative_to(repo).as_posix() for path in repo.rglob("ran"))
    assert ran == ["packages/lib", "services/api"]
    assert os.path.samefile((repo / "packages/lib/ran").read_text(), repo / "packages/lib")
    command = shlex.join([sys.executable, "-c", SCRIPT])
    assert err.splitlines()[0] == f"uvaffected: api: {command} in services/api"
    assert err.splitlines()[-1] == "uvaffected: the command succeeded in 2 members"


def test_run_goes_on_after_a_failure_and_exits_1(repo, capsys):
    commit(repo, {"packages/core/src/module.py": CHANGE})
    script = 'import pathlib, sys; pathlib.Path("ran").touch(); sys.exit(pathlib.Path.cwd().name == "lib")'
    code, _, err = uvaffected(capsys, "run", "--base", "main", "--", sys.executable, "-c", script)
    assert code == 1
    assert len(list(repo.rglob("ran"))) == 4
    assert err.splitlines()[-1] == "uvaffected: the command failed in lib-utils (exit status 1)"


def test_run_gives_the_command_no_input(repo):
    script = 'import pathlib, sys; pathlib.Path("input").write_text(sys.stdin.read())'
    command = [sys.executable, "-m", "uvaffected.cli", "run", "--all", "--", sys.executable, "-c"]
    result = subprocess.run(
        [*command, script], input="typed", capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert [path.read_text() for path in sorted(repo.rglob("input"))] == ["", "", "", ""]


def test_run_with_no_member_runs_nothing(repo, capsys):
    code, _, err = uvaffected(capsys, "run", "--base", "main", "--", sys.executable, "-c", "1/0")
    assert (code, err) == (0, "uvaffected: no member is affected, so there is nothing to run\n")


def test_run_stops_a_command_that_takes_too_long_with_what_it_started(repo, capsys, tmp_path):
    commit(repo, {"services/api/plugins/auth/src/module.py": CHANGE})
    pid_file = tmp_path / "pid"
    script = (
        "import subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); time.sleep(60)"
    )
    started = time.monotonic()
    code, _, err = uvaffected(
        capsys, "run", "--base", "main", "--timeout", "2", "--", sys.executable, "-c", script
    )
    assert time.monotonic() - started < 30
    assert code == 1
    assert (
        err.splitlines()[-1] == "uvaffected: the command failed in auth (timed out after 2 seconds)"
    )
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the command's own child process is still running")


def test_run_finds_programs_only_in_absolute_path_entries(repo, capsys, monkeypatch):
    write(repo, {"bin/planted-tool": "#!/bin/sh\ntouch planted\n"})
    (repo / "bin" / "planted-tool").chmod(0o755)
    monkeypatch.setenv("PATH", f"bin{os.pathsep}{Path(GIT).parent}")
    code, _, err = uvaffected(capsys, "run", "--all", "--", "planted-tool")
    assert (code, err) == (2, "uvaffected: planted-tool was not found on PATH\n")
    assert not list(repo.rglob("planted"))


def test_run_runs_a_path_relative_to_each_member(repo, capsys):
    for folder in FOLDERS.values():
        write(repo / folder, {"check.sh": "#!/bin/sh\ntouch ran\n"})
        (repo / folder / "check.sh").chmod(0o755)
    (repo / "packages/core/check.sh").unlink()
    code, _, err = uvaffected(capsys, "run", "--all", "--", "./check.sh")
    assert code == 1
    assert len(list(repo.rglob("ran"))) == 3
    assert "core (could not start: No such file or directory)" in err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["run", "--all"], "give the command to run after --"),
        (["run", "--all", "--"], "give the command to run after --"),
        (["run", "--all", "pytest"], "unrecognized arguments: pytest"),
        (["run", "--all", "--timeout", "0", "--", "pytest"], "expected a number of seconds"),
        (["run", "--", "pytest"], "one of the arguments --base --all is required"),
    ],
)
def test_run_usage_errors(repo, capsys, args, message):
    code, _, err = uvaffected(capsys, *args)
    assert code == 2
    assert message in err


# `hash`


def lock_hash(capsys, member):
    code, out, err = uvaffected(capsys, "hash", member)
    assert code == 0, err
    assert re.fullmatch(r"[0-9a-f]{64}\n", out)
    return out.strip()


def test_hash_is_stable_and_differs_between_members(repo, capsys):
    hashes = {name: lock_hash(capsys, name) for name in ALL}
    assert len(set(hashes.values())) == 4
    assert lock_hash(capsys, "Lib_Utils") == hashes["lib-utils"]
    assert {name: lock_hash(capsys, name) for name in ALL} == hashes


def test_hash_changes_only_for_members_that_need_the_changed_package(repo, capsys):
    before = {name: lock_hash(capsys, name) for name in ALL}
    edit(repo / "uv.lock", 'name = "six"\nversion = "1.17.0"', 'name = "six"\nversion = "1.17.1"')
    after = {name: lock_hash(capsys, name) for name in ALL}
    # lib-utils needs six, and api has lib-utils in its dev group. auth needs api, but not api's
    # dev group, and core needs nothing.
    changed = sorted(name for name in ALL if before[name] != after[name])
    assert changed == ["api", "lib-utils"]


def test_hash_ignores_sections_that_do_not_resolve_the_member(repo, capsys):
    before = lock_hash(capsys, "core")
    edit(repo / "uv.lock", "revision = 5", "revision = 6")
    assert lock_hash(capsys, "core") == before
    edit(repo / "uv.lock", 'requires-python = ">=3.13"', 'requires-python = ">=3.14"')
    assert lock_hash(capsys, "core") != before


def test_hash_of_an_unknown_member(repo, capsys):
    code, out, err = uvaffected(capsys, "hash", "legacy")
    assert (code, out, err) == (2, "", "uvaffected: legacy is not a member of the workspace\n")
