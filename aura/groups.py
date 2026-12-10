"""Lab Group Shared Consensus Feed Engine.

Computes group-level affinity rankings combining feedback from multiple research
group members (e.g., Durham cosmology group) with differential role weightings
for supervisors, collaborators, postdocs, PhD students, and general members.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

import numpy as np

from .database import PaperDatabase

logger = logging.getLogger(__name__)

ROLE_WEIGHTS: Dict[str, float] = {
    "supervisor": 2.0,
    "pi": 2.0,
    "collaborator": 1.5,
    "postdoc": 1.4,
    "phd_student": 1.2,
    "member": 1.0,
}

SUPERVISOR_ROLES = {"supervisor", "pi"}


def default_weight_for_role(role: str) -> float:
    """Return the default consensus weighting for a given lab group role."""
    return ROLE_WEIGHTS.get((role or "member").strip().lower(), 1.0)


def normalise_rating_signal(rating: int) -> tuple[float, float]:
    """Map an AURA rating value into (preference_score in [0, 1], signal_confidence).

    - 1..5 stars -> linear [0.0, 1.0] with confidence 1.0
    - 0 (explicit dislike) -> 0.0 with confidence 1.0
    - -1 (skip) -> 0.35 with calibrated attenuation 0.25
    """
    if rating >= 1:
        clamped = min(5, max(1, int(rating)))
        return (clamped - 1.0) / 4.0, 1.0
    if rating == -1:
        return 0.35, 0.25
    return 0.0, 1.0


class GroupConsensusEngine:
    """Computes weighted shared consensus feeds for research groups."""

    def __init__(self, db: PaperDatabase):
        self.db = db

    def compute_group_centroid(self, group_id: int) -> Optional[np.ndarray]:
        """Compute weighted L2-normalised embedding centroid of papers liked by group members."""
        ratings = self.db.get_group_member_ratings(group_id)
        if not ratings:
            return None

        weighted_vecs: List[np.ndarray] = []
        weights: List[float] = []
        paper_cache: Dict[str, Optional[np.ndarray]] = {}

        for row in ratings:
            rating = int(row["rating"])
            if rating < 4:
                continue
            arxiv_id = row["arxiv_id"]
            if arxiv_id not in paper_cache:
                paper_cache[arxiv_id] = self.db.get_embedding(arxiv_id)
            emb = paper_cache[arxiv_id]
            if emb is None:
                continue
            member_weight = float(row.get("weight") or default_weight_for_role(row.get("role", "member")))
            rating_boost = 1.2 if rating >= 5 else 1.0
            weighted_vecs.append(emb.astype(np.float32))
            weights.append(member_weight * rating_boost)

        if not weighted_vecs:
            return None

        stacked = np.stack(weighted_vecs, axis=0)
        w_arr = np.array(weights, dtype=np.float32)[:, None]
        centroid = np.sum(stacked * w_arr, axis=0) / max(float(np.sum(w_arr)), 1e-6)
        norm = float(np.linalg.norm(centroid))
        if norm <= 1e-8:
            return None
        return (centroid / norm).astype(np.float32)

    def get_consensus_feed(
        self,
        group_id: int,
        limit: int = 50,
        sort_by: str = "consensus",
        include_unrated_discovery: bool = True,
    ) -> Dict[str, Any]:
        """Return the weighted consensus paper feed and diagnostics for a research group."""
        group = self.db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "Group not found", "papers": [], "members": []}

        members = self.db.get_group_members(group_id)
        total_group_weight = sum(
            float(m.get("weight") or default_weight_for_role(m.get("role", "member")))
            for m in members
        )
        ratings_rows = self.db.get_group_member_ratings(group_id)
        centroid = self.compute_group_centroid(group_id)

        # Group ratings by arxiv_id
        by_paper: Dict[str, List[Dict[str, Any]]] = {}
        for row in ratings_rows:
            by_paper.setdefault(row["arxiv_id"], []).append(row)

        ranked_items: List[Dict[str, Any]] = []

        for arxiv_id, votes in by_paper.items():
            paper = self.db.get_paper(arxiv_id)
            if not paper:
                continue

            total_w = 0.0
            weighted_sum = 0.0
            supervisor_endorsed = False
            positive_count = 0
            raters_summary: List[Dict[str, Any]] = []
            scored_votes: List[tuple[float, float]] = []

            for v in votes:
                role = (v.get("role") or "member").lower()
                member_w = float(v.get("weight") or default_weight_for_role(role))
                rating_val = int(v["rating"])
                pref_score, signal_conf = normalise_rating_signal(rating_val)
                eff_w = member_w * signal_conf

                total_w += eff_w
                weighted_sum += pref_score * eff_w
                scored_votes.append((pref_score, eff_w))

                if rating_val >= 4:
                    positive_count += 1
                    if role in SUPERVISOR_ROLES:
                        supervisor_endorsed = True

                raters_summary.append(
                    {
                        "user_id": v["user_id"],
                        "email": v["email"],
                        "role": role,
                        "weight": round(member_w, 2),
                        "rating": rating_val,
                    }
                )

            if total_w <= 0:
                continue

            weighted_mean = weighted_sum / total_w
            variance = (
                sum(w * ((s - weighted_mean) ** 2) for s, w in scored_votes) / total_w
                if len(scored_votes) > 1
                else 0.0
            )
            weighted_std = math.sqrt(max(0.0, variance))
            agreement_ratio = round(max(0.0, 1.0 - min(1.0, weighted_std / 0.45)), 3)

            participation_ratio = min(1.0, total_w / max(total_group_weight, 1.0))

            # Optional group centroid cosine similarity
            centroid_affinity = 0.5
            if centroid is not None:
                emb = self.db.get_embedding(arxiv_id)
                if emb is not None:
                    emb_norm = float(np.linalg.norm(emb))
                    if emb_norm > 1e-8:
                        cos_sim = float(np.dot(emb / emb_norm, centroid))
                        centroid_affinity = max(0.0, min(1.0, (cos_sim + 1.0) / 2.0))

            # Consensus score combines weighted preference, multi-member breadth, supervisor signal, and centroid fit
            breadth_bonus = 0.12 * participation_ratio
            supervisor_bonus = 0.08 if supervisor_endorsed else 0.0
            consensus_score = (
                0.72 * weighted_mean
                + 0.12 * centroid_affinity
                + breadth_bonus
                + supervisor_bonus
            )
            consensus_score = round(max(0.0, min(1.0, consensus_score)), 4)

            if len(votes) >= 2 and agreement_ratio < 0.55:
                badge = "Contested"
            elif len(votes) >= 2 and weighted_mean >= 0.72 and agreement_ratio >= 0.70:
                badge = "Strong Consensus"
            elif supervisor_endorsed:
                badge = "Supervisor Pick"
            elif weighted_mean >= 0.55:
                badge = "Group Interest"
            else:
                badge = "Low Priority"

            item = dict(paper)
            item.update(
                {
                    "consensus_score": consensus_score,
                    "consensus_percent": int(round(consensus_score * 100)),
                    "weighted_rating": round(1.0 + 4.0 * weighted_mean, 2),
                    "best_rating": max(int(v["rating"]) for v in votes),
                    "rater_count": len(votes),
                    "positive_count": positive_count,
                    "agreement_ratio": agreement_ratio,
                    "supervisor_endorsed": supervisor_endorsed,
                    "consensus_badge": badge,
                    "centroid_affinity": round(centroid_affinity, 3),
                    "raters": sorted(raters_summary, key=lambda r: (-r["weight"], -r["rating"])),
                }
            )
            ranked_items.append(item)

        # Optionally include top unrated papers aligned with group centroid for discovery
        if include_unrated_discovery and centroid is not None and len(ranked_items) < limit:
            rated_ids = set(by_paper.keys())
            candidates = self.db.get_papers_with_embeddings()
            discovery: List[tuple[float, Dict[str, Any]]] = []
            for p, emb in candidates:
                if p["arxiv_id"] in rated_ids:
                    continue
                emb_norm = float(np.linalg.norm(emb))
                if emb_norm <= 1e-8:
                    continue
                cos_sim = float(np.dot(emb / emb_norm, centroid))
                if cos_sim < 0.25:
                    continue
                affinity = max(0.0, min(1.0, (cos_sim + 1.0) / 2.0))
                score = round(0.55 * affinity, 4)
                item = dict(p)
                item.update(
                    {
                        "consensus_score": score,
                        "consensus_percent": int(round(score * 100)),
                        "weighted_rating": 0.0,
                        "best_rating": 0,
                        "rater_count": 0,
                        "positive_count": 0,
                        "agreement_ratio": 1.0,
                        "supervisor_endorsed": False,
                        "consensus_badge": "Group Discovery",
                        "centroid_affinity": round(affinity, 3),
                        "raters": [],
                    }
                )
                discovery.append((score, item))
            discovery.sort(key=lambda x: x[0], reverse=True)
            needed = max(0, min(10, limit - len(ranked_items)))
            ranked_items.extend(item for _, item in discovery[:needed])

        if sort_by == "supervisor_picks":
            ranked_items.sort(
                key=lambda p: (not p["supervisor_endorsed"], -p["consensus_score"], p.get("published", "")),
            )
        elif sort_by == "contested":
            ranked_items.sort(
                key=lambda p: (p["rater_count"] < 2, p["agreement_ratio"], -p["rater_count"]),
            )
        elif sort_by == "recent":
            ranked_items.sort(key=lambda p: p.get("published", ""), reverse=True)
        else:
            ranked_items.sort(
                key=lambda p: (-p["consensus_score"], -p["rater_count"], p.get("published", "")),
            )

        return {
            "ok": True,
            "group": group,
            "members": members,
            "role_weights": ROLE_WEIGHTS,
            "total_group_weight": round(total_group_weight, 2),
            "papers": ranked_items[:limit],
            "total": len(ranked_items),
        }
