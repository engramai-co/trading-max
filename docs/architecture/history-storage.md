# History storage and artifact formats

Immutable artifacts keep stable logical SHA-256 identities independent of physical representation. API manifest loads set `verify_artifacts=False` (no per-artifact hash sweep), and download routes (`/v1/artifacts/{key}`, `/v1/snapshots/{run_id}/artifacts/{key}`) first check existence via `artifact_path()` (`exists()` checks loose file or object pack without hashing):

- **JSON artifacts (`media_type == "application/json"`):** validated via `get_ref()` and served as decoded original JSON envelope bytes via `content_bytes()`; missing or corrupt blocks fail closed.
- **Non-JSON (binary) artifacts:** streamed directly from the loose file with `FileResponse` without calling `get_ref()` or re-hashing on download (`get_bytes()` / `get_ref()` verify sidecar `content_sha256` and identity when invoked directly).

*Note on backups & conversion:* offline conversion/migration and pack-writing maintenance tools (`tools/compact_storage.py`, `tools/pack_storage.py`, scheduled `trading-max backup`, `com.engram.trading-max-backup` and recovery manifest catalogs) were removed in `v1.97.16`. New writes are always loose files. Local workstation `deploy/local/upgrade.sh` (`v1.97.19`) separately writes point-in-time upgrade backups under `~/Backups/Trading Max/`. See [storage maintenance](../operations/storage-maintenance.md).

## Loose artifact store (`ContentAddressedArtifactStore`)

- JSON envelopes live at `artifacts/sha256/<artifact_id>`; binary artifacts store raw bytes beside `<artifact_id>.meta.json`.
- `get_json()` verifies the canonical SHA-256 digest of loose and packed envelopes once per physical file stamp (`stamp_for()`) per store instance and re-verifies whenever file or pack metadata changes; chunked artifacts are verified on every read ([ADR-0120](../adr/0120-artifact-digest-verification-per-file-stamp.md)).
- **`TRADING_MAX_HISTORY_STORAGE`** (`legacy` default | `shadow` | `chunked`) applies to `HISTORY_KEYS = {"account/nav/valuation_history.json", "account/nav/intraday_anchors.json"}`:
  - `shadow` writes parallel descriptors under `artifacts/history-shadow/<id>.json`.
  - `chunked` writes `trading-max-history-v1` (max 8 MiB descriptor, 256 MiB envelope, 16 MiB block): consecutive UTC-date groups, max 512 points/block, storing `values` and `sources` (`[present_bool, value]`) gzip level 3 (`mtime=0`) under `artifacts/history-chunks/<digest[:2]>/<digest>.gz`, verified byte-exact on encode.
- **`TRADING_MAX_ARTIFACT_STORAGE`** (`legacy` default | `compressed` | `chunked`):
  - `compressed` wraps envelopes with 8-byte magic `TMJSON1\0` + 8-byte big-endian size + 32-byte SHA-256 + gzip level-3 payload (max 256 MiB), emitted only when strictly smaller than raw JSON. Also applies to `snapshots/<run_id>/manifest.json` and `research-cache/disclosures` filing caches when mode `!= "legacy"`.
  - `chunked` encodes envelopes `> 64 KiB` (except history keys when history mode is `chunked`) as `trading-max-json-v1` under `artifacts/json-chunks/<digest[:2]>/<digest>.gz` (128 KiB target block, depth ≤ 64, sorted object keys; arrays `≤16` stay inline `["list", ...]`, `17..128` group by **16**, `>128` group by **128**). Smaller envelopes use `TMJSON1\0`.

## Read-only object packs

Pre-`1.97.16` sealed packs at `artifacts/object-packs/blocks/<sha256>.pack` remain readable by `ObjectPacks` (`hub/backend/src/trading_max/infrastructure/object_packs.py`) for keys `artifact/<id>`, `history/<digest>` and `json/<digest>`. No production CLI invokes `ObjectPacks.add()` or `recover_pending()`.

- **Binary format:** 8-byte magic `TMPACK1\0` + 4-byte big-endian directory length + Zstandard level-9 (checksummed) JSON directory `[key, offset, length, sha256]` + Zstandard payload frame (limits: 64 MiB payload, 16 MiB directory, 100,000 records).
- **Locator index:** derived SQLite file `artifacts/object-packs/index.sqlite3` (`user_version=1`, rollback journal, `WITHOUT ROWID` tables `packs(digest)` and `records(key, pack, offset, size, digest)` + `record_digest` index), opened strictly read-only (`?mode=ro`, `query_only=ON`). Raises `PackIndexMissingError` if `.pack` files exist without `index.sqlite3`. `ObjectPacks.rebuild()` reconstructs the index atomically (`PRAGMA integrity_check` + `fsync` + rename).
- **Caching & safety:** 16 MiB LRU keyed on `(digest, (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns))`; rejects symlinks; never falls back to mask a corrupt authoritative loose file.

## Rebuildable history query index

`HistoryReader` (`hub/api/trading_max_api/history_reader.py`) maintains two separate derived SQLite caches:

- `runtime/history-query-cache-v1/index.sqlite3` (latest published snapshot)
- `runtime/retained-history-query-cache-v1/index.sqlite3` (pinned older retained snapshots)

Properties of each cache:

- Tables `datasets`, `observations`, `members`; `PRAGMA application_id=0x544D4801`; `PRAGMA auto_vacuum=FULL`; directory mode `0700`, file mode `0600`.
- First use initializes and closes a temporary database in the same directory. A hard link publishes it only if the destination is still absent. An interrupted initialization leaves the next read free to retry.
- Rows are zlib-compressed and SHA-256 verified.
- Retains at most **2 datasets** within a **64 MiB** file budget (clears all rows after serving if exceeded).
- Symlinks or mismatched `application_id` fail closed; SQLite/zlib/checksum corruption preserves the damaged file for diagnosis and falls back to projecting directly from the immutable source artifact.
- Local upgrades (`deploy/local/upgrade.sh`) back up secondary `.sqlite3` files alongside `trading_max.db`.

## Surviving space/time invariants

- Retain source-boundary anchors outside requested history windows (first point, first broker point, last point).
- Never downsample inputs to P&L or drawdown calculations; keep daily risk history available when the selected money window is short.
- Standalone Next.js pruning in `deploy/macos/release-manager.py` verifies `server.js`, `next/package.json`, `BUILD_ID`, `static`, `public` and `.node-runtime/node`, rejecting external symlinks.
- Transfer-size reduction alone does not prove lower browser latency; measure with the loading benchmark (`CONTRIBUTING.md`).
