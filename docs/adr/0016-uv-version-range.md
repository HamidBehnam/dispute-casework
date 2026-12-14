# ADR 0016: uv version range

Status: Accepted. Supersedes 0001 in part: the sentence "Its version is pinned in `pyproject.toml` and read by the setup action, so local and CI runs use the same binary."; in its Context, "every tool version is pinned so that local and CI results match", uv as one of those tools; in "uv 0.13.13 for dependency resolution, the lockfile, interpreter installation and task running, with `uv_build` as the build backend.", the version as the only one in use; and in "Tools are pinned exactly in `pyproject.toml`; runtime dependencies use floors, with `uv.lock` as the exact pin.", uv as one of those tools.

## Context

ADR 0001 pinned uv to one version through `required-version`, and uv exits with an error when its own version does not meet that setting. Dependabot updates `uv.lock` with the uv its updater ships, 0.13.7 on 2026-12-13, not with this repository's. Under the pin `==0.13.13` uv 0.13.7 refuses to run, so Dependabot cannot update a locked Python package.

## Decision

- `required-version` is `>=0.13.7`: the version Dependabot ships, and the lowest one shown to work on this repository. It has no upper bound.
- CI installs uv 0.13.13, set by the `version` input of the setup action. The image copies uv 0.13.13 from its official image, pinned by tag and digest in the `Dockerfile`.
- Dependabot's weekly minor and patch updates of the Python packages outside `dev-tools` form one group, `python-packages`. A major update of such a package comes as its own pull request, and no group applies to security updates; a package that `dependabot.yml` ignores gets no version-update pull request.

## What it does

The range admits Dependabot's uv, today's and later ones. The setup action takes its `version` input before it looks at `pyproject.toml`, so the range does not move CI's uv. A lock file whose schema version is newer than CI's uv supports fails `uv sync --locked`, the first uv command in CI.

## What it changed and what it costs

- In a copy of the repository with the range, uv 0.13.7 updated one locked package, and uv 0.13.13 accepted the lock file it wrote. This does not show a Dependabot job passing: none had run under the range when this was written.
- A developer's uv may be any version from 0.13.7 on, so local and CI runs can use different versions.
- uv's version is now written in the workflow and in the `Dockerfile`, and nothing compares the two; the exact pin made uv refuse to run in either place at another version. They must be changed together.
- `uv.lock` is unchanged.

## Why it over the alternatives

- A range over the exact pin with updates made by hand: security updates would also wait for someone to make them; reliability decided.
- A range over an exact pin equal to Dependabot's version: CI, the image and every developer would have to move each time Dependabot's uv does, and updates would stop until they had; reliability decided.
- No upper bound over `<0.14`: the bound would stop the updates again once Dependabot ships uv 0.14, and it is not needed to catch a lock file CI cannot read, since uv rejects a newer schema version itself; correctness decided.
- The `version` input over leaving the action to read `pyproject.toml`: for a minimum without an upper bound the action installs the latest uv, so CI would change version without a commit; reliability decided.
- One group over a pull request per package: one pull request carries all of the group's updates in one lock file, so CI tests them together before they merge; correctness decided.
