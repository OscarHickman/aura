"""On-Device Edge Inference Manifest, Weight Distillation & ONNX Export.

Provides compact, mobile-ready representations of a user's preference network,
positive/negative embedding prototypes, and ONNX sentence-transformer metadata
so the AURA mobile app can score papers and compute similarity locally without
network round-trips.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import torch
import torch.nn as nn

from .model import PreferenceModel
from .timeutil import utcnow

logger = logging.getLogger(__name__)

# Default quantized ONNX sentence-transformer specification matching AURA's MiniLM embeddings
ONNX_EMBEDDING_MODELS: Dict[str, Dict[str, Any]] = {
    "all-MiniLM-L6-v2": {
        "model_id": "all-MiniLM-L6-v2",
        "onnx_repo": "Xenova/all-MiniLM-L6-v2",
        "onnx_url": "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model_quantized.onnx",
        "vocab_url": "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/vocab.txt",
        "embedding_dim": 384,
        "max_seq_length": 128,
        "pooling": "mean_l2",
        "quantization": "int8",
        "approx_size_mb": 23.0,
        "inputs": ["input_ids", "attention_mask", "token_type_ids"],
        "output": "last_hidden_state",
    },
    "all-mpnet-base-v2": {
        "model_id": "all-mpnet-base-v2",
        "onnx_repo": "Xenova/all-mpnet-base-v2",
        "onnx_url": "https://huggingface.co/Xenova/all-mpnet-base-v2/resolve/main/onnx/model_quantized.onnx",
        "vocab_url": "https://huggingface.co/Xenova/all-mpnet-base-v2/resolve/main/vocab.txt",
        "embedding_dim": 768,
        "max_seq_length": 128,
        "pooling": "mean_l2",
        "quantization": "int8",
        "approx_size_mb": 110.0,
        "inputs": ["input_ids", "attention_mask"],
        "output": "last_hidden_state",
    },
}

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "using", "based", "study", "paper", "results", "show",
    "which", "into", "their", "these", "our", "can", "also", "more", "than",
    "between", "over", "under", "about", "been", "being", "such", "both",
    "used", "use", "model", "models", "data", "analysis", "method", "new",
}


def export_preference_mlp_weights(
    pref_model: PreferenceModel, decimals: int = 5
) -> List[Dict[str, Any]]:
    """Export PaperPreferenceNet Linear layers as compact float arrays for on-device inference."""
    layers: List[Dict[str, Any]] = []
    linear_modules = [m for m in pref_model.model.net if isinstance(m, nn.Linear)]
    total = len(linear_modules)
    for idx, mod in enumerate(linear_modules):
        weight_arr = np.round(mod.weight.detach().cpu().numpy().astype(np.float32), decimals)
        bias_arr = np.round(mod.bias.detach().cpu().numpy().astype(np.float32), decimals)
        layers.append(
            {
                "in_features": int(mod.in_features),
                "out_features": int(mod.out_features),
                "activation": "sigmoid" if idx == total - 1 else "relu",
                "weight": weight_arr.tolist(),
                "bias": bias_arr.tolist(),
            }
        )
    return layers


def export_preference_head_onnx(
    pref_model: PreferenceModel, output_path: Path
) -> Dict[str, Any]:
    """Export PaperPreferenceNet to an ONNX file if ONNX runtime export is available."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    pref_model.model.eval()
    dummy_input = torch.zeros((1, pref_model.embedding_dim), dtype=torch.float32, device=pref_model.device)
    try:
        torch.onnx.export(
            pref_model.model,
            (dummy_input,),
            str(output_path),
            input_names=["embedding"],
            output_names=["preference_score"],
            dynamic_axes={"embedding": {0: "batch_size"}, "preference_score": {0: "batch_size"}},
            opset_version=17,
        )
        return {
            "ok": True,
            "path": str(output_path),
            "size_bytes": output_path.stat().st_size,
            "embedding_dim": pref_model.embedding_dim,
        }
    except Exception as exc:
        logger.info(f"ONNX export unavailable in current Python environment: {exc}")
        return {
            "ok": False,
            "error": str(exc),
            "fallback": "json_mlp_weights",
        }


def build_edge_model_manifest(
    embedding_model: str = "all-MiniLM-L6-v2",
    embedding_dim: int = 384,
    onnx_head_available: bool = False,
) -> Dict[str, Any]:
    """Build the edge model manifest consumed by the mobile ONNX Runtime engine."""
    spec = dict(
        ONNX_EMBEDDING_MODELS.get(
            embedding_model,
            ONNX_EMBEDDING_MODELS["all-MiniLM-L6-v2"],
        )
    )
    spec["embedding_dim"] = embedding_dim
    return {
        "schema_version": 1,
        "runtime": "onnxruntime-react-native",
        "fallback_runtime": "local-js-mlp-and-hash",
        "embedding_model": spec,
        "preference_head": {
            "format": "onnx" if onnx_head_available else "json_mlp",
            "profile_endpoint": "/api/edge/profile",
            "onnx_endpoint": "/api/edge/preference.onnx" if onnx_head_available else None,
        },
        "generated_at": utcnow().isoformat(),
    }


def _extract_domain_terms(papers: List[Dict[str, Any]], top_k: int = 40) -> Dict[str, float]:
    """Extract normalized term weights from a list of papers for lightweight offline scoring."""
    counts: Counter[str] = Counter()
    for p in papers:
        text = f"{p.get('title', '')} {p.get('abstract', '')}".lower()
        tokens = re.findall(r"[a-z][a-z0-9_-]{2,}", text)
        for tok in tokens:
            if tok not in _STOPWORDS:
                counts[tok] += 1
    if not counts:
        return {}
    max_c = float(counts.most_common(1)[0][1])
    return {tok: round(cnt / max_c, 4) for tok, cnt in counts.most_common(top_k)}


def build_user_edge_profile(
    engine: Any,
    user_id: int = 1,
    include_mlp_weights: bool = True,
) -> Dict[str, Any]:
    """Build the authenticated user's compact on-device preference profile."""
    pref_model: PreferenceModel = engine.get_user_preference_model(user_id)
    emb_dim = int(pref_model.embedding_dim)

    # Compute positive & negative centroids from user's rated papers
    embs, labels, weights = engine.db.get_weighted_training_data(user_id=user_id, include_skips=False)
    pos_vecs: List[np.ndarray] = []
    neg_vecs: List[np.ndarray] = []
    for emb, label, _w in zip(embs, labels, weights):
        if emb is None or len(emb) != emb_dim:
            continue
        if float(label) >= 0.5:
            pos_vecs.append(np.asarray(emb, dtype=np.float32))
        else:
            neg_vecs.append(np.asarray(emb, dtype=np.float32))

    def _mean_unit(vecs: List[np.ndarray]) -> Optional[List[float]]:
        if not vecs:
            return None
        mean = np.mean(np.stack(vecs, axis=0), axis=0)
        norm = float(np.linalg.norm(mean))
        if norm <= 1e-8:
            return None
        return np.round(mean / norm, 5).tolist()

    # Extract domain terms from liked/disliked papers for instant zero-download local scoring
    rated_rows = engine.db.get_rated_papers(user_id=user_id)
    liked_papers: List[Dict[str, Any]] = []
    disliked_papers: List[Dict[str, Any]] = []
    for p, _emb, r in rated_rows:
        if r >= 4:
            liked_papers.append(p)
        elif r in (0, 1, 2):
            disliked_papers.append(p)
    liked_papers = liked_papers[:50]
    disliked_papers = disliked_papers[:30]

    # Prototype clusters (lightweight centroid vectors + labels)
    raw_clusters = engine.get_user_clusters(user_id=user_id) if hasattr(engine, "get_user_clusters") else []
    clusters_payload = []
    for c in raw_clusters:
        entry: Dict[str, Any] = {
            "cluster_id": int(c.get("cluster_id", 0)),
            "label": str(c.get("label", "")),
            "keywords": list(c.get("keywords", [])),
            "paper_count": int(c.get("paper_count", 0)),
        }
        centroid = c.get("centroid")
        if centroid is not None:
            arr = np.asarray(centroid, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm > 1e-8:
                entry["centroid"] = np.round(arr / norm, 5).tolist()
        clusters_payload.append(entry)

    return {
        "schema_version": 1,
        "user_id": user_id,
        "embedding_model": getattr(engine, "embedding_model", "all-MiniLM-L6-v2"),
        "embedding_dim": emb_dim,
        "total_trained": int(getattr(pref_model, "total_trained", 0)),
        "positive_count": len(pos_vecs),
        "negative_count": len(neg_vecs),
        "positive_centroid": _mean_unit(pos_vecs),
        "negative_centroid": _mean_unit(neg_vecs),
        "clusters": clusters_payload,
        "positive_terms": _extract_domain_terms(liked_papers, top_k=40),
        "negative_terms": _extract_domain_terms(disliked_papers, top_k=25),
        "mlp_layers": export_preference_mlp_weights(pref_model) if include_mlp_weights and pref_model.total_trained > 0 else [],
        "updated_at": utcnow().isoformat(),
    }
