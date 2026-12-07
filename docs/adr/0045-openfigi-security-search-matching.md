# ADR-0045: OpenFIGI Script and Width-Truncation Matching Rules

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Security search verifies candidate listings and depositary receipts against OpenFIGI. OpenFIGI imposes two external data constraints:

- Stored issuer and listing names are Latin script only, so non-Latin queries cannot match via name search.
- Depositary-receipt listing names are truncated to a fixed character width limit, either dropping trailing words or cutting the final word mid-token (for example `ENTERTAINM-SP ADR`).

## Decision

1. **Skip OpenFIGI name search for non-Latin queries:** When resolving a non-Latin query (such as CJK text), bypass OpenFIGI name search and verify entity-resolved candidate tickers directly through the OpenFIGI mapping endpoint (`test_resolved_foreign_issuer_is_verified_through_its_depositary_receipt`).
2. **Allow prefix truncation only at the width limit:** In `same_issuer`, accept dropped trailing words or a mid-token final word only when the listing name reflects OpenFIGI's width limit (`test_listing_name_names_issuer_through_listing_forms_contractions_and_width_cuts`).
3. **Reject missing words when truncation did not occur:**
   - An intact legal-form suffix before the ADR marker (for example `SA-SPON ADR`) shows the listing name was not cut, so omitted qualifying words such as `(Chile)` distinguish a separate issuer.
   - A short listing name well below the width limit had room for the next word, so absent trailing words (for example `NORTHSTAR CAPITAL` vs. `Northstar Capital Lending Fund`) indicate distinct issuers (`test_listing_name_does_not_turn_a_related_or_similar_issuer_into_identity`).

## Consequences

- Non-Latin issuer queries avoid guaranteed-empty OpenFIGI name searches while preserving ticker verification.
- Genuine width-truncated depositary receipts match their issuer without falsely equating distinct subsidiaries, funds, or regional entities.
- References: [test_watchlist.py](../../services/api/tests/test_watchlist.py), [test_security_search_matching.py](../../services/api/tests/test_security_search_matching.py).
