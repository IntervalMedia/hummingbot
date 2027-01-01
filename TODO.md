# IntervalMedia arbitrage work

Scope is the opt-in [V2 paper strategy](docs/smart-arbitrage.md). Keep upstream CLI proposals separate in the [CLI roadmap](hummingbot/cli/README.md#roadmap).

## Original strategy

- [x] Select venue-specific maker and taker rates from configured volume tiers.
- [x] Rank candidates by estimated net quote profit across book depth, balances and connector precision.
- [x] Compare both XEMM directions and paired taker orders. Default to scanning.
- [x] Track partial fills, reserve pending hedges, cancel stale maker orders and bound recovery attempts.
- [x] Document configuration and cover pricing and order events with isolated tests.

## Execution and reporting

- [x] Persist cycle intents, order IDs, fills, exposure and settlement in SQLite. Block restart until outstanding orders and balances have been reviewed.
- [x] Reconcile base and quote fees from paper balances. Refresh fee tiers from operator-provided account volume and enforce both venues' supplied rules. No authenticated account access is required.
- [x] Bound estimated gross entry exposure and daily realised losses. Persist the operator stop and log failure alerts.
- [x] Record time-aligned depth and replay delayed orders with queue, partial-fill and inventory constraints.
- [x] Export a local HTML dashboard and CSV for estimates, fills, settlements and recovery slippage.

## Validation

- [x] Run the focused tests in a compiled Hummingbot 2.18.0 checkout. All 28 passed. Diff coverage was 349 of 371 changed executable lines (94.1%, target 80%).
- [x] Run the repository stable test selection in batches after the single make test process exited 137. Across the batches, 9,113 passed, one skipped and two failed, counting overlapping Coinbase coverage once. The Evedex rate-oracle failure passed on rerun. The XRPL failure reproduced on the untouched merge commit.
- [x] Exercise paired and XEMM paper cycles with compiled mock exchanges, including five-second fills, maker cancellation, nonzero fees, balances and residual inventory.
- [x] Exercise disconnects and restart with two queued paper orders. Confirm the restart interlock prevents new submissions.
- [x] Load the example through hbot and verify zero submissions with advancing synthetic feeds. The example started both configured paper connectors.
- [x] Run a synthetic July to December 2026 smoke test. The 552 samples covered 184 short windows and 183 gaps. This only tests the simulator.

## Remaining checks

- [ ] Observe both live public feeds advancing together in scan mode and confirm zero order intents. DNS resolution failed for Coinbase and Kraken in the test environment.
- [ ] Validate six continuous months of paired depth. No matching historical archive was available. Review gaps, residual inventory and costs before reporting performance.
- [ ] After historical validation, compare additional venues, executable quote conversion and triangular routes using the [assessment criteria](docs/smart-arbitrage.md#route-expansion-assessment).
- [ ] Track the pre-existing XRPL failure in `TestXRPLTransactionPipelineSubmit.test_submit_propagates_exception`. On Python 3.12.16, shutdown raises `RuntimeError: cannot reuse already awaited coroutine` on both the changed checkout and parent `050da727`.
