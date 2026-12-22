"""Tell CI which members of a uv workspace a change touches.

The members are the folders that the workspace's `members` globs find and its `exclude` globs do
not, and uv.lock says which of them depend on which. A file that changed since the merge base with
`--base` belongs to the member whose folder holds it, unless a rule in `[tool.uvaffected.paths]`
says which members it affects. Every member that depends on an affected member, directly or
through others, is affected too.
"""

import argparse
import contextlib
import dataclasses
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tomllib
import traceback
from collections import defaultdict
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from typing import Any

GIT_TIMEOUT = 60  # seconds
RUN_TIMEOUT = 3600  # seconds, for the command in each member
# Changes to these files at the workspace root affect every member: they hold settings that all
# members share. A change to uv.lock affects the members whose locked dependencies it changes.
# `[tool.uvaffected.paths]` can map any of them differently.
DEFAULT_RULES: dict[str, Any] = {
    "pyproject.toml": "all",
    "uv.toml": "all",
    ".python-version": "all",
}
# A member's tests, relative to its folder: the members that depend on it do not install them.
DEFAULT_TESTS = ["tests/**"]
NAME = re.compile(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?", re.IGNORECASE)  # a valid project name
SHOWN = 5  # unmatched files named on stderr

type Toml = dict[str, Any]


class Failure(Exception):
    """Stops the command with exit status 2."""


@dataclass
class Workspace:
    root: Path
    members: dict[str, str]  # normalized name: folder relative to the root, "." for the root
    rules: dict[str, Any]  # glob: "all", or a list of member names
    tests: list[str]  # globs relative to each member's folder
    lock: Toml


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def printable(text: str) -> str:
    """`text` with control characters escaped: a file name with a line break cannot start a log line
    of its own, which GitHub Actions would read as a workflow command, and no name can send escape
    sequences to a terminal."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def strings(value: object, message: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Failure(message)
    return value


def read_toml(path: Path) -> Toml:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise Failure(f"{path} is not valid TOML: {exc}") from exc


def find_root(start: Path) -> tuple[Path, Toml]:
    """The nearest folder from `start` up whose pyproject.toml has [tool.uv.workspace]."""
    for folder in (start, *start.parents):
        path = folder / "pyproject.toml"
        if path.is_file():
            pyproject = read_toml(path)
            if "workspace" in pyproject.get("tool", {}).get("uv", {}):
                return folder, pyproject
    raise Failure("found no pyproject.toml with [tool.uv.workspace] in this folder or above it")


def discover(root: Path, pyproject: Toml) -> dict[str, str]:
    """The workspace members as uv finds them: the root if it has a [project] table, and each folder
    that a `members` glob matches and no `exclude` glob does, that has a pyproject.toml and does not
    set `tool.uv.managed = false`."""
    workspace = pyproject["tool"]["uv"]["workspace"]
    patterns = strings(workspace.get("members", []), "tool.uv.workspace.members must be a list")
    excludes = strings(workspace.get("exclude", []), "tool.uv.workspace.exclude must be a list")
    folders = ["."] if "project" in pyproject else []
    real_root = root.resolve()
    for pattern in patterns:
        try:
            matches = sorted(root.glob(pattern))
        except (ValueError, NotImplementedError) as exc:
            raise Failure(f"workspace member glob {pattern!r} is not valid: {exc}") from exc
        for match in matches:
            folder = match.relative_to(root).as_posix()
            # As in uv, `*` in an exclude glob also matches `/`.
            if any(fnmatch.fnmatchcase(folder, exclude) for exclude in excludes):
                continue
            if not (match / "pyproject.toml").is_file():
                continue
            # Changed files are matched to members by their path in git, which a link hides.
            if match.resolve() != Path(os.path.normpath(real_root / folder)):
                raise Failure(f"workspace member {folder} is a symbolic link or inside one")
            folders.append(folder)
    members: dict[str, str] = {}
    for folder in dict.fromkeys(folders):
        path = root / folder / "pyproject.toml"
        project = pyproject if folder == "." else read_toml(path)
        if project.get("tool", {}).get("uv", {}).get("managed") is False:
            continue
        name = project.get("project", {}).get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise Failure(f"{path} has no valid project name")
        if (name := normalize(name)) in members:
            raise Failure(f"two workspace members are named {name}: {members[name]} and {folder}")
        members[name] = folder
    return members


def read_lock(root: Path, members: dict[str, str]) -> Toml:
    """uv.lock, once it is known to list exactly these members, in these folders."""
    path = root / "uv.lock"
    if not path.is_file():
        raise Failure("the workspace has no uv.lock; run `uv lock`")
    lock = read_toml(path)
    if lock.get("version") != 1:
        raise Failure(f"uv.lock has version {lock.get('version')!r}, which uvaffected cannot read")
    locked = {
        (normalize(package["name"]), posixpath.normpath(source[kind]))
        for package in lock.get("package", [])
        for source in [package.get("source", {})]
        for kind in ("editable", "virtual", "directory")
        if kind in source
    }
    stale = {name for name, folder in members.items() if (name, folder) not in locked}
    stale |= set(map(normalize, lock.get("manifest", {}).get("members", []))) - members.keys()
    if stale:
        names = ", ".join(sorted(stale))
        raise Failure(f"uv.lock does not match the workspace members ({names}); run `uv lock`")
    return lock


def read_settings(pyproject: Toml, members: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    """The rules for paths, and the globs for each member's tests."""
    settings = pyproject.get("tool", {}).get("uvaffected", {})
    if unknown := sorted(set(settings) - {"paths", "tests"}):
        raise Failure(f"[tool.uvaffected] has unknown settings: {', '.join(unknown)}")
    paths = settings.get("paths", {})
    if not isinstance(paths, dict):
        raise Failure("[tool.uvaffected.paths] must be a table of globs")
    rules = DEFAULT_RULES | paths
    for pattern, targets in rules.items():
        if targets == "all":
            continue
        where = f'[tool.uvaffected.paths] "{pattern}"'
        names = [normalize(t) for t in strings(targets, f'{where} must be "all" or a list')]
        if unknown := [name for name in names if name not in members]:
            raise Failure(f"{where} names {', '.join(unknown)}, which is not a workspace member")
        rules[pattern] = names
    tests = strings(settings.get("tests", DEFAULT_TESTS), "[tool.uvaffected] tests must be a list")
    return rules, tests


def load(start: Path) -> Workspace:
    root, pyproject = find_root(start)
    members = discover(root, pyproject)
    rules, tests = read_settings(pyproject, members)
    return Workspace(root, members, rules, tests, read_lock(root, members))


def find(program: str) -> str | None:
    # Only absolute PATH entries: a relative one such as "." would run a program from the
    # repository being checked.
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return shutil.which(program, path=os.pathsep.join(filter(os.path.isabs, entries)))


def git(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> bytes:
    executable = find("git")
    if not executable:
        raise Failure("git was not found on PATH")
    try:
        result = subprocess.run(
            [executable, *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise Failure(f"git {args[0]} did not finish within {GIT_TIMEOUT} seconds") from exc
    if result.returncode not in ok:
        message = result.stderr.decode(errors="replace").strip()
        raise Failure(message or f"git {args[0]} exited with {result.returncode}")
    return result.stdout if result.returncode == 0 else b""


def shallow_hint(root: Path, message: str) -> str:
    if git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
        return (
            f"{message}; this clone is shallow, so it may not have that history: fetch it, "
            "for example with `fetch-depth: 0` in actions/checkout"
        )
    return message


def changed_files(root: Path, base: str) -> tuple[str, str, list[str]]:
    """The commit that `base` names, its merge base with HEAD, and the files that changed between
    that merge base and HEAD, relative to the workspace root."""
    if not base or base.startswith("-"):
        raise Failure(f"refusing --base {base!r}: give a commit or a branch")
    prefix = os.fsdecode(git(root, "rev-parse", "--show-prefix").removesuffix(b"\n"))
    commit = git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", ok=(0, 1))
    if not commit:
        raise Failure(shallow_hint(root, f"{base} is not a commit in this repository"))
    sha = commit.decode().strip()
    merge_base = git(root, "merge-base", sha, "HEAD", ok=(0, 1)).decode().strip()
    if not merge_base:
        raise Failure(shallow_hint(root, f"{base} and HEAD have no commit in common"))
    # Renames count as a deletion and an addition, so a file moved from one member to another
    # touches both. --no-relative keeps the paths relative to the top of the repository whatever
    # the diff.relative setting is.
    output = git(
        root,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-relative",
        "--no-ext-diff",
        merge_base,
        "HEAD",
        "--",
    )
    files = {os.fsdecode(name) for name in output.split(b"\0") if name}
    return sha, merge_base, sorted(posixpath.relpath(name, prefix or ".") for name in files)


def owner(folders: dict[str, str], path: PurePosixPath) -> str | None:
    """The member whose folder holds `path`: the innermost one, for members inside members."""
    outside = path.parts[:1] == ("..",)
    for parent in map(str, path.parents):
        if parent in folders and not (outside and parent == "."):
            return folders[parent]
    return None


def relocked(workspace: Workspace, merge_base: str) -> set[str]:
    """The members whose locked dependencies, as `lock_hash` covers them, differ in uv.lock at
    `merge_base`: all of them if that uv.lock cannot be read."""
    text = git(workspace.root, "cat-file", "blob", f"{merge_base}:./uv.lock", ok=(0, 128))
    try:
        before = tomllib.loads(text.decode())
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        before = {}
    if before.get("version") != 1:
        return set(workspace.members)
    earlier = dataclasses.replace(workspace, lock=before)
    return {
        name for name in workspace.members if lock_hash(workspace, name) != lock_hash(earlier, name)
    }


def select(
    workspace: Workspace, files: list[str], merge_base: str
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """The members that `files` touch themselves; the members whose dependents they do not
    affect: those with changes only to their tests and, if uv.lock changed and no rule covers it,
    those whose locked dependencies changed; and the files outside every member that no rule
    covers. Each member comes with the first reason found for it. A file that a rule covers
    affects what its rules say, not the member it is in."""
    folders = {folder: name for name, folder in workspace.members.items()}
    touched: dict[str, str] = {}
    themselves: dict[str, str] = {}
    unmatched = []
    for name in files:
        path = PurePosixPath(name)
        rules = [(p, t) for p, t in workspace.rules.items() if path.full_match(p)]
        for pattern, target in rules:
            for member in workspace.members if target == "all" else target:
                touched.setdefault(member, f'{name} matches "{pattern}"')
        if rules:
            continue
        if name == "uv.lock":
            for member in relocked(workspace, merge_base):
                themselves.setdefault(member, "its locked dependencies changed in uv.lock")
        elif member := owner(folders, path):
            inside = PurePosixPath(posixpath.relpath(name, workspace.members[member]))
            if any(inside.full_match(glob) for glob in workspace.tests):
                themselves.setdefault(member, f"{name} changed, in its tests")
            else:
                touched.setdefault(member, f"{name} changed")
        else:
            unmatched.append(name)
    return touched, themselves, unmatched


def graph(lock: Toml) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """What each package in uv.lock needs, by name: through its dependencies and extras, and
    separately through its dependency groups."""
    needs: dict[str, set[str]] = defaultdict(set)
    groups: dict[str, set[str]] = defaultdict(set)
    for package in lock.get("package", []):
        name = normalize(package["name"])
        lists = [
            package.get("dependencies", []),
            *package.get("optional-dependencies", {}).values(),
        ]
        needs[name].update(normalize(dep["name"]) for deps in lists for dep in deps)
        for deps in package.get("dev-dependencies", {}).values():
            groups[name].update(normalize(dep["name"]) for dep in deps)
    return needs, groups


def with_dependents(workspace: Workspace, touched: dict[str, str]) -> dict[str, str]:
    """`touched` and every member that depends on one of them, directly or through others, each
    with the reason it is affected."""
    needs, groups = graph(workspace.lock)
    users: dict[str, set[str]] = defaultdict(set)
    for name, deps in needs.items():
        for dep in deps:
            users[dep].add(name)
    reached, todo = dict(touched), list(touched)
    while todo:
        dep = todo.pop()
        # A package from an index is not listed, so its own reason goes along.
        why = (
            f"depends on {dep}"
            if dep in workspace.members
            else f"depends on {dep}, which {reached[dep]}"
        )
        for user in sorted(users[dep] - reached.keys()):
            reached[user] = why
            todo.append(user)
    # A member's dependency groups, such as its test tools, are its own: a change in one reaches
    # that member, not the members that depend on it.
    for name in workspace.members:
        if name not in reached and (used := sorted(groups[name] & reached.keys())):
            reached[name] = f"has {used[0]} in a dependency group"
    return {name: why for name, why in reached.items() if name in workspace.members}


def affected(args: argparse.Namespace) -> tuple[Workspace, str | None, dict[str, str], list[str]]:
    """The workspace, the base commit, the affected members by name with the reason for each, and
    the unmatched files."""
    workspace = load(Path.cwd())
    if args.all:
        return workspace, None, dict.fromkeys(sorted(workspace.members), "listed with --all"), []
    commit, merge_base, files = changed_files(workspace.root, args.base)
    touched, themselves, unmatched = select(workspace, files, merge_base)
    if unmatched:
        names = ", ".join(map(printable, unmatched[:SHOWN]))
        if len(unmatched) > SHOWN:
            names += f" and {len(unmatched) - SHOWN} more"
        print(
            f"uvaffected: no member or rule covers {count(len(unmatched), 'changed file')}: {names}",
            file=sys.stderr,
        )
    # A member's tests are not part of what its dependents install. The lock hash of a member
    # already covers what it needs, so a member that depends on one whose locked dependencies
    # changed is among them too if its own did, and unaffected if not.
    reasons = with_dependents(workspace, touched)
    reasons |= {name: why for name, why in themselves.items() if name not in touched}
    return workspace, commit, dict(sorted(reasons.items())), unmatched


def list_members(args: argparse.Namespace) -> int:
    output = os.environ.get("GITHUB_OUTPUT")
    if args.github_matrix and not output:
        raise Failure("--github-matrix writes to the file that GITHUB_OUTPUT names, which is unset")
    workspace, commit, reasons, unmatched = affected(args)
    names = list(reasons)
    members = [{"name": name, "path": workspace.members[name]} for name in names]
    if args.json:
        listed = [member | {"why": reasons[member["name"]]} for member in members]
        print(json.dumps({"base": commit, "members": listed, "unmatched": unmatched}, indent=2))
    else:
        for name in names:
            print(printable(f"{name}: {reasons[name]}" if args.why else name))
    if args.github_matrix and output:
        matrix = {"include": [{"member": m["name"], "path": m["path"]} for m in members]}
        # One line each: JSON escapes line breaks, so no folder name can end its line and add an
        # output of its own.
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"members={json.dumps(names)}\n")
            file.write(f"matrix={json.dumps(matrix)}\n")
            file.write(f"count={len(names)}\n")
    return 0


def run_in(command: list[str], folder: Path, timeout: float) -> str | None:
    """Run `command` in `folder`: None if it exits with 0, otherwise what went wrong."""
    try:
        # A process group of its own, so that a timeout also stops what the command started, such
        # as the Python process under `uv run`.
        process = subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, process_group=0)
    except OSError as exc:
        return f"could not start: {exc.strerror}"
    try:
        status = process.wait(timeout)
    except BaseException as exc:
        # Also on Ctrl-C, which the terminal does not send to another process group.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            return f"timed out after {timeout:g} seconds"
        raise
    return None if status == 0 else f"exit status {status}"


def run_command(args: argparse.Namespace, command: list[str]) -> int:
    # A path is run as given, relative to each member's folder; a name is looked up once.
    program = command[0] if "/" in command[0] else find(command[0])
    if not program:
        raise Failure(f"{command[0]} was not found on PATH")
    workspace, _, reasons, _ = affected(args)
    names = list(reasons)
    if not names:
        print("uvaffected: no member is affected, so there is nothing to run", file=sys.stderr)
        return 0
    failed = []
    for name in names:
        folder = workspace.members[name]
        line = f"uvaffected: {name}: {shlex.join(command)} in {folder}"
        print(printable(line), file=sys.stderr, flush=True)
        if problem := run_in([program, *command[1:]], workspace.root / folder, args.timeout):
            failed.append(f"{name} ({problem})")
    if failed:
        print(printable(f"uvaffected: the command failed in {', '.join(failed)}"), file=sys.stderr)
        return 1
    print(f"uvaffected: the command succeeded in {count(len(names), 'member')}", file=sys.stderr)
    return 0


def lock_hash(workspace: Workspace, member: str) -> str:
    """A hash of what uv.lock holds for `member`: its own entry and those of everything it needs
    through its dependencies, extras and dependency groups, and so on down."""
    name = normalize(member)
    if name not in workspace.members:
        raise Failure(f"{member} is not a member of the workspace")
    needs, groups = graph(workspace.lock)
    seen, todo = {name}, [*needs[name], *groups[name]]
    while todo:
        if (dep := todo.pop()) not in seen:
            seen.add(dep)
            todo.extend(needs[dep])
    entries = sorted(
        json.dumps(package, sort_keys=True, default=str)
        for package in workspace.lock.get("package", [])
        if normalize(package["name"]) in seen
    )
    entries.insert(0, json.dumps(workspace.lock.get("requires-python")))
    return hashlib.sha256("\n".join(entries).encode()).hexdigest()


def positive(text: str) -> float:
    try:
        number = float(text)
    except ValueError:
        number = 0.0
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError(f"expected a number of seconds above 0, got {text!r}")
    return number


def package_version() -> str:
    try:
        return version("isumitjha-uvaffected")
    except PackageNotFoundError:  # run straight from a checkout, as the action does
        return "unknown"


def selection(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--base",
        metavar="REF",
        help="the changes are those between the merge base of this commit or branch with HEAD, "
        "and HEAD; for example origin/main",
    )
    group.add_argument("--all", action="store_true", help="every member, without comparing")


RUN_USAGE = "uvaffected run (--base REF | --all) [--timeout SECONDS] -- COMMAND [ARG ...]"
USAGE = f"""uvaffected (--base REF | --all) [--json | --github-matrix] [--why]
       {RUN_USAGE}
       uvaffected hash MEMBER"""
EXIT_STATUS = (
    "Exit status: 0 on success, also when no member is affected; 1 when run's command fails in a "
    "member; 2 on usage errors, invalid workspace files and git errors."
)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="uvaffected",
        usage=USAGE,
        description="List the members of a uv workspace that a change touches, with every member "
        "that depends on them. `run` runs a command in each of them, and `hash` prints a hash of a "
        "member's locked dependencies.",
        epilog=EXIT_STATUS,
    )
    parser.add_argument("--version", action="version", version=package_version())
    selection(parser)
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json",
        action="store_true",
        help="print the members with their folders, and the changed files that no member or rule "
        "covers, as JSON",
    )
    output.add_argument(
        "--github-matrix",
        action="store_true",
        help="also write the outputs members, matrix and count to the file that GITHUB_OUTPUT names",
    )
    parser.add_argument(
        "--why",
        action="store_true",
        help="print why each member is affected next to its name; --json always has it",
    )
    run = argparse.ArgumentParser(
        prog="uvaffected run",
        usage=RUN_USAGE,
        description="Run a command in the folder of each affected member, one after another, "
        "and fail if it fails in any of them.",
        epilog=EXIT_STATUS,
    )
    selection(run)
    run.add_argument(
        "--timeout",
        type=positive,
        default=RUN_TIMEOUT,
        metavar="SECONDS",
        help=f"stop the command in a member after this long (default: {RUN_TIMEOUT})",
    )
    hasher = argparse.ArgumentParser(
        prog="uvaffected hash",
        description="Print a hash of what uv.lock holds for a member and everything it depends "
        "on, for cache keys that change only when that member's dependencies do.",
        epilog=EXIT_STATUS,
    )
    hasher.add_argument("member", help="the member's project name")
    try:
        if argv[:1] == ["run"]:
            end = argv.index("--") if "--" in argv else len(argv)
            args = run.parse_args(argv[1:end])
            if not argv[end + 1 :]:
                run.error("give the command to run after --")
            return run_command(args, argv[end + 1 :])
        if argv[:1] == ["hash"]:
            args = hasher.parse_args(argv[1:])
            print(lock_hash(load(Path.cwd()), args.member))
            return 0
        return list_members(parser.parse_args(argv))
    except Failure as exc:
        print(f"uvaffected: {printable(str(exc))}", file=sys.stderr)
        return 2
    except OSError as exc:
        where = f"{exc.filename}: " if exc.filename else ""
        print(f"uvaffected: {printable(where + (exc.strerror or str(exc)))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("uvaffected: interrupted", file=sys.stderr)
        return 130
    except Exception:  # noqa: BLE001 - a bug exits with 2 like any other error, never 0 or 1
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
