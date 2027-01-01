# IntervalMedia arbitrage work

Scope is the opt-in [V2 paper strategy](docs/smart-arbitrage.md). Keep upstream CLI proposals separate in the [CLI roadmap](hummingbot/cli/README.md#roadmap).

## Implemented in this change

- [x] Select venue-specific maker and taker rates from configured volume tiers.
- [x] Rank candidates by estimated net quote profit across book depth, balances and connector precision.
- [x] Compare both XEMM directions and paired taker orders. Default to scanning.
- [x] Track partial fills, reserve pending hedges, cancel stale maker orders and bound recovery attempts.
- [x] Document configuration and cover pricing and order events with isolated tests.

## Before merging

- [ ] Run the focused tests and full suite in a compiled Hummingbot checkout. Check changed-line coverage against the 80% contribution target.
- [ ] Load the example config via hbot. Verify both feeds advance and scan mode submits zero orders.
- [ ] Run paired and XEMM paper cycles, verify cancellations and delayed fills, and reconcile balances, fees and residual exposure.
- [ ] Verify behaviour on connector disconnect and restart with outstanding paper orders.

## Follow-up engineering

- [ ] Persist order IDs, fills and exposure. Reconcile outstanding orders before enabling restart.
- [ ] Account for base-denominated fees, refresh actual volume tiers, and enforce both venues' trading rules.
- [ ] Add daily loss and aggregate exposure limits, a persistent stop switch and failure alerts.
- [ ] Record synchronised quotes and depth. Replay six months with latency, queue position, partial fills and inventory constraints.
- [ ] Add dashboard reporting and CSV export for estimates, fills, realised P&L and recovery costs.
- [ ] Evaluate additional venues, quote conversion and triangular routes after replay validation.
