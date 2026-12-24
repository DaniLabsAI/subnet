# AI pull request review

Every pull request in DaniLabsAI gets an advisory review from our own GLM inference, using spare capacity only. It never approves, never requests changes and never blocks a merge.

## How it works

1. A PR is opened, pushed to, reopened or marked ready. Drafts, fork PRs, bot PRs and PRs labelled `skip-ai-review` are skipped.
2. The job builds one shared context: PR title and description, repository rules (`AGENTS.md`, `CLAUDE.md`, `REVIEW.md`, `.github/ai-review.md` from the base branch, in the root and in parent folders of changed files), and the diff with whole changed functions and new-file line numbers. Lock files, minified and binary files are left out; add more globs in `.github/ai-review-ignore`.
3. **Stage 1, five independent reviewers** go to the DaniLabs Batch API as one job:

   | Reviewer | Sees | Looks for |
   |---|---|---|
   | `bugs-diff` | diff only | obvious bugs in changed lines |
   | `bugs-context` | diff + full changed files | logic, error handling, concurrency, cleanup |
   | `security` | diff + full changed files | exploitable vulnerabilities this PR adds |
   | `compat` | diff + full changed files | mixed-version, deploy-order and rollback breakage |
   | `rules` | diff + rules files | violations of a quoted repository rule (only when a rules file exists) |

4. Findings below `medium` severity or 0.7 confidence are dropped, near-duplicates are merged, and at most 12 go on.
5. **Stage 2, one verifier per finding** re-checks it against the full file and answers "valid" or "invalid" first. Only `valid` with confidence 0.8 or more survives.
6. One GitHub review (event `COMMENT`) is posted: inline comments on diff lines, at most 8. A finding already posted on an earlier push is not posted again, and a re-review with nothing new posts nothing.

All prompts are in [`prompts/`](prompts). Each repository has its own copy of this folder so prompts can be tailored per repository; the reviewer runs from the base branch, so prompt changes take effect after merge. Every reviewer shares the same system and context messages, so the Batch queue can reuse the prefix cache across reviewers and the verifiers.

## Why this design

It follows what the published, production-tested reviewers do:

- **Several narrow reviewers, then an independent validation pass, high signal only.** This is the structure of Anthropic's open-source Claude Code `code-review` plugin (two rules agents, two bug agents, a validator per issue, an explicit false-positive list). ByteDance's BitsAI-CR found a separate filter stage was what raised precision to about 75% in production; fine-tuning alone did not.
- **Precision over recall.** Developers ignore noisy reviewers (BitsAI-CR, Greptile, OpenAI's guidance). Hence the "never report" list, the severity floor, confidence thresholds and the comment cap.
- **Security reviewer adapted from Anthropic's `claude-code-security-review`**: only newly introduced issues, at least 80% sure of exploitability, DoS and rate-limiting excluded, with DaniLabs' own trust boundaries (customers, miners, chain).
- **Small, scoped repository rules.** OpenAI's Codex review guidance: put rules in `AGENTS.md`, state the invariant and the safe alternative, keep them few, and delete rules that only make noise.
- **A DaniLabs-specific `compat` reviewer**, because our costliest incidents came from version skew between control, gateway and miners and from rollback paths.

## Model

`zai-org/GLM-5.3-Flash`, the text model our fleet serves: 320B total / 18B active MoE, 1M context, and vendor-reported coding scores close to frontier models (Terminal-Bench 2.1 84.3, DeepSWE 63.4). Settings: `reasoning_effort: high` (Z.ai suggests comparing high with max on your own tasks and keeping high when quality holds; high also frees the GPUs sooner), vendor default temperature, 24k output tokens for reviewers and 8k for verifiers.

## Spare capacity only

- Requests use the **Batch lane**. The gateway admits Batch work only while direct (interactive) customer requests are not waiting, keeps two sequences and 64k KV tokens reserved for them, and holds Batch back when KV cache is above 90% or the engine queue is long.
- The review account is configured as a **background owner** in the control service (`background_owners`, from the `service` PR "background tier"): its items are dispatched only after every other customer's runnable Batch item, and at most `background_max_inflight` (default 1) run at once. A background owner can't be a GLM failover owner, so reviews never go to OpenRouter.
- The job waits up to 40 minutes for capacity. If none frees up, it cancels its Batch job and exits quietly; re-run the job to try again (the same commit reuses the same idempotency key).

## Setup

1. Control service: deploy the background tier, create a customer account for PR review (no billing, not in GLM failover `owners`), add its owner id to `background_owners` in the managed inference config, and create an API key.
2. GitHub: store the key as the `DANI_REVIEW_API_KEY` secret in this repository. The workflow skips quietly until it exists.

## Copies in other repositories

service, miner-kit, platform and subnet each carry `.github/ai-review/` and `.github/workflows/ai-review.yml`. `review.py` and `test_review.py` should stay identical across them; prompts may differ per repository on purpose.

## Tuning

Settings are environment variables in `.github/workflows/ai-review.yml` and `review.py` (`AI_REVIEW_*`: reviewers, wait time, budgets, thresholds). Run the tests with `python3 -m unittest discover -s .github/ai-review -p 'test_*.py'`.
