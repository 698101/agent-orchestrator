# Commit hash map

Before publication the history was rewritten once to remove a personal e-mail address and private billing details.
Audit reports and older documents cite the original hashes. Commit order, dates and messages are unchanged.
The only files that differ are `docs/ACTIVATION_CHECKLIST.md` and `docs/SECURITY_FREEZE_HANDOVER.md` (two wording changes).

| Original | Published | Subject |
|---|---|---|
| `1bbbc9d` | `c49a48c` | Multi-agent orchestration framework: supervisor interface, Codex/Claude Code workers, state, review loops, budget and security controls |
| `d1624ff` | `4ffd59f` | Add WSL runtime for the Codex worker (distro/user selection, path translation, worktree git env, env isolation, Linux-side process control) |
| `5b2e9f0` | `4b3038d` | Add independent audit script and WSL documentation |
| `a9612c7` | `d386763` | Fix findings from independent Codex audit of 5b2e9f0 |
| `1b41a2c` | `a0fb5cb` | Record Codex re-audit of a9612c7 (not approved; 13 findings, fixes pending) |
| `94be992` | `d78525a` | Fix regression and high findings from Codex re-audit of a9612c7 |
| `0be149a` | `ff2a014` | Record third Codex audit of 94be992 (not approved; 11 findings, fixes pending) |
| `b265e86` | `fdc156a` | Fix high findings and WSL kill bug from third Codex audit of 94be992 |
| `b95e0a0` | `466123f` | Record fourth Codex audit of b265e86 (not approved; 9 findings, fixes pending) |
| `ce1adad` | `922ffd2` | Fix process-cleanup, recovery and medium findings from fourth Codex audit of b265e86 |
| `dcccc9e` | `4e2996a` | Remove stray crash dump; record fifth Codex audit of ce1adad (not approved; 9 findings) |
| `47b1397` | `433388e` | Fix contained findings from fifth Codex audit of ce1adad |
| `8be096a` | `33227d3` | Record sixth Codex audit of 47b1397 (not approved; 6 findings) |
| `850fd59` | `56443cd` | Add sandbox milestone plan (bwrap + systemd user scope in WSL; trusted two-sandbox acceptance harness) |
| `b1e76f2` | `f9d54e9` | Release candidate: isolated execution, trusted acceptance harness, global process registry |
| `ebc97e6` | `89afc83` | Audit script: LF checkout so the auditor's Linux git sees a clean tree |
| `0da7bf3` | `c662abf` | Release candidate 2: durable supervisor spend accounting (V8) and Codex exposure controls |
| `d2b9061` | `66c63f6` | Fix final-audit findings A1-A10 (3 high, 7 medium) from Codex audit of 0da7bf3 |
| `d47a561` | `4b02ec1` | Fix B1/B2 from targeted verification of d2b9061 |
| `9d0f439` | `0525178` | Fix C1-C4 from narrow verification of d47a561 (bounded git/archive runner) |
| `38ce7b6` | `6ae1b74` | Release: record final narrow verification (no critical/high) and test results; docs only |
| `18abdb5` | `66f8c5f` | Snapshot: Codex hybrid-supervisor work-in-progress for independent audit |
| `7eebb15` | `1b82dee` | Audit fix F1: failed/unusable supervisor output is never cached; retry is human-gated |
| `e50111a` | `b8ef2ab` | Readiness: F3 dedicated CODEX_HOME enforced; fail-closed F2 canary; activation checklist |
| `f6ed981` | `c1b9275` | Docs: milestone-1 plan split into 1a/1b; sandbox scientific-Python prerequisite |
| `f8175cf` | `7d33aab` | Sandbox blocker fix: read-only /etc/alternatives so numpy/scipy load; freeze milestone 1 spec |
| `19f23c4` | `2217054` | Fix Codex audit of f8175cf: F3-1, F2-1..F2-4, F1-1, MOUNT-1 |
| `349ef1e` | `fb5936d` | Root-cause fixes for Codex audit of 19f23c4 (F2-1, F3-1a, F3-1b, F1-1, F2-4a, F2-4b) |
| `850b46c` | `80b68d9` | Freeze orchestrator: record Codex audit 3 (not approved) and security handover |
| `ffd2a9c` | `84a9cb0` | Docs: onboarding, contribution rules and ignore list for publication; no code change |
| `fd3dd71` | `acdd78a` | Docs: project status, onboarding and contribution rules; no code change |
