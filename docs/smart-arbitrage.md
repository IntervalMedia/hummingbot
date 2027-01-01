# Smart arbitrage for Hummingbot V2

The [script](../scripts/smart_arbitrage.py) uses the Hummingbot clock, spot paper connectors, order books, buy/sell/cancel methods and order callbacks. The [pricing module](../hummingbot/strategy_v2/smart_arbitrage.py) uses Decimal arithmetic. Existing controllers and executors are unchanged.

## Start in scan mode

Use the fork's compiled Hummingbot environment. In the client paper trade settings, include both `coinbase_advanced_trade` and `kraken` in `paper_trade_exchanges`. Add simulated USD and BTC balances to `paper_trade_account_balance`, for example 5000 USD and 0.05 BTC. The stock defaults omit Coinbase and USD. Verify that both paper connectors load and publish the selected pair before interpreting a blank list.

Save the following as `conf/scripts/conf_smart_arbitrage.yml`.

```yaml
script_file_name: smart_arbitrage.py
controllers_config: []
mode: scan
pair: BTC-USD
min_quote: 25
max_quote: 250
volume_30d_usd:
  coinbase_advanced_trade_paper_trade: 0
  kraken_paper_trade: 0
schedules:
  coinbase_advanced_trade_paper_trade: [[0, 40, 60], [10000, 25, 40], [50000, 15, 25]]
  kraken_paper_trade: [[0, 25, 40], [10000, 20, 35], [50000, 14, 24]]
```

Run `hbot start conf_smart_arbitrage.yml`, inspect `hbot status` and `hbot logs`, then run `hbot stop`. Stop before editing the YAML and restart to apply changes. Use only paper balances. The script checks the connector classes and rejects attached controllers.

| Mode | Behaviour |
| --- | --- |
| scan | Rank all routes without submitting orders. |
| paired | Send two paper market orders for the best eligible taker pair. |
| xemm | Rest a paper limit at the maker bid or ask. Hedge observed fills on subsequent ticks. |
| auto | Select the highest scoring paired or XEMM route. |

## Reading the estimates

Each fee row gives the minimum 30-day USD volume, maker bps and taker bps. These are illustrative inputs. Replace the schedules with verified rates. The volume source depends on the mode, as described below. Native paper accounting uses its own fees. The model reports signed quote cash flow from gross fill quantities at configured fees, less an emergency reserve. Open exposure, base-denominated fees and inventory valuation can make this differ from account P&L.

Two venues share one spot pair. Candidate sizes include depth boundaries, the affordable size and a 24-step grid. Both connectors must accept the same quantity. The quote cap applies to estimated entry cost before fees. Each route must clear the configured minimum after fees, latency and slippage allowances. XEMM scores multiply estimated net by an assumed fill probability of 0.35. This is a ranking heuristic. Maker pricing assumes a fill at the displayed best price with no queue model.

The strategy waits for a change in each book's update IDs. Its 2.5-second freshness check measures local observations. A quiet book can therefore be skipped. Paper limit orders have a crossing check but no exchange-enforced post-only guarantee. Hummingbot delays paper market orders by five seconds. The 15-second timeout stops new submissions on unknown outcomes. Neither setting represents live latency.

Only one cycle runs at a time. Pending market quantities count toward the hedge. Partial maker fills trigger cancellation of the remaining maker quantity. After terminal events, a mismatch permits one emergency market order and a separate 15 bps model reserve. Unresolved exposure halts the script. Inspect orders and balances before restarting. A durable journal blocks re-entry after an incomplete cycle. Shutdown cannot guarantee pending market orders settle.

## Paper execution profile

Scan works with the YAML above. To select paired, xemm or auto, also set `profile_path` to a local JSON file. Refresh that file atomically from current venue rules and account volume exports. Never include API keys. The adapter reloads it every 60 seconds or at expiry, whichever comes first. A missing, future, expired or invalid profile halts execution. The default `profile_max_age` is 86400 seconds. A change to the configuration itself requires a restart.

This schema example deliberately has an expired Unix timestamp. Supply both venues' verified values. The fields describe the base lot step, quote price tick, minimum and maximum base quantity, minimum quote notional and trailing 30-day USD volume. The profile governs both entry legs, hedges and recovery. The strategy also checks connector precision, depth and available funds.

```json
{
  "timestamp": 0,
  "pair": "BTC-USD",
  "venues": {
    "coinbase_advanced_trade_paper_trade": {
      "step": "0.0000001", "tick": "0.01", "min_base": "0.0001",
      "max_base": "1", "min_quote": "10", "volume_30d_usd": "0"
    },
    "kraken_paper_trade": {
      "step": "0.0000001", "tick": "0.01", "min_base": "0.0001",
      "max_base": "1", "min_quote": "10", "volume_30d_usd": "0"
    }
  }
}
```

Without a profile, scan uses configured volumes. Omit a venue's volume to derive it from the previous 30 days of journal fills for USD pairs. Other quotes default to zero without a supplied USD volume. The paper connector has no authenticated account feed. The operator supplies actual volume and rules. There is no automatic exchange download.

## Risk controls and recovery

Use dedicated paper balances, one process per journal and a stable, private, writable `journal_path` outside source control. The default is `smart-arbitrage.sqlite3` in the engine working directory. Keep the WAL files together with the database. Never delete the file to bypass a halt.

- The default `gross_limit` is 550 quote units across entry legs, including the planned hedge. Recovery orders are checked separately. The estimate cannot cap prices at fill time.
- The default `daily_loss` is 50 quote units of net closed-cycle losses since midnight UTC. Open inventory is excluded. Halts persist across days and restarts.
- Create a file with the journal path plus `.stop` to halt on the next tick. The strategy attempts maker cancellation. Queued market orders can still fill. Failures appear in the Hummingbot error log and journal.
- Each cycle records opening balances before submission, order intents, connector IDs, fills, terminal events and settlement. After all legs terminate, base and quote balance changes determine the remaining exposure and realised result. Fees are inferred from differences against gross fills. External balance changes would contaminate these figures. Recovery slippage is signed against the original side's estimated average price and already affects realised cash flow.
- On restart, any pending cycle or connector order blocks submission. A restart record captures outstanding IDs and balances. With the bot stopped, compare recorded IDs, fills and balances against paper orders and history. Resolve every open order and any residual inventory. A paper restart may reset balances. Record any manual adjustments separately. Remove the stop file and run the review command below only after reconciliation. This clears the interlock and preserves the audit trail. It cannot cancel orders or reconstruct missing fills.

```sh
python -m hummingbot.strategy_v2.arbitrage_journal smart-arbitrage.sqlite3 --export report
# Only after manual reconciliation, replace the note with the actual evidence.
python -m hummingbot.strategy_v2.arbitrage_journal smart-arbitrage.sqlite3 --review "Checked order IDs and reconciled balances"
```

Open `report.html` locally for totals and the latest 200 events. Regenerate it to refresh. The CSV includes all non-depth events and their raw details. Filter by estimate, fill, settlement or close. Only flat cycles contribute realised P&L. Unresolved or manually reviewed cycles require separate accounting.

## Depth capture and replay

Set `record_depth: true` to store the top 25 levels on both sides, balances, rates and local update times. The default `max_skew` is one second between observations. These timestamps describe local detection, not exchange sequencing. Monitor disk space during capture. A long run can generate millions of records.

```sh
python -m hummingbot.strategy_v2.arbitrage_replay conf/scripts/conf_smart_arbitrage.yml \
  2026-07-01T00:00:00Z 2027-01-01T00:00:00Z --latency 1 --queue 1
```

The end time is exclusive. The replay uses initial recorded inventories, book depth, a 1e-7 lot grid, recorded fee tiers and the same route optimiser. Scan replays both styles. A market leg consumes available depth after latency. A maker requires a crossing snapshot exceeding the selected fraction of displayed queue ahead (0 to 1). This is a proxy without trade prints. After a partial maker fill it assumes cancellation of the remainder, then delays the hedge. An unmatched position gets one recovery attempt. A gap over five seconds during execution or an unresolved residual stops replay. Check the state, gaps, first and last times and balances before interpreting results. Historical rule changes, cancellation races and the runtime loss interlock are outside this model.

## Reproducible checks

```sh
python -m unittest -v test.hummingbot.strategy_v2.test_smart_arbitrage test.hummingbot.strategy_v2.test_smart_paper
```

The second module uses compiled paper exchanges and a backtest clock. The synthetic replay fixture covers one three-second window per UTC day from July through December 2026. It deliberately leaves 183 gaps and exercises inventory reversal. It cannot establish historical returns. See [TODO.md](../TODO.md) for outstanding validation.

## Route expansion assessment

The current execution gate remains two paper exchanges and one common pair. The following are engineering checks for the historical study.

| Candidate | Evidence in this checkout | Decision criterion |
| --- | --- | --- |
| Gemini | Its [connector](../hummingbot/connector/exchange/gemini/gemini_utils.py) uses BTC-USD as an example and models buy fees deducted from returns. | Test a separate two-venue profile first. Compare settled base, stale-book frequency, rejected lots and realised quote after recovery against the original pair of venues. |
| BTC Markets | Its [connector](../hummingbot/connector/exchange/btc_markets/btc_markets_utils.py) uses BTC-AUD as an example. | Require synchronised executable AUD/USD depth, a pre-funded conversion leg and a separate exposure cap. Reject a comparison using the FX midpoint or nominal parity. |
| Triangular spot | The current order state machine assumes a single base asset. | Simulate all three legs with the next leg sized from net proceeds after fees and rounding. Stress a failed final leg and price the unwind of both residual assets. |

Before enabling any route, compare identical time windows and starting inventory, include latency and queue sensitivity, and report worst daily loss, residuals, recovery cost and net results on held-out data. No venue ranking or profitability conclusion is supported by the synthetic fixture.
