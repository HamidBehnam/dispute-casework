# ADR 0014: Python 3.15

Status: Accepted. Supersedes 0001 in part: the sentence "Python 3.13, pinned by minor in `.python-version`."

## Context

ADR 0001 pinned Python 3.13 by minor and said that moving to Python 3.14 is recorded in a new ADR, after the suite has been run on it; this ADR does the same for the move to 3.15. Python 3.15.0 was released on 2026-10-09 and 3.15.3 on 2026-12-08; PEP 790 schedules bugfix releases of 3.15 until October 2028 and source-only security releases until about October 2031.

Eight locked packages published no wheel for CPython 3.15 at their locked versions, and pydantic 2.13.5 pinned one of them exactly. These nine were moved first, on Python 3.13, to releases that install on 3.15 from a wheel: pydantic 2.13.5 to 2.14.4 with the pydantic-core it pins, 2.46.5 to 2.50.5; asyncpg 0.31.0 to 0.32.0; fastavro 1.12.2 to 1.13.1; ormsgpack 1.12.2 to 1.13.1; pyyaml 6.0.3 to 6.0.4; uuid-utils 0.17.1 to 0.20.0; zstandard 0.25.0 to 0.26.0; and pytrec-eval-terrier 0.5.10 to 0.5.11, whose version line is the only change in the two results files that record it.

## Decision

- `.python-version` is `3.15`, `requires-python` is `">=3.15"`, and the image is built from `python:3.15-slim`, pinned by the digest of its multi-platform index; the three and the lock change in one commit.
- `uv.lock` is solved for `>=3.15` with no package version or source changed: the resolution forks for 3.13 and 3.14, the one dependency that applied only below 3.15 and the wheels for interpreters below 3.15 leave it.
- uv stays at 0.13.13, whose managed CPython 3.15 is 3.15.2.
- ruff takes its target from `requires-python`, now py315: three quoted return annotations in the tests lose their quotes (UP037) and one `except` clause takes the unparenthesized form.
- The bank seed is regenerated on 3.15 by its command; only its `source` line changes.

## What it does

`.python-version` and the image name one minor, 3.15; `requires-python` makes 3.15 the minimum, and the lock is solved for 3.15 and later.

## What it changed and what it costs

- On macOS arm64 with uv's managed 3.15.2, every locked dependency for that platform installed from a wheel with source builds refused, and ruff, mypy, the suite and pip-audit passed; the suite's counts equal those on 3.13.
- The image built locally for linux/arm64 runs 3.15.3, installed every dependency from a wheel and imports the application; it was not started against a database.
- 26 of the 41 direct dependencies admit 3.15 in `requires_python` but do not list it among their classifiers at the versions locked on 2026-12-09, among them fastapi, uvicorn, langchain-core, langchain-openai, langchain-postgres, pydantic-settings, azure-identity and openai; they install on 3.15, and the suite passes with them.
- On 3.15 the suite reports deprecation warnings from deepeval 4.2.8 and cohere 7.2.0 for `asyncio.iscoroutinefunction`, which Python 3.16 is to remove, and a SyntaxWarning from deepeval when that module is first compiled; none comes from this repository's code.
- ruff 0.16.9 supports a py315 target as a preview only, and warns that its support for Python 3.15 is under development and may be unstable.
- The files in `docs/results` record runs made on Python 3.13 and are not regenerated.
- The deployed Container App keeps its Python 3.13 image until an image is next built and deployed.

## Why it over the alternatives

- `>=3.15` over `>=3.13`: `requires-python` declares the minimum supported version, and 3.13 and 3.14 are no longer run, so keeping them would declare support that nothing tests and keep the lock solved for them; correctness decided.
- `>=3.15` over `==3.15.*`: the upper bound would declare 3.16 unsupported without a run to show it, packaging guidance advises against an upper bound, and `.python-version` and the image already fix the minor in use; correctness decided, and the locked packages and ruff's target are the same under both.
