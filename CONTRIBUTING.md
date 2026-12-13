# Contributing

**This repository is frozen.** The last independent audit was not approved, and code changes are paused until the owner
lifts the freeze. Until then, only documentation fixes, questions and security reports are welcome. Active development
is in [`quant-research`](https://github.com/698101/quant-research).

Do not activate the hybrid supervisor, run `examples/canary_f2.py --i-approve-live-calls`, use the orchestrator on
another project or enable paid API use.

## Avoiding duplicate work

Check open issues and pull requests, then `docs/SECURITY_FREEZE_HANDOVER.md`, which lists the open findings and their
fix directions. Open an issue that names the files and behaviour you want to change, and wait for an answer before you
start. Two people should not edit `orchestrator/engine.py` or the same worker adapter at the same time.

## Branches and pull requests

- One topic per branch: `feature/<topic>`, `fix/<finding-id>-<topic>` or `docs/<topic>`.
- Hybrid-supervisor changes branch from, and target, `dev/hybrid-supervisor-codex-20261208`.
- Never push directly to `main` or `dev/*`, and never force-push a shared branch.
- State what changed and why, findings affected, tests added, commands run and their result, remaining limitations and AI
  tools used.

## Review and tests

- Someone who did not write the change reviews it. An author, human or AI, never approves their own work.
- Anything that affects financial results (budget and cost accounting here, all calculations in `quant-research`) needs
  a reviewer who recomputes the numbers independently.
- Every fix starts with a regression test that fails on the old code. Reproduce the exploit first, then show it fails.
- Security changes need adversarial tests that check effects from outside the sandbox.
- Run the full suite (`py -m pytest -q`, about 18 minutes, at least 3 GB of free memory) and report skipped tests.
- Never weaken or delete a test to make a change pass. Audit reports are never edited.

## Promotion

A development branch reaches `main` only with a passing suite, an independent audit without open critical or high
findings, and the owner's explicit approval. Publishing or testing a branch is not an approval.

## Never commit

Credentials, tokens, `.env` files, `local.toml`, `.orch/` state, billing records, CLI session data, personal information
or market data. If something slips in, tell the owner at once and revoke the credential. Deleting the file in a later
commit does not remove it from history.

Commits publish your Git e-mail address. Use GitHub's private address if you do not want that (GitHub Settings, Emails).
