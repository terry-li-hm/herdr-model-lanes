# Changelog

## Unreleased

### Changed

- The Claude and Antigravity status lines now show quota remaining. Claude's
  signed pace mark counts percentage points below spending pace. Cache files
  are unchanged.
- On Linux with Bash 5, the Antigravity and Claude status-line wrappers reuse
  the last render per agent process for five seconds without starting Python.
  Set `MODEL_LANES_STATUSLINE_MIN_INTERVAL=0` to disable the render cache.
- The model-scoped weekly segment of the `claude-statusline` line now carries
  a signed pace mark: the scoped utilization minus the share of the week that
  had already passed when the reading was taken, in whole percentage points
  (`Fable 91% +10 1d6h` means the limit is being spent ten points faster than
  the week is passing; `+0` is on pace). The mark is never shed with the
  width, a pace above +10 colours the segment at least yellow, and it is
  dropped when the reading is more than two hours old or its reset does not
  bound the reading's own week.
- The `claude-statusline` line now shows what a session is costing as well
  as what the plan has left. It reads `Fable 5.2 xhigh | ctx 143K | 5h 40%
  1h58m | 7d 27% | Fable 45% 2d1h | a6`: the reasoning effort follows the
  model, `ctx` is the context depth from `context_window.total_input_tokens`,
  and a short label names a non-default `CLAUDE_CONFIG_DIR`. Countdowns lose
  their brackets, and the 7d countdown is dropped when the model-scoped limit
  resets at the same moment and prints it. Segments with no source are
  omitted. Quota readings turn yellow at 70% and red at 90%, context depth
  at 150K and 200K tokens, and `max` effort is yellow; `NO_COLOR` turns the
  colours off. The persisted cache is unchanged.
- The `claude-statusline` line now fits the terminal. Claude Code exports
  the width as `COLUMNS`, and a line wider than that width less a
  four-column margin sheds detail in a fixed order until it fits: the
  account label, the weekly countdowns, the `ctx` label, the 5h countdown,
  the bar separators, the effort and finally the model name. A 62-column
  split reads `Fable 5.2 xhigh | 143K | 5h 40% 1h58m | 7d 27% | Fable 45%`
  and a 45-column phone pane reads `Fable 5.2 143K 5h 40% 7d 27% Fable 45%`. The
  percentages and context depth are never shed, `max` effort always stays,
  and with no usable `COLUMNS` the full line is printed as before.
- `claude-statusline` is now safe to run on a timer. Claude Code does not
  re-run the command when the terminal is resized, so the line stays laid
  out for the old width until the next event; setting `refreshInterval` in
  the `statusLine` setting fixes that. A timer run in an idle session
  carries that session's last, possibly old, windows, so the collector now
  writes the cache only while the session's transcript has changed within
  the last 60 seconds. An idle session still renders, but can no longer
  overwrite a busier session's newer reading or stamp an old one as fresh.
  A session that has not been prompted yet has no transcript, so it writes
  only during its first minute. A payload with no usable `transcript_path`
  is written as before.
- The Herdr sidebar quota display is now two compact rows instead of one
  token. `model_quota_core` carries only the live Codex and Claude weekly
  windows; `model_quota_other` carries only the live tighter Claude
  constraints (five-hour, Sonnet) and the optional Grok, GLM, Antigravity,
  Kimi, and Cursor windows. Rows use compact `Cx 75%·2d0h` segments
  separated by two spaces, never wider than 36 display characters, fitting
  only whole segments and ending with a `+N` count when live segments
  remain. Unavailable providers are omitted (never `n/a`), an empty row
  clears its token, the legacy `model_quota` token is cleared on every
  publish and clear, and refresh stdout still prints the full one-line
  quota string unchanged.
- Human-readable `ag usage` rows now spell out each provider and the quota
  window its reader selects while retaining the compact abbreviation:
  `Codex weekly (Cx)`, `Claude weekly (Cl)`, `Grok weekly (Gk)`, `GLM 5h
  (Gl)`, `Antigravity Gemini (Ag)`, `Kimi coding (Km)`, and `Cursor monthly
  (Cu)`. The compact picker/sidebar output, the `ag usage --json` schema,
  and its provider keys are unchanged.

### Added

- Passive quota observation with automatic control disabled. The opt-in
  `observe_only` flag records private source IDs, timestamps and evidence hashes
  after exact-session corroboration. It never parks sessions, launches agents,
  forwards task content, changes account exclusions or sends notifications.
  The `enabled` control flag remains false, including on older installations.

- Experimental, disabled-by-default Linux quota handoff for configured Claude
  profiles and Pi with GPT-6.1 Sol. It checks exact-session errors, independent
  account capacity and process identity before parking a source and preparing
  one unfocused successor. Native successors always await confirmation. Pi
  can continue only from an explicit private unclassified checkpoint. Account
  holds, generic throttling, unknown identity and ambiguous mutations never
  authorize automatic continuation. Live positive acceptance remains pending;
  see `QUOTA_HANDOFF.md` before enabling.

- Claude Max usage now comes primarily from the documented Claude Code
  `statusLine` feed. The new `claude_statusline.py` collector (launched via
  `bin/claude-statusline`) reads at most 1 MiB of status-line JSON from
  stdin, persists only `captured_at` plus the normalized `five_hour` and
  `seven_day` windows (the documented `used_percentage` normalized to
  `utilization`, plus reset epoch; a payload without a valid live
  `seven_day` window never overwrites a prior cache) to
  `claude-statusline.json` in the plugin state directory with the same
  `HERDR_PLUGIN_STATE_DIR`/`MODEL_LANES_STATE_DIR`/`XDG_STATE_HOME`
  precedence as `ag`, atomically at mode `0600`, and forwards the original
  stdin bytes to any argv after `--` without a shell and with a short
  timeout (one second; a cache write failure emits one fixed warning and
  never suppresses the downstream command or rendered line), preserving
  downstream stdout on success. Reset epochs more than one year ahead are
  rejected in both collector and reader. Sensitive input fields
  (`session_id`, `model`, `cwd`, transcript paths, prompts) are never
  persisted. `claude_max_usage.py` reads this cache before any credential or
  network access and uses it while `captured_at` is no more than 30 minutes
  old and the weekly window is live, dropping an expired `five_hour` window
  independently; `--refresh` does not bypass a valid cache. Missing, stale,
  malformed, or expired caches fall back to the existing credential plus
  undocumented OAuth endpoint unchanged.

- Linux Claude Max quota support in `claude_max_usage.py`: the helper now
  reads the same `claudeAiOauth` payload from
  `CLAUDE_CONFIG_DIR/.credentials.json` (or `~/.claude/.credentials.json`)
  when `sys.platform` is Linux. The read is bounded to 64 KiB and refuses
  symlinks, non-regular files, files owned by another effective user, and
  group/world permission bits. macOS Keychain behavior, expiry checks,
  redirect rejection, and normalized output are unchanged. Any other platform
  fails clearly and shows `Cl n/a`.

### Removed

- The Antigravity public Pro selector. The owner-only marker file at
  `~/.config/herdr-model-lanes/antigravity-public-pro`, its `cli-public-pro`
  source stamp, its five-minute cadence and the `fetch_public_pro` /
  `PublicProError` names are gone; the helper now always asks the native
  `~/.local/bin/agy usage --json` first (`fetch_native_cli`, `NativeCliError`)
  and falls back to an already-running local server. A cache or attempt
  file still stamped with `"source"` is treated as absent.

### Fixed

- Credential-boundary hardening from the August 2026 review that never
  reached main. Every HTTP usage helper now rejects a body over 1 MiB before
  `json.loads` and reports deeply nested JSON as invalid instead of crashing.
  The Claude helper passes through only a 0-100 utilization and a short,
  timezone-aware reset timestamp, and the Grok helper fully parses its
  period-end timestamp, so neither copies an untrusted string to stdout.
  Non-UTF-8, oversized or nested helper output now shows that lane as
  `n/a` instead of aborting the whole refresh.

## 3.8.0 - 2026-08-25

### Added

- `ag usage` now includes the existing Codex weekly quota reader. The new
  read-only `--plan` projection classifies each provider as `unknown`,
  `conserve`, `on_pace`, or `surplus` and caps any pull-forward recommendation
  at one ready, verifiable task and one accepted artifact. Capacity does not
  create demand. Planning uses a 5% pace tolerance to absorb rounded provider
  data; routing thresholds are unchanged.

## 3.7.0 - 2026-08-22

### Added

- Cursor quota reader: the bundled `cursor_usage.py` helper is the sole
  credential boundary. It reads a still-fresh `cursorAuth/accessToken` from
  Cursor.app's local `state.vscdb`, calls `GET https://cursor.com/api/usage-summary`
  with a `WorkosCursorSessionToken=::<jwt>` cookie, and prints only the
  monthly plan window. The refresh token is never read. The existing `cursor`
  lane now ranks by remaining quota instead of always `n/a`.

## 3.6.0 - 2026-08-22

### Changed

- `ag` and the plugin CLI now use argparse (stdlib only, no Typer/Click
  dependency). `ag --help` documents the picker; `route`, `refresh`, and
  `clear` are real subcommands. The numbered picker moved into Python, and
  `bin/ag` is a thin exec into `herdr_model_lanes.py ag`. Starting a lane
  uses `os.execvp` instead of `eval exec`.

## 3.5.0 - 2026-08-22

### Added

- Kimi Code (`kimi`) quota reader: the bundled `kimi_usage.py` helper is the
  sole credential boundary. It reads `KIMI_CODE_API_KEY` from the process
  environment, then `~/.env.resolved`, then a still-fresh access token from
  `~/.kimi-code/credentials/kimi-code.json`, calls
  `GET https://api.kimi.com/coding/v1/usages`, and prints only the tightest
  coding window (weekly, or the five-hour rate limit when that is more
  constrained). Moonshot Open Platform keys are ignored. The helper never
  reads or uses the CLI refresh token. The `kimi` lane sits in `medium`
  after Antigravity and before Cursor, is not classified-safe, and `ag` can
  number-pick it to spend unused Kimi Code quota.

## 3.4.0 - 2026-08-22

### Added

- Antigravity (`agy`) quota reader: the bundled `antigravity_usage.py` helper is
  the sole credential boundary. It probes a same-user Antigravity.app
  `language_server` (or a running `agy` CLI) on loopback, POSTs
  `RetrieveUserQuotaSummary`, and prints only the tightest Gemini window. The
  CSRF token is read from process argv and never logged, cached, or echoed.
  The helper does not spawn `agy`; if the app and CLI are both closed, `Ag`
  shows `n/a`. The `agy` lane sits in `medium` after Grok and before Cursor,
  is not classified-safe, and `ag` can number-pick it to spend unused Google
  quota instead of leaving it on the table.

## 3.2.1 - 2026-08-22

### Fixed

- GLM key lookup skips Pi `models.json` values that start with `!` (sialyl
  wrappers) as well as `$` (env refs), and reads `~/.env.resolved` after the
  process environment so the coding-plan `ZHIPU_API_KEY` is used instead of a
  token that 500s on the quota API.

## 3.3.0 - 2026-08-22

`ag` shows each lane's quota with the suggestion marked and waits for Enter / a
number / q (auto-accept after `AG_TIMEOUT`, `-y` to skip); `route --lane NAME`
overrides the pick; the surplus-before-reset rule now applies only to windows
longer than 48 hours, so GLM's five-hour window no longer overrides class order.

## 3.2.0 - 2026-08-22

### Added

- GLM (Z.ai / bigmodel coding plan) quota reader: the bundled `glm_usage.py`
  helper is the sole credential boundary, reading the key from the `ZHIPU_API_KEY`/
  `ZHIPUAI_API_KEY`/`ZAI_API_KEY`/`ZAI_KEY`/`BIGMODEL_API_KEY`/`GLM_API_KEY`
  environment order, then `~/.pi/agent/models.json`, then the Zhipu/BigModel
  config key files, and printing only the normalized five-hour token window from
  `{base}/api/monitor/usage/quota/limit`. `QuotaWindow` gained an explicit
  `window_seconds` (weekly by default, five hours for GLM) so `_lane_health`
  judges each window on its own pace; the `Gl` segment refreshes at a five-minute
  cadence and the `glm` lane is routable when it is the healthy choice.

## 3.1.0 - 2026-08-22

`ag` and the readers work without Herdr: `MODEL_LANES_STATE_DIR` is honoured when
`HERDR_PLUGIN_STATE_DIR` is unset, and the README documents the standalone install.

## 3.0.0 - 2026-08-22

Renamed from `herdr-model-lanes` to `herdr-model-lanes`: the plugin id is now
`terry.herdr-model-lanes`, the module is `herdr_model_lanes.py`, and the state
directory moves with the id. This is a breaking change for existing installs:
uninstall `terry.herdr-model-lanes`, then install `terry-li-hm/herdr-model-lanes`.
Behaviour is unchanged from 2.3.x (three quota readers, two classes, `ag`).

## 2.3.0 - 2026-08-22

### Added

- `high` model class (Fable 5 on Claude Max, Sol 5.6 on Codex) and a
  five-lane `medium` class (Sol, Grok 4.6, Opus 5, GLM-5.3, Cursor Agent);
  Opus sits after Sol and Grok so medium spends independent pools before
  the Claude Max window that high reserves. Lanes with no quota reader
  (`glm`, `cursor`) are `n/a` and rank last.
- Surplus rule in `select_lane`: among healthy candidates, a lane with
  `health >= SURPLUS_HEALTH` (2.0) whose reset falls within
  `SURPLUS_RESET_WINDOW_SECS` (48h) is picked first — spend headroom that
  expires with the window.
- `route <class> --argv`: prints the chosen lane's shell-quoted command on
  stdout with the rationale on stderr, no Herdr environment required; the
  Herdr notification in the `--explain` path is now non-fatal.
- `bin/ag` launcher: `ag [class] [--explain] [--classified]` execs the
  chosen lane in the current pane; install with
  `ln -s "$PWD/bin/ag" ~/.local/bin/ag`.
- `route-high` plugin action.

## 2.2.0 - 2026-08-22

### Added

- Bundled `grok_usage.py` helper: the sole credential boundary for Grok,
  reading the login key from the nested `~/.grok/auth.json` shape and
  normalizing the Grok billing endpoint to one weekly credits window. A
  monthly period is an error, never shown as a weekly window.
- `Gk` segment in the workspace row with the same `!`/`!!`/`~` rules and
  30-minute cadence as Claude, its own atomic cache, and `Gk n/a` when the
  helper cannot run. Codex and Claude behavior is unchanged; the segment
  appears only when a Grok login exists.
- `route` subcommand with `classes.toml`: session-start model-class routing
  (first lane with health >= 1 and remaining >= 20, else highest health,
  `n/a` ranks last), `--explain`, `--launch`, and `--classified`.
- `route-medium` and `route-explain` plugin actions and a Grok data-source
  section, routing rule, and kill rule in the README.

## 2.1.0 - 2026-08-17

### Added

- Bundled `claude_max_usage.py` helper: the sole credential boundary for
  Claude Max usage, reading the Claude Code OAuth token from the macOS
  Keychain and normalizing the undocumented Anthropic OAuth usage endpoint to
  the `five_hour`, `seven_day`, and `seven_day_sonnet` windows.
- Apache-2.0 `LICENSE`, `SECURITY.md`, and a GitHub Actions verifier for
  Python 3.11 and 3.13.
- Documented installation as a pinned `herdr plugin install` release, and
  carried the Claude experimental, macOS-only, undocumented-endpoint caveat
  into the plugin manifest description so it reaches a marketplace card.

### Changed

- Claude Max usage no longer depends on any private helper repository; the
  plugin is self-contained. `query_claude`/`refresh` accept an injectable
  `claude_command` list (default: current Python executable plus the bundled
  helper resolved from `__file__`) instead of the previous private-helper
  binary parameter.
- Documentation now states plainly that the Anthropic usage endpoint is
  undocumented, that Claude support is experimental and macOS-only, and that
  Codex remains credential-blind and cross-platform.

### Fixed

- All cache, backoff, expiry, subprocess-bound, and focused-workspace
  publication behavior is preserved unchanged.

## 2.0.0

- Initial release: Codex and Claude Max weekly capacity in the focused
  workspace row, independent refresh intervals, atomic normalized caches,
  failure backoff with `~` staleness, and a six-hour display limit.
