# ADR 0009: Distributions are credited to a separate bucket, not to cash

Date: 2026-12-02 · Status: Accepted

## Context

Midas keeps its own ledger and mirrors every order to an Alpaca paper
account, adopting the broker's fills. Alpaca paper does not simulate
dividends ("Paper trading account does NOT simulate dividends"), and the
ledger had no dividend handling either. Since ADR 0008 the account holds
85% of its value in SGOV, a T-bill ETF that pays its whole return as a
monthly distribution (about $0.30 a share, ex-date the first business day of
the month, the day the core book rebalances). Without a credit every ex-date
shows as a loss and the reported return is about 3 percentage points a year
short of the T-bill rate the backtest pays. The broker also charges small
regulatory fees (FEE activities, a cent at a time) that fills do not carry,
so ledger cash drifted from the broker's.

## Decision

1. **Fees are deducted from cash.** Each pass fetches the broker's FEE
   activities and deducts the ones not yet recorded, once each, keyed on
   the activity id (`cash.fee`). Ledger cash then tracks the broker's.
2. **Distributions are credited to a separate bucket**,
   `paper_account.distributions_usd`, not to cash. The broker will never
   hold this money; if it were cash, Midas would size orders the broker
   cannot fund. The amount is per-share distribution x the quantity held at
   the close before the ex-date, derived from filled orders (so a position
   sold on the ex-date still earns it and one bought on it does not), and is
   credited on the ex-date.
3. **Two equities.** Tradable equity (cash + positions) is what every sizing
   rule, cash check, loss limit and the broker-divergence check uses. Total
   equity (tradable + the bucket) is what the recorded equity curve
   (`equity_points`) and the UI equity figure report.
4. **One credit per symbol and ex-date**, enforced by a unique constraint on
   the `cash_income` table, not by code that checks first.
5. **A broker DIV activity wins.** If Alpaca pushes the dividend to the
   paper account, its cash is adopted into ledger cash and the bucket is not
   credited (also when the activity arrives after the bucket was credited:
   the credit moves from the bucket to cash).
6. Data source: Alpaca's data API corporate-actions endpoint first, yfinance
   as the fallback, asked for rows up to 60 days ahead (the feed lists a
   distribution only once it is far enough along: SGOV's 1 December row was
   absent with an end date of today and present with a later one). A
   distribution seen late is credited on the pass that first sees it, dated
   to its ex-date, and on the ex-date it is booked when the session opens so
   the credit and the price drop land in one equity point.
7. The sync runs once an hour after the stop layer, in its own database
   session that commits on success and rolls back on any error, with an
   explicit timeout on every network call. Each credit is an insert-or-ignore
   claim in the same transaction as its cash or bucket effect and its audit
   event, so a pass killed half-way leaves nothing behind.
8. Every broker DIV activity is adopted into ledger cash once (idempotent on
   its activity id). One that pays a distribution already in the bucket,
   matched by symbol and pay date (else the nearest earlier ex-date), takes
   that credit out of the bucket; any other is logged as unmatched.

## Consequences

Live results and the backtest now measure the same thing: the backtest pays
the T-bill rate on the sleeve, and the live curve now includes the SGOV
distributions. They still differ in one way: the live distribution is cash
that is never reinvested (the bucket is not tradable), while the backtest
compounds the T-bill rate. Over a year this is well under a tenth of a percent on the
sleeve and it goes the same direction every month, so a live curve a little
under the backtest's is expected; it is not a defect.

Total equity will not match the broker's equity: the broker's is lower by the
bucket (the divergence alert compares the broker with tradable equity, so it
stays quiet). Comparing the ledger against the broker means comparing cash
and tradable equity, not total equity.

Loss limits keep reading tradable equity, so an ex-date price drop counts
toward the day's loss anchor (about 0.25% of the account for SGOV in the
85% configuration), where the equity curve shows none of it.

There is exactly one claim per symbol and ex-date, whatever the source, and it
credits the sum of that day's rows from the source that answered (so Alpaca's
answer and yfinance's, or a reissued action id, can never both be credited).
The limit: a special distribution that appears in the feed after its ex-date
has been claimed is missed, never doubled. A broker DIV with no pay-date
match settles the oldest credit still in the bucket. A symbol closed out more
than 120 days ago is no longer asked about.

Known limits, left alone on purpose: splits between a fill and an ex-date are
not adjusted; fee reversals and DIVNRA (withholding) activities are not
handled; a distribution rate revised after crediting is not re-credited; the
standing-stop path stamps detection time rather than fill time on its fills,
which can move a quantity across an ex-date. Code older than this change
rebuilds `paper_account` from cash and equity alone and would erase the
bucket, so the loop and the UI must both be restarted onto the new code
together before the first credit; after a downgrade, clear `cash_income`
rows and the bucket before upgrading again, or the claims will block
credits that the erased bucket no longer holds.

## Alternatives considered

- **Add the distribution to cash.** The simplest, and wrong: ledger cash
  would exceed the broker's and Midas would size orders the broker rejects.
- **Reinvest it.** The broker cannot be made to hold it, and it changes
  sizing; out of scope.
- **Ask Alpaca support to push each dividend to the paper account.** Manual
  and not repeatable; handled if it happens (decision 5), not relied on.
