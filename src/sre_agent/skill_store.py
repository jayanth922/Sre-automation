#!/usr/bin/env python3
"""
Skill memory — the self-improving loop.

When a remediation is applied for an incident, it is recorded as a **skill**
keyed by the incident's signature (alert / service / failure class). When a
similar incident recurs, the agent can retrieve the matching skill and
propose "apply the fix that worked last time" instead of re-reasoning from
scratch — and each recurrence increments the skill's success count, so the
most battle-tested fix rises to the top. First-party and independent of the
actor backend (see src/sre_agent/actor_runtime.py).

This complements the existing Qdrant incident memory (semantic recall of past
incidents); skills are the *actionable* distillation — the concrete remediation
steps that resolved a class of incident.

Pure/stdlib and backend-agnostic (in-memory default) so it is fully testable; a
Qdrant/DB-backed store can be swapped in behind the same interface later.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

try:
    from qdrant_client import QdrantClient
    from qdrant_client.models import (
        Distance,
        FieldCondition,
        Filter,
        MatchValue,
        PointStruct,
        VectorParams,
    )
    QDRANT_AVAILABLE = True
except ImportError:
    QDRANT_AVAILABLE = False
    QdrantClient = None

logger = logging.getLogger(__name__)

# Qdrant collection for skill semantic recall — a separate collection from
# memory_store.py's sre_incidents_v2 (different point schema: one skill_id per
# point, not one per incident) but the same self-hosted Qdrant instance, so
# enabling this costs no extra infra (see infra/local/docker-compose.yaml).
SKILLS_COLLECTION = "sre_skills_v1"

# Cosine floor applied at the Qdrant query itself — a cheap pre-filter so
# obviously-irrelevant points are never deserialised or resolved to skills.
_SEMANTIC_QUERY_FLOOR = 0.3

# Cosine floor for a semantic hit to be *admitted* when the keyword pass already
# rejected it. Deliberately not find_matching()'s `threshold`: that grades
# match_score, which is additive (0.5 failure class + 0.3 service + 0.2 alert
# name), so threshold=0.5 means precisely "same failure class". Cosine over
# signature_text() is a different scale that merely shares the 0..1 range, and
# reusing 0.5 there admitted essentially everything.
#
# Measured over all 231 pairs of the 22 v2 benchmark signatures with the
# production embedding model (evals/benchmarks/calibrate_semantic_floor.py), the two
# populations separate cleanly with no overlap:
#
#     same failure class (n=70)       min 0.851   p50 0.898   max 1.000
#     different failure class (n=161) min 0.564   p50 0.680   max 0.764
#
# 0.80 sits inside that gap: it admits 0/161 wrong-class pairs while keeping
# 70/70 same-class ones. The previous behaviour — reusing threshold=0.5 —
# admitted all 161. Re-run the calibration if the embedding model or
# signature_text() changes; the script fails if the gap no longer holds.
_SEMANTIC_MATCH_FLOOR = 0.80

# Stable namespace for deriving Qdrant point IDs from skill_id (uuid5 is
# deterministic across processes; distinct from memory_store.py's namespace so
# the two collections' IDs can never collide if ever queried together).
_SKILL_POINT_NAMESPACE = uuid.UUID("2e6a2f3c-8b1e-4b9f-a6b0-4c9f2a7d5e31")


def _skill_point_id(skill_id: str) -> str:
    return str(uuid.uuid5(_SKILL_POINT_NAMESPACE, skill_id))


def signature_text(signature: "IncidentSignature", notes: str = "") -> str:
    """Text representation of a skill's problem signature, for embedding.

    Combines the fields match_score() already reasons about (failure_class,
    service, alert_name) plus free-text notes, so semantic search can catch
    incidents match_score's fixed keyword taxonomy misses — e.g. a novel
    alert name/description that means the same thing as a past incident but
    shares no keyword with it.
    """
    parts = [signature.failure_class, signature.service, signature.alert_name]
    if notes:
        parts.append(notes)
    return " | ".join(p for p in parts if p and p.lower() != "unknown")


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


# Map alert-name keywords to a coarse failure class (the taxonomy in
# docs/ACT_PHASE_DESIGN.md §6). This is what lets a skill generalize across
# differently-named alerts of the same underlying kind.
_FAILURE_CLASS_KEYWORDS = {
    "crashloop": "crashloop",
    "oom": "oom",
    "memory": "oom",
    "imagepull": "imagepull",
    "latency": "latency",
    "slow": "latency",
    "error": "high_error_rate",
    "provider": "dependency",
    "dependency": "dependency",
    "saturation": "saturation",
    "cpu": "saturation",
    "deploy": "bad_deploy",
    "rollout": "bad_deploy",
}


def _failure_class(alert_name: str) -> str:
    n = (alert_name or "").lower()
    for kw, cls in _FAILURE_CLASS_KEYWORDS.items():
        if kw in n:
            return cls
    return "unknown"


@dataclass(frozen=True)
class IncidentSignature:
    alert_name: str
    service: str
    failure_class: str
    organization_id: str = ""
    cluster_id: str = ""

    def key(self) -> str:
        return (
            f"{self.organization_id}|{self.cluster_id}|"
            f"{self.alert_name.lower()}|{self.service.lower()}|{self.failure_class}"
        )


@dataclass
class Skill:
    skill_id: str
    signature: IncidentSignature
    actions: List[Dict[str, Any]]  # [{action_type, target, parameters?}]
    source_incident_id: Optional[str] = None
    success_count: int = 1
    notes: str = ""
    outcome: str = "verified_success"
    verification_status: Optional[str] = None
    reviewer_id: Optional[str] = None
    run_manifest_sha256: Optional[str] = None
    config_fingerprint: Optional[str] = None
    invalidated: bool = False
    invalidation_reason: Optional[str] = None

    def brief(self) -> Dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "failure_class": self.signature.failure_class,
            "service": self.signature.service,
            "actions": [a.get("action_type") for a in self.actions],
            "success_count": self.success_count,
            "outcome": self.outcome,
            "verification_status": self.verification_status,
            "invalidated": self.invalidated,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "signature": {
                "alert_name": self.signature.alert_name,
                "service": self.signature.service,
                "failure_class": self.signature.failure_class,
                "organization_id": self.signature.organization_id,
                "cluster_id": self.signature.cluster_id,
            },
            "actions": self.actions,
            "source_incident_id": self.source_incident_id,
            "success_count": self.success_count,
            "notes": self.notes,
            "outcome": self.outcome,
            "verification_status": self.verification_status,
            "reviewer_id": self.reviewer_id,
            "run_manifest_sha256": self.run_manifest_sha256,
            "config_fingerprint": self.config_fingerprint,
            "invalidated": self.invalidated,
            "invalidation_reason": self.invalidation_reason,
        }

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "Skill":
        sig = d.get("signature", {})
        return Skill(
            skill_id=d["skill_id"],
            signature=IncidentSignature(
                sig.get("alert_name", ""),
                sig.get("service", ""),
                sig.get("failure_class", ""),
                sig.get("organization_id", ""),
                sig.get("cluster_id", ""),
            ),
            actions=d.get("actions", []),
            source_incident_id=d.get("source_incident_id"),
            success_count=int(d.get("success_count", 1)),
            notes=d.get("notes", ""),
            outcome=str(d.get("outcome", "verified_success") or "verified_success"),
            verification_status=d.get("verification_status"),
            reviewer_id=d.get("reviewer_id"),
            run_manifest_sha256=d.get("run_manifest_sha256"),
            config_fingerprint=d.get("config_fingerprint"),
            invalidated=bool(d.get("invalidated", False)),
            invalidation_reason=d.get("invalidation_reason"),
        )


def signature_from_alert(
    alert: Any,
    *,
    organization_id: Optional[str] = None,
    cluster_id: Optional[str] = None,
) -> IncidentSignature:
    """Derive an incident signature from an alert context (dict or object)."""
    alert_name = str(
        _get(alert, "alert_name", "")
        or _get(_get(alert, "labels", {}) or {}, "alertname", "")
        or "unknown"
    )
    labels = _get(alert, "labels", {}) or {}
    service = str(labels.get("service") or labels.get("app") or "unknown")
    return IncidentSignature(
        alert_name=alert_name,
        service=service,
        failure_class=_failure_class(alert_name),
        organization_id=str(organization_id or ""),
        cluster_id=str(cluster_id or ""),
    )


def match_score(a: IncidentSignature, b: IncidentSignature) -> float:
    """Similarity in [0,1]: failure class dominates, then service, then exact name."""
    score = 0.0
    if a.failure_class == b.failure_class and a.failure_class != "unknown":
        score += 0.5
    if a.service == b.service and a.service != "unknown":
        score += 0.3
    if a.alert_name.lower() == b.alert_name.lower():
        score += 0.2
    return score


class InMemorySkillStore:
    """Process-local skill store. Merges recurrences (success_count compounds)."""

    def __init__(self) -> None:
        self._skills: Dict[str, Skill] = {}
        self._negatives: Dict[str, Dict[str, Any]] = {}

    def add(self, skill: Skill) -> Skill:
        if skill.invalidated or skill.outcome != "verified_success":
            raise ValueError("only verified successful skills may be promoted")
        if (
            not skill.verification_status
            or str(skill.verification_status).upper() != "RESOLVED"
        ):
            raise ValueError("skills require RESOLVED verification provenance")
        if not skill.source_incident_id:
            raise ValueError("skills require a verified source incident_id")
        key = skill.signature.key()
        existing = self._skills.get(key)
        if existing and not existing.invalidated:
            existing.success_count += 1
            existing.actions = skill.actions or existing.actions
            existing.source_incident_id = (
                skill.source_incident_id or existing.source_incident_id
            )
            existing.verification_status = (
                skill.verification_status or existing.verification_status
            )
            existing.reviewer_id = skill.reviewer_id or existing.reviewer_id
            existing.run_manifest_sha256 = (
                skill.run_manifest_sha256 or existing.run_manifest_sha256
            )
            existing.config_fingerprint = (
                skill.config_fingerprint or existing.config_fingerprint
            )
            return existing
        self._skills[key] = skill
        return skill

    def add_negative(self, exemplar: Dict[str, Any]) -> Dict[str, Any]:
        exemplar_id = str(exemplar.get("exemplar_id") or "").strip()
        if not exemplar_id:
            raise ValueError("negative exemplar_id is required")
        self._negatives[exemplar_id] = dict(exemplar)
        return self._negatives[exemplar_id]

    def invalidate(
        self,
        skill_id: str,
        *,
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Optional[Skill]:
        for skill in self._skills.values():
            if skill.skill_id != skill_id:
                continue
            skill.invalidated = True
            skill.invalidation_reason = reason
            if evidence:
                skill.notes = (
                    f"{skill.notes}\ninvalidated:{json_dumps(evidence)}"
                    if skill.notes
                    else f"invalidated:{json_dumps(evidence)}"
                )
            return skill
        return None

    def find_matching(
        self, signature: IncidentSignature, threshold: float = 0.5
    ) -> List[Tuple[Skill, float]]:
        """Recall verified skills for this signature, recording the call shape.

        Instrumented here rather than in each subclass so the semantic store's
        `super()` call cannot double-count. `requested` is the candidate pool
        actually considered — with a store this small the useful ratio is
        "scanned N, returned M", not "asked for k".
        """
        # tests/test_skill_store.py loads this module by file path, so there is
        # no parent package for a relative import to resolve against. The
        # absolute fallback keeps the instrumentation exercised under that
        # loader instead of silently disappearing from the tests that cover it;
        # retrieval_metrics is pure stdlib, so importing it costs nothing.
        try:
            from .retrieval_metrics import SKILL_STORE, track_retrieval
        except ImportError:
            from sre_agent.retrieval_metrics import SKILL_STORE, track_retrieval

        with track_retrieval(
            SKILL_STORE,
            requested=len(self._skills),
            threshold=threshold,
            tenant_scoped=bool(signature.organization_id),
        ) as observed:
            hits = self._find_matching(signature, threshold, observed)
            observed["scores"] = [score for _, score in hits]
            return hits

    def _find_matching(
        self,
        signature: IncidentSignature,
        threshold: float,
        observed: Dict[str, Any],
    ) -> List[Tuple[Skill, float]]:
        # Tenant/cluster scope is a hard boundary, not a similarity signal: a
        # skill learned from one org's or cluster's incidents must never be
        # proposed into another's investigation, so it's filtered out here
        # before match_score ever runs, not merely ranked lower.
        scored = [
            (s, match_score(signature, s.signature))
            for s in self._skills.values()
            if not s.invalidated
            and s.outcome == "verified_success"
            and s.signature.organization_id == signature.organization_id
            and s.signature.cluster_id == signature.cluster_id
        ]
        hits = [(s, sc) for s, sc in scored if sc >= threshold]
        hits.sort(key=lambda t: (t[1], t[0].success_count), reverse=True)
        return hits

    def all(self) -> List[Skill]:
        return list(self._skills.values())

    def negatives(self) -> List[Dict[str, Any]]:
        return list(self._negatives.values())

    def _skill_by_id(self, skill_id: str) -> Optional[Skill]:
        # self._skills is keyed by signature.key(), not skill_id — a small
        # linear scan (store sizes are one entry per failure-class/service
        # combo, not per-incident) is simpler than maintaining a second index.
        for skill in self._skills.values():
            if skill.skill_id == skill_id:
                return skill
        return None


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class JsonSkillStore(InMemorySkillStore):
    """Skill store persisted to a JSON file — survives process restarts.

    Same interface as InMemorySkillStore; loads on init and saves on every add.
    A DB/Qdrant-backed store can drop in behind the same interface later.
    """

    def __init__(self, path: str) -> None:
        super().__init__()
        import os

        self.path = path
        self._load()
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)

    def _load(self) -> None:
        import json
        import os

        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, list):
                skills = payload
                negatives = []
            elif isinstance(payload, dict):
                skills = payload.get("skills", [])
                negatives = payload.get("negatives", [])
            else:
                return
            for d in skills:
                skill = Skill.from_dict(d)
                self._skills[skill.signature.key()] = skill
            for negative in negatives:
                if isinstance(negative, dict) and negative.get("exemplar_id"):
                    self._negatives[str(negative["exemplar_id"])] = dict(negative)
        except Exception as e:  # corrupt/partial file → start empty, don't crash
            logger.warning(f"SkillStore: could not load {self.path}: {e}")

    # Why the last write did not reach the file, or None. The write stays
    # best-effort; this lets the act report say the lesson was not kept.
    last_save_error: Optional[str] = None

    def _save(self) -> None:
        import json

        self.last_save_error = None
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "skills": [s.to_dict() for s in self._skills.values()],
                        "negatives": list(self._negatives.values()),
                    },
                    f,
                    indent=2,
                )
        except Exception as e:
            self.last_save_error = type(e).__name__
            logger.warning(f"SkillStore: could not persist {self.path}: {e}")

    def add(self, skill: Skill) -> Skill:
        stored = super().add(skill)
        self._save()
        return stored

    def add_negative(self, exemplar: Dict[str, Any]) -> Dict[str, Any]:
        stored = super().add_negative(exemplar)
        self._save()
        return stored

    def invalidate(
        self,
        skill_id: str,
        *,
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Optional[Skill]:
        skill = super().invalidate(skill_id, reason=reason, evidence=evidence)
        if skill is not None:
            self._save()
        return skill


class SemanticSkillStore(JsonSkillStore):
    """JSON-persisted skill store with Qdrant-backed semantic recall.

    ``find_matching()``'s keyword scoring (failure_class/service/alert_name
    equality via ``match_score``) stays the source of truth — it is exact,
    cheap, and requires no external service. This class *adds* a second,
    independent recall path: skills are also embedded and indexed in Qdrant
    (same self-hosted instance memory_store.py already uses), so an incident
    whose wording doesn't hit any of skill_store.py's fixed failure-class
    keywords can still surface a semantically similar past skill.

    Guarded: any Qdrant/embedding failure — at init or per-call — degrades to
    the inherited keyword-only behavior rather than raising, so this is safe
    to make the platform default (mirrors src/sre_agent/litellm_backend.py's
    fallback-on-failure convention).
    """

    def __init__(self, path: str, qdrant_url: Optional[str] = None) -> None:
        super().__init__(path)
        self._qdrant: Optional["QdrantClient"] = None
        self._embed_text = None
        self._semantic_available = False
        self._init_semantic(qdrant_url)

    def _init_semantic(self, qdrant_url: Optional[str]) -> None:
        if not QDRANT_AVAILABLE:
            logger.info("SkillStore: qdrant-client not installed; keyword-only recall")
            return
        try:
            try:
                from .embedding import embed_text
            except ImportError:  # direct-file unit-test loading has no package context
                from sre_agent.embedding import embed_text

            url = qdrant_url or os.getenv("QDRANT_URL", "http://localhost:6333")
            # No version check on a thread of its own: see memory_store.
            client = QdrantClient(url=url, timeout=10, check_compatibility=False)
            client.get_collections()  # connectivity check
            embed_text("startup healthcheck")  # confirms the embedding model loads

            self._qdrant = client
            self._embed_text = embed_text
            self._ensure_collection()
            self._semantic_available = True
            self._backfill_index()
            logger.info("SkillStore: semantic recall enabled (%s)", SKILLS_COLLECTION)
        except Exception as e:
            logger.warning(
                f"SkillStore: semantic recall unavailable ({e}); falling back to keyword-only match"
            )
            self._qdrant = None
            self._semantic_available = False

    def _ensure_collection(self) -> None:
        try:
            from .embedding import EMBEDDING_DIM
        except ImportError:  # direct-file unit-test loading has no package context
            from sre_agent.embedding import EMBEDDING_DIM

        names = [c.name for c in self._qdrant.get_collections().collections]
        if SKILLS_COLLECTION not in names:
            self._qdrant.create_collection(
                collection_name=SKILLS_COLLECTION,
                vectors_config=VectorParams(size=EMBEDDING_DIM, distance=Distance.COSINE),
            )

    def _index_skill(self, skill: Skill) -> None:
        if not self._semantic_available:
            return
        try:
            vector = self._embed_text(signature_text(skill.signature, skill.notes))
            payload = {
                "skill_id": skill.skill_id,
                "organization_id": skill.signature.organization_id,
                "cluster_id": skill.signature.cluster_id,
            }
            self._qdrant.upsert(
                collection_name=SKILLS_COLLECTION,
                points=[PointStruct(id=_skill_point_id(skill.skill_id), vector=vector, payload=payload)],
            )
        except Exception as e:
            logger.warning(f"SkillStore: failed to index skill '{skill.skill_id}' for semantic recall: {e}")

    def _backfill_index(self) -> None:
        # Skills loaded from the JSON file (i.e. from before semantic recall
        # existed, or from a run where Qdrant was briefly unavailable) have no
        # Qdrant point yet — index them now so recall doesn't silently miss
        # anything already on disk.
        for skill in self._skills.values():
            if not skill.invalidated and skill.outcome == "verified_success":
                self._index_skill(skill)

    def add(self, skill: Skill) -> Skill:
        stored = super().add(skill)
        self._index_skill(stored)
        return stored

    def invalidate(
        self,
        skill_id: str,
        *,
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Optional[Skill]:
        skill = super().invalidate(skill_id, reason=reason, evidence=evidence)
        if skill is not None and self._semantic_available:
            try:
                self._qdrant.delete(
                    collection_name=SKILLS_COLLECTION,
                    points_selector=[_skill_point_id(skill_id)],
                )
            except Exception as e:
                logger.warning(f"SkillStore: failed to remove '{skill_id}' from semantic index: {e}")
        return skill

    def _find_matching(
        self,
        signature: IncidentSignature,
        threshold: float,
        observed: Dict[str, Any],
    ) -> List[Tuple[Skill, float]]:
        # Two recall paths on two different scales, kept apart. Keyword hits are
        # graded by match_score against `threshold`; semantic hits by cosine
        # against _SEMANTIC_MATCH_FLOOR. A score from one scale is never
        # compared with, nor substituted for, a score from the other: a skill
        # the keyword pass admitted keeps its match_score even if Qdrant also
        # returns it, and the tiered ordering below puts every keyword hit ahead
        # of every semantic-only one. So semantic recall can add a candidate the
        # keyword pass missed — the whole reason this subclass exists — but can
        # never outrank or rescore a real signature match.
        keyword: Dict[str, Tuple[Skill, float]] = {
            s.skill_id: (s, sc)
            for s, sc in super()._find_matching(signature, threshold, observed)
        }
        semantic: List[Tuple[Skill, float]] = []

        if not self._semantic_available:
            observed["error"] = "semantic index unavailable; keyword-only recall"
        else:
            try:
                query_vector = self._embed_text(signature_text(signature))
                tenant_filter = Filter(
                    must=[
                        FieldCondition(
                            key="organization_id", match=MatchValue(value=signature.organization_id)
                        ),
                        FieldCondition(key="cluster_id", match=MatchValue(value=signature.cluster_id)),
                    ]
                )
                response = self._qdrant.query_points(
                    collection_name=SKILLS_COLLECTION,
                    query=query_vector,
                    limit=10,
                    score_threshold=_SEMANTIC_QUERY_FLOOR,
                    query_filter=tenant_filter,
                )
                for point in response.points:
                    skill_id = point.payload.get("skill_id")
                    skill = self._skill_by_id(skill_id) if skill_id else None
                    if skill is None or skill.invalidated or skill.outcome != "verified_success":
                        continue
                    if skill.skill_id in keyword or point.score < _SEMANTIC_MATCH_FLOOR:
                        continue
                    semantic.append((skill, point.score))
            except Exception as e:
                logger.warning(
                    f"SkillStore: semantic recall query failed ({e}); using keyword-only matches"
                )
                observed["error"] = f"semantic recall failed: {type(e).__name__}: {e}"

        def rank(pair: Tuple[Skill, float]) -> Tuple[float, int]:
            return (pair[1], pair[0].success_count)

        if semantic:
            # Scores below are on two scales; record how many are cosines so the
            # retrieval metrics aren't read as one distribution.
            observed["semantic_only"] = len(semantic)
        return sorted(keyword.values(), key=rank, reverse=True) + sorted(
            semantic, key=rank, reverse=True
        )


_GLOBAL_STORE: Optional[InMemorySkillStore] = None


def get_skill_store() -> InMemorySkillStore:
    """Process store. JSON-backed + semantic recall when SKILL_STORE_PATH is
    set (falling back to keyword-only if Qdrant/embeddings aren't reachable),
    else a process-local in-memory dict.
    """
    global _GLOBAL_STORE
    if _GLOBAL_STORE is None:
        path = os.getenv("SKILL_STORE_PATH")
        _GLOBAL_STORE = SemanticSkillStore(path) if path else InMemorySkillStore()
    return _GLOBAL_STORE


def skill_from_remediation(
    alert: Any,
    actions: List[Dict[str, Any]],
    incident_id: Optional[str],
    *,
    organization_id: Optional[str] = None,
    cluster_id: Optional[str] = None,
    verification_status: str = "RESOLVED",
    reviewer_id: Optional[str] = None,
    run_manifest_sha256: Optional[str] = None,
    config_fingerprint: Optional[str] = None,
) -> Skill:
    sig = signature_from_alert(
        alert, organization_id=organization_id, cluster_id=cluster_id
    )
    skill_id = f"skill-{sig.organization_id or 'default'}-{sig.cluster_id or 'default'}-{sig.failure_class}-{sig.service}"
    return Skill(
        skill_id=skill_id,
        signature=sig,
        actions=actions,
        source_incident_id=incident_id,
        verification_status=verification_status,
        reviewer_id=reviewer_id,
        run_manifest_sha256=run_manifest_sha256,
        config_fingerprint=config_fingerprint,
        outcome="verified_success",
    )


def record_successful_remediation(
    store: InMemorySkillStore,
    alert: Any,
    executed_actions: List[Dict[str, Any]],
    incident_id: Optional[str] = None,
    *,
    organization_id: Optional[str] = None,
    cluster_id: Optional[str] = None,
    verification_status: str = "RESOLVED",
    reviewer_id: Optional[str] = None,
    run_manifest_sha256: Optional[str] = None,
    config_fingerprint: Optional[str] = None,
) -> Optional[Skill]:
    """Record live-verified remediation actions as a reusable skill."""
    if not executed_actions:
        return None
    skill = skill_from_remediation(
        alert,
        executed_actions,
        incident_id,
        organization_id=organization_id,
        cluster_id=cluster_id,
        verification_status=verification_status,
        reviewer_id=reviewer_id,
        run_manifest_sha256=run_manifest_sha256,
        config_fingerprint=config_fingerprint,
    )
    stored = store.add(skill)
    logger.info(
        f"🧠 SkillStore: recorded '{stored.skill_id}' (success_count={stored.success_count})"
    )
    return stored


def propose_skills(
    store: InMemorySkillStore,
    alert: Any,
    limit: int = 3,
    threshold: float = 0.5,
    *,
    organization_id: Optional[str] = None,
    cluster_id: Optional[str] = None,
) -> List[Skill]:
    """Retrieve prior skills that match the current incident, best-first."""
    sig = signature_from_alert(
        alert, organization_id=organization_id, cluster_id=cluster_id
    )
    return [s for s, _ in store.find_matching(sig, threshold=threshold)][:limit]


def format_skills_for_prompt(skills: List[Skill]) -> str:
    if not skills:
        return ""
    lines = ["## 🧠 Learned skills for this incident class (apply if still valid):"]
    for s in skills:
        acts = ", ".join(a.get("action_type", "?") for a in s.actions)
        lines.append(f"- **{s.skill_id}** (worked {s.success_count}×): {acts}")
    return "\n".join(lines) + "\n"
