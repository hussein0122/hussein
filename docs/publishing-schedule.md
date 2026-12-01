# Cairo publishing schedule

The only scheduled publisher is `.github/workflows/offline-documentary.yml`.
The AI Shorts workflow and one-off episode workflow remain manual-only.

## Slot validation

The gate maps the active Cairo UTC offset to one of the configured local slots:
10:05, 16:05, and 22:05. It accepts a run up to five minutes early and up
to thirty minutes late. Inactive-season cron expressions are neutral skips.

If an active-season cron arrives outside that bounded window, the gate writes
`should_run=false` and exits non-zero. This makes the Actions run visibly
failed instead of showing a green workflow whose documentary job was skipped.
It still refuses to publish stale content.

A scheduled event that starts before today's matching Cairo slot by more than
the five-minute early tolerance must be a delayed event from the previous day:
the current day's cron occurrence has not happened yet. The gate evaluates it
against yesterday's slot and reports it as expired, rather than misclassifying
it as an early run for today's future slot.

## Publication verification

A scheduled run is not a publication. Count a slot as published only when:

1. The `documentary` job completed successfully.
2. The upload step explicitly logged `YOUTUBE_VIDEO_ID` and
   `YOUTUBE_URL`.
3. The resulting video is public on YouTube.

A skipped `documentary` job, missing upload confirmation, or missing video
identifier is a missed publication, even if the overall workflow was green.

## Scheduling limitation

GitHub Actions scheduled events can be delayed or omitted by GitHub. The
repository gate prevents out-of-slot publication; it cannot force GitHub to
start a runner at the exact minute. If exact delivery remains unreliable,
use a separately configured scheduler with a narrowly scoped, user-managed
GitHub credential. Do not widen the grace window or enable a second publisher
as a workaround.
