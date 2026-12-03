# Token usage

`/usage` summarizes provider-reported usage from saved sessions in the current workspace. The status line shows
only the current session. Neither is a bill; check your provider’s dashboard for charges.

## The three views

Use `Tab` or `1`–`3` to switch between **Models**, **Sessions**, and **Calendar**. Press `Esc` or `q` to close.

![Calendar view of /usage](/screens/usage-calendar.svg)

**Calendar** uses a GitHub-style heatmap. Shades are relative to your active days in this workspace, not a fixed
token scale. Use `←` / `→` to move by week and `↑` / `↓` by day.

In **Models**, input and output bars use separate scales. In **Sessions**, token bars use a square-root scale so
small sessions stay visible. Compare the numbers rather than the bars.

::: details Models and Sessions screenshots
![Models view of /usage](/screens/usage-models.svg)

![Sessions view of /usage](/screens/usage-sessions.svg)
:::

## What is counted

- **`in` + `out`** is the total. Input counts each time it is sent, including history resent on later calls.
- **`cached`** is the share of input served from the provider’s cache. A dash means there was no input or cache reporting was incomplete.
- **`reasoning`** is the provider-reported reasoning token count, already included in `out`.
- **Requests** counts model calls recorded with usage, including compaction.
- **Sessions** counts saved conversations, excluding subagent sessions and their usage. Forked history is not counted twice.
- **Dates** use your local time zone.

The first run scans saved sessions and builds `usage.json` alongside them under `~/.zettcode/sessions`. Later runs
reuse the index. Delete it to rebuild on the next `/usage`.
