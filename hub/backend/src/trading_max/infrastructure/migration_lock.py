"""Pin the Hub and diagnostics migration histories across the rollback window."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path


def _checksums(rows: str) -> dict[str, str]:
    return {name: digest for digest, name in (line.split() for line in rows.strip().splitlines())}


HUB = _checksums("""
66bfa7783434e996860674428cd782e38964631ae4388a2c51f8ae8e3fdc4b3c  0001_initial.sql
19901fe5dc29a08a05a8605bc18d855e69dca363c0339765deb3de8b9dac755f  0002_queue_metadata.sql
f4e33a161f3541a70c735846f2355c972f4668d55a1f385bdade54d2aa022583  0003_job_cancellation.sql
0cd91b805687dd8049a14b9461c3379f2e260584ffa0f98a5f8e2a5c59ef37b4  0004_worker_heartbeat.sql
cfe69f21dcab3cd338c28f5c7fc9e573dbb193bef1c3a742338495dd5d647459  0005_stage_cache.sql
10a9c3ffc0f0650914ff7400c9e877e99e914f3ad3d41d80da1d3bee8a12df61  0006_analysis_state.sql
8bcfc6f8a21408eb53544119a64c35311752c79874a3f9d8d9d551f0e7b4207e  0007_intraday_jobs.sql
e8e44f066f942dcfe580db0f60c2a2c4d51c31378aa7d21a43560d5325ecbe72  0008_settings_profile_integrations.sql
cc32e3ee4c95d303eb5bba61a154fd515041758c3021838809c2341098020c88  0009_llm_provider_routing.sql
fa463de4622f866f159a8762330e5a806af502aa92a1a6af54894537d7a32e61  0010_analysis_route_provenance.sql
6285fc22ea7c944d6a59b5d29089f4852a1b52754a5009e9838e28aa26e949d4  0011_analysis_adapter_provenance.sql
17187880d0d6f35083e40a4a1d0754a6cb54bf347ab8f5d9651239b7094fcb6e  0012_analysis_lens_identity.sql
8981b53d9d49cce98d5d9b4ba7fe1689e69d673270a5e60a948c55e13436ccd6  0013_cfd_account_label.sql
34850db7115016594308c593ce0d6c0848bf4ebc69376f54ed19a66204deef2b  0014_automation_preferences.sql
5e54bcc4d7ef7dad3711163e4d152fb3f71bf12cae76ef276b9fbfee46ebc13b  0015_cfd_job_scope.sql
99fccd7e1342b439ab60aa64d49d2cfbd7dad606282fd29018bbea63ec10af30  0016_three_scope_automation.sql
3fd3215a45f6d88616c4ce3edd45366a5721c073f4dddae8f2804ae7752d8c39  0017_three_scope_jobs.sql
3376a7b259a9c73887eabe00ad5dad9d38381135cde84fd3594cc8911caf2f43  0018_alpaca_market_data.sql
eb049d839e95e6962fcf52b25c5f3303aaa0e067acc518732f5f68dfa2052f81  0019_pi_model_connections.sql
73cf88c09b5ab9a24c92fed584663676191c69edb7585405a730a06d2a5dd4bd  0020_openai_oauth.sql
0065d581f580bb99dee7ccc69a21df810318f20f5db83b4ddda6828d1460c22e  0021_estimate_history.sql
eaf0c76a7e2f8c8a93f06802ab31946e66397f39baa120d5349705b523725d88  0022_eodhd_market_data.sql
a6ba641eee0e73580bbbd85bd6fd13c2eb3d968e0a9ca11630df3667865a9501  0023_assistant_providers.sql
851eed8c9b1e2f5754204b05c1bc162506cc44cd8041e85aad025e597f52c134  0024_assistant_conversations.sql
fea6f29184d859157549b15f1a850cf6a3b6bbfc272b410f5af22b7186841800  0025_assistant_privacy_preferences.sql
63d055f984c5ee06e397b6dc052ac72f1c391e59911c9ead949a49cb6605e5bc  0026_assistant_readings.sql
69a19f44a06fe8de6e5fc34489ad53feae975d251dcaefb9c6008555e7034aff  0027_evidence_notices.sql
2ce8928c8497038c248dfe2d4abfdf4baf2ed19663959d27d04181489326cad0  0028_latest_terminal_jobs.sql
e3bf109492cb964bc71f359070355854cb7d923bbe0119ddd7c26b58c2577a9c  0029_pending_account_check.sql
2fdf790f715824d4705f0c1d009e2058bf2a43559f0fe8e26535483874177e8a  0030_assistant_model_tiers.sql
68cda2d51a7d0babd02885306408e94884cc6f41dbcf7a508e72a7823b7adab7  0031_local_workspace_binding.sql
52ef465414fdc045b8a6fb7b9dc86ef9b4544616497bb2afdcd93daded9d8f77  0032_assistant_visibility.sql
8fc8c376eef0e646a67df06e6f357605f5191be0ac41063447b3e0d85dde3ecb  0033_device_sessions.sql
a5c7c8da60accee3162d1ab536ecd12c7a47eb4c7b5742c0e63c04152ced62c0  0034_model_spend.sql
f2add96975a54489726ad740e7b8d9f1947e00876828c27b809c2a98019b5950  0035_connected_ai.sql
3873317b95011d43f05014902fc21b8af7e54266893250b4ad38de1eb5d40c95  0036_model_limits.sql
3e349c689ac4d4b6ebc89d2c7d6404d3acfb39e5063151dd84d2a20870ba5cef  0037_assistant_chat_consents.sql
e200399dba1ebd089355f81d2a8134d5178527cef0beb747a97e888981bf309b  0038_watchlist_follow_up.sql
26fc86c29c8e1fdda842cc1d100dac1329c9b33b743ced31378b11ca85dee500  0039_assistant_replay.sql
""")

DIAGNOSTICS = _checksums("""
a2ca61c1113b30a59b7ee29a92220adf4abe21630c94b92de5be1f3a5cf092fb  0001_initial.sql
b68b674717c2457e81829d5f6bb5194b070c2962b53ba65d229d061c73b7ad9c  0002_single_active_admin_credential.sql
02fb98c285de9c391ce87bfe981ae2fb527eb96fe88c4cc2834de7bd85316401  0003_merged_issues_and_last_gap_seq.sql
6b9d908435befc0a4f057fdccb7147daab1464c14688df283a64cfcc756cae56  0004_stale_price_count.sql
""")

_ADDITIVE = re.compile(
    r"CREATE (?:TABLE|INDEX) |ALTER TABLE [a-z_][a-z_0-9]* ADD COLUMN [a-z_][a-z_0-9]* (?:TEXT|INTEGER|BLOB|REAL)$",
    re.IGNORECASE,
)


def migration_statements(sql: str) -> Iterator[str]:
    start = 0
    for end, char in enumerate(sql, 1):
        if char == ";" and sqlite3.complete_statement(sql[start:end]):
            if statement := sql[start : end - 1].strip():
                yield statement
            start = end
    if tail := sql[start:].strip():
        yield tail


def verified_scripts(directory: Path, *, require_complete: bool = False) -> dict[str, str]:
    paths = sorted(directory.glob("*.sql"))
    diagnostic = any(path.name in DIAGNOSTICS and path.name not in HUB for path in paths)
    approved = DIAGNOSTICS if diagnostic else HUB
    legacy = 3 if diagnostic else 32
    names = [p.name for p in paths]
    if (
        not names
        or names != list(approved)[: len(paths)]
        or (require_complete and len(paths) != len(approved))
    ):
        raise ValueError("Unknown or incomplete migration sequence")
    scripts = {}
    for number, path in enumerate(paths, 1):
        data = path.read_bytes()
        if (
            not path.name.startswith(f"{number:04d}_")
            or hashlib.sha256(data).hexdigest() != approved[path.name]
        ):
            raise ValueError(f"Migration checksum mismatch: {path.name}")
        sql = data.decode("utf-8")
        if number > legacy:
            for statement in migration_statements(sql):
                normalized = " ".join(statement.split())
                if not _ADDITIVE.match(normalized):
                    raise ValueError(f"Migration requires a recovery plan: {path.name}")
        scripts[path.name] = sql
    return scripts
