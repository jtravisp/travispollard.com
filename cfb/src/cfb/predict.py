"""The prediction log (SPEC-phase1 4).

One object per week holding every game on that week's slate, written before
kickoff and never replaced. SPEC-phase1 1.1 reversed the PRD's plan to commit
these to git; what survives the reversal is the property, not the mechanism:

    write-once keys      a regenerate is a new object, the first one stays
    IfNoneMatch on PUT   two runs racing cannot clobber each other
    no s3:DeleteObject   the pipeline has no verb that removes one

So a prediction written Thursday at 12:00 cannot become a different prediction on
Sunday at 18:00. Both exist, both are timestamped, and the accuracy page is
computed from whichever one preceded the game.

**The ``model`` block is the point of the document.** §4.2: "a prediction that
cannot be re-derived is an assertion, not a record." It names the exact Sagarin
manifest the HFA came from, the exact page the season was seeded from, and the
exact Elo state object the run started from -- so any number in here can be
recomputed from ``raw/`` months later, by someone who does not trust it.

**Everything the model produces is from the home team's perspective**, including
at neutral sites where "home" is whatever CFBD says (§4.2). One convention,
stated once, so nothing downstream carries sign-flipping logic.

**The one exception is ``market_line``, and it is deliberate.** CFBD signs a
spread the other way -- negative favours the home team -- and the value is stored
exactly as published rather than converted on the way in, so the document records
what the vendor said. ``sources.market_home_margin`` is the single place the two
conventions meet.
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cfb.crosswalk import Crosswalk
from cfb.crosswalk import load as load_crosswalk
from cfb.elo import SCHEMA_VERSION, Game, constants_of
from cfb.elo import predict as forecast
from cfb.elo.state import previous_state
from cfb.errors import ReplayError, ShadowRoleError, StaleSlateError, UnmappedTeamError
from cfb.models import Manifest, SagarinSnapshot, validating
from cfb.sources import (
    HFA_COLUMN,
    RawGame,
    RawGameLines,
    hfa_at,
    hfa_manifests,
    market_line_for,
    sagarin_manifests,
    sagarin_snapshot,
    week_lines,
    week_position,
    week_slate,
)
from cfb.storage import SnapshotStore

__all__ = [
    "INDEX_KEY",
    "PUBLISHED_MODEL",
    "Forecast",
    "parse_predictions",
    "upgrade_to_v3",
    "ModelBlock",
    "PredictedGame",
    "PredictionIndex",
    "PredictionLog",
    "index_entries",
    "predict_week",
    "prediction_generations",
    "prediction_key",
    "merge_generations",
    "predictions_to_score",
    "read_predictions",
    "rebuild_index",
    "write_predictions",
]

#: SPEC-phase1 4.1. The one mutable object in the layout, so the publish step and
#: the site do not have to list a prefix.
INDEX_KEY = "predictions/index.json"

_STRICT = ConfigDict(strict=True, extra="forbid", frozen=True)

#: Second resolution and no colons, matching every other key this project builds.
_STAMP_FORMAT = "%Y-%m-%dT%H%M%SZ"


#: The forecasting system whose numbers the site shows, and the key its per-game
#: forecast is filed under. Named once so the reader, the writer and the v2 upgrade
#: cannot disagree about it.
PUBLISHED_MODEL = "elo"


class ModelBlock(BaseModel):
    """What produced the numbers, in enough detail to reproduce them (§4.2).

    **One entry per forecasting system since SPEC-phase3 3.3**, each carrying its
    own constants and provenance -- the shape ``ModelConstants`` already
    established for ``EloState``.
    """

    model_config = _STRICT

    #: No longer ``Literal["elo"]``: the log has to be able to name a challenger
    #: before there is one, which is the entire point of building the slot early.
    name: str = Field(min_length=1)
    #: **Normative, not descriptive** (SPEC-phase3 3.3). ``published`` forecasts
    #: reach ``/cfb/data/*``; ``shadow`` forecasts reach this log and nothing else.
    #:
    #: Defaulted to ``published`` so a v2 document -- which predates roles and had
    #: exactly one model, the one on the site -- upgrades to the truth about
    #: itself rather than to an assumption.
    role: Literal["published", "shadow"] = "published"
    #: SPEC-phase3 3.1, riding along in the same bump. ``None`` means the same
    #: value as ``elo_per_point``, which is what every log written before this
    #: field existed actually used.
    probability_scale: float | None = None
    #: A challenger's own version and lineage. ``None`` for the Elo champion,
    #: which is versioned by this repository rather than by an experiment record.
    version: str | None = None
    base: str | None = None
    fitted_from: str | None = None
    #: ``float``, not ``int``, since SPEC-phase2 4.2 made these fitted: a grid
    #: search has no reason to land on a whole number and 4.1's own example
    #: carries 17.5. Stored logs holding integers still load -- pydantic's strict
    #: mode accepts an int for a float -- so no written document changes meaning.
    #: Elo's own constants. Optional because a challenger has none of them and a
    #: block that required them could not describe one -- but every field stays
    #: required *in practice* for the published Elo model, which `predict_week`
    #: always fills. ``float``, not ``int``, since SPEC-phase2 4.2 made these
    #: fitted: a grid search has no reason to land on a whole number.
    elo_per_point: float | None = Field(default=None, gt=0)
    k: float | None = Field(default=None, gt=0)
    #: The value used for every game in this slate, and the manifest it came from.
    #: One per run rather than one per game -- see ``predict_week``.
    hfa: float | None = None
    hfa_source: str | None = None
    seeded_from: str | None = None
    elo_state: str | None = None
    #: The Sagarin page the benchmark margins were read off. Not in §4.2's example,
    #: and it belongs: ``sagarin_predictor_margin`` is a number from a source, and a
    #: number whose source the document cannot name is the thing the model block
    #: exists to prevent.
    sagarin_predictions_from: str | None = None
    #: The ``/lines`` capture the market lines came from, or ``None`` when the week
    #: has none stored. Same reasoning as the field above.
    market_lines_from: str | None = None


class Forecast(BaseModel):
    """What one model said about one game (SPEC-phase3 3.3).

    **Only the numbers a model produces live here.** The kickoff, the teams, the
    market line and Sagarin's margin stay on ``PredictedGame`` because they are
    facts about the game rather than claims about it -- two models forecasting the
    same fixture read the same line, and duplicating it per model would create two
    places for it to be different.

    ``extra="allow"`` rather than ``forbid``, uniquely in this project, and the
    reason is the slot this whole section exists to build: a challenger publishes
    numbers Elo has no name for -- §3.3's own example carries ``sigma`` on the
    NGBoost block -- and a log that refused them could not hold the model it was
    built to hold. The fields below are still validated; anything extra is carried
    verbatim and read by nothing until something declares it.
    """

    model_config = ConfigDict(strict=True, extra="allow", frozen=True)

    predicted_margin: float
    #: Unclamped. §3.7's ``[0.001, 0.999]`` is presentational and applied at
    #: publish; the Brier scores of §5.3 are computed on what the model said.
    win_probability: float
    #: Full precision, not the rounded values §4.2's example shows. Rounding here
    #: would make the row unable to reproduce its own margin. ``None`` for a model
    #: that has no Elo ratings behind it.
    elo_home: float | None = None
    elo_away: float | None = None


class PredictedGame(BaseModel):
    """One game's forecast (§4.2). Home perspective throughout.

    **Since SPEC-phase3 3.3 the model-produced numbers live in ``forecasts``**,
    keyed by model name, so a shadow challenger's opinion can sit beside the
    published one in the same append-only row.

    ``predicted_margin``, ``win_probability``, ``elo_home`` and ``elo_away``
    remain readable as attributes and mean what they always meant: **the published
    model's** numbers. Everything downstream -- scoring, the board, the site --
    reads them and none of it needed changing, which is what keeps a schema bump
    from becoming a rewrite of the pipeline that depends on it.
    """

    model_config = _STRICT

    cfbd_game_id: int
    kickoff: datetime
    #: Canonical ids, never vendor names. ``cfbd_game_id`` is the one vendor
    #: identifier in the document, and §5.1 explains why it has to be.
    home: str = Field(min_length=1)
    away: str = Field(min_length=1)
    neutral_site: bool
    #: One entry per model that forecast this game, keyed by ``ModelBlock.name``.
    forecasts: dict[str, Forecast]
    #: The market spread **exactly as CFBD published it**, which is the opposite
    #: sign convention to ``predicted_margin``: negative here means the home team
    #: is favoured. Stored verbatim so the document records what the vendor said;
    #: ``sources.market_home_margin`` is the only place the two are reconciled.
    #:
    #: Named ``market_line`` rather than ``closing_line`` because there is no
    #: closing line to have. The response carries ``spread`` (the price at the
    #: moment of capture) and ``spreadOpen``, and nothing else -- a Thursday fetch
    #: cannot know a number that does not exist until kickoff.
    #:
    #: ``None`` when no book priced the game. **Never zero**: zero is a pick'em,
    #: which is a real and very different claim.
    market_line: float | None
    #: Which book ``market_line`` came from, resolved through
    #: ``sources.PROVIDERS``. ``None`` exactly when ``market_line`` is. This is
    #: what makes §6.3's ``line_source`` a fact rather than a guess.
    market_line_source: str | None
    #: Sagarin PREDICTOR, home perspective, benchmark only and an input to
    #: nothing (§1.2). ``None`` when the game is not on the page.
    sagarin_predictor_margin: float | None

    @property
    def published(self) -> Forecast:
        """The forecast the site shows, and the one every mean is computed over."""
        try:
            return self.forecasts[PUBLISHED_MODEL]
        except KeyError:
            raise ShadowRoleError(
                f"game {self.cfbd_game_id} carries forecasts from "
                f"{sorted(self.forecasts) or 'no model at all'} and none from "
                f"{PUBLISHED_MODEL!r}. A row with only shadow forecasts has nothing "
                f"the site may show, and scoring it would grade a model that has not "
                f"served its four weeks (SPEC-phase3 3.3)."
            ) from None

    @property
    def predicted_margin(self) -> float:
        return self.published.predicted_margin

    @property
    def win_probability(self) -> float:
        return self.published.win_probability

    @property
    def elo_home(self) -> float | None:
        return self.published.elo_home

    @property
    def elo_away(self) -> float | None:
        return self.published.elo_away


class PredictionLog(BaseModel):
    """One week's predictions, as stored (§4.2)."""

    model_config = _STRICT

    schema_version: int = Field(ge=1)
    season: int = Field(ge=1869)
    week: str = Field(min_length=1)
    generated_at: datetime
    #: The earliest kickoff this log forecasts, when it covers less than the
    #: whole week. ``None`` means it covers the slate entire, which is the
    #: ordinary case and what every log written before this field existed means.
    #:
    #: **A pipeline that comes online mid-week can only forecast what has not
    #: happened**, and §4.1's "every game on that week's slate" was written
    #: assuming that never happens. CFBD's week 1 of 2026 is ten days long and
    #: spans two Saturdays, so a run on the first of them legitimately covers
    #: half a week. `scoring` reads this to tell a game nobody could have
    #: forecast from a join that failed.
    forecast_from: datetime | None = None
    #: One entry per forecasting system (SPEC-phase3 3.3). Exactly one carries
    #: ``role: "published"``; the rest are shadows and reach no page.
    models: list[ModelBlock]
    games: list[PredictedGame]

    @model_validator(mode="after")
    def _exactly_one_published_model(self) -> "PredictionLog":
        published = [block for block in self.models if block.role == "published"]
        if len(published) == 1:
            return self
        if not published:
            raise ShadowRoleError(
                f"the week {self.week} log of season {self.season} carries "
                f"{len(self.models)} model(s) and none is published: "
                f"{sorted(block.name for block in self.models)}. A log of shadows "
                f"only has nothing the site may show (SPEC-phase3 3.3)."
            )
        raise ShadowRoleError(
            f"the week {self.week} log of season {self.season} carries "
            f"{len(published)} published models: "
            f"{sorted(block.name for block in published)}. "
            f"Which forecast the site shows would have no answer, and a reader "
            f"would silently take whichever came first (SPEC-phase3 3.3)."
        )

    @property
    def model(self) -> ModelBlock:
        """The published model's block.

        Kept as an attribute so every existing reader -- scoring, replay, the
        publisher, the CLI -- goes on meaning "the model whose numbers the site
        shows" without a single call site changing. A schema bump that forced nine
        files to be rewritten would be a much larger change to review for a
        property that was already true.
        """
        return next(block for block in self.models if block.role == "published")

    @property
    def shadows(self) -> list[ModelBlock]:
        """Every non-published model, in declaration order."""
        return [block for block in self.models if block.role != "published"]


class IndexEntry(BaseModel):
    """One season-week's newest prediction object."""

    model_config = _STRICT

    season: int
    week: str = Field(min_length=1)
    key: str = Field(min_length=1)
    generated_at: datetime


class PredictionIndex(BaseModel):
    """``predictions/index.json`` -- newest generation per week (§4.1).

    A pure projection of a key listing: every field is derivable from the keys
    themselves, so rebuilding it reads no prediction objects at all. That is what
    "derived and rebuildable from a listing" has to mean for it to be safe to
    overwrite -- an index built from the objects could disagree with them, and then
    the site would be serving one and the accuracy page computing from the other.
    """

    model_config = _STRICT

    schema_version: int = Field(ge=1)
    generated_at: datetime
    weeks: list[IndexEntry]


def prediction_key(*, season: int, week: str, generated_at: datetime) -> str:
    """``predictions/season=2026/week=04/2026-09-17T120000Z.json`` (§4.1)."""
    week_position(week)  # rejects a partition value that would open a second prefix
    return (
        f"predictions/season={season}/week={week}/"
        f"{generated_at.strftime(_STAMP_FORMAT)}.json"
    )


def predict_week(
    *,
    store: SnapshotStore,
    season: int,
    week: str,
    now: datetime,
    crosswalk: Crosswalk | None = None,
    crosswalk_dir: Path | None = None,
    hfa_manifest: Manifest | None = None,
    retrospective: bool = False,
) -> PredictionLog:
    """Forecast every week's slate. Does not write.

    **One HFA for the whole run, not one per game.** ``sources.hfa_for`` takes a
    game's own kickoff as the boundary, which is right for scoring a game that has
    already been played. A prediction run is different: it happens once, and it
    cannot use a snapshot that lands mid-week without claiming knowledge it did
    not have. `test_a_snapshot_landing_mid_week_is_not_used` pins that.

    The boundary is the first kickoff **among the games this run is forecasting**,
    which is the slate's first kickoff on any ordinary week. The two come apart
    only when a run happens partway through a week, and then the earlier number
    would be a boundary for games this document does not contain.

    The two rules agree in the ordinary week -- the Sagarin cron is Tuesday and
    games run Thursday to Saturday, so the newest capture before the first kickoff
    is also the newest before every later one.

    **The Elo state is the one before this week**, exactly as §4.2's example shows
    (a week 04 prediction naming ``elo/.../week=03/``). Nothing here advances the
    ratings: predicting a week must not depend on results from it.
    """
    resolver = crosswalk or load_crosswalk(season, data_dir=crosswalk_dir)
    target = week_position(week, label="--week")

    state = previous_state(store, season=season, week=week)
    if state is None:
        raise ReplayError(
            f"no stored Elo state before week {week} of season {season}, so there are no "
            f"ratings to predict from. Seed the season and bring the state up to date:\n"
            f"  uv run cfb elo seed --season {season}\n"
            f"  uv run cfb elo advance --season {season} --week <each completed week>"
        )

    slate, _ = week_slate(store, season, lambda raw: raw.order == target)
    if not slate:
        fetch_it = (
            f"\n  uv run cfb fetch cfbd --resource games --season {season} "
            f"--week {int(week)}"
            if week.isdigit()
            else ""
        )
        raise ReplayError(
            f"no games on the week {week} slate for season {season} under "
            f"raw/cfbd/season={season}/. An empty slate would write an empty, permanent, "
            f"write-once object rather than a prediction; fetch the week first:{fetch_it}"
        )

    # Sorted by kickoff so the document reads in the order the week happens. Elo
    # is path-dependent but nothing here folds anything, so this is presentational
    # -- unlike the identical sort in `replay`, which is load-bearing.
    slate.sort(key=lambda pair: (pair[0].start_date, pair[0].id))

    # **Games already under way are not forecast.** Predicting a game that has
    # kicked off is not a prediction, and on an ordinary Thursday this filter
    # removes nothing -- the whole slate is ahead. It matters exactly once per
    # season, and it mattered in 2026: CFBD's week 1 runs ten days across two
    # Saturdays, so a run during it covers the second Saturday and not the first.
    #
    # Before this, the HFA boundary below was the *slate's* first kickoff, and
    # week 1 was refused entire because one 08-27 FCS game predated the first
    # Sagarin capture this project ever took -- taking eight days of forecastable
    # games down with it, including Texas's.
    # `retrospective` is passed by `cfb backtest` and by nothing else. A backtest
    # grades a week the model was not live for, so every game in it has been
    # played and the filter below would empty the slate. It opts out here for the
    # same reason it supplies its own `hfa_manifest`: the honesty of a backtest
    # comes from where it is stored and how it is labelled, not from pretending
    # its inputs were available earlier than they were.
    ahead = slate if retrospective else [pair for pair in slate if pair[0].start_date >= now]
    played = len(slate) - len(ahead)
    if not ahead:
        raise ReplayError(
            f"every game on the week {week} slate for season {season} had already kicked "
            f"off at {now.isoformat()}, so there is nothing to forecast. A prediction "
            f"written after the games is not a prediction (SPEC-phase1 5.4); score the "
            f"week instead, or use `cfb backtest` to grade it retrospectively"
        )
    slate = ahead
    first_kickoff = slate[0][0].start_date

    lines, lines_keys = week_lines(store, season, lambda record: record.order == target)

    # `hfa_manifest` is supplied only by `cfb backtest`, which is explicitly
    # retrospective and cannot satisfy the rule below -- week 1 of 2026 opened
    # before this project had captured a single page. Passing it in rather than
    # adding a fallback keeps the default path strict: there is no branch here
    # that quietly relaxes §3.3 when it cannot be met.
    if hfa_manifest is None:
        hfa_manifest = hfa_at(
            hfa_manifests(sagarin_manifests(store, season)),
            before=first_kickoff,
            season=season,
            what=f"the week {week} slate, whose first kickoff is {first_kickoff.isoformat()}",
        )
    hfa = hfa_manifest.hfa[HFA_COLUMN]

    benchmark = _sagarin_margins(sagarin_snapshot(store, hfa_manifest), resolver)
    ratings = state.state.ratings

    # The constants the *state* was written under, not the season's current set
    # (SPEC-phase2 4.1). These ratings are on a scale, and a margin is an Elo gap
    # divided by that scale -- read the gap on one and divide by another and the
    # forecast is wrong by their ratio, silently and for every game. Reading it
    # off the document makes the pairing impossible to get wrong, and the model
    # block below then records what was actually used.
    constants = constants_of(state.state)

    games = []
    for raw, _ in slate:
        home = resolver.from_cfbd(raw.home_team)
        away = resolver.from_cfbd(raw.away_team)
        game = Game(
            cfbd_game_id=raw.id,
            home=home,
            away=away,
            neutral_site=raw.neutral_site,
            kickoff=raw.start_date,
        )
        prediction = forecast(ratings, game, hfa=hfa, constants=constants)
        # Joined on the game id, for SPEC-phase1 5.1's reasons: a game moves week
        # for weather and the two sources disagree about who is home at a neutral
        # site, and the id survives both. A game no book priced is simply absent.
        # What the id does *not* survive is the two captures disagreeing about who
        # is home, because the spread is signed for the home side.
        if raw.id in lines:
            _refuse_reversed_line(raw, lines[raw.id], resolver)
        market = market_line_for(lines[raw.id]) if raw.id in lines else None
        games.append(
            PredictedGame(
                cfbd_game_id=raw.id,
                kickoff=raw.start_date,
                home=home,
                away=away,
                neutral_site=raw.neutral_site,
                # One entry, because one model forecasts today. The slot exists
                # so that a challenger can be added here without the log, the
                # scorer or the site changing shape again (SPEC-phase3 3.3).
                forecasts={
                    PUBLISHED_MODEL: Forecast(
                        predicted_margin=prediction.predicted_margin,
                        win_probability=prediction.win_probability,
                        elo_home=ratings[home],
                        elo_away=ratings[away],
                    )
                },
                market_line=market[0] if market else None,
                market_line_source=market[1] if market else None,
                sagarin_predictor_margin=_benchmark_for(benchmark, home, away),
            )
        )

    with validating(f"prediction log for season {season} week {week}"):
        return PredictionLog(
            schema_version=SCHEMA_VERSION,
            season=season,
            week=week,
            generated_at=now,
            # Only when the log is partial. A full slate says nothing, so an
            # ordinary week's document is unchanged by any of this.
            forecast_from=first_kickoff if played else None,
            models=[ModelBlock(
                name=PUBLISHED_MODEL,
                role="published",
                probability_scale=constants.probability_scale,
                elo_per_point=constants.elo_per_point,
                k=constants.k,
                hfa=hfa,
                # The `.meta.json`, not the `.txt`: the HFA was read from the
                # manifest, and naming the page would point at bytes this run
                # never opened for that number.
                hfa_source=_manifest_key(hfa_manifest.snapshot_key),
                seeded_from=state.state.seeded_from,
                elo_state=state.key,
                sagarin_predictions_from=hfa_manifest.snapshot_key,
                market_lines_from=lines_keys[0] if lines_keys else None,
            )],
            games=games,
        )


def _refuse_reversed_line(raw: RawGame, record: RawGameLines, resolver: Crosswalk) -> None:
    """Raise unless the slate and the lines name the same home and away teams."""
    slate = (resolver.from_cfbd(raw.home_team), resolver.from_cfbd(raw.away_team))
    quoted = (resolver.from_cfbd(record.home_team), resolver.from_cfbd(record.away_team))
    if slate == quoted:
        return
    raise StaleSlateError(
        f"game {raw.id}: the slate has {slate[1]} at {slate[0]} and the lines have "
        f"{quoted[1]} at {quoted[0]}. A spread is signed for its home team, so storing "
        f"this one would invert it. The older capture is usually the wrong one; fetch "
        f"both again and re-run:\n"
        f"  uv run cfb fetch cfbd --resource games --in-progress\n"
        f"  uv run cfb fetch cfbd --resource lines --in-progress"
    )


def write_predictions(store: SnapshotStore, log: PredictionLog) -> str:
    """Store one week's predictions write-once. Returns the key.

    ``put_bytes``, so an existing key raises rather than being replaced (§4.1).
    That is the mechanism the whole integrity story rests on, and it is the same
    one ``raw/`` runs under.
    """
    key = prediction_key(season=log.season, week=log.week, generated_at=log.generated_at)
    store.put_bytes(key, log.model_dump_json(indent=2).encode("utf-8"), "application/json")
    return key


def upgrade_to_v3(payload: dict) -> dict:
    """A schema 2 prediction log, in the shape schema 3 reads (SPEC-phase3 3.3).

    **In memory, at the read boundary, and never written back.** ``predictions/``
    is append-only and tamper-evident -- Phase 1 §1.1 gave up git to keep the
    property that the public record is of forecasts made before kickoff, and
    rewriting eight stored documents to suit a newer reader would spend exactly
    that. The eight already written for weeks 1 and 2 of a live season are re-read
    every Monday by ``cfb score`` and ``cfb elo replay``; a reader that could not
    parse them would not be a schema bump, it would be the season's record
    becoming unreadable.

    Two moves, and both are faithful rather than assumed:

    * ``model`` becomes a one-entry ``models`` list with ``role: "published"``. A
      v2 log had exactly one model and it was the one on the site, so this is the
      truth about the document rather than a default applied to it.
    * each game's flat ``predicted_margin``/``win_probability``/``elo_home``/
      ``elo_away`` become a single ``elo`` entry in ``forecasts``.

    **A dict in and a dict out, rather than a pydantic validator**, and that is
    forced. A ``model_validator(mode="before")`` on a ``strict=True`` model makes
    every subsequent field validate under Python rules instead of JSON ones, so
    ``generated_at`` and every ``kickoff`` in the document stop parsing from their
    own ISO strings -- a failure with nothing to do with the upgrade, on fields the
    upgrade never touches. Proven by construction: a before-validator that returns
    its input unchanged breaks them just the same.
    """
    if payload.get("models") is not None:
        return payload

    upgraded = dict(payload)
    block = upgraded.pop("model", None)
    if isinstance(block, dict):
        upgraded["models"] = [{**block, "role": "published"}]
    elif block is not None:
        upgraded["models"] = [block]

    upgraded["games"] = [_upgrade_game(game) for game in upgraded.get("games", [])]
    return upgraded


def _upgrade_game(game: dict) -> dict:
    if not isinstance(game, dict) or "forecasts" in game:
        return game
    row = dict(game)
    forecast = {
        key: row.pop(key)
        for key in ("predicted_margin", "win_probability", "elo_home", "elo_away")
        if key in row
    }
    if forecast:
        row["forecasts"] = {PUBLISHED_MODEL: forecast}
    return row


def parse_predictions(data: bytes | str) -> PredictionLog:
    """Validate one prediction log's bytes, upgrading a v2 document on the way.

    Re-serialised after the upgrade so validation still runs in JSON mode, which
    is what lets ``strict=True`` read an ISO string as a ``datetime``. The cost is
    one round-trip through ``json`` on a ~50KB document; the alternative is a
    reader that rejects every log this project has written.
    """
    return PredictionLog.model_validate_json(json.dumps(upgrade_to_v3(json.loads(data))))


def read_predictions(store: SnapshotStore, key: str) -> PredictionLog:
    """One stored prediction log, validated at the boundary.

    These bytes were written by an earlier run rather than by the code reading
    them, so nothing guarantees they still match the schema this reader was built
    against -- the same reason ``elo.state.load_state`` validates. Since
    SPEC-phase3 3.3 that includes the schema *version*: a v2 document is upgraded
    in memory rather than refused.
    """
    with validating(f"prediction log at {key}"):
        return parse_predictions(store.get_bytes(key))


def prediction_generations(
    store: SnapshotStore, *, season: int, week: str
) -> list[tuple[datetime, str]]:
    """Every generation stored for one season-week, oldest first.

    Every one of them, not the newest. §4.1 makes these write-once precisely so a
    regenerate leaves both, and something has to be able to see both to choose
    between them -- which is what ``predictions_before`` does.

    Read from the keys, like ``index_entries``: the stamp in the key is what
    ordered the writes, and reading ``generated_at`` out of the objects to sort
    them would let a document's contents disagree with its own name.
    """
    found = []
    for key in store.list_keys(f"predictions/season={season}/week={week}/"):
        parsed = _parse_prediction_key(key)
        if parsed is None:
            continue
        _, parsed_week, generated_at = parsed
        if parsed_week == week:
            found.append((generated_at, key))
    return sorted(found)


def predictions_to_score(
    store: SnapshotStore, *, season: int, week: str
) -> list[PredictionLog]:
    """Every generation a scoring run may draw on, newest first.

    **A list, not one document, and that is what makes an honest re-run safe.**
    The rule used to pick a single generation -- the newest written before its own
    slate opened -- which quietly punished the re-run it was meant to permit.
    Regenerating a week partway through produces a log covering only the games
    still ahead; being newest and honest, it won outright and the games already
    played fell out of the record. 37 of week 1's 144 would have gone that way.

    So the choice moves from the week to the game. ``score_week`` walks these
    newest-first and takes, for each game, the first generation that both holds it
    and was written strictly before *that game's* kickoff. Nothing is graded
    against a forecast made after it started, and nothing is dropped for having
    been forecast early.

    A generation is kept when it is honest for **any** of its games and is used
    only for those, which is stricter than it sounds: one written after every game
    had started is honest for none and never appears.

    **Not simply the newest.** A week can hold several generations -- write-once
    means a regenerate adds a key rather than replacing one (§4.1) -- and some of
    them can have been written after the games were played. Grading one of those
    would publish an accuracy figure for a forecast made with the results in
    hand, which is the single overclaim SPEC-phase1 1.1 gives up git to avoid.

    **The boundary comes from each document's own slate, not from the week's
    results.** Both are "the earliest kickoff that week" in the ordinary case,
    and they come apart in exactly the case that matters: a game moved *into* the
    week from an earlier one is already played by the time the week is predicted,
    so a boundary taken from the results would sit in the past and reject a
    perfectly honest Thursday generation. Judging each candidate against the
    slate it actually claimed asks the only question worth asking -- did this
    forecast precede the games it forecast -- and it is the same check
    SPEC-phase1 11 step 1 runs from the bucket side.

    Strictly before, because a generation stamped at the kickoff second knew the
    game had started.
    """
    generations = prediction_generations(store, season=season, week=week)
    if not generations:
        raise ReplayError(
            f"no predictions are stored for week {week} of season {season} under "
            f"predictions/season={season}/week={week}/, so there is nothing to score "
            f"the week against. A week with results and no prediction is a `cfb predict` "
            f"run that never happened, not an empty scoring run"
        )

    usable, rejected = [], []
    for generated_at, key in reversed(generations):
        candidate = read_predictions(store, key)
        if not candidate.games:
            raise ReplayError(
                f"{key} holds no games. An empty prediction log would score as a week "
                f"in which nothing was forecast and nothing was missed, which is the "
                f"one shape §5.2's join failures cannot see"
            )
        if any(generated_at < game.kickoff for game in candidate.games):
            usable.append(candidate)
            continue
        last = max(game.kickoff for game in candidate.games)
        rejected.append(f"{key} (every game had started by {last.isoformat()})")

    if usable:
        return usable

    listed = "\n  ".join(rejected)
    raise ReplayError(
        f"every generation stored for week {week} of season {season} was written after "
        f"its own games had started, so none of them can be scored:\n  {listed}\n"
        f"Grading one would publish accuracy for a forecast made with the results in "
        f"hand; run `cfb predict` before kickoff, not after"
    )


def merge_generations(
    logs: Sequence[PredictionLog],
) -> list[tuple[PredictedGame, datetime]]:
    """Every game a week was honestly forecast for, with when it was forecast.

    One rule, two callers. ``score_week`` grades against this and ``build_slate``
    draws the board from it, so the record and the page can never disagree about
    which forecast stands for a game.

    Newest generation first, and the first that was written strictly before a
    game's own kickoff wins it. A generation contributes only the games it was
    early for; one written after every game it holds contributes nothing.

    **Why the board wants this too.** ``next-game.json`` shows the newest thing the
    model said about one fixture, which is right for a headline. A board is a
    record of the week, and taking only the newest generation shrinks it every time
    a week is regenerated -- the 2026 week 1 re-run would have cut it from 96 games
    to 82 and dropped every played marker, because the newer log can only hold the
    games still ahead.

    Returned in kickoff order, which is the order both callers want and neither
    should have to restate.
    """
    chosen: dict[int, tuple[PredictedGame, datetime]] = {}
    for log in sorted(logs, key=lambda log: log.generated_at, reverse=True):
        for game in log.games:
            if game.cfbd_game_id in chosen:
                continue
            if log.generated_at < game.kickoff:
                chosen[game.cfbd_game_id] = (game, log.generated_at)

    return sorted(chosen.values(), key=lambda pair: (pair[0].kickoff, pair[0].cfbd_game_id))


def index_entries(store: SnapshotStore) -> list[IndexEntry]:
    """Newest generation per season-week, newest week first (§4.1).

    Reads keys only. Every field comes out of the key itself, which is what makes
    the index safe to overwrite: it can never disagree with the objects it
    describes, because it never looked at them.
    """
    newest: dict[tuple[int, str], str] = {}
    for key in store.list_keys("predictions/"):
        parsed = _parse_prediction_key(key)
        if parsed is None:
            continue
        season, week, _ = parsed
        # Lexicographic ascending from `list_keys`, and the stamps are fixed-width
        # UTC, so the last sighting of a season-week is its newest generation.
        newest[(season, week)] = key

    entries = [
        IndexEntry(
            season=season,
            week=week,
            key=key,
            generated_at=_parse_prediction_key(key)[2],
        )
        for (season, week), key in newest.items()
    ]
    return sorted(entries, key=lambda e: (e.season, week_position(e.week)), reverse=True)


def rebuild_index(store: SnapshotStore, *, now: datetime) -> PredictionIndex:
    """Rebuild ``predictions/index.json`` from a listing and write it.

    The one mutable object (§4.1), and ``put_json`` is deliberate: this is the
    manifest-shaped exception, derived rather than evidence, and rebuildable at any
    time from the keys that are evidence.
    """
    index = PredictionIndex(
        schema_version=SCHEMA_VERSION, generated_at=now, weeks=index_entries(store)
    )
    store.put_json(INDEX_KEY, index.model_dump(mode="json"))
    return index


def _sagarin_margins(
    snapshot: SagarinSnapshot, resolver: Crosswalk
) -> dict[frozenset[str], tuple[str, float]]:
    """Sagarin's PREDICTOR margins, keyed by the unordered pair of canonical ids.

    **Unordered on purpose.** §5.1 records that the two sources can disagree about
    which team is nominally home at a neutral site, and Sagarin's ``@`` marker is
    its own view rather than CFBD's. Keying on the pair and re-signing the margin
    to CFBD's home team is what makes the join survive that; keying on
    ``(home, away)`` would silently miss every neutral-site game, which is
    disproportionately the interesting ones.
    """
    margins: dict[frozenset[str], tuple[str, float]] = {}
    for row in snapshot.predictions:
        home = resolver.from_sagarin(row.home)
        away = resolver.from_sagarin(row.away)
        pair = frozenset({home, away})
        if pair in margins:
            raise UnmappedTeamError(
                f"two prediction rows on the Sagarin page resolve to the same pair "
                f"{sorted(pair)}: rank {row.rank} collides. One matchup cannot carry two "
                f"benchmark margins"
            )
        margins[pair] = (home, row.predicted_margin)
    return margins


def _benchmark_for(
    margins: dict[frozenset[str], tuple[str, float]], home: str, away: str
) -> float | None:
    """Sagarin's margin re-signed to CFBD's home team, or ``None`` if absent.

    ``None`` is ordinary: the page carries about 106 rows against a ~130-game FBS
    slate, so most weeks have games it does not cover. §4.2 says as much, and the
    benchmark being partial is why §5.3 reports it beside the market line rather
    than instead of it.
    """
    found = margins.get(frozenset({home, away}))
    if found is None:
        return None
    sagarin_home, margin = found
    return margin if sagarin_home == home else -margin


def _manifest_key(snapshot_key: str) -> str:
    """The ``.meta.json`` beside a snapshot. Mirrors ``cfb.manifest.manifest_key``."""
    head, _, _ = snapshot_key.rpartition(".")
    return f"{head}.meta.json" if head else snapshot_key


def _parse_prediction_key(key: str) -> tuple[int, str, datetime] | None:
    """``(season, week, generated_at)`` from a prediction key, or ``None``.

    ``None`` rather than a raise: this walks a prefix that holds ``index.json``
    alongside the week objects, and a listing is not the place to fail over a
    stray key someone put there by hand.
    """
    if not key.startswith("predictions/season=") or not key.endswith(".json"):
        return None
    try:
        _, season_part, week_part, stamp = key.split("/")
        season = int(season_part.removeprefix("season="))
        week = week_part.removeprefix("week=")
        generated_at = datetime.strptime(
            stamp.removesuffix(".json"), _STAMP_FORMAT
        ).replace(tzinfo=UTC)
    except ValueError:
        return None
    return season, week, generated_at
