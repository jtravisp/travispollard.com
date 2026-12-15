# Postseason support — proposal, 2026-12-15

**Nothing here is built.** It is the recommended shape for forecasting bowls and the playoffs and for
scoring them as they finish.

## What stops it today

| Where | What it does with a bowl |
|---|---|
| `calendar.coming_week`, `completed_weeks` | Exclude the postseason, so predict, publish, score and `--in-progress` all skip, green |
| `_request_for` (CFBD) | Rejects `week=postseason`; needs `seasonType=postseason` and no `week` |
| `_week_arg` (`fetch --week`) | Accepts 1–15 only |
| `week_position("postseason")` | Is `(1, 99)`, but a bowl's `RawGame.order` is `(1, 1)`. Every `order == target` caller — predict, score, `_finished`, the line join — would match nothing |
| `_score_one` | `StaleCaptureError` until the partition closes, **2027-01-28** |
| `_score` | Skips any week that already has a scored document, so a second pass would never run |
| `previous_state` | Strictly before the week, so a quarterfinal forecast would ignore the first round |
| `_refuse_unpredicted_results` | Raises on a fixture nobody forecast, including unplayed ones. Later rounds appear as the bracket fills |
| `_scheduled_next` | Reports `season_over`. **Wrong on the live site now: Texas hosts Boise State, 2026-12-19 20:30Z** |

## Recommendation: one partition, many passes

Keep `week=postseason` as a single partition and let it be forecast and scored repeatedly.

- **Forecast** every run. Generations are already write-once and `merge_generations` already takes, per
  game, the newest one written before that game's kickoff.
- **Rate** every run. `advance(week="postseason")` already starts from week 15 and folds in every
  completed bowl, so rerunning it is idempotent. `predict` alone needs to read the postseason's own newest
  state; the games in it are finished and the ones being forecast are not, so nothing leaks.
- **Score** every run. Write a new `scored/.../week=postseason/` generation when a completed, forecast game
  is missing from the newest one. `scored_weeks` already reads only the newest generation, so nothing is
  counted twice.

The alternative is synthetic weekly partitions ("bowls 1", "quarterfinals"). That reuses the closing logic
but invents week values CFBD does not have, which every key, model and page would have to learn.

## Rules that must not loosen

1. **Regular weeks keep `StaleCaptureError`.** Only the postseason may be scored while open.
2. **Open does not mean lenient.** A bowl that kicked off well before the capture and has no score still
   raises. Allow for games in progress (say 6 hours), or a run during a game goes red. A *cancelled* bowl
   needs a decision; SPEC-phase1 §12 already leaves that open.
3. **A completed game nobody forecast still raises**, bounded by the *earliest* generation's
   `forecast_from`, not the newest's. With daily runs the newest bound moves past any game every run
   missed, and the check would stop seeing it. Bowls played before launch fall outside the bound and
   should be listed on the page as not forecast.
4. **The slate and line orientation check stays on.** 35 of the 42 remaining games are at neutral sites, where
   the nominal home side is most likely to be exchanged.

## Schedule

One workflow, `cfb-postseason.yml`, with ordered steps: fetch games, fetch lines, fetch Sagarin, score,
replay check, predict, publish. Separate crons are not ordered, and drift reached 17 hours in December.

Run it at 06:00 and 12:00 UTC through 2027-01-28; every step is safe to repeat. That is about 4 CFBD calls a
day, around 125 a month of the 1,000. **Dispatch it by hand on Friday 2026-12-18**: the first playoff game is
2026-12-19 01:00Z.

## Reporting

- **Report the postseason separately** from weeks 1–15 on `/cfb/accuracy`. About 40 games cannot support a
  claim about the model, and folding them in blurs the regular-season record. SPEC-phase3 already buckets
  this way.
- **Say what the model cannot see:** opt-outs, transfers, coaching changes. In a local preview it sat 10 or
  more points off the line in 7 of 40 bowls, against 31 of 802 games in weeks 1–15.
- Split playoff games from other bowls if both are shown. Opt-outs mostly affect the latter.
- **Do not refit on bowls.**

## Order of work

1. **By Friday:** the `(1, 99)` mismatch, the CFBD request, `coming_week` returning `postseason`, predict and
   publish. This puts Texas–Boise State on the page with a forecast made before kickoff.
2. **By the quarterfinals:** repeated scoring and rating, so round two uses round one.
3. **After that:** the separate accuracy bucket and the workflow's cron.

Step 1 is the only part with a deadline. A forecast not written before kickoff can never be added; scoring
can be done at any time afterwards.
