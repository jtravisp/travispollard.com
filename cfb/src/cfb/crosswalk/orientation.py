"""Vendor home/away corrections (SPEC-phase1 section 5.2).

``superseded.py`` covers a game whose *id* moved after it was forecast. This
covers one whose id held still while CFBD exchanged the two teams.

2026 produced two in a fortnight. Illinois State v Austin Peay moved venue
between Monday's slate and Thursday's forecast, and the Big Ten championship had
its nominal home side flipped at a neutral site. Each forecast was written from
the stale slate, so ``score_week`` refused it -- correctly: graded as filed, the
margin, the error and the ATS verdict all invert and look normal.

**The scorer still never infers a swap.** An unrecorded one raises exactly as
before. An entry is a reviewed statement of which side was really at home, and
the graded row is still team-checked after it is applied.

**The forecast is re-expressed, never re-made.** The margin is negated and the
probability complemented: the same claim about the same two teams, including any
home edge it credited to the wrong side. Recomputing it would be a forecast
written after kickoff, and voiding it would be a dropped row.

**``line_home`` is the trap this file exists to make explicit.** ``market_line``
came from a separate ``/lines`` capture, which can already carry the corrected
orientation while the slate does not -- both 2026 entries do. Negating it along
with the margin would break a number that was right. So an entry names the team
that capture listed at home, and the line is re-signed only when that team is not
the real home side.
"""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from cfb.errors import OrientationError

__all__ = ["Orientation", "Orientations", "load_orientations", "orientations_path"]

_DEFAULT_DATA_DIR = Path(__file__).parent.parent.parent.parent / "data" / "crosswalk"


class Orientation(BaseModel):
    """One corrected game. Teams are canonical slugs."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    season: int
    week: str = Field(min_length=1)
    #: As played, per the results capture.
    home: str = Field(min_length=1)
    away: str = Field(min_length=1)
    #: The home side of the ``/lines`` record the stored ``market_line`` came from.
    line_home: str = Field(min_length=1)
    #: Why a reviewer should believe it. Required: this is an assertion.
    note: str = Field(min_length=1)

    @model_validator(mode="after")
    def _teams_are_coherent(self) -> "Orientation":
        if self.home == self.away:
            raise ValueError(f"home and away are both {self.home!r}")
        if self.line_home not in (self.home, self.away):
            raise ValueError(f"line_home {self.line_home!r} is neither team in the game")
        return self


class Orientations:
    """A season's corrections, by CFBD game id."""

    def __init__(self, season: int, entries: dict[int, Orientation]) -> None:
        self.season = season
        self.entries = entries

    def __len__(self) -> int:
        return len(self.entries)

    def get(self, cfbd_game_id: int) -> Orientation | None:
        return self.entries.get(cfbd_game_id)


def orientations_path(season: int, *, data_dir: Path | None = None) -> Path:
    return (data_dir or _DEFAULT_DATA_DIR) / f"games-reoriented-{season}.yaml"


def load_orientations(season: int, *, data_dir: Path | None = None) -> Orientations:
    """The committed corrections for ``season``; empty when the file is absent."""
    path = orientations_path(season, data_dir=data_dir)
    if not path.is_file():
        return Orientations(season, {})

    raw = yaml.safe_load(path.read_bytes())
    if raw is None:
        return Orientations(season, {})
    if not isinstance(raw, dict):
        raise OrientationError(f"{path} is not a mapping of game id -> entry")

    entries: dict[int, Orientation] = {}
    for game_id, fields in raw.items():
        if not isinstance(game_id, int) or isinstance(game_id, bool):
            raise OrientationError(f"key {game_id!r} in {path} is not a CFBD game id")
        try:
            entry = Orientation.model_validate(fields)
        except ValidationError as exc:
            raise OrientationError(f"game {game_id} in {path}: {exc}") from exc
        if entry.season != season:
            raise OrientationError(
                f"game {game_id} in {path} names season {entry.season}, but the file is "
                f"season {season}'s"
            )
        entries[game_id] = entry
    return Orientations(season, entries)
