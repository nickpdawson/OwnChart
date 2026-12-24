"""Citation validation shared by every answer path.

The model may only cite evidence it was shown. Chat used to check `fact`
and `source` ids and pass every other citation type through; Home and
topic briefs persisted whatever ids came back. The audit (2026-11-10,
item 7) called that out: an injected id from another record, or a made-up
one, could land in the saved research artifact with a source-backed badge.

`filter_citations` returns the accepted citations and an audit record that
callers persist next to the answer, so the saved artifact says how many
citations were removed and why rather than showing a quietly shorter list.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

# Citation types the application can verify today. Anything else is
# dropped: there is no allowed-id set for it, so it cannot be checked.
VERIFIABLE_TYPES: frozenset[str] = frozenset({"fact", "source", "anchor"})


@dataclass
class CitationAudit:
    accepted: int = 0
    dropped: int = 0
    reasons: dict[str, int] = field(default_factory=dict)

    def drop(self, reason: str) -> None:
        self.dropped += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "dropped": self.dropped,
            "reasons": dict(self.reasons),
        }


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def filter_citations(
    citations: Iterable[Any],
    *,
    fact_ids: set[uuid.UUID],
    source_ids: set[uuid.UUID],
    anchor_ids: set[uuid.UUID] | None = None,
) -> tuple[list[dict[str, Any]], CitationAudit]:
    """Keep citations whose (type, subject_id) is in the supplied evidence.

    Dedupes on (type, subject_id) and preserves order. `anchor_ids`
    defaults to empty, so anchor citations are dropped unless the caller
    supplies the anchors it showed the model.
    """
    allowed: dict[str, set[uuid.UUID]] = {
        "fact": fact_ids,
        "source": source_ids,
        "anchor": anchor_ids or set(),
    }
    audit = CitationAudit()
    seen: set[tuple[str, uuid.UUID]] = set()
    out: list[dict[str, Any]] = []
    for c in citations:
        if not isinstance(c, dict):
            audit.drop("malformed")
            continue
        ctype = c.get("citation_type")
        sid = _as_uuid(c.get("subject_id"))
        if not ctype or sid is None:
            audit.drop("malformed")
            continue
        if ctype not in VERIFIABLE_TYPES:
            audit.drop(f"unverifiable_type:{ctype}")
            continue
        if (ctype, sid) in seen:
            continue
        if sid not in allowed[ctype]:
            audit.drop(f"not_in_evidence:{ctype}")
            continue
        seen.add((ctype, sid))
        audit.accepted += 1
        out.append({**c, "subject_id": str(sid)})
    return out, audit


def filter_fact_ids(
    ids: Iterable[Any], allowed: set[uuid.UUID],
) -> tuple[list[str], int]:
    """Keep ids that name supplied facts; return (kept, dropped_count)."""
    kept: list[str] = []
    dropped = 0
    seen: set[uuid.UUID] = set()
    for raw in ids:
        fid = _as_uuid(raw)
        if fid is None or fid not in allowed:
            dropped += 1
            continue
        if fid in seen:
            continue
        seen.add(fid)
        kept.append(str(fid))
    return kept, dropped


def filter_statements(
    statements: Iterable[Any], allowed: set[uuid.UUID],
) -> tuple[list[dict[str, Any]], int]:
    """For brief `well_supported` / `uncertain` entries ({statement,
    fact_ids}): keep each statement but strip fact_ids not in evidence.
    A statement left with no supporting ids is kept and flagged
    `unsupported: true` so the UI can qualify it instead of showing it
    with an empty, confident citation list."""
    out: list[dict[str, Any]] = []
    dropped_ids = 0
    for s in statements:
        if not isinstance(s, dict):
            continue
        kept, dropped = filter_fact_ids(s.get("fact_ids") or [], allowed)
        dropped_ids += dropped
        entry = {**s, "fact_ids": kept}
        if not kept:
            entry["unsupported"] = True
        out.append(entry)
    return out, dropped_ids


# ---------------------------------------------------------------------------
# Claim-level citations (ownchart#22, audit A7/C1)
#
# A flat `citations` list says which evidence the answer leaned on, not
# which sentence each id supports. Removing a bad id from the flat list
# left the sentence it was meant to support looking source-backed. From
# general_ask@8, ask_query@5, episode_intelligence@5, dossier_brief@4 and
# dossier_followup@2 the model also emits `claims`: one entry per
# statement about this person's record, each naming its own evidence ids
# and how it is supported. `validate_claims` checks every id against the evidence the
# turn showed the model and flags, rather than hides, a claim that asserts
# support it does not have.

SUPPORT_DIRECT = "direct"
SUPPORT_INFERRED = "inferred"
SUPPORT_ABSENT_RETRIEVED = "absent_in_retrieved"
SUPPORT_ABSENT_IMPORTED = "absent_in_imported"
SUPPORT_VALUES: frozenset[str] = frozenset({
    SUPPORT_DIRECT, SUPPORT_INFERRED,
    SUPPORT_ABSENT_RETRIEVED, SUPPORT_ABSENT_IMPORTED,
})

# The only coverage state in which "not in your imported records" is a
# true statement (llm/retrieval_coverage.py). Any other state, or no
# coverage at all, means the item was at most not retrieved.
FULL_IMPORTED_RECORD = "full_imported_record"

# Bounds on what a model reply can make us store.
MAX_CLAIMS = 60
MAX_STATEMENT_CHARS = 2000
MAX_IDS_PER_CLAIM = 25


@dataclass
class ClaimAudit:
    claims_total: int = 0
    claims_grounded: int = 0
    claims_ungrounded: int = 0
    # Inferred or absence claims with no ids: labeled for what they are,
    # so not ungrounded, but not backed by a cited row either.
    claims_uncited: int = 0
    claim_ids_stripped: int = 0
    absence_scope_conflicts: int = 0
    claims_malformed: int = 0
    claims_truncated: int = 0
    by_support: dict[str, int] = field(default_factory=dict)

    def merge(self, other: ClaimAudit) -> ClaimAudit:
        merged = ClaimAudit(by_support=dict(self.by_support))
        for name in (
            "claims_total", "claims_grounded", "claims_ungrounded",
            "claims_uncited", "claim_ids_stripped", "absence_scope_conflicts",
            "claims_malformed", "claims_truncated",
        ):
            setattr(merged, name, getattr(self, name) + getattr(other, name))
        for k, v in other.by_support.items():
            merged.by_support[k] = merged.by_support.get(k, 0) + v
        return merged

    def as_dict(self) -> dict[str, Any]:
        return {
            "claims_total": self.claims_total,
            "claims_grounded": self.claims_grounded,
            "claims_ungrounded": self.claims_ungrounded,
            "claims_uncited": self.claims_uncited,
            "claim_ids_stripped": self.claim_ids_stripped,
            "absence_scope_conflicts": self.absence_scope_conflicts,
            "claims_malformed": self.claims_malformed,
            "claims_truncated": self.claims_truncated,
            "by_support": dict(self.by_support),
        }


def _id_list(value: object) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _validate_one(
    raw: dict[str, Any],
    *,
    fact_ids: set[uuid.UUID],
    source_ids: set[uuid.UUID],
    completeness: str | None,
    default_support: str,
    audit: ClaimAudit,
    extra_keys: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    statement = raw.get("statement")
    if not isinstance(statement, str) or not statement.strip():
        audit.claims_malformed += 1
        return None
    kept_f, dropped_f = filter_fact_ids(_id_list(raw.get("fact_ids")), fact_ids)
    kept_s, dropped_s = filter_fact_ids(_id_list(raw.get("source_ids")), source_ids)
    kept_f, kept_s = kept_f[:MAX_IDS_PER_CLAIM], kept_s[:MAX_IDS_PER_CLAIM]
    audit.claim_ids_stripped += dropped_f + dropped_s

    claimed = raw.get("support")
    support = claimed if isinstance(claimed, str) and claimed in SUPPORT_VALUES else None
    entry: dict[str, Any] = {
        "statement": statement.strip()[:MAX_STATEMENT_CHARS],
        "fact_ids": kept_f,
        "source_ids": kept_s,
        "support": support or default_support,
        "ungrounded": False,
    }
    for key in extra_keys:
        value = raw.get(key)
        if isinstance(value, str):
            entry[key] = value[:MAX_STATEMENT_CHARS]
    if support is None and claimed is not None:
        # An unknown support value is read as the strictest one: a claim
        # that says something about the record and needs evidence.
        entry["support_claimed"] = (
            claimed[:64] if isinstance(claimed, str) else type(claimed).__name__
        )
    if dropped_f or dropped_s:
        entry["ids_stripped"] = dropped_f + dropped_s

    if entry["support"] == SUPPORT_ABSENT_IMPORTED and completeness != FULL_IMPORTED_RECORD:
        # "Not in your imported records" is only true after a search of
        # the whole imported record. Anything narrower was a retrieval
        # miss; say so on the claim instead of letting it stand.
        entry["support_claimed"] = SUPPORT_ABSENT_IMPORTED
        entry["support"] = SUPPORT_ABSENT_RETRIEVED
        entry["absence_scope_conflict"] = True
        entry["ungrounded"] = True
        audit.absence_scope_conflicts += 1

    has_ids = bool(kept_f or kept_s)
    if not has_ids and (entry["support"] == SUPPORT_DIRECT or dropped_f or dropped_s):
        # A direct claim needs evidence; any claim whose every cited id
        # was outside the evidence pointed at rows that do not exist here.
        entry["ungrounded"] = True

    audit.by_support[entry["support"]] = audit.by_support.get(entry["support"], 0) + 1
    if entry["ungrounded"]:
        audit.claims_ungrounded += 1
    elif has_ids:
        audit.claims_grounded += 1
    else:
        audit.claims_uncited += 1
    return entry


def validate_claims(
    claims: object,
    *,
    fact_ids: set[uuid.UUID],
    source_ids: set[uuid.UUID] | None = None,
    completeness: str | None = None,
    default_support: str = SUPPORT_DIRECT,
    extra_keys: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], ClaimAudit]:
    """Check each claim's ids against the evidence shown this turn.

    - ids outside `fact_ids` / `source_ids` are stripped and counted;
    - a `direct` claim left with no ids is kept and marked
      `ungrounded: true`, never presented as source-backed;
    - `absent_in_imported` is downgraded to `absent_in_retrieved` and
      marked `ungrounded` unless `completeness` is full_imported_record;
    - entries are rebuilt from known keys only, so a reply cannot store
      arbitrary fields on the saved answer.

    A missing or non-list `claims` returns `[]` (older prompt versions and
    replays have none).
    """
    audit = ClaimAudit()
    out: list[dict[str, Any]] = []
    if not isinstance(claims, list):
        if claims is not None:
            audit.claims_malformed += 1
        return out, audit
    if len(claims) > MAX_CLAIMS:
        audit.claims_truncated = len(claims) - MAX_CLAIMS
    for raw in claims[:MAX_CLAIMS]:
        if not isinstance(raw, dict):
            audit.claims_malformed += 1
            continue
        entry = _validate_one(
            raw, fact_ids=fact_ids, source_ids=source_ids or set(),
            completeness=completeness, default_support=default_support,
            audit=audit, extra_keys=extra_keys,
        )
        if entry is not None:
            out.append(entry)
    audit.claims_total = len(out)
    return out, audit


def validate_statements(
    statements: object,
    *,
    fact_ids: set[uuid.UUID],
    default_support: str,
    completeness: str | None = None,
) -> tuple[list[dict[str, Any]], ClaimAudit]:
    """`validate_claims` for brief `well_supported` / `uncertain` entries.

    Keeps `why_uncertain` and the older `unsupported: true` flag on an
    entry left with no fact_ids (set since the 2026-11-10 audit fix)."""
    out, audit = validate_claims(
        statements, fact_ids=fact_ids, completeness=completeness,
        default_support=default_support, extra_keys=("why_uncertain",),
    )
    for entry in out:
        entry.pop("source_ids", None)
        if not entry["fact_ids"]:
            entry["unsupported"] = True
    return out, audit


def filter_section_fact_ids(
    value: object, allowed: set[uuid.UUID],
) -> tuple[object, int]:
    """EI sections sometimes come back as `{summary, cited_fact_ids}`
    instead of a string; iOS shows those ids as evidence chips. Keep only
    ids that were shown."""
    if not isinstance(value, dict) or "cited_fact_ids" not in value:
        return value, 0
    raw = value.get("cited_fact_ids")
    kept, dropped = filter_fact_ids(raw if isinstance(raw, list) else [], allowed)
    if not isinstance(raw, list) and raw is not None:
        dropped += 1
    return {**value, "cited_fact_ids": kept}, dropped


def typed_citations_from_claims(
    accepted: list[dict[str, Any]], claims: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Top-level `{citation_type, subject_id}` list for chat and EI: the
    already accepted citations, then any validated claim id they lack.

    Old clients read only the flat list; this keeps it a superset of the
    claim-level evidence so the two can never disagree."""
    out = list(accepted)
    seen = {(c.get("citation_type"), c.get("subject_id")) for c in accepted}
    for claim in claims:
        for ctype, key in (("fact", "fact_ids"), ("source", "source_ids")):
            for sid in claim.get(key) or []:
                if (ctype, sid) in seen:
                    continue
                seen.add((ctype, sid))
                out.append({"citation_type": ctype, "subject_id": sid})
    return out


def fact_citations_from_claims(
    accepted: list[dict[str, Any]], claims: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Same as `typed_citations_from_claims` for the `{fact_id}` shape
    used by /api/ask and topic briefs."""
    out = list(accepted)
    seen = {str(c.get("fact_id")) for c in accepted}
    for claim in claims:
        for fid in claim.get("fact_ids") or []:
            if fid in seen:
                continue
            seen.add(fid)
            out.append({"fact_id": fid})
    return out


def citation_audit(
    flat: CitationAudit | None,
    claims: ClaimAudit,
    *,
    added_from_claims: int = 0,
) -> dict[str, Any]:
    """One audit dict for `structured_output.citation_audit`.

    Keeps the original `accepted` / `dropped` / `reasons` keys and adds
    the claim counts. `stripped_ids_count` is every id removed this
    turn: flat citations dropped plus ids stripped from claims.
    `citations_added_from_claims` counts claim ids the model left out of
    its flat list and OwnChart added back."""
    base: dict[str, Any] = flat.as_dict() if flat is not None else {
        "accepted": 0, "dropped": 0, "reasons": {},
    }
    return {
        **base,
        **claims.as_dict(),
        "stripped_ids_count": base["dropped"] + claims.claim_ids_stripped,
        "citations_added_from_claims": added_from_claims,
    }


# ---------------------------------------------------------------------------
# Overall claim label (ownchart#107)
#
# A SensemakingCandidate carries one docs/08 claim label for the whole
# answer. Event Intelligence used to stamp `source_backed` on every
# candidate, so an answer with ungrounded claims or fabricated ids still
# read as source-backed. The label is now derived from the checked claims
# and audit counts, never from what the model says about itself.

LABEL_SOURCE_BACKED = "source_backed"
LABEL_INFERRED = "inferred"
LABEL_UNKNOWN = "unknown"


def derive_claim_label(
    claims: list[dict[str, Any]],
    claim_audit: ClaimAudit,
    flat_audit: CitationAudit | None,
    *,
    cited: int,
) -> str:
    """Pick `source_backed`, `inferred` or `unknown` for a checked answer.

    `claims` and `claim_audit` come from `validate_claims` (with any later
    section-id stripping already added to `claim_ids_stripped`);
    `flat_audit` from `filter_citations`; `cited` is the number of
    citations left after checking.

    - Any ungrounded claim, or any id that named evidence the model was
      not shown (stripped from a claim or section, or dropped from the
      flat list as `not_in_evidence`): `unknown`. Part of the answer
      asserts support that is not there.
    - With claims: `source_backed` only when every claim that is not an
      absence claim is `direct` and kept its ids (at least one). An
      inference beside a cited fact makes the answer `inferred`, so the
      overall badge never vouches for the interpretation. Absence claims
      only: `unknown`.
    - `claims` sent but none usable (not a list, or every entry
      malformed): `unknown`; flat citations do not stand in for them.
    - Without claims (older prompts, or no claim about the record):
      `source_backed` when at least one citation survived, else `unknown`.
    """
    not_in_evidence = 0
    if flat_audit is not None:
        not_in_evidence = sum(
            n for reason, n in flat_audit.reasons.items()
            if reason.startswith("not_in_evidence:")
        )
    if (
        claim_audit.claims_ungrounded
        or claim_audit.claim_ids_stripped
        or not_in_evidence
        or any(c.get("ungrounded") for c in claims)
    ):
        return LABEL_UNKNOWN
    if claims:
        asserted = [
            c for c in claims
            if c.get("support") not in (SUPPORT_ABSENT_RETRIEVED, SUPPORT_ABSENT_IMPORTED)
        ]
        if not asserted:
            return LABEL_UNKNOWN
        if all(
            c.get("support") == SUPPORT_DIRECT and (c.get("fact_ids") or c.get("source_ids"))
            for c in asserted
        ):
            return LABEL_SOURCE_BACKED
        return LABEL_INFERRED
    if claim_audit.claims_malformed:
        return LABEL_UNKNOWN
    return LABEL_SOURCE_BACKED if cited > 0 else LABEL_UNKNOWN
