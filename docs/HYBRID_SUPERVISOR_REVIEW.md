# Independent review of Claude's original hybrid proposal

Reviewer: Codex, 2026-12-08. Reviewed baseline: `38ce7b6` plus the two untracked proposal files.
This reviews Claude's design, **not approval of the subsequent Codex implementation**. The implementation
requires Claude's independent audit. No production-readiness certification is given.

## Scope and evidence

Inspected tracked/untracked inventory, both proposal documents, Python engine/models/config/state/budget,
worker adapters and environment/WSL boundaries, supervisor factory and dormant Fable adapter, validation,
trusted harness/broker, git/process/lease/registry controls, tests, examples and documentation/audit history.
The original tracked modifications reported by git had no differences under `git diff --ignore-space-at-eol`:
they were line-ending changes, not a separate feature implementation. Preserved unrelated files.
Ignored local profile selects native Windows Claude, WSL Codex and WSL validation; it contains runtime
configuration. Ignored demo/state artifacts were inventoried as prior runtime artifacts, not trusted evidence
of present correctness. No existing project state or credentials were changed. The later test runner's
mis-translated Linux path artifact was moved into `.dev-artifacts`.

The prior audit's JSON says `approved=false`, even though AUDIT.md calls its two remaining medium findings
non-blocking. Do not replace that audit verdict with the prose classification.

## Findings on the original proposal

| ID | Severity | Evidence / problem | Required resolution |
|---|---|---|---|
| H1 | high | Proposal §3.2 says a notional-cost tripwire bounds paid overage damage. CLI cost is an estimate, not an authoritative billing-mode receipt; a request can already spend before any tripwire. | Remove the guarantee. Fail closed without fresh owner attestation that credit consumption/overage and auto-reload are disabled. If an account cannot disable credit consumption, do not run it. Never create attestations on the owner's behalf. |
| H2 | high | `workers/codex.py:parse_login_status` accepted any text containing “logged in” unless it also contained “api key”. Factory could construct the live Fable transport by configuration. | Positive ChatGPT method allowlist, explicit CLI auth/provider restriction, reject paid transport in config AND factory AND engine (including mutated configs). |
| H3 | high | `workers/claude_code.py:build_argv` had permission modes/tool lists but no explicit outside-directory read boundary. Native CLI process runs as the user; `IntegrityMonitor` detects writes, not reads, and excludes SQLite DBs. Worktrees are not OS isolation. | Explicit read/write boundary settings, minimum supported CLI version, restricted tools and trusted test runner; no tools for Claude supervision. Preserve Codex outer namespace. A real canary probe is an activation prerequisite, not something a unit test proves. |
| H4 | high | Proposed completed-only supervisor table cannot distinguish never-called from dispatched-but-unacknowledged. Counting only returned worker usage also omits uncertain supervisor calls. | Durable pre-dispatch record and run count; atomic result/usage settlement; no automatic replay of an uncertain call; human retry approval bound to the specific dispatch. |
| H5 | high | Proposal accepts disagreements through existing approval policy, which permits `auto`; no content binding was specified. | Force human/deny for disagreement and uncertain retry regardless of `auto`. Bind approval to exact plan, challenge, integration SHA and semantic config. Retain inspectable candidate. |
| H6 | medium | `_validate_plan` did not detect cycles or cap task attempts against engine settings. `_schedule` had no project repair cap. Repair validation was weaker than initial validation. | Engine caps, cycle/dependency validation for both initial and repair batches, validate whole batch before writing. |
| H7 | medium | `Plan.hidden_files` maps/default properties are not portable strict CLI schemas; no independent plan critique exists at baseline. | Array-of-file wire schema, all fields required, closed objects, conversion with duplicate-path rejection, schema-valid challenge required. Live schema acceptance remains unverified until safe smoke. |
| H8 | medium | A planner's hidden tests and later implementation share model/vendor biases. Selectively showing test contents to a challenger is not independent test authorship. | Critique every hidden test, fresh ephemeral sessions, omit hidden source from implementation prompts, retain trusted validation and independent code review. Explicitly retain correlated-model risk. |
| H9 | medium | A quota “probe” is inference, consumes allowance and can spend on overage; resume could invalidate completed work when an attestation changes. | No inference probe or timer retries. Refresh auth only, resume the actual incomplete operation on explicit resume. Exclude attestation timestamps from semantic checkpoint bindings. |
| D1 | medium | Existing `worktree.run_bounded` loses sink/thread exceptions; `tar_from_git` can return an incomplete archive after ENOSPC. Reproduced by injected sink exception. | Propagate capture errors, kill producer and let existing archive failure cleanup remove partial output. Regression required. |
| D2 | medium | Existing POSIX git runner uses process groups, not cgroups. `setsid()` descendants can escape; bounded joins can add ~20 s beyond timeout. Prior raw audit reproduces it. | Remains open, outside hybrid scheduling. Hostile git aliases/hooks are not a supported POSIX trust boundary. Do not claim Windows taskkill alone proves detached-descendant containment. |

Disposition: **the original proposal is not accepted as written**. The revised design resolves H1–H9 at the
architecture level through explicit fail-closed preconditions and narrower claims. Implementation may proceed
on a development branch using fake workers. Activation still requires independent implementation audit and
runtime evidence; this is not an architectural or operational production approval.

## Answers to the original review questions

1. Most reuse claims are correct. `MockSupervisor` is not independently an acceptance authority: its final-attempt
medium-issue relaxation is still constrained by `_enforce_invariants`, which requires actual reviewer approval.
The existing registry, lease, sandbox harness and review checkpoint bindings should remain.
2. Positive OAuth login is insufficient to guarantee zero spend. No live inference was used to check billing.
The factory must refuse paid transports; environment allowlisting cannot establish account billing settings.
3. Distinct workers do not mean independent underlying knowledge. No third arbiter exists. Human disagreement
approval accepts a plan only, never a task implementation, security violation, or promotion.
4. The engine needs a repair cap and bounded attempts; the hybrid protocol needs bounded draft/challenge cycles
and durable dispatch counts. Agents must never gain delegation or approval tools.
5. Completed calls can be reused only with a matching semantic binding. Exactly-once provider execution across
process death is impossible without a provider idempotency contract; retain uncertainty and require human retry.
Completed task checkpoints remain; incomplete implementation work needs preservation before reset.
6. Without a live run, code inspection proves the old Claude adapter did not enforce an explicit read boundary;
it does **not** prove whether this installed CLI would permit a specific Read call. No credentials or state DB
were exposed to a live model for testing. Supported boundary settings/version checks address the design gap;
a fresh canary test is still required before activation. Codex retains its own login/history directory exposure.
7. Drop the misleading spend tripwire and no-op inference probe. Keep the changes local to the existing engine,
state and adapters; no services, brokers, paid APIs, extra agent framework or scheduled task is needed.
8. Strict schemas can be structurally validated offline. That does not establish acceptance by installed CLI
versions; both providers' real schema probes remain gated.
9. §13: Claude outside-read behavior is not empirically established; paid Codex credits are documented; no
supported authoritative per-request included-vs-credit billing proof was established for either CLI; strict
schema live acceptance is unverified; the revised hybrid path does not construct a live API transport.

## Official sources checked 2026-12-08

- [OpenAI pricing](https://learn.chatgpt.com/docs/pricing): included allowance can be extended with credits or
usage-based billing; API-key billing is separate. An existing credit balance can continue usage after limits.
- [OpenAI configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference):
`forced_login_method` restricts authentication method. It is not a subscription-overage kill switch.
- [Claude usage credits](https://support.claude.com/en/articles/12429409-manage-usage-credits-for-paid-claude-plans):
credits apply to Claude Code; disabling credit use limits access to included plan usage; disabling only
reloading does not disable consumption of an existing balance.
- [Claude permissions](https://code.claude.com/docs/en/permissions) and
[settings reference](https://code.claude.com/docs/en/settings-reference): explicit outside-working-directory
file boundaries exist; writes require v2.1.314+. They are file-tool controls, not an OS sandbox for arbitrary shell.

No source establishes a zero-spend guarantee solely from `total_cost_usd`, login status, or token counts.
