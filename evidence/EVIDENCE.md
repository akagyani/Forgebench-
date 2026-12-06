# ForgeBench evidence

Base: pallets/click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` (8.5.1).

## Stage 1 - profile
- 3x pytest determinism: **identical**, 2434 deterministic passing tests, 0 flaky excluded
- HEAD == pinned SHA: True; tag 8.5.1 peels to SHA: True

## Stage 2 - plan
- 20 proposals, 14 passed the novelty gate (origin/main @ `08b803cf32ceb2ae6a772c62d5da42757a897d44`), selected: choice-prefix-match, option-mutually-exclusive, formatting-write-key-value, context-alias-resolution, termui-prompt-validator

## Tasks

| task | axis | f2p | p2p | nop | oracle | repairs | mutants killed | runner (val/mut) |
|---|---|---|---|---|---|---|---|---|
| clirunner-env-update | termui_testing | 5 | 2434 | 0.0 | 1.0 | 0 | 1/1 | local/local |
| context-ephemeral-meta | context | 5 | 2434 | 0.0 | 1.0 | 0 | 3/3 | local/local |
| help-section-groups | formatting | 5 | 2434 | 0.0 | 1.0 | 0 | 3/3 | local/local |
| masked-string-type | types | 5 | 2434 | 0.0 | 1.0 | 0 | 2/3 | local/local |

Harbor-certified (docker nop=0.0, oracle=1.0, kill-rate >= 2/3): **0**

## LLM usage
- calls: 283 (failed/retried: 101), tokens in/out: 3704580/550289, latency: 5014.9s

## Stage wall-clock (s)
- 1-profile: 336.21
- 2-plan: 962.28
- 3-specify: 1538.0
- 4-synthesize: 2428.46
- 6-validate: 386.38
- 7-mutate: 108.64
