# ADR-0001: CFD Ledger Ingestion, FX Conversion, and Household Transfer Boundaries

## Status

Accepted

## Context

Trading Max ingests manual Trading 212 CFD CSV exports alongside live-synced Invest and ISA accounts. Those exports exhibit several non-obvious broker conventions and lifecycle constraints:

- Column ordering and header phrasing vary across exports (for example `Date (UTC)` vs `Time (UTC)`), while auditability requires retaining verbatim broker headings.
- The `Exchange rate` column has no unit label, so its quotation direction cannot be inferred from the CSV header alone.
- `Dividend adjustment` rows can omit `Amount net (account currency)` and/or `Withholding tax (account currency)`, where a blank tax cell does not prove zero withholding.
- Standalone charge rows (`Overnight interest`, `Dividend adjustment`) carry no broker ID, unlike keyed `Transaction`, `Order`, and `Closed position` rows, yet must deduplicate deterministically across overlapping exports and split cleanly across multiple closed positions.
- Internal transfers between CFD and Invest/ISA accounts appear in the Invest and ISA NAV ledgers as account-level external cash flows (opposite sign). Cross-ledger same-day matching can fail because of settlement lag or missing FX rates.
- Users can upload duplicate CSVs manually or run isolated `scope='cfd'` imports without triggering a full broker sync and NAV rebuild.

## Decision

### 1. Header Aliasing and Verbatim Provenance

In [`hub/backend/src/trading_max/analytics/cfd.py`](../../hub/backend/src/trading_max/analytics/cfd.py) (`_HEADERS`), resolve canonical fields strictly through case-insensitive header aliases without positional indexing. Store every original `(header, value)` pair verbatim in `CfdEventProvenance.raw_columns` so downstream audits retain exact broker headings and non-empty unknown columns.

### 2. Dividend Withholding Semantics

In [`hub/backend/src/trading_max/analytics/cfd.py`](../../hub/backend/src/trading_max/analytics/cfd.py) (`_parse_event`), treat the exported `dividend_net` (`Amount net (account currency)`) as authoritative. Derive `dividend_net = dividend_gross` only when `dividend_net is None` and `withholding_tax == 0` explicitly. Leave `dividend_net = None` when only gross is supplied and tax is blank so missing withholding metadata never inflates net dividends.

### 3. Unkeyed Event Identity and Deduplication

In [`hub/backend/src/trading_max/analytics/cfd.py`](../../hub/backend/src/trading_max/analytics/cfd.py) (`_event_economic_identity`), compare keyed records (`Transaction`, `Order`, `Closed position`) field-by-field to detect conflicting amounts across overlapping exports that share a broker ID. For standalone unkeyed records (`Overnight interest`, `Dividend adjustment`), return `(*common, event.event_id)`, relying on `_event_identity` hashing their economic fields into `event_id`.

### 4. Broker Exchange-Rate Direction and GBP Precision

- **Quotation direction (`_notional_account_currency`):** Treat Trading 212 CFD `Exchange rate` as instrument-currency units per 1 account-currency unit (for example USD per GBP). Convert instrument-currency notional to account currency via `notional / exchange_rate`.
- **GBP derivation (`_event_fx`):** Because `Exchange rate` quotes instrument units per account unit, it proves an account-to-GBP rate only when `instrument_currency` is `GBP` or `GBX` (never for a cross such as a USD instrument in a EUR account). Pass `native_per_gbp = (100 if GBX else 1) / event.exchange_rate` to `resolve_fx` only for `GBP` and `GBX` instruments; otherwise defer to the dated FX resolver.
- **Sub-penny quantization (`_gbp`):** Quantize non-sterling GBP conversions to `GBP_QUANTUM = Decimal('0.00000001')` using `ROUND_HALF_EVEN` via `_gbp_precision`, keeping native `GBP`/`GBX` amounts exact and preserving raw native amounts and FX quotes in provenance.
- **Standalone slice allocation (`analyse_cfd_ledger`):** When splitting standalone overnight interest or dividend adjustments across multiple closed positions, convert every slice using the charge event's own timestamp FX quote (`quotes[event_id]`), not position close dates. Assign `total_gbp - assigned_gbp` to the final slice so allocated GBP slices reconcile exactly to `total_gbp`.

### 5. Household Internal-Transfer Boundary

In [`hub/backend/src/trading_max/application/cfd_stages.py`](../../hub/backend/src/trading_max/application/cfd_stages.py) (`_daily_proxy_csv`):

- Publish the realised proxy only as `RealisedCashEquityProxyGBP`. The dashboard can still read `SyntheticNAVGBP` from older CFD exports.
- Treat the broker's `Info` counter-account label (`_transfer_profile`) as authoritative for classifying a transfer as household-internal and including it in `CumulativeInternalTransferCounterflowGBP`.
- Use exact same-day GBP cross-ledger matching against Invest/ISA NAV external flows—requiring non-zero transfer and counterpart, available GBP FX, and `abs(transfer + counterpart) <= Decimal('0.01')`—solely to set verification status (`verified` vs `partial`/`unavailable`), populate `CumulativeMatchedInternalTransferCounterflowGBP` vs `CumulativeUnmatchedInternalTransferGBP`, and emit warnings.
- Accumulate the CFD-side signed `transfer_amount` so summing Invest/ISA external flows with the CFD counterflow cancels internal `CFD <-> Invest/ISA` reallocations at the household boundary without mutating individual Invest/ISA NAV ledgers.

### 6. Stage Dependencies and Duplicate Uploads

- **Empty stage dependencies:** In [`hub/backend/src/trading_max/application/cfd_stages.py`](../../hub/backend/src/trading_max/application/cfd_stages.py) (`CfdAccountStage`), keep `CfdAccountStage.dependencies` empty. Read Invest/ISA daily NAV CSV artifacts from `upstream_artifact_ids` first in full/account plans, falling back to `self.snapshots.latest()` when `context.scope == 'cfd'`.
- **Idempotent cache-rebuilding duplicate uploads:** In [`hub/backend/src/trading_max/ingestion/cfd_imports.py`](../../hub/backend/src/trading_max/ingestion/cfd_imports.py) (`CfdImportStore.import_bytes`), keep original CSVs immutable and content-addressed by SHA-256. Treat matching SHA-256 uploads as economically idempotent (`'status': 'duplicate'`), yet still persist any missing original copy, re-run `_rebuild`, rewrite deterministic caches (`ledger.json` and `analysis.json`), and update `last_imported_at`.

## Consequences

- Reordered or alias-renamed CFD CSV exports parse deterministically without losing verbatim broker headers or unknown non-empty columns.
- Cross-currency notional and GBP conversions depend on Trading 212 maintaining its instrument-per-account quotation direction; non-sterling cross trades safely fall back to dated FX.
- Dividend rows with gross only and blank tax surface downstream as unquantified (`dividend_net = None`) instead of silently overstating net return.
- `_event_identity` hashes `amount`, `dividend_net`, and `gross_result` (not `dividend_gross` or `withholding_tax`); any change to standalone economic fields must update `_event_identity` in lockstep with `_event_economic_identity`.
- Fixed `1e-8` GBP quantization guarantees exact associative bucket sums regardless of grouping order without 1p per-event rounding loss; allocated standalone charges absorb at most a few `1e-8` GBP residual units into the final slice.
- Known internal transfers are never double-counted as household deposits or withdrawals even when same-day matching lags or lacks FX, while unverified status remains explicitly disclosed.
- Isolated `scope='cfd'` imports avoid re-running broker sync or NAV stages, but full and account plans rely on stage registry ordering to execute `accounts.nav` before `accounts.cfd`.
- Re-uploading an existing CSV acts as a safe, self-healing cache repair and parser-upgrade mechanism without modifying stored originals or duplicating events.
- Verified by [`hub/backend/tests/unit/test_cfd.py`](../../hub/backend/tests/unit/test_cfd.py), [`hub/backend/tests/unit/test_cfd_stage.py`](../../hub/backend/tests/unit/test_cfd_stage.py), [`hub/backend/tests/unit/test_cfd_imports.py`](../../hub/backend/tests/unit/test_cfd_imports.py).
