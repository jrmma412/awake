# Releasing

1. In a pull request: set `VERSION` in `awake` and `linux/awake` (they must match), set `REF` in
   `install.sh` and `linux/install.sh` to the new `vX.Y.Z`, and add a `## X.Y.Z (date)` section at the
   top of `CHANGELOG.md`. Merge it once the checks pass.
2. Tag the merge commit on `main` and push the tag:

   ```
   git switch main && git pull
   git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z
   ```

That push starts the `release` workflow (`.github/workflows/release.yml`), which:

- checks the tag matches both `VERSION` lines, both installer pins and the changelog, and is on `main`;
- runs the tests on Linux and macOS;
- only if they pass, creates the GitHub release with that changelog section as its notes, and commits
  `Formula: pin to vX.Y.Z` to `main` (the tag and its commit hash, via `scripts/pin-formula.sh`).

Homebrew users tap this repository, so that commit is what `brew upgrade awake` picks up.

If a run fails (for example GitHub had no macOS runner), fix the cause and re-run it from the Actions
tab, or use "Run workflow" on `release` with the tag. Steps that are already done are skipped.
