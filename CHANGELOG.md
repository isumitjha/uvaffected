# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `--why` prints next to each member why it is affected: a file that changed in it, in its tests or not, a rule and the file it matched, a change to its locked dependencies, or the member or package it depends on. `--json` gives the same reason as `why` for each member.

### Changed

- A change to a member's tests affects that member, not the members that depend on it. The tests are the files that match the globs in `tests` in `[tool.uvaffected]`, relative to each member's folder: `tests/**` by default, and `tests = []` turns it off.
- A change to `uv.lock` affects only the members whose locked dependencies changed: those whose own entry, or the entry of a package they need, differs from the lockfile at the merge base. A lockfile that only uv rewrote affects no member. When `requires-python` changed, or the lockfile at the merge base cannot be read, every member is still affected, and a rule for `uv.lock` still decides instead.

## [0.1.0]

### Added

- `uvaffected --base REF` lists the members of a uv workspace that the changes since HEAD's merge base with `REF` touch, plus every member that depends on them through dependencies or extras in `uv.lock`, directly or through other packages. A member with an affected member in a dependency group is affected too, but not its own dependents. `--all` lists every member.
- Members are found as uv finds them, from the `members` and `exclude` globs of `[tool.uv.workspace]` and the root project; `uv.lock` must list exactly those members, in their folders. Each changed file belongs to the innermost member whose folder holds it, and a moved file counts at both paths.
- `[tool.uvaffected.paths]` maps globs to `"all"`, to a list of members, or to none. Changes to `pyproject.toml`, `uv.toml`, `uv.lock` and `.python-version` at the workspace root affect every member unless a rule says otherwise. Other files outside every member are listed on stderr.
- Output as a list of names, `--json` with each member's folder and the unmatched files, or `--github-matrix`, which writes the outputs `members`, `matrix` and `count` to `GITHUB_OUTPUT`.
- `uvaffected run -- COMMAND` runs a command in each affected member's folder, without a shell, stopping it with everything it started after `--timeout` seconds. `uvaffected hash MEMBER` prints a hash of the member's locked dependencies, for cache keys.
- A composite GitHub Action that compares with the pull request's or merge group's base commit, or the commit before a push, lists every member when there is none, and sets the same outputs. It needs only `contents: read` and installs nothing.
- git runs only from absolute `PATH` entries, with argument lists and timeouts; a `--base` that starts with `-` is refused, and a shallow clone that lacks the history is named as the cause. Exit codes: 0 on success, also with no member affected; 1 when `run`'s command fails; 2 on errors.
