# Token usage, cost and usage-rate dashboard

The **Dashboard** card now has a **Token usage & estimated cost** section below
the existing tiles. It shows:

- **Tokens**: total tokens across the Manager and all worker sessions.
- **Est. cost**: estimated USD cost of those tokens.
- **Rate (60 s)**: tokens per minute over the last 60 seconds.
- **Cost / hour**: the last-60-second spend projected to an hourly rate.
- **Per-model table**: calls, uncached input, cache (read + write), output,
  tokens and estimated cost for each provider/model. Models without a price are
  marked `n/a` and excluded from the estimate.

The section header shows the number of model calls and the average tokens/min
over the run's active span (first to last model call). It is refreshed from the
run's existing Manager/worker session ids (the same ids shown in the dashboard's
Manager thread tile and worker cards), at most once per second.

## Where the numbers come from

DSH writes every model call to its own session log:

```
$DSH_HOME/sessions/<workspace>/<session-id>/session.v4.jsonl[.zstd]
```

An `assistant/message` record carries `data.usage` (`inputTokens`,
`cacheReadTokens`, `cacheWriteTokens`, `outputTokens`) and the provider/model in
`data.message.source`. The dashboard reads those records read-only with
`usage_metrics.py`. It never changes DSH logs or any other logging.

`inputTokens` is the **uncached** input; cache hits are in `cacheReadTokens`.
The token total is `input + cache read + cache write + output`, which is the
same sum DSH uses for `rows.tokenUsage.val.totals` in
`$DSH_HOME/storages/session_projcache/sessions/<session-id>.json`.

## How to verify the numbers

1. **Automated match against DSH's own totals** (run after the job finishes;
   DSH's project cache is written lazily while a session is still active):

   ```bash
   python3 usage_metrics.py --session <session-id> --check-dsh
   ```

   This compares uncached input, cache read, cache write, output and total
   tokens with DSH's `rows.tokenUsage.val.totals` and exits non-zero on a
   mismatch. A real run gives:

   ```
   DSH check: PASS — session-log totals match DSH's rows.tokenUsage.val.totals
   ```

2. **See the per-model table** for a session (repeat `--session` for several):

   ```bash
   python3 usage_metrics.py --session <session-id>
   ```

   `--json` prints the same data machine-readably.

3. **Cross-check in DSH's own UI**: open the session's Stats view and compare
   the per-model input/cache/output totals with the table. DSH's stats show the
   provider/model on each step.

4. **Run the tests**:

   ```bash
   python3 -m unittest tests.test_usage_metrics -v
   python3 -m unittest tests.test_usage_panels_gui -v   # needs DISPLAY
   ```

5. **Manual check in the app**: start a run (or reuse a finished run's Manager
   and worker session ids), watch **Dashboard → Token usage & estimated cost**
   update, then click **Raw log** and confirm events are unchanged. A session
   that has not written a log yet shows `… session log(s) not found yet`; no
   error or blocked run is produced.

Session ids can be found in `Manager/manager-thread.json`, in the `SESSION:`
lines of the Manager/worker logs, or from the dashboard's Manager-thread tile
and worker cards.

## Cost model

Prices are DeepSeek list prices in USD per 1M tokens, checked 2026-12-18 from
<https://api-docs.deepseek.com/quick_start/pricing>:

| model | cache read (off-peak / peak) | input (off-peak / peak) | output (off-peak / peak) |
| --- | --- | --- | --- |
| `deepseek-flash` (V4.1-Flash; legacy aliases use this price) | 0.003 / 0.006 | 0.15 / 0.30 | 0.60 / 1.20 |
| `deepseek-v4-pro` | 0.022 / 0.044 | 0.66 / 1.32 | 1.98 / 3.96 |

Cost is computed per call at that call's timestamp: peak is 01:00-04:00 and
06:00-10:00 UTC, Monday-Friday. Weekday Chinese public holidays are not
modelled, so those days are estimated at peak rates. Calls with an unknown
timestamp are also estimated at peak rates. Cache writes are charged at the
cache-miss input rate.

Override any price with the `CEREALBOX_PRICING` environment variable (JSON, USD
per 1M tokens; a number applies all day, `[off_peak, peak]` sets both):

```bash
CEREALBOX_PRICING='{"deepseek-flash": {"input": [0.15, 0.30], "cache_read": [0.003, 0.006], "output": [0.60, 1.20]}}' \
  ./cereal-box
```

The estimate reflects what DSH records in the session logs; calls DSH does not
attach usage to (for example session-title generation) are not included, so the
estimate can differ slightly from the provider invoice. It is an estimate, not
a billing statement.

## Files

- `usage_metrics.py` — new: session-log reader, per-model aggregation, pricing,
  usage-rate and CLI/`--check-dsh` verification. Tk-free.
- `cereal_box_gui.py` — dashboard card gains the usage section and refresh hook.
- `tests/test_usage_metrics.py`, `tests/test_usage_panels_gui.py` — new tests.
- `USAGE-METRICS.md` — this document.

Existing dashboard tiles, phase/progress bar, workflow, Manager live, briefing,
results, API-key dialog and raw log are unchanged.
