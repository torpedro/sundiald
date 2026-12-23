"""Release-flow regression tests using local Git repositories and fake Cargo calls."""

import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tarfile
import unittest
from unittest.mock import patch

import rust_release as release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(directory) / "checkout"
        self.origin = Path(directory) / "origin.git"
        subprocess.run(["git", "init", "--bare", "--quiet", str(self.origin)], check=True)
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(self.root)], check=True)
        previous = Path.cwd()
        os.chdir(self.root)
        self.stack.callback(os.chdir, previous)
        release.run("git", "config", "user.name", "Release Test")
        release.run("git", "config", "user.email", "release@example.invalid")
        release.run("git", "config", "commit.gpgsign", "false")
        release.run("git", "config", "tag.gpgsign", "false")
        Path("Cargo.toml").write_text('[package]\nname = "sundiald"\nversion = "0.1.6"\n')
        Path("Cargo.lock").write_text('version = 4\n')
        Path("CHANGELOG.md").write_text('# Changelog\n\n## Unreleased\n\n- Example fix.\n')
        release.run("git", "add", ".")
        release.run("git", "commit", "--quiet", "-m", "Example fix")
        release.run("git", "remote", "add", "origin", str(self.origin))
        release.run("git", "push", "--quiet", "origin", "main")
        self.base = release.git("rev-parse", "HEAD")
        self.cargo_calls = []
        self.uploaded = None
        self.failure = None
        real_run = release.run

        def run(*args, **kwargs):
            if args[0] != "cargo":
                return real_run(*args, **kwargs)
            self.cargo_calls.append((args, kwargs))
            if args[1] == self.failure:
                raise subprocess.CalledProcessError(1, args)

        def manifest_version(cwd="."):
            return re.search(r'^version = "([^"]+)"$',
                             (Path(cwd) / "Cargo.toml").read_text(), re.M)[1]

        def published(version, commit, resume):
            if self.uploaded:
                release.require(resume and commit == self.uploaded, "Published commit mismatch")
                return True
            return False

        def publish():
            commit = release.git("rev-parse", "HEAD")
            self.assertEqual(release.remote_main(None), commit)
            self.assertEqual(release.git("tag", "--list"), "")
            self.uploaded = commit

        self.stack.enter_context(patch.object(release, "run", side_effect=run))
        self.stack.enter_context(patch.object(release, "manifest_version", side_effect=manifest_version))
        self.stack.enter_context(patch.object(release, "published", side_effect=published))
        self.publisher = self.stack.enter_context(patch.object(release, "publish", side_effect=publish))
        self.confirmation = self.stack.enter_context(patch.object(release, "confirm", return_value=True))
        self.output = self.stack.enter_context(redirect_stdout(io.StringIO()))

    def invoke(self, *, dry_run=False, resume=False):
        args = argparse.Namespace(bump=None if resume else "patch", dry_run=dry_run, resume=resume)
        commit = release.git("rev-parse", "HEAD")
        release.check_tree(commit)
        release.release(args, commit, None)

    def assert_unchanged(self):
        self.assertEqual(release.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(release.remote_main(None), self.base)
        self.assertEqual(release.git("status", "--porcelain"), "")
        self.assertEqual(release.git("tag", "--list"), "")
        self.publisher.assert_not_called()

    def test_dry_run_verifies_without_mutating_checkout_or_remote(self):
        with patch.dict(os.environ, {"CARGO_TARGET_DIR": "/shared/build"}):
            self.invoke(dry_run=True)
        self.assert_unchanged()
        self.confirmation.assert_not_called()
        self.assertEqual([args[1] for args, _ in self.cargo_calls],
                         ["check", "fmt", "clippy", "test", "publish"])
        for _, kwargs in self.cargo_calls:
            self.assertNotEqual(kwargs["cwd"], self.root)
            self.assertEqual(kwargs["env"]["CARGO_TARGET_DIR"], str(kwargs["cwd"] / "target"))
        self.assertIn("--dry-run", self.cargo_calls[-1][0])
        self.assertIn("--allow-dirty", self.cargo_calls[-1][0])

    def test_cancel_leaves_checkout_unchanged(self):
        self.confirmation.return_value = False
        self.invoke()
        self.assert_unchanged()
        self.confirmation.assert_called_once()

    def test_failed_verification_stops_before_confirmation(self):
        self.failure = "test"
        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke()
        self.assert_unchanged()
        self.confirmation.assert_not_called()

    def test_release_pushes_commit_before_upload_and_tags_after_upload(self):
        self.invoke()
        self.assertEqual(release.git("log", "-1", "--format=%s"), "sundiald 0.1.7")
        self.assertEqual(release.git("status", "--porcelain"), "")
        self.assertEqual(release.git("rev-parse", "v0.1.7^{}"), self.uploaded)
        self.assertEqual(release.check_tags("v0.1.7", self.uploaded, True, None), (True, True))
        self.assertIn("## 0.1.7 -", Path("CHANGELOG.md").read_text())
        self.confirmation.assert_called_once()

    def test_resume_after_failed_upload_does_not_bump_again(self):
        self.publisher.side_effect = subprocess.CalledProcessError(1, ["cargo", "publish"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke()
        commit = release.git("rev-parse", "HEAD")
        self.assertEqual(release.git("tag", "--list"), "")
        self.publisher.side_effect = lambda: setattr(self, "uploaded", commit)
        self.invoke(resume=True)
        self.assertEqual(release.git("rev-parse", "HEAD"), commit)
        self.assertEqual(release.git("rev-parse", "v0.1.7^{}"), commit)
        self.assertNotIn("--allow-dirty", self.cargo_calls[-1][0])

    def test_resume_uploaded_release_only_finishes_tags(self):
        def uploaded_then_timeout():
            self.uploaded = release.git("rev-parse", "HEAD")
            raise subprocess.CalledProcessError(1, ["cargo", "publish"])

        self.publisher.side_effect = uploaded_then_timeout
        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke()
        self.invoke(resume=True)
        self.publisher.assert_called_once()
        self.assertEqual(release.git("rev-parse", "v0.1.7^{}"), self.uploaded)
        self.confirmation.reset_mock()
        self.invoke(resume=True)
        self.confirmation.assert_not_called()
        self.assertIn("Release already complete.", self.output.getvalue())

    def test_dirty_checkout_is_rejected(self):
        Path("unrelated.txt").write_text("do not include in release")
        with self.assertRaises(SystemExit):
            self.invoke()
        self.confirmation.assert_not_called()
        self.publisher.assert_not_called()

    def test_existing_tag_blocks_a_new_release(self):
        release.run("git", "tag", "v0.1.7")
        with self.assertRaisesRegex(SystemExit, "Conflicting local tag"):
            self.invoke()
        self.confirmation.assert_not_called()
        self.publisher.assert_not_called()
        self.assertEqual(self.cargo_calls, [])

    def test_unpushed_changes_block_a_new_release(self):
        release.run("git", "commit", "--quiet", "--allow-empty", "-m", "Unpushed change")
        with self.assertRaisesRegex(SystemExit, "Synchronize main"):
            self.invoke()
        self.confirmation.assert_not_called()
        self.publisher.assert_not_called()
        self.assertEqual(self.cargo_calls, [])


class PublishedTests(unittest.TestCase):
    def archive(self, commit, dirty=False):
        content = json.dumps({"git": {"sha1": commit, "dirty": dirty}}).encode()
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as package:
            member = tarfile.TarInfo("sundiald-0.1.7/.cargo_vcs_info.json")
            member.size = len(content)
            package.addfile(member, io.BytesIO(content))
        archive.seek(0)
        return archive

    def test_resume_requires_a_clean_matching_published_commit(self):
        for commit, dirty in [("expected", False), ("different", False), ("expected", True)]:
            with self.subTest(commit=commit, dirty=dirty), patch.object(
                release, "urlopen", side_effect=[io.BytesIO(b"{}"), self.archive(commit, dirty)]
            ) as request:
                if commit == "expected" and not dirty:
                    self.assertTrue(release.published("0.1.7", "expected", True))
                else:
                    with self.assertRaisesRegex(SystemExit, "does not match"):
                        release.published("0.1.7", "expected", True)
                self.assertEqual(request.call_args_list[0].args[0].full_url,
                                 "https://crates.io/api/v1/crates/sundiald/0.1.7")

    def test_existing_version_cannot_be_published_without_resume(self):
        with patch.object(release, "urlopen", return_value=io.BytesIO(b"{}")):
            with self.assertRaisesRegex(SystemExit, "already published"):
                release.published("0.1.7", "expected", False)


class VersionTests(unittest.TestCase):
    def test_increasing_versions_and_prereleases(self):
        self.assertEqual(release.choose("0.1.6", "patch"), "0.1.7")
        self.assertEqual(release.choose("0.1.7-rc.1", "patch"), "0.1.7")
        for value in ["0.1.6", "0.1.5", "01.2.3", "1.2.3-01", "1.2.3+build", "1.2.3-rc..1"]:
            with self.subTest(value=value), self.assertRaises(SystemExit):
                release.choose("0.1.6", value)


if __name__ == "__main__":
    unittest.main()
