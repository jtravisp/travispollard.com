# CFB forecast pipeline

Python data pipeline that ingests college football data, computes Elo ratings, and writes JSON to S3. It does not build or deploy the website. The Next.js routes under `../frontend/app/cfb/` read the JSON it produces.

## Commands

```bash
uv sync --extra s3               # install -- NOT a bare `uv sync`, see below
uv run pytest                    # all tests
uv run pytest tests/test_sagarin_parser.py   # parser only
uv run ruff check --fix .        # lint
terraform -chdir=terraform plan  # infra
```

## Hard rules

**IMPORTANT: Raw source data is immutable.** Every fetch writes the unmodified bytes to S3, date-partitioned, before anything parses them. Never parse-and-discard.

**Validation failures raise. They never return None, log-and-continue, or coerce.** A dropped row means a game silently vanishes from the training set and the published accuracy numbers become false. This is the one failure mode the whole project is designed to prevent.

**An unmapped team name is an error.** The crosswalk in `src/crosswalk/` is a versioned artifact with tests. Do not add fallback matching, fuzzy matching, or a default.

**Never hardcode home-field advantage.** Read it from the source snapshot. See the `sagarin-format` skill.

**The prediction log at `data/predictions/` is append-only.** Never edit or delete a past prediction. The tamper-evident record is the point of the project.

## Boundaries

- This directory never writes to the site bucket.
- Terraform here has its own state, separate from the repo root. Do not reference the root state.
- The CloudFront distribution is owned by the root Terraform. Read its ID from SSM, never hardcode it.

## Conventions

- Ratings are floats but rank is the join key. Sagarin publishes ties in rating that are not ties in rank.
- All timestamps stored UTC, ISO 8601.
- Season and week are always explicit in filenames and schemas. Never infer "current".

## Gotchas

- **A bare `uv sync` prunes boto3 and breaks every S3-backed command.** boto3 is an optional extra
  (`[project.optional-dependencies] s3`) so the offline suite installs neither it nor botocore --
  which is why `uv sync --extra s3` is the sync command for this project. Without it,
  `--store s3://...` and the SSM credential read both fail. They now fail as a
  `MissingDependencyError` naming the fix rather than as a `ModuleNotFoundError` nine frames deep;
  if you ever see the raw traceback again, an optional import somewhere lost its
  `errors.optional_import` wrapper.
- CFBD free tier is 1,000 calls/month. Sync incrementally, back off on 429, and never call it from a test.
- Sagarin's page is pinned to HTTPS and redirects are refused. It served HTTP only until late 2026-11
  and reversed by 2026-12-02; if it moves again the fetch goes red naming the new location.
- CFBD can exchange home and away under an unchanged game id. `cfb score` refuses the game until it is
  recorded in `data/crosswalk/games-reoriented-<season>.yaml`. Check the stored line's own capture
  before filling in `line_home`: the line may already be the right way round.
- Tests use fixtures in `tests/fixtures/`. No network calls in tests, ever.

## AWS: set `AWS_PROFILE` in every shell

**Account `679878703800`, profile `tp-site`, region `us-east-1`** — except the Terraform state bucket
`travispollard.com-tf-state`, which is `us-west-2` and is the only thing that is.

`AWS_PROFILE` does not persist between commands here: each shell starts without it, so anything touching
AWS needs it set on the command or exported in that shell first.

```bash
export AWS_PROFILE=tp-site
aws sts get-caller-identity --query Account --output text   # expect 679878703800
```

**Confirm the account before believing an empty result.** A second account, `100611042748`, is reachable
under the similarly-named `jtravisp` profile. Commands aimed at it succeed — they list, read and assume
without error — and simply return nothing, because the buckets and parameters are not there. There is no
access-denied to tell you. An unexpectedly empty `s3 ls` or a missing SSM parameter is the symptom to
check this first, not last.
