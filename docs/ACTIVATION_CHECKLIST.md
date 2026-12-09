# Hybrid supervisor activation checklist (owner actions)

Everything an agent could do without live model calls or account access is done; see the end of this file.
The steps below need your accounts, your judgement or your approval. Do them in order.

## 1. Turn off paid continuation on both accounts (F4)

**Claude (claude.ai)**
1. Open Settings → Usage.
2. Switch the **Usage credits** toggle **off**. Per Anthropic's help article, this limits Claude and Claude Code to
   your plan's included usage. Turning off auto-reload alone is **not** enough, because an existing balance would
   still be spent.
3. Make sure **auto-reload is off**. Any remaining credit balance stays on the account; it is not used
   while the toggle is off.

**Codex (ChatGPT Plus)**
1. Open the ChatGPT settings page where your plan shows Codex usage and credits.
2. Turn **auto-reload off**, and turn off any option that lets Codex continue on credits or usage-based billing
   after the plan limit.
3. If the page offers no way to stop an existing credit balance being consumed, the balance must be **$0**.
   Otherwise **do not attest** (the orchestrator then refuses to run Codex).

## 2. Record the attestations

Only after step 1. In `C:\Users\bossb\quant-research\.orch\config.toml`, uncomment and set both lines to the
current time with your UTC offset. They are valid for 24 hours.

```toml
[zero_spend]
claude_overage_disabled_at = "2026-12-08T20:00:00+02:00"
codex_overage_disabled_at  = "2026-12-08T20:00:00+02:00"
```

The file is a protected control. Once the project has a state folder, every edit requires
`py -m orchestrator trust-controls --repo C:\Users\bossb\quant-research` (deferred item F6).

## 3. Log Codex into its dedicated home (F3)

Orchestrated Codex runs now use `/home/boss1000/.codex-orch`. Your interactive `~/.codex`, with its session
history, is never mounted into a run. It needs its own ChatGPT login, done once by you:

```powershell
wsl -d Ubuntu -u boss1000 -- env CODEX_HOME=/home/boss1000/.codex-orch /home/boss1000/.local/bin/codex login --device-auth -c forced_login_method=chatgpt
```

Sign in with your ChatGPT account, **not** an API key. Check it:

```powershell
wsl -d Ubuntu -u boss1000 -- env CODEX_HOME=/home/boss1000/.codex-orch /home/boss1000/.local/bin/codex login status
```

Expected: `Logged in using ChatGPT`.

## 4. Codex review of Claude's changes (no live orchestrator run)

In your Codex session, have Codex follow `docs/hybrid_fix_review_prompt.md` (F1 fix, F3 enforcement, canary
script). It is read-only and saves `docs/audit-codex-hybrid-f1-fix.json`. Proceed if it reports no critical or
high finding.

## 5. Approve and run the F2 canary (3 subscription calls)

```powershell
cd C:\Users\bossb\agent-orchestrator
py examples\canary_f2.py --config C:\Users\bossb\quant-research\.orch\config.toml            # preflight only
py examples\canary_f2.py --config C:\Users\bossb\quant-research\.orch\config.toml --i-approve-live-calls
```

The canary first runs a deterministic Codex namespace probe, with no model involved. It then makes three
subscription calls: a Claude implement run whose own tool events must show each restricted Read being denied, a
Claude planning call and a Codex challenge call. Result: `docs/canary-f2-result.json`. It is redacted and the
temporary files are always deleted.

- `PASS` resolves F2.
- `INCONCLUSIVE` is not a pass. For example, Claude may decline to attempt the reads; inspect the report and
  decide whether to re-run.
- `FAIL` (schema) or `FAIL_SECURITY` means no hybrid run.

## 6. Final approval

With steps 1 to 5 passed: approve merging `dev/hybrid-supervisor-codex-20261208` into `main`. The first
milestone objective can then start on quant-research with the $1 budget field irrelevant (no API spend) and the
supervisor-call / worker-run caps as limits.

## Already done (no owner action)

- F1 fix + regression tests; F3 enforced in the engine (real Codex refused without a dedicated home) and
  `local.toml` points to `/home/boss1000/.codex-orch` (created, mode 700). Live namespace probe: interactive
  `~/.codex` invisible, dedicated home writable.
- quant-research config: `kind = "hybrid"`, Fable disabled, attestation lines left blank for you.
- Canary preflight run: fails closed as intended (attestations missing, Codex home not logged in). No model calls.
- No API-key or base-URL variables in the process, user or machine environment.
