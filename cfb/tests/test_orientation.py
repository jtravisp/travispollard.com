"""Recorded home/away corrections (SPEC-phase1 5.2).

The property that matters is that nothing got looser: an unrecorded swap still
raises (`test_scoring.py::TestTeamMismatch` and below), a wrong entry still
raises, and the market line is re-signed only when its own capture was reversed.
"""

import pytest
import yaml

from cfb.crosswalk import load as load_crosswalk
from cfb.crosswalk import load_orientations
from cfb.errors import OrientationError, StaleSlateError, UnscoredGameError
from cfb.predict import _refuse_reversed_line
from cfb.sources import RawGameLines
from test_scoring import SEASON, log, predicted, result, score

GAME = 7


def record(tmp_path, game_id=GAME, **overrides):
    """Really Ohio State at home; `predicted()` files Texas there."""
    entry = {
        "season": SEASON,
        "week": "01",
        "home": "ohio-state",
        "away": "texas",
        "line_home": "ohio-state",
        "note": "test",
        **overrides,
    }
    path = tmp_path / f"games-reoriented-{SEASON}.yaml"
    path.write_text(yaml.safe_dump({game_id: entry}), encoding="utf-8")
    return load_orientations(SEASON, data_dir=tmp_path)


#: Ohio State, at home, wins by 10.
PLAYED = {"home": "Ohio State", "away": "Texas", "home_points": 27, "away_points": 17}


class TestScoring:
    def test_the_forecast_is_re_expressed_from_the_real_home_side(self, tmp_path):
        game = score(
            log(predicted(GAME, margin=7.0, probability=0.75, sagarin=6.5)),
            [result(GAME, **PLAYED)],
            orientations=record(tmp_path),
        ).games[0]
        assert (game.home, game.away) == ("ohio-state", "texas")
        assert game.predicted_margin == -7.0
        assert game.win_probability == 0.25
        assert game.sagarin_predictor_margin == -6.5
        assert game.actual_margin == 10
        assert game.abs_error == 17
        assert game.home_away_corrected

    def test_a_line_already_the_right_way_round_is_left_alone(self, tmp_path):
        """Both real 2026 entries. Negating this one corrupts a correct number."""
        game = score(
            log(predicted(GAME, market_line=-2.5)),
            [result(GAME, **PLAYED)],
            orientations=record(tmp_path),
        ).games[0]
        assert game.market_line == -2.5
        assert game.market_margin == 2.5
        assert game.beat_market is False

    def test_a_line_from_a_reversed_capture_is_re_signed(self, tmp_path):
        game = score(
            log(predicted(GAME, market_line=-2.5)),
            [result(GAME, **PLAYED)],
            orientations=record(tmp_path, line_home="texas"),
        ).games[0]
        assert game.market_line == 2.5
        assert game.market_margin == -2.5

    def test_a_missing_line_stays_missing(self, tmp_path):
        game = score(
            log(predicted(GAME, market_line=None, source=None)),
            [result(GAME, **PLAYED)],
            orientations=record(tmp_path, line_home="texas"),
        ).games[0]
        assert game.market_line is None

    def test_a_forecast_already_the_right_way_round_is_not_flipped(self, tmp_path):
        game = score(
            log(predicted(GAME, home="ohio-state", away="texas", margin=3.0)),
            [result(GAME, **PLAYED)],
            orientations=record(tmp_path),
        ).games[0]
        assert game.predicted_margin == 3.0
        assert not game.home_away_corrected

    def test_an_unrecorded_swap_still_raises_and_names_the_file(self, tmp_path):
        empty = load_orientations(SEASON, data_dir=tmp_path)
        with pytest.raises(UnscoredGameError, match=r"games-reoriented-2026\.yaml"):
            score(log(predicted(GAME)), [result(GAME, **PLAYED)], orientations=empty)

    def test_an_entry_the_results_contradict_raises(self, tmp_path):
        """Recorded as swapped, and the results say it was not."""
        with pytest.raises(UnscoredGameError, match="disagrees on teams"):
            score(log(predicted(GAME)), [result(GAME)], orientations=record(tmp_path))


class TestTheRecord:
    def test_a_missing_file_is_empty(self, tmp_path):
        assert len(load_orientations(SEASON, data_dir=tmp_path)) == 0

    @pytest.mark.parametrize(
        "bad",
        [
            {"season": 2025},
            {"line_home": "alabama"},
            {"home": "texas"},
            {"note": ""},
            {"surprise": 1},
        ],
    )
    def test_a_malformed_entry_is_refused(self, tmp_path, bad):
        with pytest.raises(OrientationError):
            record(tmp_path, **bad)

    def test_a_key_that_is_not_a_game_id_is_refused(self, tmp_path):
        with pytest.raises(OrientationError, match="not a CFBD game id"):
            record(tmp_path, game_id="7")

    def test_the_committed_file_names_real_teams(self):
        crosswalk = load_crosswalk(SEASON)
        committed = load_orientations(SEASON)
        assert {401934098, 401869534} <= set(committed.entries)
        for entry in committed.entries.values():
            assert crosswalk.division(entry.home)
            assert crosswalk.division(entry.away)


class TestPredictRefusesAReversedLine:
    def lines(self, home, away):
        return RawGameLines.model_validate(
            {"id": GAME, "season": SEASON, "week": 1, "seasonType": "regular",
             "homeTeam": home, "awayTeam": away,
             "lines": [{"provider": "DraftKings", "spread": -2.5}]}
        )

    def test_agreement_passes(self):
        _refuse_reversed_line(
            result(GAME), self.lines("Texas", "Ohio State"), load_crosswalk(SEASON)
        )

    def test_a_reversed_record_raises(self):
        with pytest.raises(StaleSlateError, match="the slate has ohio-state at texas"):
            _refuse_reversed_line(
                result(GAME), self.lines("Ohio State", "Texas"), load_crosswalk(SEASON)
            )
