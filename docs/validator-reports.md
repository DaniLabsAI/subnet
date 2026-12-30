# Validator reports and scoring

The validator evaluates miners using signed performance reports for finalized
Finney SN2 epochs. Each report includes its ID, content digest, and epoch
boundaries. Compare results from the same report ID and digest.

## Platform commitment windows

The worker previews one epoch. For platform commit/reveal, the signer combines
all contiguous finalized reports after the last revealed report through the
latest completed epoch. It checks eligibility per epoch against current fleet
approval and finalized registrations, sums availability and output separately,
then normalizes once. Each output token for the assigned text model counts
once. Each second of verified video delivered by the same registration counts
as 500 units across all video models, even after a model switch.

A fresh signer starts with the latest verified report. An existing pending
commitment keeps its original row. Retries use the saved row and report hashes.
Only a finalized reveal or verified recovery advances the saved boundary.
Expired commitments leave the interval open. Missing reports or historical
chain data defer new commitments until verification succeeds. If Finney has
pruned an epoch boundary or timestamp, the validator can read the missing
value at the same block hash from the genesis-checked archive. It rejects
conflicting evidence. Registration checks and submissions stay on the primary RPC.

## Reports

- [Latest finalized report](https://api.danilabs.ai/v1/validator/reports/latest)
- [Previous finalized report](https://api.danilabs.ai/v1/validator/reports/latest?offset=1)
- [Report verification key](https://api.danilabs.ai/v1/validator/key)

To fetch a report by ID, append the ID to
`https://api.danilabs.ai/v1/validator/reports/`. Report contents are immutable
after publication. Each report includes its measurement version so validators
can interpret historical data under the corresponding scoring rules.

## Verification

The worker verifies the sr25519 signature over the exact response bytes using
the public key pinned in its report configuration. The HTTP headers are
`X-Dani-Report-Signature` and `X-Dani-Report-Key-ID`.

The worker checks epoch boundaries and miner registrations against finalized
Finney state. It rejects reports with invalid signatures, mismatched network
or epoch metadata, duplicate miner identities, and inconsistent measurements.
It rechecks miner registrations as the chain advances so a reassigned UID
cannot inherit a prior miner's results. A platform report can contain successive
registrations for one UID. Only the hotkey and registration block matching the
finalized head can earn. A repeated hotkey or repeated UID and registration
block within one report still invalidates it.

## Performance scoring

| Component | Weight | Normalized factor |
| --- | ---: | --- |
| Decode throughput | 50% | TPS / (TPS + target TPS) |
| Time to first token | 35% | Target TTFT / (target TTFT + measured TTFT) |
| Completion reliability | 10% | Successful completions / (successful completions + failures) |
| Gateway-to-miner latency | 5% | 250 ms / (250 ms + measured round-trip time) |

Completion reliability also multiplies the weighted sum. Client cancellations
are excluded from the reliability denominator. A successful response without
valid decode timing counts toward reliability and stays outside throughput
cohorts. Missing round-trip measurements contribute zero to that component.

Miners are compared within the same model and input/output-length cohort.
Model budgets are allocated across workload cohorts by observed output volume.
Scores determine shares within each cohort. The resulting weight vector uses
deterministic largest-remainder rounding. A window with no eligible
measurements produces an empty vector.

## Measurement definitions

- **Decode TPS** divides output tokens after the first token by the interval
  from the first token to completion. `decode_tps_milli` is thousandths of a
  token per second.
- **Time to first token (TTFT)** measures from gateway admission through the
  first nonempty content or reasoning delta, including queue time.
- **Gateway-to-miner RTT** uses WebSocket Ping/Pong measured at the gateway.
  Reports store it in microseconds.

Reports contain aggregate measurements. Gateway timing is observed at the
gateway, and token counts come from the serving runtime. The report signature
authenticates the published measurements. Independent token and correctness
checks provide separate evidence about execution.

## Platform IM v7 — availability across the full epoch

After burn, eligible miners share 20% by availability and 80% by delivered work. Each LLM output token earns one unit. Each second of video earns 500 units at any resolution. Five seconds and 2,500 output tokens earn equal work credit.

Eligible work stays credited across model switches within the same registration.
When measured work is zero, the existing availability-only split applies. If
there is only one eligible miner, normalization gives it the full miner share.
A switch has no fixed fine. Missed minutes, failed work and lost eligibility
are what hurt a miner's competitiveness.

### Measurement and scoring

1. Miner Kit reports the model, ready workers, readiness and pause state.
   Service checks session identity, measures gateway RTT and signs aggregate
   counts. Only Service can issue a switch order for two reviewed profiles.
   See the [measurement contract](https://github.com/DaniLabsAI/service/blob/main/docs/validator-reports.md).
2. The validator checks the signed report, registration and fresh fleet
   approval. Each contributing epoch needs five observed state samples, five
   actual ready samples, five pings and at least one completion. Operator
   switches and replacement hardware still use the existing qualification rules.
3. Count minutes by their close time. Missing observations, including time
   before a new registration, contribute zero. A completed, platform-directed
   switch can excuse up to five minutes. Exemptions never create readiness,
   pings, work or eligibility.

```text
minutes = floor(window_end / 60) - floor(window_start / 60)
epoch   = ready_state_samples / (minutes - switch_minutes)
day     = ready_minutes_24h / (1440 - switch_minutes_24h)
success = completed / (completed + failed)
ping    = 250000 / (250000 + median_gateway_rtt_us)
score   = epoch × (0.5 + 0.5 × day) × success × (0.95 + 0.05 × ping)
```

The trailing day includes the current epoch. The multiplier ranges from
0.5 to 1 so a new miner can compete immediately. It affects only the
availability score. The separate output share stays intact. Cancellations
remain excluded. Latency here means network round trip. A signed observation
does not prove continuous uptime or correct inference.

For example, 10 ready minutes among 11 observations in a 72-minute epoch
earn 10/72 coverage. With only those 10 ready minutes in the last day,
the score before reliability and ping is 0.0699. The diagnostic
`observed_ready_fraction` still describes observed samples only. In
`platform_scoring`, the two fractions describe the latest contributing
epoch and `availability_score` sums all contributing epochs.

### Rollout checklist

- [ ] Deploy Service first. Check signed counts and a full day of retained
      observations, including coverage of the first minute of the window.
      Check for fleet-wide telemetry gaps before enabling scoring.
- [ ] Update Miner Kit on paired hosts before enabling directed switches.
      Verify manual, abandoned and stale orders get no exemption.
- [ ] Leave v6 active through the last commitment containing old reports.
      Confirm its reveal finalized. Verify every report needed for the next
      window has the new counters. Missing or inconsistent evidence defers
      a new allocation. Never rewrite a signed report to fill a gap.
- [ ] Replay that window offline. Check stable and intermittent peers with equal
      output, unchanged owner burn, total weight 65,535 and registration pins.
- [ ] Upgrade worker and signer together. Verify the next finalized commitment
      and reveal against the preview for the same window and fleet. If evidence
      diverges, restore the previous tested release and preserve any pending
      commitment exactly.
