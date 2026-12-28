#!/usr/bin/env python3
"""Interactive release helper. Run it as ./release/make_release.py."""

import argparse
from contextlib import contextmanager
import datetime
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# Project settings. Everything after this block is shared, unchanged, between the
# projects that use this script: when copying it, change only these values.

# Release name, used for the commit and tag titles and the repository URL.
NAME = "sundiald"
# Crates published together at one version. Cargo uploads them in dependency order.
CRATES = [NAME]
# Command that sets the version in the release clone, with "{version}" replaced,
# or None to rewrite the [package] version in Cargo.toml.
SET_VERSION = None
# The only files a release commit may change.
RELEASE_FILES = {"Cargo.toml", "Cargo.lock", "CHANGELOG.md"}
# Checks run in the release clone before package verification: (title, command).
CHECKS = [
    ("Formatting", ["cargo", "fmt", "--all", "--check"]),
    ("Clippy", ["cargo", "clippy", "--locked", "--all-targets", "--", "-D", "warnings"]),
    ("Tests", ["cargo", "test", "--locked", "--all-targets"]),
]
# Python distributions uploaded to PyPI after the crates, or None. For example:
# {"project": "example-client",
#  "build": ["uv", "build", "--project", "clients/python", "--out-dir", "dist"],
#  "files": ["dist/example_client-{version}-py3-none-any.whl",
#            "dist/example_client-{version}.tar.gz"],
#  "token_file": "pypi_token"}
# "build" runs in the release clone and must produce "files" there. "token_file" is
# optional: an untracked file at the checkout root whose first line is the token.
# Without it the token is asked for.
PYPI = None


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def git(*args, **kwargs):
    return subprocess.check_output(["git", *args], text=True, **kwargs).strip()


def confirm(question):
    while True:
        answer = input(f"{question} [y/n] ").strip().lower()
        if answer in ("y", "yes", "n", "no"):
            return answer.startswith("y")


def steps():
    return ["Checking repository", "Checking version", *(title for title, _ in CHECKS),
            "Package verification", *(["Python distributions"] if PYPI else []),
            "Release commit and crates.io", *(["PyPI"] if PYPI else []), "Git tag"]


def step(title):
    names = steps()
    print(f"\n[{names.index(title) + 1}/{len(names)}] {title}", flush=True)


def user_agent():
    return {"User-Agent": f"{NAME}-release (github.com/torpedro/{NAME})"}


def version_key(version):
    # Build metadata cannot distinguish releases on crates.io.
    number = r"(0|[1-9][0-9]*)"
    match = re.fullmatch(r"\.".join([number] * 3) + r"(?:-([a-zA-Z0-9.-]+))?", version)
    require(match, f"Expected major.minor.patch with optional prerelease: {version}")
    major, minor, patch, pre = match.groups()
    core = tuple(map(int, (major, minor, patch)))
    require(max(core) < 2**64, "Version component too large.")
    identifiers = []
    for part in pre.split(".") if pre else []:
        require(part and not (part.isdigit() and part.startswith("0") and len(part) > 1),
                f"Invalid prerelease: {version}")
        identifiers.append((0, int(part)) if part.isdigit() else (1, part))
    return core, pre is None, identifiers


def choose(current, choice):
    (major, minor, patch), stable, _ = version_key(current)
    options = {
        "patch": f"{major}.{minor}.{patch + int(stable)}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }
    if not choice:
        for i, (name, value) in enumerate(options.items(), 1):
            print(f"  {i}) {name:6} {value}")
        choice = input("  4) custom\n  q) quit\nSelect: ").strip()
        if choice.lower() == "q":
            sys.exit(0)
        choice = dict(zip("123", options)).get(choice, choice)
        if choice == "4":
            choice = input("Version: ").strip()
    target = options.get(choice, choice)
    require(version_key(target) > version_key(current), "Version must increase.")
    return target


def manifest_version(cwd="."):
    data = subprocess.check_output(
        ["cargo", "metadata", "--locked", "--no-deps", "--format-version", "1"], cwd=cwd)
    versions = {package["name"]: package["version"] for package in json.loads(data)["packages"]}
    require(sorted(versions) == sorted(CRATES), f"Expected the crates {', '.join(CRATES)}.")
    require(len(set(versions.values())) == 1, f"Crate versions differ: {versions}")
    return versions[CRATES[0]]


def check_tree(commit):
    require(git("branch", "--show-current") == "main", "Switch to main first.")
    require(git("rev-parse", "HEAD") == commit, "HEAD changed during release.")
    require(not git("status", "--porcelain"), "Commit or stash all changes first.")


@contextmanager
def remote_session():
    # Respect custom transports and keep the socket out of Cargo's environment.
    if (os.name != "posix" or any(key in os.environ for key in
            ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT")) or
            subprocess.run(["git", "config", "--get", "core.sshCommand"],
                           stdout=subprocess.DEVNULL).returncode != 1):
        yield None
        return

    # Keep Unix socket paths short, including on macOS. %C separates destinations.
    with tempfile.TemporaryDirectory(prefix=f"{NAME}-ssh-", dir="/tmp") as directory:
        command = (f"ssh -o ControlMaster=auto -o ControlPath={directory}/%C "
                   "-o ControlPersist=15m -o ServerAliveInterval=30")
        try:
            yield dict(os.environ, GIT_SSH_COMMAND=command)
        finally:
            for socket in Path(directory).iterdir():
                if socket.is_socket():
                    subprocess.run(["ssh", "-S", str(socket), "-O", "exit", "localhost"],
                                   stderr=subprocess.DEVNULL)


def remote_main(env):
    return git("ls-remote", "--exit-code", "origin", "refs/heads/main", env=env).split()[0]


def check_tags(tag, commit, resume, env):
    ref = f"refs/tags/{tag}"
    local = git("tag", "--list", tag)
    remote = dict(line.split()[::-1] for line in
                  git("ls-remote", "origin", ref, ref + "^{}", env=env).splitlines())
    if local:
        require(resume and git("rev-parse", ref + "^{}") == commit,
                f"Conflicting local tag {tag}.")
    if remote:
        require(resume and remote.get(ref + "^{}", remote[ref]) == commit,
                f"Conflicting remote tag {tag}.")
    return bool(local), bool(remote)


def published(crate, version, commit, resume):
    url = f"https://crates.io/api/v1/crates/{crate}/{version}"
    try:
        with urlopen(Request(url, headers=user_agent()), timeout=30) as response:
            json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return False
        raise
    require(resume, f"{crate} {version} is already published.")
    # A matching version alone is not proof that we published this commit.
    archive = f"{crate}-{version}"
    with urlopen(f"https://static.crates.io/crates/{crate}/{archive}.crate", timeout=30) as response:
        with tarfile.open(fileobj=io.BytesIO(response.read()), mode="r:gz") as package:
            info = json.load(package.extractfile(f"{archive}/.cargo_vcs_info.json"))["git"]
    require(info["sha1"] == commit and not info.get("dirty"),
            f"Published crate {crate} does not match the release commit.")
    return True


def pypi_files(version):
    """Map each file PyPI holds for this version to its SHA-256; None if it has none."""
    url = f"https://pypi.org/pypi/{PYPI['project']}/{version}/json"
    try:
        with urlopen(Request(url, headers=user_agent()), timeout=30) as response:
            data = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    return {file["filename"]: file["digests"]["sha256"] for file in data["urls"]} or None


def notes(base):
    tags = git("tag", "--merged", base, "--list", "v[0-9]*").splitlines()
    previous = max(tags, key=lambda tag: version_key(tag[1:])) if tags else None
    span = f"{previous}..{base}" if previous else base
    return git("log", "--no-merges", "--format=- %s (%h)", span) or "Maintenance release."


def prepare(root, current, target):
    env = verification_environment(root)
    if SET_VERSION:
        run(*(part.format(version=target) for part in SET_VERSION), cwd=root, env=env)
    else:
        manifest = root / "Cargo.toml"
        content, count = re.subn(
            rf'(?m)^version = "{re.escape(current)}"$', f'version = "{target}"',
            manifest.read_text(), count=1)
        require(count, "Could not locate package version.")
        manifest.write_text(content)
    changelog = root / "CHANGELOG.md"
    heading = "## Unreleased\n"
    if changelog.exists() and heading in changelog.read_text():
        section = f"{heading}\n## {target} - {datetime.date.today()}\n"
        changelog.write_text(changelog.read_text().replace(heading, section, 1))
    run("cargo", "check", "--quiet", cwd=root, env=env)
    require(manifest_version(root) == target, "Version update failed.")


def verification_environment(root):
    # Package verification must not overwrite the checkout's development binary,
    # even when the caller normally shares a CARGO_TARGET_DIR across projects.
    return dict(os.environ, CARGO_TARGET_DIR=str(root / "target"))


def packages(crates):
    return [argument for crate in crates for argument in ("--package", crate)]


def verify(root, resume, target, dist):
    """Run the checks in the clone; return the Python distributions, copied to dist."""
    env = verification_environment(root)
    for title, command in CHECKS:
        step(title)
        run(*command, cwd=root, env=env)
    step("Package verification")
    # Only the disposable clone may contain an uncommitted version bump.
    run("cargo", "publish", "--dry-run", "--locked", "--registry", "crates-io",
        *packages(CRATES), *([] if resume else ["--allow-dirty"]), cwd=root, env=env)
    if not PYPI:
        return []
    step("Python distributions")
    run(*PYPI["build"], cwd=root, env=env)
    built = []
    for name in PYPI["files"]:
        source = root / name.format(version=target)
        require(source.is_file(), f"The Python build did not produce {source.relative_to(root)}.")
        built.append(Path(shutil.copy2(source, dist / source.name)))
    return built


def publish(crates):
    command = ["cargo", "publish", "--locked", "--registry", "crates-io", *packages(crates)]
    auth_error = False
    # Cargo rebuilds the package before uploading. In the checkout's target directory
    # that would replace the development binary with one it never sees as out of date.
    with (tempfile.TemporaryDirectory(prefix=f"{NAME}-publish-") as target,
          subprocess.Popen(command, stderr=subprocess.PIPE, text=True, errors="replace",
                           env=dict(os.environ, CARGO_TARGET_DIR=target)) as cargo):
        for line in cargo.stderr:
            sys.stderr.write(line)
            if re.search(r"authentication failed|no token found|status 40[13]\b", line, re.I):
                auth_error = True
    if cargo.returncode and auth_error:
        sys.exit(
            "\nRelease stopped: check your crates.io credentials and publishing permissions.\n"
            f"Create a token allowed to publish updates to {', '.join(CRATES)} at "
            "https://crates.io/settings/tokens\n"
            "Then run these commands, pasting the token only at Cargo's login prompt:\n\n"
            "  unset CARGO_REGISTRY_TOKEN\n"
            "  cargo login --registry crates-io\n"
            "  ./release/make_release.py --resume\n\n"
            "Keep the release commit at HEAD. Do not bump the version again."
        )
    if cargo.returncode:
        raise subprocess.CalledProcessError(cargo.returncode, command)


def pypi_token():
    name = PYPI.get("token_file")
    if name and Path(name).is_file():
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch", "--", name],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(tracked.returncode != 0,
                f"{name} is tracked by git: remove it with git rm --cached and revoke the token.")
        token = next(iter(Path(name).read_text().splitlines()), "").strip()
        require(token, f"{name} is empty.")
        print(f"Using the PyPI token from {name}.")
        return token
    token = getpass.getpass("PyPI token: ").strip()
    require(token, "No PyPI token given.")
    return token


def upload_python(files, token):
    # The token goes only to uv, never into this process's environment or arguments.
    run("uv", "publish", *map(str, files), env=dict(os.environ, UV_PUBLISH_TOKEN=token))


def main():
    parser = argparse.ArgumentParser(prog="./release/make_release.py", description=__doc__)
    parser.add_argument("bump", nargs="?", help="patch, minor, major, or a version")
    parser.add_argument("--dry-run", action="store_true", help="verify in a temporary clone only")
    parser.add_argument("--resume", action="store_true", help="continue a release commit at HEAD")
    args = parser.parse_args()
    if args.resume and args.bump:
        parser.error("--resume takes no version")
    # Everything below works on the checkout this file belongs to.
    os.chdir(Path(__file__).resolve().parent.parent)

    step("Checking repository")
    commit = git("rev-parse", "HEAD")
    check_tree(commit)
    with remote_session() as env:
        release(args, commit, env)


def release(args, commit, env):
    # Holds the verified Python distributions until they are uploaded.
    with tempfile.TemporaryDirectory(prefix=f"{NAME}-dist-") as dist:
        run_release(args, commit, env, Path(dist))


def run_release(args, commit, env, dist):
    remote = remote_main(env)
    base = git("rev-parse", "HEAD^") if args.resume else commit
    require(remote in (base, commit), "Synchronize main with origin/main first.")
    require(git("rev-parse", "--is-shallow-repository") == "false", "Fetch full history first.")

    step("Checking version")
    current = manifest_version()
    print(f"Current version: {current}")
    target = current if args.resume else choose(current, args.bump)
    tag = f"v{target}"
    title = f"{NAME} {target}"
    if args.resume:
        version_key(target)
        changed = set(git("diff", "--name-only", base, commit).splitlines())
        require(git("log", "-1", "--format=%s") == title and
                "Cargo.toml" in changed and changed <= RELEASE_FILES,
                f"Expected a release commit named '{title}' at HEAD.")
    local_tag, remote_tag = check_tags(tag, commit, args.resume, env)
    uploaded = [crate for crate in CRATES if published(crate, target, commit, args.resume)]
    pending = [crate for crate in CRATES if crate not in uploaded]
    remote_python = pypi_files(target) if PYPI else None
    require(args.resume or not remote_python, f"{PYPI and PYPI['project']} {target} is already on PyPI.")
    require(not pending or not (local_tag or remote_tag), "Tag exists without published crates.")
    body = notes(base)
    print(f"\n{title} ({tag}, main)\n\n{body}", flush=True)

    with tempfile.TemporaryDirectory(prefix=f"{NAME}-release-") as directory:
        root = Path(directory)
        run("git", "clone", "--quiet", "--no-local", "--single-branch", "--branch", "main",
            ".", directory)
        require(git("rev-parse", "HEAD", cwd=root) == commit, "Source changed during clone.")
        if not args.resume:
            prepare(root, current, target)
        built = verify(root, args.resume, target, dist)
        changes = set(git("diff", "HEAD", "--name-only", cwd=root).splitlines())
        require(changes <= RELEASE_FILES and
                (not changes if args.resume else "Cargo.toml" in changes),
                "Unexpected changes during verification.")
        if changes:
            run("git", "add", "--", *sorted(changes), cwd=root)
        verified_tree = git("write-tree", cwd=root)
        patch = subprocess.check_output(["git", "diff", "--cached", "--binary"], cwd=root)
        if patch:
            print(patch.decode())

    # Files already on PyPI must be the ones just built from this commit.
    python = []
    for path in built:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if remote_python and path.name in remote_python:
            require(remote_python[path.name] == digest,
                    f"{path.name} on PyPI does not match the release commit.")
        else:
            python.append(path)
    require(not python or not (local_tag or remote_tag),
            "Tag exists without published Python distributions.")

    push_main = not args.resume or remote != commit
    actions = []
    if not args.resume:
        actions.append(f"Commit {current} -> {target} ({', '.join(sorted(changes))})")
    if push_main:
        actions.append("Push release commit to origin/main")
    if pending:
        actions.append(f"Publish {', '.join(pending)} {target} to crates.io (irreversible)")
    if python:
        actions.append(f"Publish {', '.join(path.name for path in python)} to PyPI (irreversible)")
    if not remote_tag:
        if not local_tag:
            actions.append(f"Create annotated tag {tag}")
        actions.append(f"Push {tag} to origin")

    print(f"\n{title} | main | {tag}")
    passed = [*(name for name, _ in CHECKS), "Package verification",
              *(["Python distributions"] if PYPI else [])]
    print(f"Passed: {', '.join(passed)}.")
    for index, action in enumerate(actions, 1):
        print(f"  {index}. {action}")
    if not actions:
        print("Release already complete.")
        return
    if args.dry_run:
        print("Dry run complete. No checkout changes, pushes, uploads or tags.")
        return
    if not confirm("Proceed with release?"):
        print("Release cancelled. No changes made.")
        return
    # Ask before anything changes, so the rest of the release runs unattended.
    token = pypi_token() if python else None

    step("Release commit and crates.io")
    if not args.resume:
        check_tree(commit)
        run("git", "apply", "--index", "-", input=patch)
        run("git", "commit", "--only", "-m", title, "--", *sorted(changes))
        commit = git("rev-parse", "HEAD")
    print("To continue after a stop: ./release/make_release.py --resume", flush=True)
    check_tree(commit)
    require(git("rev-parse", "HEAD^{tree}") == verified_tree,
            "Commit differs from verified source. Inspect changes before resuming.")
    if push_main and remote_main(env) != commit:
        require(remote_main(env) == base, "Remote main changed; stopping.")
        run("git", "push", "--no-follow-tags", "origin", f"{commit}:refs/heads/main", env=env)
    require(remote_main(env) == commit, "Release commit is not on origin/main.")
    if pending:
        check_tree(commit)
        require(remote_main(env) == commit, "Remote main changed; stopping.")
        check_tags(tag, commit, False, env)
        publish(pending)
    else:
        print("Published crates match HEAD; skipping upload.")

    if PYPI:
        step("PyPI")
        if python:
            check_tree(commit)
            check_tags(tag, commit, False, env)
            upload_python(python, token)
        else:
            print("Published Python distributions match HEAD; skipping upload.")

    step("Git tag")
    check_tree(commit)
    local_now, remote_now = check_tags(tag, commit, True, env)
    if not remote_now:
        require(not remote_tag and (local_now or not local_tag),
                "Tag disappeared after verification; stopping.")
        if not local_now:
            run("git", "tag", "-a", tag, commit, "-m", title)
        run("git", "push", "--no-follow-tags", "origin", f"refs/tags/{tag}", env=env)
    print(f"Published {title}: https://crates.io/crates/{NAME}/{target}")
    if PYPI:
        print(f"PyPI: https://pypi.org/project/{PYPI['project']}/{target}/")
    print(f"Source: {tag} at {commit[:12]}")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nStopped.")
    except (OSError, subprocess.CalledProcessError, ValueError, tarfile.TarError, KeyError) as exc:
        sys.exit(f"Release failed: {exc}")
