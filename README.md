# uvaffected

[![CI](https://github.com/isumitjha/uvaffected/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/uvaffected/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

In a [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/), many packages share one repository and one `uv.lock`, and CI cannot tell which of them a pull request touches, so most workspaces run every member's tests on every change. uv has no command for it: [uv#6356](https://github.com/astral-sh/uv/issues/6356) has asked for one since August 2024 and is labelled "needs-design", and its comments are home-made scripts built on `git diff` and `uv tree --invert`. Build systems such as Pants, Bazel and Nx answer the question, if you adopt them.

`uvaffected` answers it for a plain uv workspace. It reads the workspace members and `uv.lock`, maps the files that changed to the members that hold them, adds every member that depends on those, and prints the list, JSON or a GitHub Actions matrix. It can run a command in each affected member, and print a hash of one member's locked dependencies for cache keys. It needs Python 3.13 and git, not uv.

## Install

Requires Python 3.13+ and git 2.28+, on macOS or Linux.

```sh
uv tool install git+https://github.com/isumitjha/uvaffected
```

## Usage

Take a workspace where `api` depends on `lib-utils`, which depends on `core`:

```console
$ git diff --name-only origin/main...HEAD
README.md
packages/lib/src/lib_utils/text.py
$ uvaffected --base origin/main
uvaffected: no member or rule covers 1 changed file: README.md
api
lib-utils
```

The change is what `git diff origin/main...HEAD` shows: everything since HEAD's merge base with `--base`, as in a pull request. The members are printed one per line, sorted by name; a change that touches no member prints nothing and still exits 0. Messages go to stderr, so the list can feed a script. `--all` lists every member, for runs with nothing to compare with.

`--why` says why each member is in the list: a file that changed in it, a rule and the file it matched, a change to its locked dependencies, or the member it depends on:

```console
$ uvaffected --base origin/main --why
uvaffected: no member or rule covers 1 changed file: README.md
api: depends on lib-utils
lib-utils: packages/lib/src/lib_utils/text.py changed
```

`--json` adds each member's folder and the same reason, and the files that no member or rule covers:

```console
$ uvaffected --base origin/main --json
{
  "base": "4be27d90c6e1d5a0e4c3f8b2a7d61e9f03b5c2a1",
  "members": [
    {
      "name": "api",
      "path": "services/api",
      "why": "depends on lib-utils"
    },
    {
      "name": "lib-utils",
      "path": "packages/lib",
      "why": "packages/lib/src/lib_utils/text.py changed"
    }
  ],
  "unmatched": [
    "README.md"
  ]
}
```

`uvaffected run` runs a command in the folder of each affected member, one after another. It goes on after a failure, and exits 1 if the command failed in any member:

```console
$ uvaffected run --base origin/main -- uv run --locked pytest -q
uvaffected: api: uv run --locked pytest -q in services/api
........                                                                 [100%]
8 passed in 0.41s
uvaffected: lib-utils: uv run --locked pytest -q in packages/lib
.....                                                                    [100%]
5 passed in 0.12s
uvaffected: the command succeeded in 2 members
```

| Exit code | Meaning |
| --------- | ------- |
| 0 | The members were listed, also when there are none; `run`: the command succeeded in every affected member; `hash`: the hash was printed |
| 1 | `run`: the command failed, timed out or could not start in at least one member |
| 2 | Invalid options; no workspace; a member, `uv.lock` or `[tool.uvaffected]` that is invalid or does not match; a `--base` that is not a commit or shares no history with HEAD; git failed; or an unexpected error |

## GitHub Actions

One job lists the affected members, and a matrix job tests each of them:

```yaml
name: Tests

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read

jobs:
  affected:
    runs-on: ubuntu-latest
    outputs:
      matrix: ${{ steps.uvaffected.outputs.matrix }}
      count: ${{ steps.uvaffected.outputs.count }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - id: uvaffected
        uses: isumitjha/uvaffected@<commit-sha> # v0.1.0

  test:
    needs: affected
    if: needs.affected.outputs.count != '0'
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.affected.outputs.matrix) }}
    name: test (${{ matrix.member }})
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d # v10.4.0
      - run: uv run --locked pytest
        working-directory: ${{ matrix.path }}
```

Replace `<commit-sha>` with the full commit SHA of the release you reviewed, as for any third-party action: a tag can be moved to other code, a commit cannot.

- `fetch-depth: 0` fetches the history that the comparison needs. In a shallow clone the base commit or the merge base is missing, and the step stops with exit code 2 and says so.
- The `if:` skips the test job when no member is affected: GitHub does not accept a matrix without entries.
- Matrix job names change with the members, so they make poor required checks. Require a last job instead that `needs: test`, runs with `if: always()`, and fails unless `needs.test.result` is `success` or `skipped`.
- Linux and macOS runners are supported. The action runs with Python 3.13 or later from `PATH` or from the runner's tool cache, which has it on GitHub-hosted runners. It installs nothing and needs only `contents: read`.

### Inputs

| Input | Default | Meaning |
| ----- | ------- | ------- |
| `base` | the pull request's base commit, the merge group's base commit, or the commit before the push | Commit or branch to compare HEAD with, such as `origin/main`. When there is none, as on the first push of a branch or on `schedule` and `workflow_dispatch`, every member is listed |
| `working-directory` | `.` | The workspace's root folder, or a folder inside it |

### Outputs

| Output | Meaning |
| ------ | ------- |
| `members` | JSON array of the affected members' names, such as `["api", "lib-utils"]` |
| `matrix` | JSON for `strategy.matrix` through `fromJSON`: `{"include": [{"member": "api", "path": "services/api"}, ...]}` |
| `count` | Number of affected members |

Outside the action, `uvaffected --base <ref> --github-matrix` writes the same outputs to the file that `GITHUB_OUTPUT` names.

## Files outside the members

A change to one of these files at the workspace root affects every member, because they hold settings that all members share:

| File | Holds |
| ---- | ----- |
| `pyproject.toml` | The workspace members, `[tool.uv]` settings, and the root project if there is one |
| `uv.toml` | uv settings |
| `.python-version` | The default Python version |

A change to `uv.lock` affects the members whose locked dependencies changed: those whose own entry, or the entry of a package they need, differs from the lockfile at the merge base, exactly as `uvaffected hash` would show. A new version of a package that only `api` needs affects `api` alone, and a lockfile that uv only rewrote, such as for a new `revision`, affects no member. When `requires-python` changed, or the lockfile at the merge base cannot be read, every member is affected.

Any other file outside every member, such as `README.md`, `.github/workflows/ci.yml` or a shared `scripts/` folder, affects no member, and is listed on stderr and in `--json`. Rules in the root `pyproject.toml` say what such files affect:

```toml
[tool.uvaffected.paths]
"scripts/**" = "all"
"proto/*.proto" = ["api", "worker"]
"docs/**" = []
"**/*.md" = []
```

- Each key is a glob relative to the workspace root, matched against the whole path, case-sensitively: `*` matches within one folder and `**` any number of folders.
- Each value is `"all"`, or a list of member names; `[]` affects nothing. The members that depend on the listed ones are affected too.
- A file that matches a rule affects what its rules say instead of the member it is in, so `"**/*.md" = []` keeps documentation changes from starting any tests. A file that matches several rules affects what all of them say.
- The three files above are rules too. Repeat one of their names to change it, such as `".python-version" = []`. A rule for `uv.lock`, such as `"uv.lock" = "all"`, replaces the comparison of the lockfiles.
- For a workspace in a folder of the repository, paths outside the workspace root start with `../`: `"../shared/**" = "all"`.

## Changes to tests

A change to a member's tests affects that member, but not the members that depend on it: they do not install its tests. The tests are the files that match a glob in `tests`, relative to each member's folder; the default is `tests/**`:

```toml
[tool.uvaffected]
tests = ["tests/**", "**/test_*.py", "**/conftest.py"]
```

`tests = []` turns this off. A file that a rule covers follows the rule, also in a member's tests. Test helpers that other members import belong outside these globs, such as in the member's package.

## Cache keys

`uvaffected hash` prints a hash of what `uv.lock` holds for one member: its own entry, the entries of the packages it needs through its dependencies, extras and dependency groups, and those of the packages they need through their dependencies and extras, and so on. It changes when any of those entries change, and not when `uv.lock` changes for other members only. Use it for cache keys that should follow one member's dependencies, such as a cached virtual environment or a Docker image layer built with `uv sync --package`:

```console
$ uvaffected hash api
1d3e0f0c8f5b2a7e9c4d6b1a0f3e5c7d9b2a4c6e8f0a1b3c5d7e9f1a3b5c7d9e
```

In a job where uvaffected is installed:

```yaml
      - id: deps
        run: echo "hash=$(uvaffected hash api)" >> "$GITHUB_OUTPUT"
      - uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: .venv
          key: venv-api-${{ runner.os }}-${{ steps.deps.outputs.hash }}
```

The hash covers every extra and dependency group of the member, so it also changes for updates that an image built with `--no-dev` would not need. It never stays the same for one that it would need.

## How it works

1. **The workspace.** From the current folder up, the first `pyproject.toml` with a `[tool.uv.workspace]` table is the workspace root.
2. **The members**, found as uv finds them: the root project, if the root `pyproject.toml` has a `[project]` table, and each folder that a `members` glob matches, that has a `pyproject.toml` and that no `exclude` glob matches, unless it sets `tool.uv.managed = false`. As in uv, `*` in an `exclude` glob also matches `/`. Names are normalized, so `Lib_Utils` is `lib-utils`.
3. **The lockfile.** `uv.lock` must list exactly these members, each in its folder. If it does not, as after adding a member without running `uv lock`, uvaffected stops with exit code 2 rather than guess the dependencies.
4. **The changed files**: `git diff --name-only --no-renames` between HEAD and its merge base with `--base`. Only committed changes count, not the working tree or the index. A moved file counts at its old and its new path, so a file moved from one member to another affects both.
5. **Each file** goes to the rules that match it; `uv.lock` otherwise to the members whose locked dependencies changed; any other file to the member whose folder holds it, the innermost one where members are nested, as they are inside a root project, and is one of its tests if it matches `tests`; otherwise it is unmatched.
6. **The dependents**, from `uv.lock`: every member that needs an affected member through its dependencies or extras is affected, then the members that need those, and so on. Packages from an index count as links in that chain too. A dependency group belongs to its own member: a member that has `lib-utils` in its `dev` group is affected by a change to `lib-utils`, because its tests use it, but the members that depend on that member are not. Neither are those of a member whose tests alone changed, nor those of a member that a change to `uv.lock` affects: the comparison of the lockfiles already found each member whose own locked dependencies changed.

## Safety

- **Read-only.** uvaffected reads `pyproject.toml` files, `uv.lock` and the git history, and writes nothing but the `GITHUB_OUTPUT` file with `--github-matrix`. Only `run` starts a program, the one you give it.
- **git.** It runs git from an absolute `PATH` entry only, never from a relative one such as `.`, which would run a file from the repository, with a fixed argument list, no shell and a timeout of 60 seconds. A `--base` that starts with `-` is refused, so it cannot be read as an option, and it is resolved to a commit before anything else uses it.
- **run.** A command name is looked up in absolute `PATH` entries only; a path such as `./check.sh` is run as given, from each member's folder. There is no shell, and the command reads no input. Each member's command runs in a process group of its own. After `--timeout` seconds (default 3600), or on Ctrl-C, it is stopped with everything it started.
- **Links.** A member that is a symbolic link, or inside one, is refused: changed files are matched to members by their path in git, which a link would hide. `**` in a `members` glob does not follow links to folders.
- **Output.** The GitHub outputs are one line of JSON each, where line breaks in folder names are escaped, so a crafted folder name cannot add or change an output. File names on stderr and in `--why` are printed with control characters escaped, so they cannot start a line with a workflow command or send escape sequences to a terminal. Member names must be valid project names.
- **The action.** Its input reaches the script only as an environment variable, never as text in it, and is passed as `--base=<value>`. It installs nothing and uses no token.

## Limits

- uvaffected sees the dependencies declared in `uv.lock`, not imports. A member that imports another without declaring it, or tests that read files from another member's folder, need a rule.
- A dependency through an extra counts, even if no member installs that extra.
- The root project, when there is one, holds every file outside the other members, and `run` runs the command for it at the workspace root, where pytest also collects the other members' tests unless `testpaths` says otherwise.
- A path dependency outside the workspace, such as `{ path = "../shared" }`, is not a member: its changes are unmatched unless a rule covers them.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

The tests run offline. They build real git repositories around a workspace of four members locked by uv: a library, a member that depends on it, one that also has that member in a dependency group, and one in the third one's folder that needs it through an extra. They also run the action's script with bash against a stand-in runner environment. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
