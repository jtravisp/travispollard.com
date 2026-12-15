"""The exception hierarchy (SPEC-phase0 section 9).

Every failure in this package raises. Nothing here is caught to log-and-continue:
a validation failure demoted to a warning is the exact failure mode the project
exists to prevent. Any ``CfbError`` reaching the CLI is exit 1 and a red workflow.

Almost every error below is a *data* fault -- a page that changed shape, a name
nothing maps, a result the model has no answer for. ``MissingDependencyError`` is
the one environment fault, and it is here for the same reason the others are:
SPEC 9 promises a message and no traceback, and it does not carve out the
failures that are the operator's fault rather than the data's.
"""

from collections.abc import Iterator
from contextlib import contextmanager


class CfbError(Exception):
    """Base for every error this package raises."""


class MissingDependencyError(CfbError):
    """An optional dependency is not installed.

    ``boto3`` is an extra (``uv sync --extra s3``) so the offline test suite --
    which is every test that runs without ``CFB_INTEGRATION=1`` -- installs
    neither it nor botocore. The cost of that choice is this failure, and a bare
    ``uv sync`` prunes the extra and causes it.

    **The traceback was the problem, not the error.** Unwrapped, a missing boto3
    surfaced as a ``ModuleNotFoundError`` nine frames inside
    ``S3SnapshotStore.__init__`` -- technically accurate, and it named neither the
    extra nor the command that fixes it. Both call sites already said "uv sync
    --extra s3" in a docstring, which is exactly the wrong place: the person who
    needs it is at a terminal watching a stack trace, not reading the source.
    """


@contextmanager
def optional_import(module: str, *, extra: str, needed_for: str) -> Iterator[None]:
    """Turn an ``ImportError`` inside this block into a ``MissingDependencyError``.

    The same shape as ``models.validating``, and for the same reason: an exception
    from outside this package is not a ``CfbError``, so it misses the CLI's exit-1
    clause entirely and arrives as a traceback -- the one form SPEC 9 says a
    failure never takes.

    ``needed_for`` is not decoration. The two sites that use this fail at
    different moments -- one when a store is built, one on the first CFBD request
    of a run -- and "boto3 is not installed" alone does not tell anyone which
    command they were part-way through.
    """
    try:
        yield
    except ImportError as exc:
        raise MissingDependencyError(
            f"{module} is not installed, so {needed_for} cannot run.\n\n"
            f"    uv sync --extra {extra}\n\n"
            f"{module} is an optional extra, so the offline test suite installs neither it "
            f"nor its dependencies. A bare `uv sync` prunes it, which is the usual cause of "
            f"this. Original error: {exc}"
        ) from exc


class FetchError(CfbError):
    """Network, timeout, redirect, or non-2xx after retries."""


class EncodingError(CfbError):
    """No candidate encoding decoded the bytes and contained the marker strings."""


class SnapshotExistsError(CfbError):
    """A write targeted a raw key that already holds an object.

    Raw snapshots are write-once (SPEC 2.1). A new capture gets a new timestamped
    key; it never replaces one. Manifests are the documented exception and are
    written through ``put_json``, which does not raise this.
    """


class SnapshotNotFoundError(CfbError):
    """A read targeted a key the store does not hold."""


class ParseError(CfbError):
    """A source page did not match the schema the parser was written against."""


class DuplicateRankError(ParseError):
    """The same published rank appeared twice. Rank is the join key."""


class ValidationError(CfbError):
    """A parsed row failed model validation."""


class UnmappedTeamError(CfbError):
    """A source team name has no crosswalk entry."""


class ShadowRoleError(CfbError):
    """A model's role and the place it was about to appear disagree (SPEC-phase3 3.3).

    **``role`` is normative, not descriptive.** ``published`` forecasts reach
    ``/cfb/data/*``; ``shadow`` forecasts reach the append-only log and nothing
    else. That separation is the only thing standing between a challenger and the
    front page, and §6.4's four weeks of live pre-kickoff evidence cannot be
    assembled retroactively -- a shadow model that leaked onto a page would spend
    the property Phase 1 §1.1 gave up git to keep.

    So a leak is an error rather than a filtered row. This raises when a shadow
    model reaches a published artifact, when a log carries no published model at
    all, and when it carries more than one -- the last because "which forecast is
    the site showing" would then have no answer, and a reader would silently pick
    whichever came first.
    """


class RosterBasisError(CfbError):
    """A roster expectation could not name how it was formed (SPEC-phase3 3.2).

    ``basis`` is the load-bearing field of the roster schema and its values are
    not interchangeable. ``previous-game-starter`` is derived from a completed box
    score and is backfillable across the whole training window;
    ``depth-chart`` and ``reported-out`` are captured prospectively and exist only
    from the day this collector started running.

    **A mixed-era training set that cannot tell them apart silently means two
    different things**, which is the failure the schema exists to prevent -- and
    the one §3.2 calls "retrospective leakage wearing a feature's clothes". So a
    row whose basis is missing, unrecognised, or unsupported by the evidence
    behind it raises rather than defaulting to the backfillable value, which is
    the one a consumer would trust most and the one it would be most wrong about.
    """


class SupersessionError(CfbError):
    """The committed game-supersession record is malformed (SPEC-phase1 5.2).

    The record exists because CFBD does not always amend a game in place. A
    postponement can arrive as a *new* ``/games`` row with a new id while the
    retired id disappears, which leaves the prediction log filed under an id the
    results no longer contain -- both of §5.2's first two failure modes firing on
    one physical game.

    This is the error for the mapping itself being wrong, never for a join that
    failed: an unlisted id still raises ``UnscoredGameError`` exactly as before.
    The distinction matters because the record is the one place in the pipeline
    where a human asserts that two vendor ids are the same game, and an assertion
    nobody can check is worth less than the strict join it relaxes. So the loader
    refuses a chain, a self-reference, and two retired ids claiming one
    replacement -- each of which would quietly merge or lose a game -- and the
    scorer still compares the teams afterwards.
    """


class OrientationError(CfbError):
    """The committed home/away correction record is malformed (SPEC-phase1 5.2)."""


class StaleSlateError(CfbError):
    """The slate and the lines disagree about who is at home.

    Both are joined on the game id, which survives a home/away swap, so a spread
    signed for one orientation would be stored against the other and nothing
    downstream could tell. It happened twice in 2026, both times because the
    slate was days older than the lines.
    """


class UnratedTeamError(CfbError):
    """A game named a canonical team the ratings do not hold (SPEC-phase1 3.4).

    Distinct from ``UnmappedTeamError``, which is about a *name*. This one is
    about a name that resolved: the crosswalk knew it and the seed did not
    produce a rating for it, which means the seed missed a team or the two ran
    against different crosswalk versions. Defaulting the team to 1500 would rate
    it as exactly average for the rest of the season with nothing saying so.
    """


class SeedStateError(CfbError):
    """Seeding was asked to run against a snapshot that is not a preseason page.

    SPEC-phase1 3.2 makes seeding a once-per-season operation. A mid-season
    re-seed silently discards every result the ratings have learned from and
    reverts the season to August -- and it looks like a successful run, because
    266 teams come back rated. This refusal is the only thing between that and a
    rerun of the wrong command, which is why it has a name of its own rather than
    sharing ``ParseError`` with a page that failed to parse: nothing was wrong
    with the page.
    """


class EloDomainError(CfbError):
    """The update step was handed a game whose result it defines no behaviour for.

    Three cases, all of them SPEC-phase1 3.4 reaching the edge of what it
    specifies: a game with no result, a tie, and a rating gap past the
    margin-of-victory floor. None of them is a parse failure -- the row is
    well-formed and the model simply has no answer -- and each has a silent wrong
    answer sitting next to it (a null read as zero, a tie scored as an away win, a
    multiplier that inverts) which is the reason this raises instead.
    """


class ReplayError(CfbError):
    """A season could not be rebuilt from ``raw/`` (SPEC-phase1 3.5).

    Every instance is a statement about the snapshots rather than about the
    model: no preseason page to seed from, a game with no kickoff to order by, or
    no Sagarin snapshot preceding a game to take an HFA from.
    """


class StateMismatchError(CfbError):
    """A replay from ``raw/`` did not reproduce the stored Elo state.

    SPEC-phase1 3.5 makes this the difference between a cache and a second source
    of truth, and SPEC-phase1 11 step 5 is the check. It is always a red run: the
    stored object and the snapshots it claims to be derived from disagree, and
    nothing downstream can tell which of them the published numbers came from.
    """


class UnscoredGameError(CfbError):
    """A result and the prediction of it could not be joined (SPEC-phase1 5.2).

    Three shapes, and the accuracy page cannot survive any of them being a filter
    instead: a result with no prediction, a prediction whose game was played and
    whose result never came back, and an id that matched while the teams did not.

    The last is the one with no symptom. The join succeeds, the arithmetic runs,
    and every number produced is attributed to a different game -- most invisibly
    when the two teams are merely swapped, which inverts every sign and still
    reads as an ordinary row. Everything the page publishes is a mean, and a mean
    over a set that quietly lost or mis-filed a game is wrong in no way a reader
    can see.
    """


class StaleCaptureError(CfbError):
    """A week was scored against a ``/games`` capture taken before it closed.

    The mirror of ``UnscoredGameError`` and the reason it is not enough on its
    own. §5.2 decides "unplayed, or a join that failed" against when the results
    were captured, so a game that kicked off *after* the capture is legitimately
    unplayed and is left out of the week's means -- correct while the week is
    running, and a dropped row once the week is over.

    Nothing in the scored document distinguishes the two. A week whose Sunday
    night game was never captured produces a complete-looking record, a green
    run, and a mean over a set that is missing a game (SPEC-phase1 8.4).

    So the bound is the partition close: a capture taken after it has seen every
    game the week holds. Refusing to score without one is the only check that
    fires before the number is published rather than after.
    """


class UnknownProviderError(CfbError):
    """A ``/lines`` entry names a sportsbook this project has no mapping for.

    Skipping it would drop a line silently, and a book that has never appeared
    before is precisely when someone should look before its number reaches a
    published prediction. The message names the provider and the table to add it
    to, because the fix is one line and the reader should not have to find it.
    """


class WeekResolutionError(CfbError):
    """Season/week could not be resolved from the committed calendar."""


class StaleSourceError(CfbError):
    """A source's internal date stamp has not advanced."""


class CallBudgetExceeded(CfbError):
    """A collector tried to exceed its per-run API call budget."""
