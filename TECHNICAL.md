# Technical Reference: testgraph

Documents the selector (Phase 1 + B1) and the verification layer built on it
(Phases 3–6: result record, pytest adapter, reconciliation, `verify`) — the
last four are under [From selection to verification](#from-selection-to-verification-phases-36).
The roadmap lives in the private plan
`~/.claude/plans/testgraph-verification-direction.md`.

## Architecture

testgraph reads a CodeGraph index (`.codegraph/codegraph.db`, a SQLite graph of
`nodes` and `kind`-typed `edges`) **directly** — it does not shell out to the
`codegraph` CLI, whose `impact` command returns only immediate dependents plus a
file-level cross-file bucket, not the transitive symbol closure this needs.

Data flow for `testgraph.select`:

```
git diff --unified=0 merge-base(base, head)..head      [select.diff_base, #112;
                     the pre-push hook passes exact_range: base..head as trees]
  -> changed (file, line-range) pairs        [select.changed_ranges]
  -> seed nodes: nodes whose [start,end] overlaps a changed range   [db.nodes_for_lines]
  -> impacted set: reverse-transitive closure over the graph        [db.impacted_closure]
  -> journeys whose entry symbols are in the impacted set           [registry.resolve_entries]
  -> ranked by entry fan-in
```

Two closure propagation rules, both load-bearing for recall (validated on
honeyslate):

1. **Reverse reachability** over edge kinds `calls`, `references`,
   `instantiates`, `extends`, and `imports` — "who depends on this."
2. **File expansion** — when a `file:` node enters the closure, every symbol it
   `contains` is added. This is required because the module-level singleton
   idiom (`_settings = get_settings()`) is recorded by CodeGraph *only* as an
   `imports` edge from the file node, never as a `calls` edge from the reading
   function. Without rule 2 the closure dead-ends at the file node and silently
   drops every journey that reads a shared module global.

`imports` is deliberately included: it is the only edge connecting a consuming
module to a shared symbol under that idiom. The cost is over-selection on
shared-symbol edits (a config change touches every importer) — an accepted
recall-first trade, not a bug.

## The integrity guard (`integrity.py`)

Runs before any selection and blocks if the index can't be trusted. Motivated
by a real incident: an interrupted `codegraph` run left blast radius 85% wrong,
and `codegraph sync` did NOT repair it (it cleared the pending-ref warning while
leaving edges wrong) — only a full `codegraph index` did. Three checks:

1. **Pending refs** — `unresolved_refs.status = 'pending'` above threshold means
   the index is mid-resolution. (Terminal `failed` refs are external stdlib and
   ignored.) Blocking.
2. **Freshness** — any tracked source newer than its `files.indexed_at` row, in
   **every** indexed language. Warning only (degrades precision, not recall). The
   query filtered `language = 'python'` until issue #31: harmless while non-Python
   paths could not affect selection, wrong once they could — a frontend file edited
   after the last index gave a narrow answer with no staleness warning.
3. **Caller-count spot-check** — for pinned symbols (e.g. `get_settings`), the
   direct inbound-edge count must meet a floor. This is the check the pending/
   freshness checks miss: it catches the sync-does-not-repair corruption class.
   Blocking; remedy printed is `codegraph index` (never `sync`).

## File Descriptions

- `testgraph/db.py` — connection, schema-version read, line→node mapping, the
  recursive-CTE `impacted_closure`, `caller_edge_count`, symbol resolution.
- `testgraph/integrity.py` — the three-check guard; returns `(blocking, warnings)`.
- `testgraph/registry.py` — loads the journey JSON, resolves entry `name`+`file`
  to node ids at run time (ids are stable, names drift), maps every matching
  node to its journey.
- `testgraph/select.py` — diff parsing (test/e2e/docs files exempt, unmodeled paths degrade — #117),
  orchestration, ranking, human + `--json` output, the CLI.
- `testgraph/propose.py` — drafts a registry for a repo that has none: ast scan
  for route-decorated handlers, index resolution, spot-check derivation, declared
  blind spots. Writes `approved: false`.
- `testgraph/ledger.py` — the append-only `selection`/`outcome` store and the
  `caught`/`missed`/`unasked`/`unbaselined` join over it. Never raises; a torn
  line is skipped rather than fatal.
- `testgraph/record.py` — the `outcome` writer and the `--summary` /
  `--export-kb` readers. Refuses a journey id the registry does not know.
- `testgraph/e2e.py` — `verify --runner playwright` (#122): the `--grep` for the
  selected journeys' `@tg:` tags, Playwright's JSON report into per-journey
  verdicts, `e2e-declared` rows. No trace yet, so nothing validates a pass (#157).
- `journeys/honeyslate.json` — 8 journeys (submit, browse, edit, reschedule,
  comments, auth, gcal sync, scheduler) + `spot_checks` floors for the guard.
- `harness/plugin/tgtrace.py` — pytest plugin, loaded into the TARGET's
  interpreter; records every function entered during each test body. Imports
  nothing from this project, and sits in its own directory so only that
  directory joins the target's `PYTHONPATH` — exporting `harness/` would shadow
  the stdlib `trace` module for the traced suite.
- `harness/trace.py` — runs a target's suite under that plugin and writes the
  trace JSON.
- `harness/ground_truth.py` — joins traces to journeys and scores the static
  footprint against them: `traced_only` / `static_only` / `unresolved`.
- `harness/accuracy.py` — checks each labeled commit out in an isolated worktree
  off `.bare`, builds its own index there, runs the selector for that commit,
  scores recall/precision against `harness/labels_honeyslate.json`.
- `tests/test_core.py` — closure + guard unit tests on a synthetic in-memory db.

## Integrations

- **CodeGraph** — read-only against `.codegraph/codegraph.db`. Schema is a
  codegraph-internal contract, not a public API (see limitations).
- **git** — `git diff` for input; `git worktree` (harness only) for per-commit
  indexing.

## Configuration

- `--repo` (default honeyslate/main), `--base`/`--head` (default `HEAD~1`/`HEAD`),
  `--db` (default `<repo>/.codegraph/codegraph.db`), `--registry`, `--json`.
- `--registry` resolves from `--repo` when omitted: the `journeys/*.json` whose
  `target` matches the repo name, seeing through the bare-worktree layout
  (`…/signedintake/main` → `signedintake`). It **refuses** when nothing matches.
  This default used to be honeyslate's registry, hardcoded, so any other `--repo`
  silently loaded the wrong journeys and then reported the resulting disagreement
  as `registry is stale against the index` — a wrong diagnosis of a wrong input.
  The integrity guard did block rather than answer, which is why it surfaced at
  all; matching on `target` removes the trap instead of relying on the guard.
- `git config testgraph.enabled false` disables the pre-push hook for one repo.
- `TESTGRAPH_STATE_DIR` relocates the invocation log (default
  `${XDG_DATA_HOME:-~/.local/share}/testgraph`).
- Registry `spot_checks`: `{symbol: {min_caller_edges, file}}` — the guard floors.
- Registry `file_triggers`: `{glob: [journey ids]}` — paths mapped straight to
  journeys (issue #118; "File Triggers").

## Deployment

No service to deploy — a CLI run against a target repo's index. The **live**
consumer is `hooks/pre-push`, installed by `hooks/install.sh` into the shared
hooks dir (`git rev-parse --git-common-dir`/hooks) of every repo with an approved
registry, so one install covers all of that repo's worktrees. It runs
`python3 -m testgraph.hook`, which renders a push-sized summary and appends a
`selection` row to `~/.local/share/testgraph/ledger.jsonl`.

Two properties are load-bearing and neither is about selection quality:

- **It cannot fail a push.** Every path returns 0 — blocked guard, missing index,
  missing registry, traceback, `timeout 20`. A hook that can block gets
  uninstalled, and an uninstalled hook is the zero-invocation state again.
- **It prints short.** `select._render` emits one `NOTE` per unparseable entry
  symbol — fourteen on signedintake, identically, on every push, and no re-index
  can ever clear them. The hook drops those, caps the journey list at 8 and the
  warnings at 3, and says how many it hid. A reader who learns to skip the block
  has learned to skip the answer.

The installer **refuses** a repo whose `pre-push` already belongs to another tool
instead of appending to it. Appending was the first design and review killed it
twice over: a hook ending in `exit`/`exec` — the ordinary way to write one — leaves
the appended block dead forever while the installer reports success; and a hook that
ran `set -e` leaves it set for the appended block, where one unset `git config
wt.base` exits non-zero and *fails the push*. Cohabiting properly means replaying
stdin between blocks, which is real complexity for a case that does not exist here:
no repo on this machine has a `pre-push` hook. The hook body still guards its
assignments with `|| true` in case someone merges it by hand.

`skills/testgraph-verify` (reads the exported map) and a CI gate reading `--json`
remain the other two intended consumers.

**An MCP wrapper was listed here as a future consumer and has been dropped.**
Measured 2026-07-30 across every session on this machine: 82 tool calls touched an
exported map, **none of them a whole-file `Read`** — all were `grep`/`cat`, median
275 B (~68 tokens), p90 ~410 tokens. A server returning the same rows would save
nothing worth a process. The probe that killed it, including the pre-registered
decision rule, is `~/.claude/plans/testgraph-mcp-vs-map-probe.md`.

The same probe found the thing that actually matters: those 82 calls were all
testgraph's own development, and `Skill(testgraph-verify)` had been invoked **zero
times** (issue #49). The pre-push hook exists to end that, and it carries its own
scoreboard: the `selections` count in `testgraph.record --summary`. If that number
is still near zero a week after install, the hook failed too — and the honest
conclusion would be that nothing in this workflow wants a selector, not that the
next consumer will be the one.

## Maintenance Commands

```bash
python3 -m unittest tests.test_core     # unit tests (no codegraph needed)
python3 harness/accuracy.py             # recall/precision on labeled commits
codegraph index <repo>                  # rebuild a target index (NOT sync, on corruption)
```

## Static Journey Map (issue #9)

`python -m testgraph.export` writes the selector's **reverse index** — symbol →
journeys that depend on it, grouped by file — as markdown plus JSON. An agent
mid-edit then needs no CodeGraph index, no Python, and no MCP call: it looks up
the lines it changed and reads off the journeys.

Rows are computed by running the *same* `impacted_closure` the selector runs,
seeded with one symbol at a time, and asking which journey entries land in it. A
faster inverse traversal would risk disagreeing with `select`, and a map that
disagrees is worse than no map because an agent would trust it. Runtime is ~0.3s
for honeyslate's 644 nodes, so the cheap-and-consistent trade is free.

Export runs the integrity guard and refuses to write on a blocking failure —
more important than for `select`, since the file outlives the run and carries no
warning of its own. Symbols reaching no journey are omitted, which the skill
reads as "no journeys affected".

Current map: 137 symbols across 21 files (8.4 KB).

### Where the map lives

`--into-target` writes to `<repo>/.testgraph/journey-map.md`, so the map sits in
the repo it describes and is versioned alongside it. The central copy under
`maps/` is **not** automatic — it requires an explicit
`--out maps/<target>.md`, and with no flag at all the map goes to stdout.
Resolution step 3 below is therefore manually maintained. The skill resolves, in order: `$TESTGRAPH_MAP`,
then `<repo-root>/.testgraph/journey-map.md`, then
`~/personal_projects/testgraph/main/maps/<repo-basename>.md`.

### Pinning "the map agrees with the selector" (issues #22, #32)

The consistency claim above needs a test that can *fail*, and two attempts at one
could not. Both recomputed `impacted_closure` from the row's own line range —
which always contains the row's own node, so the closure was seeded with precisely
the set `build_map` had used and equality held by construction. The second attempt
added an `assertEqual` for single-node rows, which made it look stronger while
leaving it just as vacuous.

`MapAgreesWithSelectorTests` derives the seed the way the *other* tool does: a real
git repo whose files match the fixture's node ranges, one commit per map row
editing a line inside that row, and `sel.select` run over `HEAD~1..HEAD`. The
comparison covers journey IDs *and* `verify_manually`, and the fixture is built so
the comparison crosses both axes on which the two tools have actually diverged: a
`.svelte` entry (the #21 disagreement) and a 0.5-confidence edge (a map that
dropped weak paths would under-report). Verified by mutation: narrowing
`_is_product` to `.py`, over-reporting a journey on every row, and dropping
low-confidence journeys each turn it red.

### Warnings live in the artifact (issue #23)

Only *blocking* problems stopped the write. Warnings — "codegraph schema version
unpinned", "N source file(s) newer than the index" — went to the stderr of the run
that produced the map and nowhere else, so the persisted file carried no trace of
them. That contradicted this module's own reason for refusing to write on a corrupt
index: the file outlives the run.

The warning that matters most is freshness, because a stale index makes the map
**under-report** — a symbol missing from it may still reach journeys, which is the
unsafe direction. Warnings now render as a blockquote above the tables, ship in the
`--json` sidecar's `meta`, and have an escalation row in the skill. A clean run
renders no block at all; a warning banner that is always present is one the reader
learns to skip.

### Provenance fails closed (issue #25)

The stamp was `subprocess.run(...).stdout.strip() or "unknown"` — no `check`. A
non-git `--repo`, or any git failure, wrote a map that *looked* stamped while the
consumer's staleness escalation ("`generated from commit` is far behind HEAD") had
nothing to compare and silently never fired. Provenance failing open is the same
defect class as answering `NONE` on an unmappable diff, so it now blocks on the
same path as a corrupt index: no stamp, no map, exit 2, nothing written.

The stamp also reported `HEAD` for a dirty tree, so a map built from uncommitted
code claimed clean provenance — the index can be ahead of the last commit. It is
now `<sha>-dirty`, and both the artifact and the skill say what that means.

**`git -C` walks up.** A plain directory nested inside a repository answers
`rev-parse HEAD` with *that* repository's commit, so the first version stamped a
map with an unrelated project's history — worse than `unknown`, because the
consumer's "far behind HEAD" comparison then runs against a history that keeps
moving and the map reads fresh forever. The target must therefore contain
git-tracked files, and `git status` is scoped with `-- .` so a subdirectory target
is not marked dirty by an unrelated edit elsewhere in a monorepo.

**Deliberate decision — an unborn HEAD blocks.** A freshly `git init`ed target, or
`checkout --orphan`, has no commit to record. Stamping something like
`unborn-dirty` would put a non-comparable string in the field whose only job is to
be comparable to a history, so the export refuses and says which case it is. This
is stricter than issue #25 asked for; the alternative (write the map, stamp it
dirty) is defensible and was rejected on that reasoning, not by accident of
`rev-parse` semantics.

**Failure modes that must not escape:** `git` absent from `PATH` raises
`FileNotFoundError` rather than returning non-zero, which would kill the export
with a traceback and exit 1 instead of the "map NOT written" / exit 2 contract —
`OSError` is wrapped into `StampError`. And a provenance failure prints under its
own `BLOCKED — provenance unverifiable` header, never the index one: the remedy
for a corrupt index is a multi-minute `codegraph index` rebuild, and sending
someone there because `--repo` is not a git repo wastes their time on the wrong fix.

**What counts as dirty:** only paths `select._is_product` accepts.
`impacted_closure` walks *callers*, so a test symbol's closure never contains a
journey entry and no test file has ever produced a row (honeyslate's map has 21
sections, none of them `tests/`); a `.d.ts` has no nodes at all. An uncommitted edit
to either cannot change a single row, so it must not stamp the artifact as
untrustworthy. An untracked `NOTES.md`, testgraph's own `.testgraph/journey-map.md`, or
codegraph's `.codegraph/` must not trip it — honeyslate has two untracked docs
right now, and a marker that is always on is one the reader learns to skip.
Sharing `PRODUCT_EXT` with the selector means #21's widening widened this too,
rather than leaving a Python-only provenance check behind. `git status` runs with
`-uall`: without it git collapses a wholly-untracked directory to `?? web/`, which
hides the extension, and a brand-new `web/App.svelte` read as irrelevant.

### Keyed by symbol, not by line (issue #24)

`skills/testgraph-verify/SKILL.md` matches rows by **symbol name**, treating line
ranges as a hint — they are frozen at the generation commit while the agent's own
edit has already shifted them. Insert 20 lines at the top of `config.py` and
`get_settings` moves from 84–89 to 104–109, so an agent matching by line reads
`load_type_windows`' journeys instead.

The rule was in the skill but the **artifact worked against it**: the table led
with a `lines` column, which is the first thing an agent looks at, and said
nothing about the ranges being stale. Columns are now
`symbol | journeys | lines (at generation — stale hint)`, the caveat is in the
preamble *and* the column header (an agent may jump straight to one `###`
section), and `render_markdown` — previously the only wholly untested part of the
pipeline, asserted nowhere beyond "the file exists" — now has `MarkdownRenderingTests`
covering column order, per-row cell contents, the `!` safety marker, and the
commit stamp the staleness escalation keys off.

### The consumer's escalation contract

Crucially, the map only lists symbols that existed when it was generated, so the
skill escalates to `testgraph.select` rather than concluding, for: an added symbol
or file, a deletion or rename (where `select` reports unbounded impact the map
cannot express), a file with no section at all, and a stale commit stamp. A symbol
counts as "no journeys" **only** when the map covers its file and lists other
symbols from it; every other absence is *unknown*. Reporting "none" for an unknown
is the most harmful thing the skill can do, and an earlier draft instructed
exactly that.

## Seeded-Regression Eval (issue #5)

`harness/seed_regressions.py` manufactures the hard cases the 5 hand-labeled
commits don't cover. It checks honeyslate out once, indexes once, then for each
of ~20 sampled functions edits one line *inside* that function, commits, and asks
the selector which journeys the change endangers. The edit preserves the
function's line count, so the base index stays aligned and no re-index is needed
per site.

Ground truth is `harness/ast_oracle.py` — a call graph built from source text by
Python's own `ast`, walked **forward** from each journey entry, whereas the
selector walks **backward** from changed symbols. Same relation, independently
derived; a shared missing edge cannot hide in both.

**It measures selection, not detection.** Whether a behavioral mutation would
actually fail a journey needs runnable journeys (issue #8's environment). To the
selector, a seeded diff and a seeded bug are identical — it only reads the diff.

**Adjudication.** The oracle matches calls by bare name, so it over-approximates
by construction. A disagreement is therefore a *question*, not a verdict: each is
recorded in `harness/adjudications.json` as `oracle-false-positive` (with the
call-path evidence) or `selector-miss` (a real recall bug — fix the closure).
Unadjudicated disagreements fail the run deliberately, and the oracle is never
tuned to agree.

Each verdict records the `base_sha` it was adjudicated against. An excuse is a
claim about a call path at a point in time: if the code moves, the path may now
exist and a stale excuse would suppress a real miss — this project's own failure
mode, reintroduced inside its harness. Mismatches print as `STALE EXCUSES` and
fail under `--strict-adjudications`.

**Current result, re-measured 2026-09-09 at base `3f46a54` on a freshly built
index (codegraph extraction version 26): 20 sites, adjudicated recall 1.00,
mean worst rank 2.64, mean 8.00 of 8 journeys named, 0 disagreements, VERDICT
PASS.** Three `STALE EXCUSES` print — adjudicated at `1cd0385` — which fails
under `--strict-adjudications` and is a provenance failure, not a recall one.

Two things about that line are worth reading carefully rather than quoting.

**`8.00 of 8` means recall is satisfied trivially here, so it measures nothing.**
Selecting the whole registry at every site cannot drop a journey. At this base
that is not a regression and not new: the A/B near the end of this document
records *both* arms of an earlier registry comparison at `3f46a54` selecting 8
of 8 as well. What the eval still measures at this base is RANK, and rank is
where the movement is.

**Worst rank halved, and the extractor is the variable.** The earlier figures on
the same base, same 20 sites (the site spread is deterministic — no RNG), same
registry semantics:

| run | min recall | mean worst rank | mean journeys named |
|---|---|---|---|
| published, base `1cd0385` | 1.00 | 3.17 | 3.33 / 8 |
| A/B, base `3f46a54`, extraction 25 | 1.00 | 6.00 | 8.00 / 8 |
| **this run, base `3f46a54`, extraction 26** | **1.00** | **2.64** | **8.00 / 8** |

Rows 2 and 3 are like-for-like; row 1 is at a different base and is kept only to
show what the published number was. `seed_regressions.py` indexes once with
whatever `~/.local/bin/codegraph` is, so row 2 was built by the pre-fix extractor
and row 3 by the fixed one (issues #66 / #85). The genuinely affected journeys
now rank roughly twice as high inside the same 8-journey selection.

The older "3.17 / 3.33 of 8" figure appears nowhere else in this document; it
was measured at base `1cd0385` and the target repo has since moved, which is the
staleness mechanism the A/B section describes.

## Registry Rot (issue #19)

`registry.unresolved()` reports journeys where **no** entry symbol resolves to a
node. Such a journey can never be selected: it silently disappears from every
answer while the registry — and the map's legend — still advertise it as covered.
Rename a FastAPI handler without updating `journeys/honeyslate.json` and
testgraph would report that no change can affect that journey.

`select` and `export` both **block** on it. A journey with at least one live
entry is not flagged — one resolvable entry is enough to keep it selectable.

`select(..., strict_registry=False)` downgrades it to a reported
`unresolved_journeys` field, for one specific case: the accuracy harness checks
out **historical** commits, where a journey that did not exist yet is expected
rather than rot. The harness passes the flag and drops absent journeys from that
commit's oracle, so they count against neither recall nor precision. Without the
distinction, blocking silently shrank the scored set and moved mean precision
from 0.84 to 0.69 — a headline metric changing for a reason unrelated to
selection quality.

## Live Entry Drift (issue #7)

`registry.unresolved()` compares the registry to the **index**. Both can agree and
both be stale, because the index is a snapshot: rename a handler, run `select`
before `codegraph index`, and the old node still resolves, the journey is still
selected, and every answer is about a symbol that no longer exists. Nothing else in
the pipeline reads the working tree, so nothing else can catch it.

`registry.live_drift(repo, registry)` parses the source with Python's `ast` and
reports entries the index resolves but the file does not define. It is surfaced as
a warning plus an `entry_drift` field in `select --json`, and — via #23's warning
block — inside the exported map, which needs it more because it persists.

**Deviation from the issue, deliberate.** #7 specified RunEcho for the live parse.
testgraph is a CLI with no MCP client, and stdlib `ast` answers the same question
for the only language any journey has entries in today. Non-Python entries are
reported as `unchecked` rather than silently passing, so the gap is visible instead
of assumed away. If a frontend journey is ever registered, that row starts showing
up as unchecked and asks for a real parser.

**Two channels, not one.** Entries no parser covers (`.svelte`, `.vue`) are
rendered as a footnote in the map and a `NOTE:` line in `select`'s human output, and
returned by `unchecked_entries()`, never as drift. Emitting them as drift put "the
index was not fully trustworthy" in every exported map the moment a frontend journey
existed — and prescribed `codegraph index`, which can never clear an unverifiable
entry. A permanent banner with an impossible remedy is the failure
`_map_relevant`'s own docstring warns about.

**The remedy depends on the reason.** `live_drift` reads the working tree while the
rest of `select` reads committed history, so a hard-coded "run `codegraph index`"
sent an agent to spend minutes rebuilding an index that cannot change the answer for
the commonest trigger — an uncommitted rename. `REMEDIES` maps each reason to what
actually fixes it: re-index, commit first, fix the registry, or fix the syntax error.

**Reported, never blocking.** The check approximates in one direction: an entry
re-exported into its registry `file` rather than defined there would be a false
positive, so imports count as definitions and the result is a warning. Blocking
would break real runs to report a freshness problem whose remedy is `codegraph
index`.

**Registry `file` values are suffixes.** `resolve_symbol` matches them with a LIKE,
so `routers/tasks.py` means `backend/app/routers/tasks.py`. The first version joined
them onto the repo root and reported all 16 of honeyslate's entries as "file is
gone" — caught by running it against the real registry rather than only the fixture,
and pinned by `test_registry_file_is_a_suffix_not_a_repo_relative_path`. Cost on
honeyslate: 87 ms, zero drift rows.

## Proposed Registries (issue #6)

Hand-authoring `journeys/<target>.json` is the reason testgraph covers one repo,
and "registry completeness is manual" is the documented silent-under-selection
risk. `testgraph.propose` converts authoring cost into review cost.

**The split: this module does discovery, an agent does judgment.** Discovery —
which symbols are HTTP entry points, and do they resolve in the index — is
deterministic and belongs in `ast` plus the graph. Grouping and naming are
judgment a human has to approve anyway, so they live in
`skills/testgraph-propose/`. No API key and no runtime dependency were added: the
same reasoning that made `live_drift` parse with `ast` instead of calling RunEcho
("testgraph is a CLI with no MCP client") applies unchanged here. The draft is a
complete, valid registry on its own, so the tool degrades rather than fails when
no agent is involved.

**Two scanners, one pipeline (issue #46).** `scan` reads Python decorators;
`scan_typescript` reads Next.js conventions. Both return the same
`(path, symbol, routes)` tuple, so id assignment, index resolution and journey
building are language-agnostic and neither scanner can special-case itself. The
TypeScript side is regex over lines, not a parser: no stdlib TS parser exists and
a dependency was rejected on the same grounds as the API key. The safety net is
that every candidate must resolve to an index node, so a sloppy scanner degrades
to *omission* — visible in the found count — rather than to a bad entry.

Three Next.js shapes, calibrated against signedintake rather than guessed:
route-handler exports in a `route.ts`, exported functions in a module-level
`'use server'` file, and the default export of a `page.tsx`. The URL comes from
the **file path** (strip through `app/`, drop the role leaf, drop `(group)`
segments, keep `[param]`) — a better signal than the Python case, where it has to
be read out of a decorator argument.

`'use server'` must be the module's **first meaningful line**.
`src/app/login/page.tsx:23` carries an indented one inside a component body — an
inline action — and accepting the directive anywhere in the file would register
every export of that component as a journey entry.

Journey ids use the **parent directory**, not the file stem, when the stem is a
Next.js role name (`route`, `page`, `actions`, `layout`, `index`). Every handler
in the convention lives in a `route.ts`, so stem-based ids collide repo-wide and
`assign_ids` widens all of them to paths like
`J_src_app_api_payment_requests__requestId__status_route_GET`.

**Measured against signedintake:** 19 entries drafted, recovering **all 12** the
hand-authored registry uses (`submitForm`, `issueFormLink`, `POST`, both `GET`s,
`validateAndPreview`, `createFormAndLink`, `createPaymentUpdateRequest`,
`simulatePaymentCompletion`, `Page`, `StaffIndexPage`, `SubmissionDetailPage`,
`FormDetailPage`) plus seven it does not — a registry testgraph's author did not
write. honeyslate (17), llm_history_audit (30) and coriolis-local (207) are
unchanged.

**Discovery** matches decorators by *attribute* (`.get`, `.post`, `.route`,
`.websocket`, …) rather than by receiver name, which makes it work for FastAPI,
APIRouter, Flask, Blueprint, Starlette, Sanic and AIOHTTP without naming any of
them. Module-level `def`s only: a function-local handler is not importable, so it
can never be an entry symbol the registry could resolve.

**Split, never merge.** The draft is one journey per handler. Splitting is the
safe direction — more journeys, each narrower, recall unaffected — while merging
two flows behind one id hides which of them broke. So the mechanical pass never
guesses a boundary.

**Unresolvable candidates are excluded, not shipped.** `registry.unresolved`
treats a journey with no resolvable entry as **blocking**, so one bad drafted
entry would take the whole registry down instead of degrading. They are reported
in `unresolved_candidates` with the reason.

**Blind spots are declared, not guessed.** Schedulers, CLI entry points,
callback-registered consumers and middleware carry no decorator. honeyslate's J8
(`scheduler.sweep`, `scheduler.start`) is this class — a human knew to add it. A
heuristic that tried to infer them would invent journeys, so the draft names the
gap and the skill sends the agent to close it.

**Approval is a first-class field.** Drafts carry `"approved": false`;
`select` and `export` emit `UNAPPROVED REGISTRY` on the shared warning channel and
still run, the same posture as `RECALL DEGRADED`. Blocking was rejected — it would
make the proposer useless until a human edits JSON. A **missing** `approved` key
warns too: an unmarked registry is unknown provenance, not an approved one. That is
safe from the always-on-warning failure `unchecked_entries` documents, because the
named remedy always clears it.

**Measured against honeyslate:** 17 handlers found, covering all 14 route-handler
entries the hand registry has, and surfacing three it misses — `delete_task`,
`google_status`, `google_selftest`. J8's two scheduler methods are the declared
blind spot. Two defects were caught by running it on the real repo rather than the
fixture, both now pinned by tests: the spot-check picked `login` out of
`backend/tests/conftest.py` (a test fixture anchoring the product-graph guard), and
the non-Python blind-spot count read 96 because `.svelte-kit/` and `build/` were
not in `_SKIP_DIRS` — 13 is the real number.

### Spot-check pins must be stable, not merely popular (issue #43)

Ranking candidates by raw fan-in picked `Button` (232 edges,
`frontend/src/components/ui/button.tsx`) on coriolis-local and `get`
(`frontend/src/api/client.ts`) on llm_history_audit. The spot-check is the
*blocking* half of the guard and its printed remedy is `codegraph index`, so a
pin whose count drifts under normal work blocks every run with a fix that cannot
clear it.

Two properties matter and fan-in only supplies one:

- **Sensitivity** — a high count with a tight floor detects a small edge loss.
- **Stability** — the count must not drift through ordinary work.

Stability is measured as **mean commit-count of the CALLER files** over the last
500 commits. Not the definition's own file: the floor breaks when call sites are
deleted, and `button.tsx` is a stable file whose callers churn constantly, so
definition-file churn would rank it the safest pin in the repo.

**Ranking on churn ascending was tried first and is wrong.** It makes fan-in a
pure tie-break, and since some symbol always has near-zero churn the pick
collapses to the quietest one: honeyslate went from `get_settings` (15 of 19
edges) to `hash_token` (2 of 3) — an obscure symbol in place of a real canary.
The score is `fan_in / (1 + caller_churn)`: quiet *and* load-bearing.

**`MIN_TOLERANCE_EDGES` turned out to matter more than churn.** At
`SPOT_CHECK_FLOOR = 0.8` a 3-edge symbol has a floor of 2, so deleting one caller
blocks every run — small fan-in is the most fragile pin there is, whatever its
churn. Requiring `count - floor >= 2` implies a minimum fan-in of 10 and removes
that class outright. It also corrects the premise #43 was filed on: `Button`'s
232 edges leave a 47-edge tolerance band, which is the *widest* in that repo, so
the original "deleting a few `<Button>` usages blocks the guard" was wrong by an
order of magnitude. The fragile pins were the small ones.

With both rules, honeyslate's automatic pick is `now` and **`get_settings`** —
the latter being the symbol a human independently chose for the hand-authored
registry.

No git history (shallow clone, fresh repo, plain directory) scores every
candidate at 0 and the order collapses to fan-in, i.e. the pre-#43 behaviour.
The draft records which mode ran in `spot_check_basis`, and ships
`spot_check_candidates` so a reviewer can swap a pin without re-deriving one.

**Fan-in does not rank entry points.** The draft records it, but a handler is
called by the framework, not by the codebase, so its inbound-edge count is
structurally ~0: all 17 honeyslate candidates scored 0. It is omitted from the
human output rather than printed as a column of zeros. This is also why
`_spot_checks` excludes entry symbols — pinning one sets a floor of 0 and the
guard would pass on a wrecked index.

## Schema Pin (R1)

`integrity.check()` reads the index's `schema_versions` row and compares it to
`codegraph_schema_version` in the registry (currently `17`). Mismatch, or a pin
with no row present, is **blocking** — codegraph's SQLite layout is an internal
contract, so a renamed column would make the closure query return wrong rows
rather than error. No pin in the registry downgrades to a warning that names the
version to add.

## Whole-File Changes (deletions and renames)

Deletions and renames carry no usable line ranges, and both used to vanish
silently: a deletion's `+++` header is `/dev/null` (not a `.py` path, so the file
was dropped), and a pure rename emits no `@@` hunks at all. `git diff` runs with
`-M` so a move is read as a rename rather than an unrelated delete + add.

Each such path is seeded with *every* symbol the file contains. When the path is
absent from the index — the normal case for a file deleted in `head` — its impact
is **unbounded**, so the result sets `recall_degraded: true`, warns, and lists
every registered journey with `verify_manually: true`. Degrading toward "test
everything" is the recall-first answer; degrading toward silence is the failure
mode the whole project exists to prevent.

## Non-Python Selection (issue #21)

`PRODUCT_EXT` covers `.py/.js/.jsx/.mjs/.cjs/.ts/.tsx/.mts/.cts/.svelte/.vue`;
`.d.ts`-family declarations are excluded (no runtime behavior, no nodes).
Previously only `.py` was seeded, so a frontend change produced zero seeds and
`select` answered `journeys to test: NONE` — while `export`'s map, walking all
indexed nodes, listed those same files against J8. Two tools, different answers,
and the map was right.

Widening is not free. The original claim that it "cannot invent impact" holds only
for extensions the indexer does not cover; where it *does* cover them, a false
positive can arrive over a weak edge, and one did (see Known Limitations, 0.84 →
0.68). `_is_test` gained the JS/TS conventions (`.test.`, `.spec.`, `__tests__/`)
and now matches test directories as whole path segments, so a repo-root `tests/`
or `__tests__/` is excluded rather than seeded as product code (issue #33).

## Zero-Seed Changes Degrade, Never Answer NONE (issue #29)

Widening the extension set created a second way to produce confident silence: a
file `PRODUCT_EXT` accepts whose changed lines resolve to **no** node — a newly
added module the index predates, or an extension the index does not actually
cover in this repo. Seeds stayed empty and the answer was
`journeys to test: NONE` with `recall_degraded: false` and no warning, which is
the exact failure class #21 exists to kill.

Each changed file's node set is now computed on its own; an empty one joins the
same `unmapped` channel the whole-file path uses, so it warns and degrades to
every journey with `verify_manually: true`. Per-file sets matter: with one running
total, a mapped file in the same commit would mask the unmapped one.

Measured effect on the labeled set: none. Recall 1.00 and mean precision 0.68 are
byte-identical with the degrade reverted, because no labeled commit exercises the
zero-seed path (`0b4135f` already degraded via a whole-file change). The guard is
justified by the reproduced failure in #29, not by a metric move.

## Which range a diff means (issue #112)

`select --base main --head HEAD` used to compare the two trees, so on a branch
behind main the changes that landed on main since the fork were seeded as the
branch's own: a docs-only branch listed every journey because main had added a
migration. It now diffs from `merge-base(base, head)`, which is what "what did this
branch change" means. The result carries `diff_base` when that differs from `base`.

A push means something else. It moves the remote from its old tip to the new one,
and after a rebase or a rewind the fork point hides what the push removes: a
dropped migration read as a confident NONE. So the pre-push hook calls
`select(..., exact_range=True)` and its `full:` command carries `--exact-range`.
Two degenerate cases fall back to the tree diff with a warning:
- **head behind base:** the merge-base is head itself, so the diff would be
  empty by construction.
- **no common ancestor:** `git merge-base` exits 1, for unrelated histories or
  a shallow clone.

Any other `merge-base` failure raises.

## File Triggers (issue #118)

Some dependencies the graph cannot model are still known: a SQL migration under
`packages/db/migrations/` can change RLS for every journey. A registry declares them:

```json
"file_triggers": {
  "packages/db/migrations/**": ["J1", "J2", "J3"],
  "apps/web/src/**/*.css": ["J8"]
}
```

- **Globs** are repo-relative and match the whole path, case-sensitively: `**` is
  zero or more whole segments, `*` any run inside one segment, `?` one character
  inside a segment. No `[...]`, `{...}`, `!` or `\`; no empty, `.` or `..`
  segment (so no leading `./` or `/`, trailing `/`, or `//`); `**` only as a whole
  segment, at most two per glob (more backtrack for seconds on deep paths).
- **Matched against every raw diff path** (`diff_files`: added, deleted, both
  sides of a rename, binary, submodule), before the product filter.
- **Additive.** A journey the graph also selected keeps its graph row and gains
  `triggered_by: [{pattern, path}]`, with no `reason`. A trigger-only journey gets
  a row with `reason: "file-trigger"`, `confidence: 1.0`, `verify_manually: false`:
  a human declared that dependency, which is stronger than any edge. The result
  carries `file_triggers: [{path, pattern, journeys}]`; select prints
  ``trigger: <path> matches `<glob>` → J…``, and both select and the hook label the row.
- **A trigger is a complete claim** for the paths it matches. A matched
  unmodeled path does not force the #117 all-journeys fallback, and is not
  reported as unmodeled in the text or the hook. There is no partial coverage: to
  be conservative, list more journeys. A matched product path still goes
  through the graph (and #29) as before.
- **An unmatched unmodeled path still degrades.** The globs that can never
  match a file (the shapes above) are refused. A plausible but wrong glob can't
  be detected. It fails safe for an unmodeled path, which falls back to every
  journey, but NOT for an exempt or product path, which just loses the declared
  journeys, so check new triggers against a real diff.
- **The export map lists the triggers** under `## File triggers` (and in the
  `--json` sidecar's `meta.file_triggers`), and refuses an invalid trigger as
  `select` does. Otherwise the map would disagree with the selector.
- **Invalid triggers BLOCK**: a malformed glob, a value that isn't a non-empty
  list, or an unknown journey id. A typo'd id would otherwise drop a journey
  the registry declares affected.

## Unmodeled Paths Degrade Too (issue #117)

The parser used to drop every path outside `PRODUCT_EXT` before anything looked
at it, so an external trial's migration-only diff reported **0 changed files, 0
journeys and no warning**. A SQL migration, a `Dockerfile`, CI YAML or a
stylesheet can change runtime behaviour without ever becoming a CodeGraph node;
"not indexed" is not "no impact".

Every path in the diff is now accounted for before filtering
(`_parse_unified_diff(diff, paths)`: both sides of a rename, the `---` side of a
deletion, binary and mode-only blocks) and lands in one of three buckets on the
result:

| bucket | field | effect |
|---|---|---|
| product (`_is_product`) | `changed_files` | seeded as before |
| exempt | `exempt_files` `{path: reason}` | none; reason is `test` (under a `tests/`, `e2e/` or `__tests__/` directory — not `_is_test`'s name rules, which exempted `test_and_deploy.yml`), `type declaration` (`.d.ts` family) or `docs` (`.md`/`.rst`/`.adoc`, a top-level `docs/` or `doc/`, or exactly `LICENSE`/`COPYING`/`CHANGELOG`/`NOTICE`/`AUTHORS` with no extension or a prose one — a prefix match exempted `db/authors.sql`) |
| unmodeled (anything else) | `unmodeled_files` | joins `unmapped`: warns, `recall_degraded: true`, every journey listed `verify_manually` |

`diff_files` lists every raw path, and the text renderer prints
`changed files: N product of M in diff (E exempt, U unmodeled)` plus one
`unmodeled:` line per path. The hook gives unmodeled paths their own capped NOTE
line, like `closure_confined`, so the capped warnings cannot hide them.

All-journeys rather than UNKNOWN-only was chosen deliberately. UNKNOWN exists
only for an EMPTY list, so a mixed product + unmodeled diff would have needed a
new "partial" signal in select, the hook, MCP and verify; the #29 fallback
already covers all four, and verify then runs every journey and exits 3 unless
each one passes. The exemption list is short on purpose: `requirements.txt`,
`package.json`, `.dockerignore` and the like all change what runs.

The cost, measured on the last 40 first-parent commits of each dogfooded repo:
22/40 (testgraph), 16/36 (honeyslate) and 21/36 (signedintake) touch an
unmodeled path, mostly `.json`; 12, 4 and 7 of them touch nothing else, and those
used to answer NONE. A per-registry exemption list is the lever if that noise
bites; it is not built.

verify follows the same rule from the other side: an empty selection whose
`unknown_because` is non-empty prints `journeys selected: NONE — but UNKNOWN, not
verified-safe:` as its headline (#113) and exits 3, not 0. UNKNOWN is not a pass.
One reason is left out of the exit decision: an entry no parser covers
(`entries_unchecked`) never clears, so counting it would hold every NONE in such a
repo at exit 3 for good. The headline still lists it.

`git diff` also runs with `--submodule=short --ignore-submodules=none`: with
`diff.ignoreSubmodules`, a `.gitmodules` `ignore`, or `diff.submodule=log`, a
submodule bump produced no `diff --git` block and answered a clean NONE.

## Re-verification After the Extractor Fix (2026-09-09)

Both harnesses were re-run after `codegraph` was rebuilt at extraction version
26 (the #66 fix, deployed; and the stale-index rebuild from #85, which had left
honeyslate and signedintake carrying edges from extraction 25). The question was
whether a change to the edge extractor moved the published accuracy numbers.

`harness/accuracy.py`, 5 labeled commits, per-commit worktree and index:

```
1cd0385  health         oracle []           selected []               R=1.00 P=1.00
e86bada  auth           oracle [J6]         selected [J6,J8]          R=1.00 P=0.50
9961ef5  scheduler      oracle [J8]         selected [J8]             R=1.00 P=1.00
0b4135f  gcal timeout   oracle [J4,J7,J8]   selected [J1..J8]         R=1.00 P=0.38
d6ed34a  task comments  oracle [J1..J5]     selected [J1..J5,J8]      R=1.00 P=0.83

MIN RECALL 1.00   mean precision 0.68   S1 VERDICT PASS
```

Byte-identical to the published figures — the extractor change moved neither
number on this set. `0b4135f` contributes nothing to the recall claim (selecting
all 8 satisfies any oracle), so four of five rows carry the evidence.

The seeded eval is where something did move: worst rank 6.00 -> 2.64 at the same
base, table near line 350. Recall held at 1.00 with 0 disagreements.

**What this does NOT establish.** Neither harness reads the rebuilt
`honeyslate/main/.codegraph` — both build their own indexes in throwaway
worktrees. So this confirms the CURRENT extractor still selects correctly; it is
not a validation of the rebuilt index itself. That check is `integrity.check`'s
extraction pin, which now returns silent on both repos, plus the four spot-check
floors, which all pass on the rebuilt edges (`get_settings` 21 >= 10, `Task`
23 >= 8, `db` 69 >= 55, `FormDef` 26 >= 16). Those floors were set against
extraction-25 edges, so a rebuild that had removed fabricated inbound edges the
way testgraph's `ledger.append` rebuild did would have dropped them below the
floor and blocked. It did not — honeyslate and signedintake never carried the
`append`-shaped defect, only the staleness.

## Path Confidence (B1)

Each `calls`/`imports`/`references` edge carries `metadata.confidence` (observed
range 0.5–1.0 on honeyslate). The closure propagates it as `max over paths of
(min over edges)` inside the recursive CTE, carrying a `conf` column and
`GROUP BY id` with `max(conf)` at the end. Termination is unaffected: the
confidence domain is finite and `min` is monotone, so the `(id, conf)` pair space
is finite and `UNION` still converges.

- Missing `confidence` → `DEFAULT_EDGE_CONFIDENCE = 0.9`. Deliberately high:
  confidence annotates, never filters, so guessing low on an unmeasurable edge
  would only manufacture false warnings.
- `provenance='heuristic'` (synthesized JSX/dynamic-dispatch edges) → capped at
  `0.3` whatever the metadata claims.
- `metadata.resolvedBy = 'exact-match'` **onto a name more than one symbol has**
  → capped at `AMBIGUOUS_NAME_MATCH_CONFIDENCE = 0.5`. See below.
- `contains` file-expansion inherits the file node's confidence — containment is
  structural, not an inference hop.
- A journey at or below `LOW_CONFIDENCE = 0.6` renders `VERIFY MANUALLY` and sets
  `verify_manually: true` in `--json`, plus a `weak_reason` naming which cap held
  the surviving route down.

**The cap token rides along the walk; it is not read back off the number.** The
first version of `weak_edge_reason` inferred the cap by comparing the resulting
confidence to the cap constants. That is unsound: `0.5` is not a value only the
name-collision cap can produce — it is a tier real indexes report directly, as
`LOW_CONFIDENCE`'s own comment says. On honeyslate all 37 reach-kind edges at 0.5
target a name that is unique in the index, so *every* name-collision label it
emitted was false (11 of 11 at journey level), and it reproduced on this repo's
own fixture where `mid_a` carries a plain `{"confidence":0.5}` and no
`resolvedBy`. `impacted_closure(..., with_reasons=True)` now carries a cap token
(`heuristic` / `name-collision` / `metadata` / `''`) through the CTE beside
`conf`, each hop keeping the token of whichever cap produced the value that
survived its `min`, with a tie going to the edge. Termination is unaffected: the
token comes from a four-element set, so the `(id, conf, cap)` triple space is
still finite.

`weak_reason` is deliberately a different key from `reason`, which means "why
this row is listed at all" and appears only on the bare degrade rows —
`select`'s tests read its absence as proof a journey was genuinely selected.

**The ambiguity set is built once per connection.** It is an index-wide
`GROUP BY name` (~80 ms on a 17k-node index) and `export.build_map` runs a
closure per node, so rebuilding it per call was quadratic — measured 2.4-2.7x on
the map builds. TEMP tables are per-connection, so the table's presence is the
cache key; `refresh_ambiguous_names` is the escape hatch for a connection that
outlives a re-index. Stale ambiguity data can only misgrade a cap, never change
closure membership. After the fix, honeyslate's `build_map` is 0.53s → 0.59s.

### Fabricated edges are not the same problem as synthesized ones

`provenance` marks an edge codegraph SYNTHESIZED. It says nothing about an edge
codegraph EXTRACTED and then resolved WRONG, which arrives with
`provenance = NULL` and `confidence = 0.9` — the top trust tier.

The live case (codegraph #66, reproduced against the installed 1.5.0 bundle): a
project with a module-level `append`, and `rows["k"].append(2)` extracted as a
bare `append`, then matched onto it:

```
{"confidence":0.9,"resolvedBy":"exact-match","refName":"append"}
```

`metadata.resolvedBy` is the discriminator already in the index. `import` and
`qualified-name` rest on evidence in the source; `exact-match` rests on a bare
name. On the codegraph repo's own index, 16,569 of 29,440 `calls` edges are
`exact-match` — so capping all of them would flag 56% of the graph and make
`VERIFY MANUALLY` meaningless. Capping only those whose target NAME is shared by
more than one symbol narrows it to 8,407, and an exact-match on a unique name is
left alone because it had nothing to get wrong.

**The flag does not flood.** Journey-level effect, 300 random single-symbol
changes per repo, counting journeys that go from trusted to flagged:

```
honeyslate      324 journey-selections    0 newly flagged   (0.0%)
signedintake    261 journey-selections    8 newly flagged   (3.1%)
testgraph        66 journey-selections    0 newly flagged   (0.0%)
```

`max over paths` absorbs nearly all of it: a journey with any evidence-backed
route in is unaffected. An unrecognized or missing `resolvedBy` is scored exactly
as before — a codegraph change can cost us this protection, never invent a flag.

**Note on `edges.provenance`:** the parent plan proposed keying B1 on this
column. Measured across 17 indexed repos it is binary (`NULL` / `'heuristic'`)
and honeyslate has *zero* heuristic Python edges, so a provenance-only version
would flag nothing. `metadata.confidence` is the mechanism that carries signal;
the heuristic cap is retained because it starts earning once TS/JSX journeys land.

## Who runs the journeys (decision, issue #8)

Two holes in the parent plan reduced to one question, and it blocked the results
ledger (#10) from having a writer: something must actually *run* the journeys, and
something must reset the environment between runs. Three options were on the table —
(a) testgraph stays a pure selector and requires a runnable environment as input,
(b) testgraph owns a seeded environment for honeyslate, (c) execution happens in the
agent loop.

**Decided: (c) with a homelab reset. `/autorun` runs the journeys; Proxmox snapshots
reset them.** Consequences worth stating, because they are what the decision buys
and costs:

- **testgraph does not own an environment.** No seeded-fixture code, no docker
  compose, no test-data loader lands in this repo. Seeded, resettable E2E
  environments are usually the most expensive part of E2E, and this repo stays the
  selector rather than absorbing that cost.
- **`/autorun` is the ledger's writer.** #10 was dead schema without one. The
  contract testgraph owes it is already built: `select --json` says what to run.
  What is still missing is the inbound half — a `testgraph record` that accepts
  results — which is #10's actual scope.
- **Reset is infrastructure, not application code.** Proxmox snapshot rollback is a
  homelab capability that exists independently of this project, so the reset story
  costs nothing to build here and is not testgraph's to maintain.
- **The risk accepted:** journeys run only as often as `/autorun` runs, so the
  ledger accumulates on that cadence rather than per-commit. That is the trade for
  not building an environment; if the ledger turns out to need denser data, this
  decision is the thing to revisit first.

## The results ledger (issue #10)

`testgraph/ledger.py` + `testgraph/record.py`. One append-only JSONL at
`~/.local/share/testgraph/ledger.jsonl`, two row kinds discriminated by `kind`:

| kind | written by | says |
|---|---|---|
| `selection` | `testgraph.hook` (the pre-push consumer) | testgraph named these journeys for this commit |
| `outcome` | `testgraph.record` (a human, or `/autorun` per the #8 decision) | this journey was run at this commit and passed/failed |

Neither kind is worth much alone — a selection log answers "was the tool called",
an outcome log answers "did the app break". The value is the join on
`(repo, commit)`, which yields the number this project has so far *asserted*
rather than measured: a journey that failed on a commit whose selection did not
name it.

### Four buckets for a failure, and why they must stay apart

- **caught** — the selection **answered** for that push, named the journey, and
  the journey was **known-good at the push's base**.
- **missed** — the selection **answered** for that push, did not name the
  journey, and the journey was **known-good at the push's base**. A real silent
  under-selection, the one failure mode a recall-first selector must not have.
- **unasked** — no selection answered for that commit. testgraph was never asked,
  so this says nothing about it.
- **unbaselined** — a selection answered, but nothing records the journey passing
  at that push's base, so the breakage may predate the push.

`observed_recall` is `caught / (caught + missed)` and is `None` — not `0.0` —
until something is actually judged.

The last two buckets are each a bug that was caught in review, and both had the
same shape: a row that says nothing about the selector being counted as evidence
against it.

**`unasked` is not just "no row".** `hook.run` writes selection rows on four
*non-answer* paths — `NO_REGISTRY`, `NO_INDEX`, `ERROR`, and `BLOCKED` — each with
no `journey_ids`. Treating those as "asked, and it named nothing" meant a tripped
integrity guard scored every later failure at that commit as a silent miss. Worse,
it chained: one JSON typo in an approved registry makes `resolve_for_repo` return
`None` (it swallows `ValueError`), so every push logs `NO_REGISTRY` and every
subsequent failure is blamed on the selector. Only `status == "OK"` counts as an
answer.

**`unbaselined` exists because the join compares a delta against a state.** A
`selection` row answers "what could `base..head` break" — a delta. An `outcome`
row asserts "journey J is broken *at* this commit" — a state. Joining on the head
commit alone scores this as a miss:

> push A..B breaks J3, and the selection for B correctly **names** J3. Nobody runs
> journeys. Push B..C touches only `README.md`, so the selection for C names
> nothing. The developer runs J3 at `HEAD` (=C) — exactly what USAGE.md says to do
> — and it fails, so it is recorded at C.

The selector was right both times, and the old join reported a silent miss and
dropped `observed_recall`. Requiring a recorded `pass` at the push's base before
blaming the selector removes that: **you only get to call it a miss when you had a
green baseline to regress from.** The cost is that misses stay rare unless
journeys run on every push — which is the discipline this number needs in order
to mean anything, so the cost is the point.

**The baseline gates `caught` and `missed` identically, and that symmetry was
missing for one release.** As first shipped, only `missed` required the green
baseline; `caught` required nothing. So the paragraph above was implemented in
one direction and the bucket list said "the selection for that push named the
journey" with no baseline clause — which is the *same* defect as the two above
it, pointed the other way: a row that says nothing about the selector counted as
evidence, here **for** it.

A journey that was never green banked a `caught` on every push whose selection
happened to name it. That is a perfect score for zero information — the journey
was already red, so naming it predicted nothing — and it was one-directional:
pre-existing breakage could only ever *raise* `observed_recall`, never lower it,
because the same history with a selector that named nothing fell into
`unbaselined` and was excluded from scoring. Two pushes of an always-red journey
read **2 caught / 0 missed / recall 1.00** one way and **0 / 0 / `None`** the
other.

It also propagated into the ranking gate. `RankingGateTest` built twenty pushes
of an always-red journey with no baseline anywhere and asserted the gate opened;
its `_push` helper's docstring claimed it recorded a green baseline and never
did. Twenty `unbaselined` failures now correctly leave the gate shut, and
`test_always_red_history_cannot_open_the_gate` pins that.

You only get to **credit** the selector when there was something to regress
from, for the same reason you only get to blame it then.

**Two things the widened `unbaselined` bucket then collided with, both found in
review of the fix itself.**

*The density counter and the score had diverged.* `ready_for_ranking` is
`judged_commits >= 20 AND judged > 0`, but `judged_commits` counted any commit
carrying a selection plus a pass/fail — including the `unbaselined` failures
`judged` now excludes. Twenty-four always-red pushes plus **one** properly
baselined catch read as `judged_commits: 25, caught: 1, ready: True,
observed_recall: 1.00`: the gate opened and handed ranking a recall drawn from a
single observation. A commit now counts toward density only if it carries a
`pass` a selection answered for, or a failure that was actually **scored**.

*`base` was never resolved.* `hook.run` normalises `head` into `commit` through
`resolve_commit` — with a comment explaining that two spellings of one commit
join to nothing — and stored `base` **verbatim** on the line above. That was
harmless until the baseline started gating the score: the lookup joins against
outcome rows keyed on resolved shas, so `--base HEAD~1` matched nothing, every
failure on that push fell to `unbaselined`, and `observed_recall` was pinned at
`None` for any caller passing a symbolic base. `base_commit` now carries the
resolved form; `base` is kept as spelled, because that is what the rendered
output should show.

The pattern in both: a change to what a bucket MEANS has to be chased into every
counter and every sentence that reads it. Neither of these was in the diff that
introduced the rule.

Two smaller rules follow from the same principle. Observations are deduplicated
on `(commit, journey)`, last verdict wins, so re-recording one failure does not
multiply the headline count. And the commit key must be a 40-hex sha:
`resolve_commit` returns `None` rather than the rev verbatim when git cannot
answer, because `record --repo ~/personal_projects/honeyslate` (the bare-worktree
*parent* — a directory whose `repo_name` still resolves, so every other check
passes) filed every outcome under the literal key `"HEAD"`, where two unrelated
commits' failures joined to each other and produced one fabricated catch and one
fabricated miss.

### Storage: why local JSONL, and not the KB as #10 decided

Issue #10 decided the ledger belongs in the shared `kb.*` Postgres rather than a
local store, for three reasons. One was already false, and the decision as a whole
is unbuildable at the write path:

- **"lost to `wtclean`"** — false. `state_dir()` resolves to
  `~/.local/share/testgraph`, outside every worktree. That was already true of
  `invocations.jsonl`.
- **"invisible from the work Mac"** and **"no reviewer or browsable surface"** —
  both stand, and both are real requirements.
- The blocker: **the KB is reachable only through an MCP server that an agent
  drives.** There is no Python client, so `hook.py` cannot be the writer without
  taking on a tunnel, a credential and a network round-trip inside a hook whose
  entire contract is that it never fails a push. A KB-only ledger would have *no
  writer at all* — which is precisely the defect #8 named ("the ledger has no
  writer and would ship as dead schema"), relocated one layer up.

Resolved as a split rather than a reversal: the local JSONL is the write path, and
`record --summary --export-kb` emits a proposal payload an agent pushes into the
KB. The export deliberately does **not** name a target table — KB conventions
require `kb.read.search` first and `kb.propose.extend` over a new table, which is a
decision that needs the KB in front of it, not a hardcoded guess in a CLI that has
never read it.

### Ranking is not wired to this yet, on purpose

#10 asks for staleness and failure history to feed the next ranking. It should —
but at the time this shipped the ledger held **zero rows**: the pre-push hook had
not fired once since it merged. Ranking on an empty history is manufacturing a
signal. `summarize()` therefore exposes `ready_for_ranking`, gated at
`MIN_JUDGED_COMMITS = 20` — the size of the seeded-regression eval (#5), which is
the smallest set that has yet said anything falsifiable about this selector, and a
ranking signal is a weaker instrument than that eval rather than a stronger one.
Below the threshold, `--summary` prints the distance to it.

The gate needs **both** enough judged commits and at least one judged *failure*,
and `skip` verdicts count toward neither. Twenty commits' worth of "deliberately
did not run this" used to flip the flag while carrying zero failure evidence —
which is the only quantity the threshold is actually reasoning about.

`invocations.jsonl` is still read if present, as `selection` rows, so no install
loses its history to the rename.

## Second registry: signedintake (issue #11)

`journeys/signedintake.json` + `maps/signedintake.md` — a Next.js / TypeScript app
with **zero Python**: claimant submits a signed form, staff issues a link, YAML
onboarding, submission review, payment-update request, Stripe webhook settlement,
status polling, form detail. (This was 8 hand-authored journeys; it is now 13 —
see *Re-derived from `propose`* below. The measurements in this section were taken
against the 8.)

**What this proves — the machinery is not honeyslate-shaped.** Entry resolution by
name+file suffix, the reverse closure, `build_map`, the integrity guard with its
caller-edge floors, and the schema pin all work unchanged against a `.ts`/`.tsx`
index: 169 symbols across 38 files, `unresolved()` empty, guard passing. Two features
built this week fired on real data the first time they met a second target:

- **The #23 warning block.** The map carries "81 source file(s) newer than the index"
  at the top, because signedintake's index is from 2026-07-17 and the repo moved on.
  A reader of that file cannot miss that it under-reports.
- **The #7 unchecked-entries footnote.** Every entry is `.ts`/`.tsx`, so the live
  parse cannot verify any of them and the map says so once, as a limitation — not as
  eight integrity alarms with a `codegraph index` remedy that could never clear them.

**Selectivity, measured after rebuilding the index.** The first pass over the 14
commits up to `0305ada` returned all 8 journeys on 8 of them, every one
`recall_degraded: true` — and that was diagnosed as index coverage rather than code
coupling, because `src/lib/seal-submission.ts`, `src/lib/audit.ts`,
`src/lib/labels.ts` and `staff/[submissionId]/pdf-actions.ts` had zero nodes.
`codegraph index` was then rerun: **98 files, 662 nodes** (was 78 files, 547), those
four files now carry 14/5/2/11 symbols. Re-running the same sweep:

| | signedintake (14 commits) | honeyslate (5 labeled commits) |
|---|---|---|
| mean selected | **2.21 / 8 (27.7%)** | 3.4 / 8 (42.5%) |
| journey-runs avoided | **72.3%** | 57.5% |
| `<= 2` journeys | **12 of 14** (4 of them zero) | 3 of 5 |
| `3-5` journeys | **0 of 14** | 0 of 5 |
| `>= 6` journeys | **2 of 14** | 2 of 5 |
| degraded runs | **0** | 0 |

**The diagnosis held:** zero degrades after the rebuild, so all eight of those 8/8
answers were the incomplete index, not the codebase. The earlier numbers were a tool
artifact, as flagged at the time.

**The bimodal shape replicated on an independent codebase.** Narrow or total, nothing
between: 12 commits touch 0-2 journeys, 2 touch all 8 (a merge spanning 8 files, and a
feature editing `db/schema.ts` — a shared symbol, which fans out by design). This is
#13's falsification test, and the answer is that the shape is a property of how change
lands in a codebase, not of honeyslate. Selectivity was *better* here than on
honeyslate (72.3% vs 57.5% avoided).

**What is still untested:** #13's criterion said 20+ journeys. This is a second
8-journey registry, so the shape replicates at the same scale — whether the broad tail
grows or shrinks as journey count rises is still open, and #10's ledger is what would
answer it from real runs rather than a 14-commit sweep.

**Methodology limit, stated:** these numbers come from ONE index built at `0305ada`,
not a per-commit index like `harness/accuracy.py` builds for honeyslate. For commits
at or before the index commit that is sound for coverage but not for line alignment —
a hunk's line numbers are read against the indexed snapshot, so an older commit's
ranges can map to a neighbouring symbol. There is also no hand-labeled oracle here, so
these are selection *sizes*, not precision or recall. A per-commit harness for
signedintake would fix the first and is the honest next step if these numbers ever
need to carry weight beyond "the shape replicates".

### Re-measured at 14 journeys, per-commit (`harness/selectivity.py`, 2026-07-31)

Everything above was measured against the **8-journey** registry that `17da9e1`
retired. The pre-push hook queries the 14-journey one, so the published numbers
described a registry nothing was using. `python3 harness/selectivity.py` re-runs the
sweep — same 14 commits through `0305ada` — with the methodology limit above closed:
each commit is checked out into its own worktree and indexed fresh, so line spans and
`files.content_hash` agree with the tree by construction. That is no longer optional
bookkeeping: after the content-drift guard, a shared tip-commit index would disagree
with almost every historical commit's bytes and the sweep would measure the guard
firing, not selectivity.

| | 14 journeys (per-commit index) | 8 journeys (shared index) |
|---|---|---|
| mean selected | **2.64 / 14 (18.9%)** | 2.21 / 8 (27.7%) |
| journey-runs avoided | **81.1%** | 72.3% |
| `<= 2` journeys | **11 of 14** (4 of them zero) | 12 of 14 (4 zero) |
| selects every journey | **0 of 14** | 2 of 14 |
| degraded runs | **0** | 0 |

Histogram, journeys selected -> commits: `{0: 4, 1: 2, 2: 5, 3: 1, 11: 2}`.

**"Narrow or total" survived; "total" stopped being literal.** The gap in the middle
is still there — nothing lands between 3 and 11 — but the ceiling fell from 8/8 to
**11/14**, reached by two related PDF-regeneration commits. The two commits that used
to select *everything* now select 79% of everything. J13 (`instrumentation.register`)
and J14 (the seed-staff CLI) are structurally isolated and are never pulled in by the
shared-symbol fan-out that produced a literal 8/8.

That is a partial answer to the open question above — whether the broad tail grows or
shrinks as journey count rises. Here it shrank, and selectivity *improved* with a
larger registry (81.1% vs 72.3% avoided), because the journeys added were not on the
shared-symbol paths. One repo at one step in registry size is not the 20+ journey
falsification #13 asked for, and the mechanism named — isolated journeys dilute the
fan-out — predicts the effect reverses for a registry grown along shared paths
instead. Still selection *sizes*, still no hand-labeled oracle here.

### Re-derived from `propose`, then reviewed (2026-07-30)

The 8 journeys above were hand-authored. Once `testgraph.propose` learned Next.js
(#46) it was run against the same repo as its first real use, and the draft was
reviewed into the registry that now ships: **14 journeys over 23 entries**, map
regenerated at 190 symbols across 57 files.

The draft found 19 handlers: all 12 hand-authored entries, plus **7** the hand
registry did not have. Grouping kept the original ids and merged two of the seven into
existing journeys — `OnboardingPage` into J3, `FormsIndexPage` into J8 (renamed *staff
browses forms*, index and detail being one flow). The other five became new journeys:
sign-in (J9), PDF regenerate-and-download (J10), the customer's dev-provider payment
page (J11), and the marketing home page (J12).

**Two further journeys came from the blind-spot table, not from the scan** — which is
the part of the skill that earns its keep:

- **J13**, `instrumentation.register()`: a Next.js lifespan hook that fails closed on
  production misconfiguration. A change to it can stop the app booting.
- **J14**, `npx tsx scripts/seed-staff.ts`: a CLI entry point. The first review of this
  repo checked `package.json` `scripts` — which hold only `next`/`eslint`/`vitest` —
  and wrongly concluded there were none. `scripts/` is where they actually live, and
  `src/lib/seed.ts` appeared in no row of the map until J14 registered it.

`simulatePaymentCompletion` is deliberately an entry of **both** J5 and J11: staff
create the payment request, the customer completes it, and that symbol is the hinge.

**Remaining blind spots checked and empty here:** no `middleware.ts`, no `pages/`
router, no anonymous default exports, no non-Next.js router, no schedulers. Knowingly
uncovered: client components reached by in-browser navigation (`SimulateButton`,
`PasskeyButton`, `RegeneratePdfButton`), each registered indirectly through the page or
action it calls; and `scripts/pg-backup.sh`, a shell entrypoint with no symbols in the
index to register.

The registry carries `"approved": true` and a `note` recording that review, so the
provenance warning added in #42 no longer fires for it.

### Two defects fell out of shipping it

**A shared entry symbol collapsed to one journey.** `resolve_entries` built
`node_id -> journey_id`, so a symbol listed as an entry of two journeys kept only
whichever journey came last in registry order. `simulatePaymentCompletion` is the first
registry entry to exercise it in either target, and the regenerated map caught it: the
row read `J11` alone while the legend still advertised the symbol under J5. The
duplication that was supposed to protect recall for both flows had *halved* it for one.

`unresolved()` cannot see this — it re-resolves each entry rather than reading the map,
so a journey whose entries were all shared with a later journey would vanish from every
answer while the legend still listed it. That is the #19 failure mode arriving through
a door the #19 guard does not watch. `resolve_entries` now returns `node_id -> {jid}`
and `build_map` and `select` fan out over the set.

**Journey ids sorted as plain strings.** Passing nine journeys made the exported map
read as shuffled — `J10`-`J14` sorted between `J1` and `J2`. `registry.journey_sort_key`
splits an id into prefix and number so digits compare numerically; every
journey-ordered surface uses it — the map legend, the per-symbol rows, `select`'s rank
tie-break and its unbounded-impact fallback, and the `unresolved` / `live_drift` /
`unchecked_entries` loops, so inserting a `J15` out of order stays readable.

Both were invisible at 8 single-digit journeys with no shared entries, which is why no
fixture caught either — the same lesson as #43 and #44: the bug arrives by *running*
the thing on real data at a scale the fixtures never reach.

## The null hypothesis: what selection is worth at 8 journeys (issue #13)

This section exists because the project's own premise is the thing most likely to be
wrong, and no amount of recall measurement tests it.

**Measured on the 5 labeled honeyslate commits** (`harness/accuracy.py`, current
main): selection picks a mean of **3.4 of 8 journeys**, so it avoids **57.5%** of
journey-runs. But the distribution is bimodal, not centred: **3 of 5 commits select
≤2 journeys** and **2 of 5 select ≥6** — one of them all 8, because a `Settings`
field change reaches everything. There is no "typical" saving to quote; a commit is
either narrow or nearly total.

**The null hypothesis:** at 8 journeys, `testgraph select` is close to
`codegraph_impact` plus a hand-written list, and 57.5% of a suite that takes minutes
is not worth a selector. If a full journey run is cheap, "run everything" is a
correct engineering answer and this repo is ceremony.

**What survives that hypothesis** — deliberately not the runtime saving:

1. **The target, not the time.** TDAD (arXiv:2603.17973v2) measured agents given TDD
   instructions *without* impact context regressing **worse than baseline** (9.94% vs
   6.08%). "Test your work" with no named target is actively harmful; the map supplies
   the target. That value does not scale with journey count — it is there at 8.
2. **The guards, not the list.** Most of this repo is now refusal machinery: the
   integrity spot-check that catches the corruption `codegraph sync` cannot repair,
   provenance that fails closed, the degrade-to-all-journeys paths, entry-drift
   against a live parse. Their value is preventing a *confident wrong answer*, which
   a "run everything" policy also prevents — but only if someone runs everything,
   which is exactly what does not happen under time pressure.
3. **The ranking.** When 8 of 8 are selected, `rank` and the `!` weak-edge flag still
   say which to check first and which not to trust. That is a different product from
   selection.

**Update — the second registry ran (#11) and the shape replicated.** signedintake:
mean 2.21 of 8 journeys, 72.3% of journey-runs avoided, **12 of 14 commits select <= 2
and 2 select all 8, with nothing in between**. Same bimodality, an independent
codebase, a different language, and better selectivity than honeyslate. So the shape
is how change lands in code, not a honeyslate quirk — and the "narrow or total"
pattern is what the guards and the ranking exist to serve.

**Update 2 — re-measured at 14 journeys (`harness/selectivity.py`, 2026-07-31).** The
numbers above are the retired 8-journey registry. At 14, per-commit indexes: mean
**2.64 of 14, 81.1% avoided**, 11 of 14 commits select <= 2, and **nothing selects all
14** — the ceiling is 11/14, with the histogram empty from 4 through 10. The gap in
the middle survived; "total" did not. Selectivity improved as the registry grew,
because the journeys added (a lifespan hook, a CLI script) sit off the shared-symbol
paths — which also means the effect should reverse for a registry grown *along* them.
The 20+ question below is still untested.

**What would falsify the whole thing:** if a second registry (#11) shows the same
bimodal shape at 20+ journeys — narrow commits stay narrow, shared-symbol commits
still collapse to everything — then the ceiling on selectivity is the codebase's
coupling, not the tool, and the honest move is to stop selling selection and ship the
map plus the guards. The results ledger (#10) is what would make that measurable
rather than arguable.

### Update 3 — the 20+ falsification ran, and it fired (2026-08-05)

The condition above was tested on two repos neither of which had a registry before, one
of them written by strangers. **It fired.** Selection rule and expected readings were
written to `~/.claude/plans/testgraph-20plus-journey-falsification.md` before the sweep,
because the prediction was already published and a hand-picked registry would prove
nothing.

**mealie** (`mealie-recipes/mealie`, an OUTSIDE repo — no authorship connection to
honeyslate or signedintake, which removes the same-author confound those two share).
23 drafted journeys, 40 commits, per-commit indexes:

| | value |
|---|---|
| mean selected | 1.15 / 23 (5.0%) |
| journey-runs avoided | 95.0% |
| histogram | **`{0: 38, 23: 2}`** |
| `recall_degraded` | 0 of 40 |

**There is no middle.** Not a gap with outliers on either side — literally two values,
nothing and everything. This is the "narrow or total" shape at 23 journeys, in code this
project has never seen, and it is the sharpest form of it measured so far.

**coriolis-local** (207 drafted journeys — full handler coverage, 60 commits):

| | all 60 commits | non-degraded (52) | **commits touching backend Python (25)** |
|---|---|---|---|
| mean selected | 46.88 / 207 | 22.25 / 207 | **95.00 / 207 (45.9%)** |
| journey-runs avoided | 77.4% | 89.3% | **54.1%** |
| ceiling | 207 / 207 | 189 / 207 (91%) | 207 / 207 |
| `<= 2` journeys | 36 of 60 | 36 of 52 | 5 of 25 |

Histogram over all 60: `{0:31, 1:5, 3:2, 12:4, 14:1, 25:3, 82:1, 183:1, 184:1, 185:1,
186:1, 189:1, 207:8}` — empty from 26 to 81 and from 83 to 182. The same bimodality,
with **11 of 25 backend-touching commits selecting >= 88% of the registry**.

**A methodology correction that applies to every number above this line.** The published
72.3% and 81.1% "journey-runs avoided" figures are means over *all* commits in the
window, including commits that touch no registered surface at all and therefore could
never select anything. On coriolis that difference is not cosmetic: 77.4% across all 60
commits versus **54.1%** across the 25 that touch backend Python. A commit that changes
only CI config is not evidence the selector is selective. The signedintake figures should
be read with the same discount until re-measured that way.

**A window-size correction to Update 2's reading.** At 30 commits coriolis looked like a
continuation of the trend — ceiling 82/207 (40%), nothing degraded. Extending the same
sweep to 60 found eight commits that degrade to all 207 and five more selecting 183–189.
The 30-commit result was a small-window artifact. Sweeps shorter than the repo's release
cadence do not see the shared-symbol commits, which is exactly the tail the question is
about.

**Coupling is not something a registry author can choose.** Before any sweep, the arm
construction measured coriolis's dependency structure: the shared core is **77 nodes**,
**174 of 207** handlers transitively reach **>= 90%** of it, and the floor across all 207
is **62 of 77**. There is no low-coupling 22-journey registry to build in that codebase —
the "isolated journeys" arm does not exist. That is the kill condition's mechanism stated
structurally rather than observed statistically.

**What survived, and it is the part TECHNICAL.md already argued for.** Of mealie's two
total-selection commits, one is genuine and canonical: a change to
`mealie/core/settings/settings.py` reaching all 23 journeys, the shared-config fan-out
this document has described since honeyslate. The other is a **single frontend locale
file** (`available-locales.ts`, one file, one seed) expanding to 8,721 impacted symbols
and all 23 journeys — and every one of them came back at **confidence 0.3 with
`verify_manually: true`**, the `HEURISTIC_CONFIDENCE` cap. The selector said "everything,
and trust none of it." That is B1's weak-edge flag doing exactly what it was built for,
on outside code, unprompted. By contrast coriolis's 82-journey selection from a two-file
CIDR/settings change came back at **confidence 0.9 across all 82, zero
`verify_manually`** — a genuine wide blast radius, correctly reported as one.

So: the selection claim does not survive at 20+ journeys, and the *ranking and
confidence* claim does. That is the split this document predicted under "What survives
that hypothesis" (points 2 and 3) and the evidence now points at it rather than at
selectivity.

Reproduce: `harness/couple.py` builds the arms, `harness/registries/*.json` are the
registries measured (all `approved: false` — machine-drafted measurement artifacts, never
product registries), and `harness/selectivity.py --bare ... --registry ...` runs the
sweep. `tests/test_couple.py` pins the one piece of new logic that could silently
invalidate the split: `footprint()` inverts `db.impacted_closure` exactly, checked
node-by-node against the real closure rather than by eye.

### Update 4 — trace-derived ground truth: the instrument works, the honeyslate run is blocked (2026-08-06)

Issue #12. Every recall number this project has published was scored against a
**static** oracle: five hand labels, or `harness/ast_oracle.py`, which is
independent of CodeGraph but still derived from source text. Both inherit static
analysis' blind spots — dynamic dispatch, `getattr`, decorator registries,
framework-driven entry. A trace has none of them, because it records what ran.

**The instrument** (`harness/tgtrace.py`, `harness/trace.py`,
`harness/ground_truth.py`) runs a target's own pytest suite under `sys.monitoring`
(PEP 669; `sys.setprofile` fallback below 3.12), recording every function entered
during each test *body* — not setup or teardown, because fixtures build the world
and everything they touch would land in every journey sharing a fixture. Tests map
to journeys through a hand-authored file, and the comparison is:

    traced_only = traced(J) − Dep(E)

where `Dep(E)` is `couple.footprint(entries)` — exactly the set of edits that would
cause testgraph to select J. A symbol in `traced_only` runs during J and cannot
select J. That is the silent-miss shape.

Three buckets, kept apart on purpose: `traced_only` (gated — a traversal gap),
`static_only` (reported, never gated — over-selection is the chosen direction, and
an uncovered branch produces these too, which is why this side cannot be a
precision score), and `unresolved` (traced symbols with no node at all — an
*indexing* gap, a different defect with a different fix).

**Demonstrated end to end on a controlled target.** `harness/fixtures/dyndemo` is
four modules where `routes.create` reaches `dyn.audit` only through
`getattr(mod, HOOK)`. Measured 2026-08-06:

```
1/1 journey(s) scored; 1 traced symbol(s) outside the static footprint
  J1  create a thing  ! SILENT-MISS SOURCE
      traced 5 symbol(s) -> 4 node(s); static footprint 7 (from 1 resolved entry symbol(s))
      traced_only 1   static_only 4   unresolved 0
        - audit (app/dyn.py)
```

The harness found the planted defect. That validates the instrument; it says
nothing about honeyslate.

**The honeyslate measurement did not run, and the reason is not a bug in this
code.** `backend/tests/conftest.py` declares `clean_db` as `autouse=True`, and it
opens `postgresql+psycopg://honeyslate@localhost:55433/honeyslate` before every
test. That port is **closed** on this machine (probed 2026-08-06), and Docker is
not installed under WSL, so `deploy/docker-compose.yml` cannot bring it up either.
`pytest --collect-only` finishes in 0.05s — collection imports fine — while a real
run blocks on the DB connect and was killed at 300s. The suite is not slow; it is
waiting for infrastructure that is not here.

This is the #8 decision arriving with its bill. testgraph deliberately does not own
an environment, so the trace harness inherits whatever the target needs to run, and
honeyslate needs a seeded Postgres. `harness/journey_tests_honeyslate.json` is
written and ready; the run needs a dev Postgres on :55433 and nothing else.

**The map is keyed on path suffixes, not on exact nodeids.** pytest nodeids are
relative to its *rootdir*, which for a target with no ini file falls back to the
invocation directory — so `--repo <r>/backend --tests tests` yields
`tests/test_auth.py::…` while `--repo <r> --tests backend/tests` yields
`backend/tests/test_auth.py::…` for the same test. Matching longest-suffix-first
makes the map independent of how the harness was invoked. Keying on exact
nodeids meant every test went unmapped under the other invocation form, every
journey reported `no_trace`, and the summary line read as a clean run.

**The map is coarse on purpose.** It labels at *file* level, never per test-nodeid:
a per-test label needs a reading of what each test asserts, which is the judgement
call #12 exists to replace, and a wrong per-test label is invisible in the result. A
file exercising several journeys is mapped to *all* of them, which inflates
`traced(J)` and therefore inflates `traced_only` — making the selector look worse.
Same argument as `ast_oracle.py`'s bare-name matching: an over-approximating oracle
makes the test harder to pass, never easier.

`tests/test_notifications.py` is left deliberately unmapped and is *reported* as
unmapped. A traced behaviour with no journey is a registry gap; quietly attaching
the digest mailer to J8 would hide it.

**Scope not delivered.** #12's full scope is traces *replacing* hand-labeled
journeys. This ships the measurement, not the replacement — and one hand-labeled
artifact survives by design, in its own visible file rather than as a heuristic
inside `ground_truth.py`.

### Update 5 — testgraph registers itself, and the ledger gets something to record (2026-08-06)

The results ledger shipped in #57 and held **zero rows**. Not a bug — an absence of
opportunity. `hooks/install.sh` installs only into repos with an approved registry, and
the only two were honeyslate (last pushed 2026-07-17) and signedintake (2026-07-19).
Meanwhile testgraph is the most actively pushed repo on this machine and was the one repo
the hook did not cover. `journeys/testgraph.json` closes that.

**`propose` correctly refused to write it.** `python3 -m testgraph.propose --repo .`
reports `found 0 route handler(s) -> 0 draft journey(s)` and names the reason from its own
blind-spot list: *CLI entry points and management commands*. testgraph has no decorator
routes and no Next.js pages. The registry is therefore hand-authored — one journey per CLI
surface (J1 hook, J2 select, J3 propose, J4 export, J5 record, J6 the measurement
harness), 19 entry nodes, all six resolving with no `unchecked_entries` and no approval
warning. A proposer that had invented six journeys from nothing would have been the
silent-confidence failure this codebase keeps designing against; it said "nothing here I
can see" instead.

**Selectivity, measured the corrected way from the start.** `harness/selectivity.py
--bare .../testgraph/.bare --registry journeys/testgraph.json -n 20 --branch main`, fresh
per-commit index throughout:

| | all 20 commits | **15 touching product code** |
|---|---|---|
| mean selected | 1.55 / 6 (25.8%) | **2.07 / 6 (34.4%)** |
| journey-runs avoided | 74.2% | **65.6%** |
| `<= 2` journeys | 17 of 20 | 12 of 15 |
| `recall_degraded` | 1 of 20 | 1 of 15 |

Histogram over all 20: `{0: 5, 1: 8, 2: 4, 3: 1, 6: 2}`. The all-commit column is
reported only because the numbers above this line still are; Update 3's methodology
correction says the 15-commit column is the honest one, so it is the one in bold.

**The zero-selections are exactly the non-product commits.** All five commits selecting
nothing (`cc51770e`, `62e07cb5`, `2f50ba94`, `cc23851c`, `e6833481`) touch no file that
`select._is_product` accepts, and every one of the fifteen that does touch product code
selected at least one journey.

**That is NOT "zero silent misses", and an earlier draft of this section said it was.**
Review of this PR falsified it. `testgraph/db.py` and `testgraph/registry.py` are
reachable from no journey at all: seeding every node in either file and running the full
impacted closure intersects the entry map in **zero** nodes. A commit rewriting the whole
of `db.py` — the graph traversal this tool *is* — answers `journeys to test: NONE` with
`status: OK` and `recall_degraded: false`. The window could not see it because **no commit
in it touches either file alone**, so the clean result was an artifact of co-changed files,
which is exactly the failure mode a 20-commit window is worst at detecting.

| file seeded whole | closure | journeys named | imported as |
|---|---|---|---|
| `testgraph/db.py` | 14 nodes (never leaves the file) | **NONE** | `db as dbmod` |
| `testgraph/registry.py` | 24 nodes (never leaves the file) | **NONE** | `registry as reg` |
| `testgraph/integrity.py` | 151 nodes | J2, J4, J6 | `integrity` |
| `testgraph/ledger.py` | 257 nodes | all six | `ledger` |

The cause is not the registry. **codegraph does not resolve calls through a module bound
under an alias.** `from . import ledger` then `ledger.append(...)` links; `from . import
db as dbmod` then `dbmod.connect(...)` does not — the local name no longer matches the
module name. Both forms are `module.attr()` calls in the same package, and the alias is
the only difference:

| module | bound as | `alias.attr()` call sites in source | cross-file inbound edges |
|---|---|---|---|
| `registry.py` | `reg` | **38** | **0** |
| `db.py` | `dbmod` | 18 | **0** |
| `select.py` | `sel` | 6 | 1 |
| `ledger.py` | `ledger` | 10 | **44** |
| `integrity.py` | `integrity` | 3 | **15** |

Thirty-eight call sites resolving to zero edges, against ten resolving to forty-four.
`select.py` shows the effect is not strictly all-or-nothing — one edge survives — but at
6 call sites it is the same collapse, and its journeys are covered because it is itself a
registered entry point rather than because the graph reaches it.

**This does not reach honeyslate's numbers.** Checked directly: honeyslate has 9 aliased
imports and every one aliases a *symbol* (`Session as DbSession`), never a module, so the
`alias.attr()` form never arises. The recall figures in this document are unaffected.

**Already known upstream, with a fix in flight.** colbymchenry/codegraph issue #899, and
open PR #1453, whose diagnosis matches the measurement above exactly: the submodule lookup
joins the import source with `imp.localName`, which under an alias names no module, and
`localName` coincides with `exportedName` only when the import is unaliased. Confirmed on
that PR with a five-file minimal repro — two modules identical apart from the alias, where
the unaliased one produces a `file -> file` `imports` edge and the aliased one produces
none. Nothing to do here but wait for it and re-measure; the registry declaration below
stands until then.
Adding these
files' symbols as journey `entries` would manufacture the right answer from a false claim
about what an entry is, so the registry declares the gap instead. Until the indexer links
aliased imports, a `NONE` following a `db.py` or `registry.py` change means **unknown**,
not none.

This is the sharpest available demonstration of the limitation this document already
states — that the selector's recall is bounded by the edges the indexer records — and it
was found in the repo running the instrument on itself, which is the one thing
self-reference is genuinely good for.

**A populated middle, and why it does not refute Update 3.** testgraph's histogram has
1, 2, and 3 all occupied — 13 of 20 commits — where mealie's was `{0: 38, 23: 2}` with
literally nothing between. That is *not* evidence against the bimodality finding, and
reading it that way would be the error. With six journeys the "middle" is only 1–5 wide,
so a registry this small cannot exhibit the shape either way: bimodality is a claim about
what happens at 20+ journeys, and six is not a test of it. Recorded here so the histogram
is not later mistaken for a counter-example.

**What this is not evidence for.** The instrument and the target are the same repo.
Selectivity survives that better than recall does — `harness/selectivity.py` checks each
commit into its own worktree, builds its own index, and never sees who wrote the registry
— but observed_recall from the ledger will be scored by testgraph, on testgraph, against
a registry authored while reading testgraph's source. Treat the ledger's testgraph rows
as a **liveness** test of the selection -> outcome join, not as an accuracy claim. The
accuracy claims in this document come from honeyslate's hand labels and from the outside
repos in Update 3, and nothing here changes them.

**Operational finding: `codegraph index <path>` silently indexes an ancestor.** When
`<path>` has no `.codegraph/codegraph.db` of its own, `resolveProjectPath`
(`src/bin/codegraph.ts`) discards the argument, walks up to the filesystem root, and
rebuilds the first initialized **ancestor** it finds — printing an ordinary `Done` and
never naming the project it actually indexed. **Use `codegraph init <path>` for a first
index, never `codegraph index <path>`**: `init` creates the index in the directory named,
`index` resolves an ancestor. Reported upstream as colbymchenry/codegraph#1524.

This is the mechanism behind the 279 MB stray `~/personal_projects/.codegraph` that had to
be removed before testgraph could be indexed at all — ~11,000 files across 55 unrelated
repos, which then answered every query from any un-indexed repo beneath that root. Both
`testgraph/main` and the working worktree are now indexed correctly (34 files, 798 nodes,
1,509 edges, ~0.5s).

**An earlier version of this paragraph gave the wrong cause, and the correction is the
point.** It claimed codegraph's root detection "wants a `.git` directory" and that the
bare-worktree layout — where a worktree's `.git` is a *file* — was therefore to blame.
That was inferred from the symptom (it happened in a worktree) and never checked against
the source. `resolveProjectPath` and `findNearestCodeGraphRoot` do not consult `.git` at
all; they look only for an initialized `.codegraph`, with no repo boundary to stop at.
Falsified by reproducing it with **no git repository anywhere**:

```
1. initialize ONLY the parent
   parent/.codegraph exists : yes
   child/.codegraph exists  : no
2. ask codegraph to index the CHILD, by explicit path
   ●  4 nodes, 2 edges in 363ms
   └  Done
3. child/.codegraph created : NO  <-- the request was silently ignored
   'codegraph status' from the child reports:
     Project: /tmp/.../reproindex/parent
```

The worktree layout is an *aggravating condition*, not the cause: sibling worktrees under
a shared parent are never initialized themselves, so the walk escapes the repo on the
first `index` in a fresh one. Any un-indexed subdirectory does it. The practical guidance
(`init`, not `index`) was right for the wrong reason, which is the failure mode this
document keeps naming everywhere else — a correct answer whose stated justification does
not survive being checked.

### Update 6 — the benchmark registry declared no blind spots, and had two (2026-08-06)

`journeys/honeyslate.json` carried a two-sentence note and declared no blind spots at all.
That is not the same as having none, and because the registry is `approved: true`, the
`UNAPPROVED REGISTRY` banner — whose entire job is to say *"a NONE may mean not-registered
rather than not-affected"* — never fired for it. honeyslate is the one repo whose numbers
this document quotes as **accuracy** rather than sizes, so an undeclared gap costs more
here than anywhere else.

Found with the same structural sweep that found testgraph's own blind spot (Update 5):
seed every node of each product file, run the impact closure, intersect with the entry
map. **17 of 38 honeyslate product files reached no journey.** Most were expected — 6
alembic migrations and **8** frontend files this document already excludes (the frontend count
includes `svelte.config.js` and `vite.config.js`, omitted from an earlier draft of this
tally). Two were not:

| file | why it is a real gap |
|---|---|
| `app/main.py` | `lifespan` calls `scheduler.start()`. Break it and the auto-scheduler never runs — yet no journey selected for a change to it. **A recall bug, not a registration preference.** |
| `app/routers/google.py` | a **live wired router** (`app.include_router(google.router)`) serving `/api/google/status` and `/api/google/selftest`, with no journey at all |

A third gap, found in review of this change rather than by the sweep: **`delete_task`**, a
live `@router.delete("/tasks/{task_id}")` handler that this document *already listed* at
line 504 as missed by the hand registry. The file-level sweep structurally could not see
it — `routers/tasks.py` is covered by J1–J5, so the file reaches journeys while that one
symbol does not. Seeding `delete_task` alone answered `NONE`. It joins J3, which costs no
new fan-out because that file is already reached.

Closed by extending the **entries of existing journeys**, deliberately not by adding
journeys: `lifespan` joins J8, the two Google diagnostics join J7, `delete_task` joins J3.
`create_app` was considered and **rejected** — measured, it produces a fan-out identical
to `lifespan`, so it buys nothing for selection while widening the `ast_oracle`.
`app/cli.py` stays uncovered and is now *declared*, in a structured `blind_spots` key
rather than only in prose.

**The cost of the J8 change, measured and accepted.** `impacted_closure` expands a file
node into every symbol it contains, so `file:app/main.py` enters the closure of every
router. Five files that previously did not name J8 now do — `routers/tasks.py`,
`routers/auth.py`, `auth_service.py`, `schemas.py`, `scheduling.py` — at confidence 0.9,
**above `LOW_CONFIDENCE`, so not flagged `verify_manually`**. An engineer editing only
`routers/auth.py` is now confidently told to check the auto-scheduler. That is a real
precision cost paid to close a real recall gap, and this project ranks recall first — but
it is a cost, not a free win, and it is recorded here because nothing in the harness
output would have surfaced it.

**Re-measured, because the registry changed.** `harness/accuracy.py` reads
`journeys/honeyslate.json` live, so any edit silently re-points every published number at
a registry that no longer exists — the exact defect commit `94e29a9` corrected for
signedintake. Rather than assert that four added entries were harmless, both registries
were run through the harness back to back:

| registry | entries | min recall | mean precision (non-empty oracles) |
|---|---|---|---|
| before | 16 | 1.00 | 0.68 |
| **after** | **20** | **1.00** | **0.68** |

S1 PASS either way — but **"precision unchanged" is masked, not tested**, and an earlier
draft of this section got that wrong. It said the five labeled commits "barely touch the
newly covered files", which is true and irrelevant. The real reason is stronger: **J8 was
already selected on every scored commit before the change.** The labeled set is therefore
structurally incapable of registering the five-file fan-out above, whatever files the new
entries cover. `accuracy.py` cannot see this cost, so its agreement is not evidence.

**The second harness was not re-run at first, which is the same defect this section cites
three lines above.** `harness/seed_regressions.py` also reads this registry live, for both
the selector and `ast_oracle.journey_oracle`, and it feeds the "20 sites … mean 3.33 of 8
journeys named" figures near line 350. Re-run, A/B at the same base:

| registry | min recall | mean worst rank | mean journeys named | verdict |
|---|---|---|---|---|
| before, base `3f46a54` | 1.00 | 6.00 | **8.00 / 8** | PASS |
| after, base `3f46a54` | 1.00 | 6.07 | **8.00 / 8** | PASS |
| **re-run 2026-09-09, extraction 26** | **1.00** | **2.64** | **8.00 / 8** | **PASS** |

The third row is not part of the registry A/B — it holds the registry fixed and
changes the EXTRACTOR, after the fork's #66 fix and the stale-index rebuild
(#85). Worth having beside the other two because it is the only line in this
table where worst rank moved by more than a rounding error, and it moved the
right way.

This change moves worst rank by 0.07 and nothing else. **But note what the A/B exposed
that has nothing to do with this change:** the published "3.33 of 8, worst rank 3.17" was
measured at base `1cd0385`, and the harness runs at whatever honeyslate's HEAD is now
(`3f46a54`). At the current base *both* registries select 8 of 8. The published figures
are stale because **the target repo moved**, not because the registry did — a second way
for a number to describe a world that no longer exists, and one that no registry
discipline would have caught. The run reports it as 3 `STALE EXCUSES`, adjudicated at a
different base.

**The shipped map was regenerated, and that was the finding that mattered most.**
`maps/honeyslate.md` is what the `testgraph-verify` skill reads — not a live index. Before
regeneration it had no section for `app/main.py` or `routers/google.py` at all and its
legend still read `J7 … entry: gcal_push`, so an agent editing `main.py` would have gotten
"unknown, escalate": the exact pre-fix behaviour, from a registry that had been fixed. The
first draft of this section claimed "verified after the edit" on the strength of `select`
against a live index, which does not exercise that path. Now 149 symbols across 23 files
(was 21), with both files present.

Verified after the edit: all 8 journeys resolve, 20 entry nodes, no `unchecked_entries`,
no approval warning, and `app/main.py -> [J8]`, `routers/google.py -> [J7]`,
`delete_task -> [J3]`, `app/cli.py -> NONE` (declared).

### Update 7 — the self-trace ran, and it found a real edge defect the alias blind spot doesn't explain (2026-08-13)

Issue #12, picking up where Update 4 stopped. honeyslate's Postgres is still
unreachable — port `:55433` closed, no Docker under WSL, nothing changed since
Update 4 — so this runs the cheaper target Update 4's comment proposed and
Update 5 made available: testgraph's own 251-test, stdlib-only `unittest` suite
against its own registry (`journeys/testgraph.json`, from #59). `pytest` (9.0.3,
already on this machine) collects and runs `unittest.TestCase` classes with no
code changes to the suite — `harness/trace.py --repo . --python python3 --tests
tests --root . --out traces/testgraph.json` traced all 251 tests, 127 distinct
symbols, in ~4s.

`harness/journey_tests_testgraph.json` is the new hand-authored map, one entry
per `tests/test_*.py` file against `journeys/testgraph.json`'s six journeys.
Mapped by checking which module each file exercises **unmocked**, not just
imports: `tests/test_hook.py` patches `hook.sel.select` and
`hook.reg.resolve_for_repo` on every path, so its trace stays inside `hook.py` +
`ledger.py` (J1 only); `tests/test_core.py` calls `select.select`,
`select._parse_unified_diff`, `export.build_map/main/render_markdown`, and
`registry.resolve_entries/unresolved` directly with nothing mocked, so it maps
to both J2 and J4. `tests/test_registries.py` and `tests/test_skill_contract.py`
stay unmapped, same reason honeyslate's `test_notifications.py` does — they pin
structure (registry JSON shape, a markdown skill contract), not a journey's
runtime entry path.

The self-reference caveat from `journeys/testgraph.json`'s own note applies
unchanged: this is not independent evidence the way honeyslate's or
signedintake's numbers would be, because the instrument and the target share a
repo.

```
6/6 journey(s) scored; 81 traced symbol(s) outside the static footprint
  18 traced test(s) map to no journey — tests/test_registries.py, tests/test_skill_contract.py
```

All six journeys report `! SILENT-MISS SOURCE`. Querying the 81 `traced_only`
node ids against `.codegraph/codegraph.db`, grouped by (journey, symbol) rather
than assumed from the file totals alone — an earlier draft of this section got
that grouping wrong and a review caught it before merge — splits them into
four causes:

**63 of 81 (`registry.py` 41, `db.py` 21, one `select.py` symbol) are the
blind spot Update 5 already declared** — `dbmod.resolve_symbol`,
`reg.resolve_for_repo`, `reg.repo_name`, `reg.journey_name`, and the rest, all
reached in reality through `from . import db as dbmod` / `from . import
registry as reg` then `dbmod.X()` / `reg.X()`. Update 5 found this by seeding
every node and running the static closure; the trace now confirms the same
gap by an independent method — real execution, joined against the same static
footprint. The one `select.py` symbol is the same pattern showing up a second
place: `testgraph/propose.py` does `from . import select as sel` then calls
`sel._is_test(...)` for real, and it is traced-only under J3 for exactly the
same reason `dbmod`/`reg` calls are — an aliased-module call the closure
doesn't follow.

**12 (`export.py` 5 under J2, `select.py` 5 + `integrity.py` 1 under J4,
`export.py` 1 under J3) are two distinct map-granularity artifacts, not a
defect.** `tests/test_core.py` is mapped to both J2 and J4, and it exercises
`select.py`/`export.py`/`integrity.py` directly and unmocked, so its full
traced set is charged against *both* journeys even though each journey's real
entries only reach half of it — the `export.py` calls are J4's territory,
`select.py`/`integrity.py` are J2's, and each shows up as `traced_only` noise
in the journey it doesn't belong to. Separately, `tests/test_propose.py:725`
calls `exp.render_markdown({}, {"journeys": {}}, meta)` directly as its own
unit test of an `export.py` edge case, unrelated to anything `propose.py`
itself does at runtime; mapped at file level to J3 (propose's journey), that
one call shows up as a J3 miss it has no real connection to. The methodology
note in Update 4 says this kind of inflation runs one direction only (makes
the selector look worse, never better); both mechanisms here are that
direction, showing up exactly where file-level mapping predicts it will.

**2 (`harness/plugin/tgtrace.py`, under J6) are the blind spot
`journeys/testgraph.json` already declares in its own note, point 3** — the
plugin is loaded by pytest via `-p tgtrace`, reached by the plugin loader
rather than any call edge, so no entry symbol registers it and it can never
be in a static footprint by construction.

**4 (`ledger.py`: `append` x2, `path`, `state_dir`) are new, and the root
cause is not aliasing.** `testgraph/record.py:99` calls `ledger.append(row)`
directly — no module-alias indirection, the same syntactic shape as
`ledger.path()` one line later, which resolves fine. Querying
`add_outcome`'s outgoing edges shows `known_journeys`, `resolve_commit`,
`outcome_row`, and `path` (`resolvedBy: "import"`) — **no edge to `append` at
all**. `testgraph/hook.py:44`'s `ledger.append(ledger.selection_row(record))`
is the same story from `log_invocation`: an edge to `selection_row`, none to
`append`. Querying `append`'s *incoming* edges the other direction shows why
the registry's own spot-check (`"append": {"min_caller_edges": 5}`) passed
anyway — it has 7 inbound edges, all `resolvedBy: "exact-match"`, from
`top_fanin_nodes`, `build_map`, `_merge_duplicate_hits`, `assign_ids`,
`_unscanned_product`, and `_parse_unified_diff` (`select.py`, twice) — six
functions with no relationship to `ledger.py` at all, each almost certainly
calling `.append(...)` on a plain local list. `append` and `path` sit on
adjacent lines calling the same imported module the same way; one resolves by
import, the other resolves not at all and instead collects false inbound edges
from unrelated stdlib list calls elsewhere in the repo. `path`, `state_dir`
join the miss only because they run as callees *inside* `ledger.append` at
trace time (`append -> state_dir`, `append -> path` are real static edges);
once the caller-side edge into `append` is gone, everything downstream of it is
unreachable from J1/J5 regardless.

**What this means for the selector, concretely:** a commit that breaks
`ledger.append` — the single write path both the pre-push hook (J1) and
`testgraph record` (J5) depend on to log anything at all — selects neither
journey. `min_caller_edges` spot-checks count edge *quantity*, not edge
*correctness*; this one passed while pointing at the wrong callers entirely,
which is a sharper failure than an unresolved entry, because nothing here would
have warned this document if the trace had not run.

**Not fixed here.** The `append`/false-inbound-edge defect lives in CodeGraph's
call resolver, not in this repo, and is a distinct root cause from the
already-documented module-alias gap — worth its own issue rather than folding
into #62's blind-spot list, which is about registry coverage, not indexer
correctness.

**Scope not delivered, same as Update 4.** #12's full scope — traces
*replacing* hand-labeled journeys — is still untouched. This is the second
measurement, not the replacement.

## From selection to verification (Phases 3–6)

`select` answers "which journeys could this diff break". Phases 3–6 answer the
next question — "did they break" — without letting a test run become the
confident green the selector was built to refuse. Command-level usage is in
USAGE.md; this section records the design and what each phase measured.

### Phase 3 — one result shape (`results.py`, PR #83)

A normalized per-test record every runner adapter produces, the `tg_{journey}`
tag convention, and a `runners:` spec in the registry
(`pytest -m '{marker_or}' --junitxml={out}`). Kept separate from any one
adapter so Phase 7+ runners (Playwright) emit the same rows.

### Phase 4 — the ledger gets an automatic writer (`pytest_adapter.py`)

Runs a suite once under `harness/plugin/tgtrace.py` and records which journeys
each test's *runtime trace* reached. Rows carry `edge_provenance: "trace"`;
human-written rows carry none.

**Attribution is against journey ENTRY symbols, not footprints** — the plan got
this wrong and the first run showed it. Intersecting a test's trace with a
journey's footprint (`Dep(E)`, everything the journey depends on) credited the
34 tests of `tests/test_record.py` to all six journeys, because every journey
depends on `ledger.py`. Coverage that says "everything" says nothing. Against
entry symbols — the same set `select` intersects (`registry.resolve_entries`),
so a journey means one thing in both directions — the same file covers J5 only.
A footprint answers "what could a change break"; an entry set answers "what did
this test run".

First measurement, 359 tests: `J1 20 · J2 20 · J3 12 · J4 26 · J5 10 · J7 17 ·
J8 11`, **J6 — no covering test**, 249 tests covering no journey. J6 (the
`harness/*` CLIs) genuinely has no automated coverage; it is recorded in the
registry, not papered over.

### Phase 5 — the graph on trial (`reconcile.py`, PR #84)

Two named defects, each with its own burden of proof:

| defect | meaning | evidence required |
|---|---|---|
| **STATIC MISS** | the journey's tests executed a symbol outside its static footprint | the run alone — a trace proves presence |
| **PHANTOM EDGE** | a `calls` edge no syntax in the caller can denote, never exercised | both witnesses — the source oracle proves absence of support, the trace proves it never ran |

Every phantom also reports which journeys depend on the callee *only* through
it — the output that is about the product rather than the index.

**The hermetic tests passed while the design was wrong.** The first live run
reported 16 phantoms; nine were the oracle's fault, both from treating a nested
`def` as not-a-symbol (inherited from `harness/ground_truth.py`, where dropping
`<locals>` is correct for seeds and wrong here). Only the live run found it.

**The second correction was bigger.** On testgraph's hook-synced index, the run
reported 6 confirmed phantom `ledger.append` edges, each hand-verified as a real
fabrication — and concluded the #66 extractor fix was not live. On a freshly
built index of the same commit: **0 phantoms, 91 static misses.** `codegraph
sync` re-extracts changed files only, so edges from a superseded extractor
survive a version upgrade indefinitely. #66 is fixed; the alias blind spot
(#62: `db.resolve_symbol` and `db.connect` have no inbound caller) is what the
91 misses are. That finding became the stale-edge check (#85/#86):
registries pin `codegraph_extraction_version`, and `integrity.check` warns —
naming `codegraph index`, never `sync` — when the index predates it.

**The third correction: the oracle was stricter than its own rule (#95, #96, #100).**
The module's rule is that the oracle refuses an edge only when no syntax in the
caller could denote the callee. In practice it refused the commonest real shapes,
and each refusal was a confident false accusation waiting for an untested branch.
- **Method callee:** any `x.<name>` reference now supports it, whatever the
  receiver is (a local, a parameter, `Svc.build()`, `A().run()`). This is the
  coarse rule `self.`/`cls.` already had.
- **Module-level function callee:** still strict, so the #66 shape
  (`rows.setdefault(k, []).append(v)` against `ledger.append`) still refuses.
- **Aliased imports** (`from .svc import append as ap; ap()`) resolve to the
  original name.
- **Sibling closures** (a nested def calling another nested def in the same
  enclosing function) count as support. testgraph's own run found this one:
  `close_block → note`, its only remaining oracle gap.
- **Traced `co_qualname`** (`A.run`, `outer.<locals>.git`) is matched against
  CodeGraph's `qualified_name` (`A::run`, `outer::git`). Before, it was matched
  by bare name, so `B.run` counted as run and became a proof-grade STATIC MISS.
  A symbol goes to `ambiguous_symbols` when there are several same-named nodes
  with no qualified match, or when one node's qualified name contradicts the
  trace (`B::run` for a traced `A.run`). Its candidates still count as present for
  the runtime witness, which must over-state presence: dropping them would turn
  oracle gaps into confirmed phantoms. They are left out of the static-miss count,
  where crediting a node that didn't run is a false proof.
- **`find()`** judges the union of every same-named def and ignores the indexed
  `start_line`. On a stale index the def on that line can be a different
  function, or a same-named method of another class.
- **`from . import x as y`** resolves too. The empty module means the package
  itself, as it already did without the alias.

On testgraph's own suite (535 tests traced): 55 static misses before and after.
Findings went from 2 (an oracle gap on `close_block → note` and a source-only
phantom on `harness/ast_oracle.py:_is_test`, a real
`from testgraph.select import _is_test as _sel_is_test` alias) to 0.

### Phase 6 — `verify`, and the gate that redesigned it (PRs #88, #89)

The plan was: select journeys, expand them to tests via Phase 4's stored trace
attribution, run those. The parent plan required a gate first — execute one
journey both ways and compare — **before** unit traces were trusted as ground
truth. `harness/unit_vs_journey.py` is that gate.

```
J2 (select)    base HEAD~2..~4   unit 40  real 33–34  shared = real   real_only 0
J1 (pre-push)  base HEAD~3       unit 14  real 40     shared 6        real_only 34
```

J2 passes: its tests call `select.select` unmocked. J1 fails decisively: the 34
symbols a real hook run reaches and no credited test does are the entire
selector, graph traversal, integrity guard and registry resolution —
`tests/test_hook.py` carries 15 `mock.patch` calls and stubs `sel.select` and
`reg.resolve_for_repo` on every real path. The inferred design would have taken
a diff to `db.py:impacted_closure`, selected J1, run 20 tests that never execute
it, and printed PASS. **Trace attribution's trustworthiness is a per-journey
property, not a property of the technique**, so it was withdrawn as the basis
for `verify`.

**Decided: declared markers, gated.** `testgraph.results.covers("J2")` marks a
test as exercising a journey end to end. It sets a plain `tg_journeys`
attribute and nothing else, because CI runs `python3 -m unittest discover` on a
stdlib-only checkout — `@pytest.mark` in a test module would break the runner
the suite actually uses. tgtrace reads the attribute *by name* (it never imports
this package, so it still runs against repos that have never heard of testgraph)
and turns it into a real `tg_J*` marker at collection. `verify` then builds
`-m 'tg_J1 or tg_J2'`; pytest does discovery, and no attribution map is stored,
so none can go stale.

A declaration is an assertion, checked at two levels:

1. **Every run, free.** A marked test's own trace must reach the claimed
   journey's entry symbols, or the claim is reported `unvalidated` and the
   journey is not credited.
2. **Periodically, `unit_vs_journey.py`.** Level 1 cannot catch a test that
   enters the journey and then mocks everything beneath it — J1's tests do enter
   `hook.run`. Stays a harness measurement: it needs a real index, CI has none.

Rows from validated marked tests carry `edge_provenance: "trace-journey"`.
Phase 4's bare `"trace"` stays as written — the ledger is append-only, and
retro-labelling rows with a distinction that did not exist would fabricate
provenance.

**A selected journey with no declared test is the headline and has its own
exit code:** 0 every selected journey ran and passed · 1 a journey failed · 2
refused (untrustworthy index) · 3 incomplete. Every exit returns the same
`--json` summary keys (#89: the refused and NONE paths used to omit `repo` and
`commit`, a `KeyError` for any consumer aggregating the quiet runs). Today,
testgraph declares J2, J3, J4, J5 and J8 (#92 added J5, driving `record.main()`
against a real two-commit git repo instead of a stubbed one); a full-registry
selection reports `NO JOURNEY-LEVEL TEST: J1, J6, J7` and exits 3 — the true
state of this repo, surfaced rather than rounded up to green.

**The gate itself had two bugs, both found by running it.** Its first run
printed `real 0` and "REAL-ONLY: none" — a clean bill over a null measurement,
because `TGTRACE_ROOT` pointed at the analysis target rather than the code being
imported; `render` now refuses to compare when the real half recorded nothing.
And `real_only` was padded by the instrument tracing itself (`_stop`, the
harness's `invoke` wrapper), now excluded via `TGTRACE_SKIP`, with anonymous
frames filtered from both halves so the filter cannot shift the comparison.

## Known Limitations

- **Scope:** three *approved* registries — honeyslate, signedintake, and
  testgraph itself. Only honeyslate carries hand-labeled journeys, so it remains
  the only source of a recall/precision number; signedintake and testgraph report
  sizes (`harness/selectivity.py`) rather than accuracy, and testgraph's is
  self-referential besides. `testgraph.propose`
  (issue #6) drafts one for any Python repo with decorator-style routes, but a
  draft is unreviewed by construction and says so on every run. Frontend files are
  *seeded* (issue #21), but no journey has a frontend entry point, so a frontend
  change is only visible where it reaches a backend entry.
- **The proposer reads Python decorators and Next.js conventions only.** A
  Django `urls.py`, a class-based view, Express/Fastify/tRPC, a pages-router
  `pages/api/*`, or any other framework yields no candidates. The run reports its
  blind spots, writes **nothing**, and exits 1 — an empty registry would be
  valid, approvable, and answer `NONE` for every change.
- **Precision on shared symbols:** a config/model edit fans out to most journeys
  by design (recall-first). Mean precision 0.68 on the labeled set; the low case
  is 0.38 (a `Settings` field change → all 8).
- **Registry completeness is manual:** a journey's entry set must include its
  wiring/lifecycle code, not just the leaf handler (the harness caught J8 missing
  `scheduler.start`). Missing entries cause silent under-selection.
- **Index integrity is the tool's soundness ceiling.** The guard mitigates but
  cannot fully verify a graph; a subtly wrong index yields wrong answers.
- **An index older than the change it is asked about is no longer trusted.**
  Seeds come from *line ranges*, so a changed file whose bytes differ from the
  indexed copy hands the diff's line numbers to whatever symbol used to occupy
  them — a neighbouring function, or nothing, and the answer stays confident
  while being narrower than the truth. `select` compares each changed file
  against `files.content_hash` and treats a mismatch as unmappable:
  `recall_degraded: true`, every journey listed, the file named. Detected by
  content hash, **not mtime** — `git checkout` rewrites mtimes without changing
  a byte, and `codegraph sync` leaves `indexed_at` alone when content is
  unchanged (it reports "Already up to date"), so an mtime rule fires on every
  branch switch and then never clears. The hash is what the indexer compares.
  The pre-push hook runs `codegraph sync` first so this stays the exceptional
  path rather than every push.
- **Deleted files absent from the index cannot be bounded.** A file deleted in
  `head` is normally gone from an index built at `head`, so its former
  dependents are unknowable. testgraph degrades to listing every journey with
  `recall_degraded: true` rather than answering narrowly — correct, but useless
  for selectivity on such commits. A base-time index (as the harness builds)
  resolves them properly.
- **Precision is 0.68 with non-Python selection on, down from 0.84.** Widening
  past `.py` (issue #21) added J8 as a false positive on two labeled commits,
  both via frontend files. Recall stays 1.00. Crucially the additions arrive at
  `confidence 0.5, verify_manually: true` while the genuine journeys are 1.0 —
  B1's flag firing on real data for the first time, exactly as predicted when it
  shipped. The labeled oracles were authored under a Python-only selector and may
  need re-labelling before 0.68 is read as a regression.
- **`verify` is pytest-only, and only as good as its declarations.** Three of
  testgraph's eight journeys (J1, J6, J7) have no `covers()` test, so any
  diff selecting them exits 3. Level-1 validation catches a marker that never
  enters its journey; only a periodic `unit_vs_journey.py` run catches one that
  enters and then mocks everything beneath it, and that needs a real index.
- **Attribution and reconciliation match paths differently.**
  `pytest_adapter` resolves traced frames with a bare suffix match; `reconcile`
  uses `path_matches` with a path-component boundary. Left alone on purpose —
  changing it moves Phase 4's measured numbers — and recorded in
  `reconcile.path_matches`'s docstring.
