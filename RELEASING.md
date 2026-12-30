# Releasing

How to cut a release of this template's `main` branch. This is a manual, checklist-driven procedure — no release tooling/automation is involved.

## When to release

Release little and often: whenever `dev` has a meaningful batch of base improvements, rather than letting changes pile up. A small release means a small update for each project built on this template. A monthly look, alongside the Dependabot batch, keeps it from slipping.

Generic changes (theme, layout, shared components, dependency updates) belong here, on `dev`, so every project gets them. A project branch carries only what's specific to that project; the less it carries, the cheaper each update is.

## Choosing the version number

This repo follows [SemVer](https://semver.org/) (`MAJOR.MINOR.PATCH`):

- **MAJOR** — breaking changes to the template's public surface: API route contracts, required env vars, auth dependency signatures (`app/auth.py`), or a DB schema change that isn't a straightforward `alembic upgrade head`
- **MINOR** — new features or additions that stay backwards-compatible
- **PATCH** — bug fixes, dependency/security updates, docs-only changes

## Steps

1. **Batch the dependency updates.** Dependabot targets `dev`. Just before a release, combine its open PRs into one issue and one PR on `dev`, and close the originals, so the release carries them.
2. Open an issue for the version bump and cut an `issue_NNN` branch from `dev`. On that branch, set the `version` field in `pyproject.toml`'s `[tool.poetry]` section to `X.Y.Z`. Commit, PR into `dev`, and merge via the GitHub UI. (The bump can't go in the release PR itself: that PR's source branch is `dev`, and nothing is pushed directly to `dev`.)
3. Confirm CI is green on `dev`.
4. Open a PR from `dev` into `main` via the GitHub UI, titled `Release vX.Y.Z`.
5. Get the PR reviewed and merge it into `main` via the GitHub UI, with **Create a merge commit**.
6. On the resulting `main` commit, create and push an annotated tag:

   ```bash
   git checkout main
   git pull
   git tag -a vX.Y.Z -m "vX.Y.Z"
   git push origin vX.Y.Z
   ```

7. Create a GitHub Release from that tag, reviewing/editing the generated notes for clarity:

   ```bash
   gh release create vX.Y.Z --generate-notes
   ```

8. **Take the release into each project straight away**, as the next section describes. The target is within days.

## Taking a release into a project

Each project branch follows `main`: `<project>` and `<project>_dev` (e.g. `openrvdas` and `openrvdas_dev`) contain the latest release of `main` plus the project's own commits. A release is taken in by **merging** it into `<project>_dev`, never by rebasing. Nothing is rewritten or force-pushed, so commits that downstream releases pin stay on the branch, and conflicts are resolved once, in the merge commit.

No backend release has been taken in this way yet. vite-react-template's v2.0.2 is the worked example: vite-react-template #222 (tracking), #223 (the merge), #224 (the sync), and OpenRVDAS #871 (the pin).

1. **Open a tracking issue** in this repo: "Update `<project>` to vX.Y.Z".
2. **Merge.** Cut `issue_NNN` from `<project>_dev`, then merge the release tag:

   ```bash
   git merge --no-ff vX.Y.Z
   ```

   Resolve any conflicts, keeping the project's intent and `main`'s improvements. **Don't hand-merge lockfiles:** run `poetry lock` (take either side's `poetry.lock` first, then regenerate it), and bring `requirements.txt` in line with `pyproject.toml` as `CLAUDE.md` describes.
3. **Check:** black, isort, flake8, mypy and the tests, as CI runs them, and the backend running on an install of the project, including the endpoints the release touched. Note in the tracking issue what conflicted and how each was resolved.
4. **PR into `<project>_dev`,** merged with **Create a merge commit**. Not squashed: a squash would drop `main`'s commits from the branch's history, so it would no longer follow `main`.
5. **Sync PR from `<project>_dev` into `<project>`,** with **Create a merge commit**, as for any sync.
6. **Bump the pin in the project:** for OpenRVDAS, a PR against `dev` moving `web_backend`. If both templates released, bump both pins in one PR.
7. **Close the tracking issue,** with the conflicts and what was checked.

### Checking the result

After the merge, `main` is an ancestor of the branch:

```bash
git merge-base --is-ancestor vX.Y.Z origin/<project>_dev && echo follows main
git log --oneline vX.Y.Z..origin/<project>_dev    # the project's own commits
git diff vX.Y.Z...origin/<project>_dev            # the project's own changes
```

### Previewing unreleased `dev` changes in a project

Project branches never contain unreleased `dev` changes. To see one in a project before it's released, merge `dev` into a local copy of `<project>_dev` and build that. Don't push it or pin it: the change reaches the project with the next release.

## Downstream submodule pins

A downstream project pins exact commits of this repo as a submodule: each OpenRVDAS release records one `web_backend` commit. Merging releases never rewrites `<project>` or `<project>_dev`, so those commits stay reachable. Two safety nets remain:

- **OpenRVDAS tags its pins** here as `openrvdas-<version>` when it releases, and its CI checks that each pinned commit is on a branch or tag (`scripts/check_submodule_pins.sh` in OpenRVDAS).
- **`scripts/check-downstream-pins.sh`** checks every downstream release's pin from this side. Run it, with the downstream repo checked out next to this one, if a project branch is ever rewritten:

  ```bash
  scripts/check-downstream-pins.sh ../openrvdas web_backend openrvdas
  ```

  It prints nothing when every pinned commit is on a branch or tag. Tag each `UNTAGGED` commit as `<project>-<newest pinning release>-pin`, listing the pinning releases in the tag's message, and push the tag. A `MISSING` line means GitHub no longer has the commit: raise it in the project repo.

## Notes

- The tags `v0.0.1`/`v0.0.2` predate this procedure. `v1.0.0` was tagged manually, ahead of this document existing, reconciling the `pyproject.toml` version field (which already read `1.0.0` with no corresponding tag) with actual release history — treat it as the first release under this procedure in spirit, even though this doc didn't exist yet when it was cut.
- This procedure covers `main` only. `<project>` branches (e.g. `openrvdas`) aren't independently tagged or released: they follow `main` by merging each release (see [Taking a release into a project](#taking-a-release-into-a-project)). Per-project releases, if ever needed, would be a separate addition to this doc.
- Through v2.1.0, releases were taken into projects by rebasing `<project>_dev` onto `main` and force-moving `<project>`. That rewrote history, which orphaned commits pinned by OpenRVDAS releases; they were recovered and tagged `openrvdas-<release>-pin`. The change to merging is OceanDataTools/openrvdas#868.
- GitHub only auto-closes an issue referenced with a closing keyword (`Closes #N`) in a PR once the commit reaches the repository's **default branch** (`main`), not when the PR merges into `dev`, and even then doesn't always fire reliably. Per `CLAUDE.md`'s Branching & PR Workflow, don't rely on this — close the issue manually as soon as its `issue_NNN` → `dev`/`<project>_dev` PR merges, rather than waiting for a release.
