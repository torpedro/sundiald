# Releasing sundiald

Releases are published manually to crates.io from a committed checkout. Run the
commands below from the repository root. Examples use `0.1.1`; substitute the
version being released throughout. For the first release, keep `0.1.0` if it has
not already been published.

sundiald depends on `flares-client` from crates.io. If this release needs client
behavior that is not yet published, release [flares](https://github.com/torpedro/flares)
first and update the dependency version here before continuing.

## One-time setup

Sign in to [crates.io](https://crates.io), verify your email, and create an
[API token](https://crates.io/settings/tokens) with permission to publish
`sundiald`. For subsequent releases, your account must be a crate owner.
For the first release, confirm the crate name is available.

```sh
cargo login
```

Paste the token at the prompt. Keep it out of the repository.
See Cargo's [publishing guide](https://doc.rust-lang.org/cargo/reference/publishing.html)
for account setup.

## 1. Choose the version

Use this project policy:

| Change | Version example |
| --- | --- |
| Compatible fixes or features before 1.0 | `0.1.0` → `0.1.1` |
| Breaking changes before 1.0 | `0.1.1` → `0.2.0` |
| First stable public interface | `0.x.y` → `1.0.0` |
| Compatible fixes after 1.0 | `1.0.0` → `1.0.1` |
| Compatible features after 1.0 | `1.0.1` → `1.1.0` |
| Breaking changes after 1.0 | `1.x.y` → `2.0.0` |

Consider CLI arguments, YAML configuration, HTTP API behavior, and persisted
state when assessing compatibility. Document migration steps for breaking changes.

## 2. Prepare and test

Start from the intended release branch with unrelated changes committed or set
aside. Update the README and examples for any changed behavior. Make sure
`CHANGELOG.md` records everything in this release under `## Unreleased`, including
migration steps for breaking changes; those entries become the release notes.

### Interactive helper

The helper requires Python 3 (standard library only), Git, Cargo, rustfmt, and
Clippy. Start on `main` with a clean working tree and full Git history. Local
`main` must match `origin/main`. Commit your code, documentation, and changelog
updates and push them before starting.

```sh
./release/make_release.py patch --dry-run
./release/make_release.py patch
```

Use `minor`, `major`, or an explicit version instead of `patch`, or omit the
argument to choose interactively. Versions must increase; build metadata is not
accepted. A patch bump from a prerelease selects its stable version.

The helper checks the remote branch, existing tags, and crates.io before cloning
the checkout into a temporary directory. In that clone it updates `Cargo.toml`
and `Cargo.lock`, moves `## Unreleased` entries under a dated version heading,
and runs formatting, strict Clippy, tests, and package verification. Build output
stays in the temporary clone, including when `CARGO_TARGET_DIR` is set. Only this
disposable preparation clone uses `--allow-dirty` for package verification.

After verification, it displays the release diff, commit-based notes, and the
remaining actions. `--dry-run` stops here without changing the checkout, pushing,
uploading, or tagging; it still needs network access for registry and remote
checks and may download dependencies.

A normal run asks once, **Proceed with release?**, then:

1. Applies the verified version/changelog changes and commits as `sundiald VERSION`.
2. Pushes that exact commit to `origin/main`.
3. Publishes to crates.io.
4. Creates an annotated `vVERSION` tag and pushes it to `origin`.

It checks that the committed source matches what was verified and stops if the
branch, working tree, or remote changes unexpectedly. Declining confirmation or
failing verification leaves the original checkout unchanged. A failed later step
may leave a release commit, upload, or tag already completed.

To continue after such a stop, keep the release commit at HEAD and run:

```sh
./release/make_release.py --resume
```

Resume repeats verification without bumping the version. If crates.io already
has that version, the helper checks the uploaded crate's recorded Git commit
before skipping publication. Existing tags must point to the same commit. It
performs only the remaining actions, or reports `Release already complete.`
Use `--resume --dry-run` to inspect the remaining work without making changes.

For an authentication failure, follow the helper's `cargo login` instructions;
never include a token in the repository or command history. After successful
publication and tagging, continue with the GitHub announcement in step 5 and the
public installation check in step 6. The helper does not create a GitHub release
or install the public crate.

### Manual preparation

If releasing without the helper, update `Cargo.toml`, run `cargo check` to refresh
`Cargo.lock`, and move the changelog entries under a dated version heading. Then:

```sh
cargo fmt --all --check
cargo clippy --all-targets --locked -- -D warnings
cargo test --all-targets --locked
git diff --check
git diff -- Cargo.toml Cargo.lock CHANGELOG.md
```

Keep `Cargo.lock` committed. Review unexpected dependency changes; a version bump
does not require a general `cargo update`. Stage release files explicitly:

```sh
git add Cargo.toml Cargo.lock CHANGELOG.md
git commit -m "sundiald 0.1.1"
git status --short
```

The final status output should be empty. Keep this commit checked out through
publishing and tagging, and continue with step 3.

## 3. Verify the package

```sh
cargo package --list --locked
cargo publish --dry-run --locked --registry crates-io
```

Review the file list for the source, README, license, examples, and lockfile.
The dry run packages and builds the extracted crate without uploading it. Fix
any errors or relevant warnings, commit the fixes, and repeat the checks. Release
checks should run without `--allow-dirty` or `--no-verify`.
See the [cargo publish reference](https://doc.rust-lang.org/cargo/commands/cargo-publish.html).

## 4. Publish

Push the release commit to the intended remote branch, then publish:

```sh
git push
cargo publish --locked --registry crates-io
```

Confirm the version appears on [crates.io](https://crates.io/crates/sundiald).
If Cargo times out waiting for the index, check the registry before retrying:
the upload may already have succeeded. Published versions cannot be overwritten.
See the [cargo publish reference](https://doc.rust-lang.org/cargo/commands/cargo-publish.html)
and [publishing guide](https://doc.rust-lang.org/cargo/reference/publishing.html).

## 5. Tag and announce

`release/make_release.py` creates and pushes the tag after successful publication as
part of the confirmed release. To do it by hand, tag the same commit:

```sh
git tag -a v0.1.1 -m "sundiald 0.1.1"
git push origin v0.1.1
```

Create a GitHub release for that tag, using the changelog entries for this version
as its description and including any migration steps.

## 6. Verify the public installation

Install from crates.io in a fresh directory, so the source checkout cannot mask
missing files:

```sh
cargo install sundiald --version '=0.1.1' --locked
sundiald --help
```

Installation builds the executable. Configuring and enabling the systemd service
is a separate step described in the README.

## Correcting a published release

Fix the issue and repeat this process with a new version. Preserve existing tags
so each continues to identify the source that was published. If a release has a
serious defect, consider yanking that version:

```sh
cargo yank sundiald --version 0.1.1 --registry crates-io
```

Yanking does not uninstall existing binaries or remove the published source.
Explain the issue and replacement version in the release notes.
