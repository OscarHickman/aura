"""Multimodal Figure, LaTeX Equation, and Cosmological Constraint Extractor.

Extracts cosmological constraint contour figures, LaTeX parameter equation blocks,
and numerical parameter constraints (sigma_8, S_8, Omega_m, H_0, w_0, w_a, etc.)
from arXiv source tarballs, PDFs, or paper abstracts, and computes inline tension
comparisons against Planck 2018 and DESI DR1 reference contours.
"""

from __future__ import annotations

import gzip
import io
import logging
import math
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

# Reference cosmological constraints for inline contour comparison
PLANCK_DESI_BENCHMARKS: Dict[str, Dict[str, Any]] = {
    "sigma_8": {
        "symbol": r"\sigma_8",
        "label": "σ₈",
        "unit": "",
        "planck": {"value": 0.8111, "error": 0.0060, "label": "Planck 2018 (TT,TE,EE+lowE+lensing)"},
        "desi": {"value": 0.842, "error": 0.034, "label": "DESI DR1 Full-Shape + BAO"},
        "range": [0.70, 0.92],
    },
    "S_8": {
        "symbol": r"S_8",
        "label": "S₈",
        "unit": "",
        "planck": {"value": 0.832, "error": 0.013, "label": "Planck 2018 (TT,TE,EE+lowE+lensing)"},
        "desi": {"value": 0.818, "error": 0.018, "label": "DESI DR1 + CMB Lensing"},
        "range": [0.70, 0.90],
    },
    "Omega_m": {
        "symbol": r"\Omega_m",
        "label": "Ωₘ",
        "unit": "",
        "planck": {"value": 0.3153, "error": 0.0073, "label": "Planck 2018"},
        "desi": {"value": 0.295, "error": 0.015, "label": "DESI DR1 BAO"},
        "range": [0.22, 0.40],
    },
    "H_0": {
        "symbol": r"H_0",
        "label": "H₀",
        "unit": "km s⁻¹ Mpc⁻¹",
        "planck": {"value": 67.36, "error": 0.54, "label": "Planck 2018"},
        "desi": {"value": 68.52, "error": 0.62, "label": "DESI DR1 BAO + BBN"},
        "range": [63.0, 77.0],
    },
    "w_0": {
        "symbol": r"w_0",
        "label": "w₀",
        "unit": "",
        "planck": {"value": -1.000, "error": 0.032, "label": "Planck 2018 (ΛCDM)"},
        "desi": {"value": -0.827, "error": 0.063, "label": "DESI DR1 + CMB + Pantheon+"},
        "range": [-1.35, -0.45],
    },
    "w_a": {
        "symbol": r"w_a",
        "label": "wₐ",
        "unit": "",
        "planck": {"value": 0.00, "error": 0.10, "label": "Planck 2018 (ΛCDM)"},
        "desi": {"value": -0.75, "error": 0.29, "label": "DESI DR1 + CMB + Pantheon+"},
        "range": [-1.8, 0.6],
    },
    "n_s": {
        "symbol": r"n_s",
        "label": "nₛ",
        "unit": "",
        "planck": {"value": 0.9649, "error": 0.0042, "label": "Planck 2018"},
        "desi": {"value": 0.965, "error": 0.0045, "label": "DESI DR1 + Planck Prior"},
        "range": [0.92, 1.01],
    },
    "f_sigma_8": {
        "symbol": r"f\sigma_8",
        "label": "fσ₈",
        "unit": "",
        "planck": {"value": 0.473, "error": 0.008, "label": "Planck 2018 (ΛCDM z≈0.5)"},
        "desi": {"value": 0.462, "error": 0.020, "label": "DESI DR1 Full-Shape"},
        "range": [0.35, 0.58],
    },
    "sum_m_nu": {
        "symbol": r"\sum m_\nu",
        "label": "Σm_ν",
        "unit": "eV",
        "planck": {"value": 0.12, "error": 0.0, "upper_limit": True, "label": "Planck 2018 (95% CL)"},
        "desi": {"value": 0.072, "error": 0.0, "upper_limit": True, "label": "DESI DR1 + CMB (95% CL)"},
        "range": [0.0, 0.30],
    },
}

# 2D Cosmological parameter contour planes (68% / 95% Gaussian ellipse approximations)
CONTOUR_2D_PLANES: Dict[str, Dict[str, Any]] = {
    "Omega_m_S_8": {
        "id": "Omega_m_S_8",
        "title": "Ωₘ – S₈ Posterior Contours",
        "x_param": "Omega_m",
        "y_param": "S_8",
        "x_label": "Ωₘ",
        "y_label": "S₈",
        "x_range": [0.22, 0.38],
        "y_range": [0.71, 0.89],
        "references": [
            {
                "name": "Planck 2018",
                "color": "#818cf8",
                "x": 0.3153,
                "y": 0.832,
                "sx": 0.0073,
                "sy": 0.013,
                "rho": 0.78,
            },
            {
                "name": "DESI DR1 + CMB Lensing",
                "color": "#2dd4bf",
                "x": 0.295,
                "y": 0.818,
                "sx": 0.015,
                "sy": 0.018,
                "rho": 0.42,
            },
            {
                "name": "KiDS-1000",
                "color": "#f472b6",
                "x": 0.246,
                "y": 0.759,
                "sx": 0.028,
                "sy": 0.024,
                "rho": -0.30,
            },
        ],
    },
    "Omega_m_sigma_8": {
        "id": "Omega_m_sigma_8",
        "title": "Ωₘ – σ₈ Posterior Contours",
        "x_param": "Omega_m",
        "y_param": "sigma_8",
        "x_label": "Ωₘ",
        "y_label": "σ₈",
        "x_range": [0.22, 0.38],
        "y_range": [0.73, 0.90],
        "references": [
            {
                "name": "Planck 2018",
                "color": "#818cf8",
                "x": 0.3153,
                "y": 0.8111,
                "sx": 0.0073,
                "sy": 0.0060,
                "rho": 0.55,
            },
            {
                "name": "DESI DR1 Full-Shape",
                "color": "#2dd4bf",
                "x": 0.295,
                "y": 0.842,
                "sx": 0.015,
                "sy": 0.034,
                "rho": -0.30,
            },
        ],
    },
    "w_0_w_a": {
        "id": "w_0_w_a",
        "title": "w₀ – wₐ Dark Energy Contours",
        "x_param": "w_0",
        "y_param": "w_a",
        "x_label": "w₀",
        "y_label": "wₐ",
        "x_range": [-1.30, -0.50],
        "y_range": [-1.70, 0.50],
        "references": [
            {
                "name": "Planck 2018 (ΛCDM)",
                "color": "#818cf8",
                "x": -1.000,
                "y": 0.00,
                "sx": 0.032,
                "sy": 0.10,
                "rho": -0.65,
            },
            {
                "name": "DESI DR1 + CMB + Pantheon+",
                "color": "#2dd4bf",
                "x": -0.827,
                "y": -0.75,
                "sx": 0.063,
                "sy": 0.29,
                "rho": -0.82,
            },
        ],
    },
}


def build_contour_comparisons(constraints: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Build 2D cosmological contour comparison payloads whenever matching parameter pairs exist."""
    if not constraints:
        return []
    by_param: Dict[str, Dict[str, Any]] = {}
    for c in constraints:
        if c.get("upper_limit"):
            continue
        p = c.get("parameter")
        if p and p not in by_param:
            by_param[p] = c

    planes: List[Dict[str, Any]] = []
    for spec in CONTOUR_2D_PLANES.values():
        cx = by_param.get(spec["x_param"])
        cy = by_param.get(spec["y_param"])
        if not cx or not cy:
            continue
        sx = max(1e-4, (float(cx["error_plus"]) + float(cx["error_minus"])) / 2.0)
        sy = max(1e-4, (float(cy["error_plus"]) + float(cy["error_minus"])) / 2.0)
        planes.append(
            {
                "id": spec["id"],
                "title": spec["title"],
                "x_param": spec["x_param"],
                "y_param": spec["y_param"],
                "x_label": spec["x_label"],
                "y_label": spec["y_label"],
                "x_range": spec["x_range"],
                "y_range": spec["y_range"],
                "paper": {
                    "name": "This Paper",
                    "color": "#fbbf24",
                    "x": float(cx["value"]),
                    "y": float(cy["value"]),
                    "sx": round(sx, 5),
                    "sy": round(sy, 5),
                    "rho": 0.0,
                },
                "references": spec["references"],
            }
        )
    return planes

CONTOUR_KEYWORDS = (
    "contour",
    "posterior",
    "triangle",
    "corner",
    "constraint",
    "credible",
    "confidence",
    "planck",
    "desi",
    "sigma_8",
    "sigma8",
    "s_8",
    "s8",
    "omega_m",
    "omegam",
    "h_0",
    "h0",
    "w_0",
    "w_a",
    "68%",
    "95%",
    "1\\sigma",
    "2\\sigma",
    "mcmc",
    "sbi",
    "marginalised",
    "marginalized",
    "degeneracy",
)

COSMO_EQUATION_PATTERNS = (
    r"\\sigma_8",
    r"S_8",
    r"\\Omega_m",
    r"\\Omega_{\\rm m}",
    r"\\Omega_\\Lambda",
    r"H_0",
    r"w_0",
    r"w_a",
    r"f\\sigma_8",
    r"P\(",
    r"\\xi\(",
    r"\\mathcal\{L\}",
    r"\\chi\^2",
    r"\\Delta\\Sigma",
    r"m_\\nu",
    r"n_s",
    r"\\Lambda",
    r"z\s*=",
    r"k_",
    r"M_{\\rm",
)

WEB_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".svg"}
ALL_FIGURE_EXTENSIONS = WEB_IMAGE_EXTENSIONS | {".pdf", ".eps", ".ps"}
MAX_TAR_FILE_BYTES = 25 * 1024 * 1024  # 25 MB safety limit per archive member
MAX_EXTRACTED_IMAGES = 12

# Parameter regex definitions: (canonical_name, pattern_for_symbol, plausible_min, plausible_max)
_PARAM_PATTERNS: List[Tuple[str, str, float, float]] = [
    ("sigma_8", r"(?:\\sigma_\{?8\}?|σ_?8|sigma_?8)", 0.45, 1.25),
    ("S_8", r"(?:S_\{?8\}?)", 0.45, 1.25),
    ("Omega_m", r"(?:\\Omega_\{?(?:\\mathrm\{m\}|\\rm\s*m|\\text\{m\}|m)\}?(?:,0)?|Ω_?m|Omega_?m)", 0.05, 0.70),
    ("H_0", r"(?:H_\{?0\}?)", 50.0, 95.0),
    ("w_0", r"(?:w_\{?0\}?)", -2.5, 0.0),
    ("w_a", r"(?:w_\{?a\}?)", -4.0, 2.5),
    ("n_s", r"(?:n_\{?s\}?)", 0.80, 1.10),
    ("f_sigma_8", r"(?:f\\sigma_\{?8\}?|f\s*σ_?8|f\s*sigma_?8)", 0.15, 0.85),
]

_NUM = r"[+-]?\d+(?:\.\d+)?"
_SYM_ERR = (
    rf"\s*(?:=|\\simeq|\\approx)\s*(?P<val>{_NUM})"
    rf"\s*(?:\\pm|±|\+/-)\s*(?P<err>\d+(?:\.\d+)?)"
)
_ASYM_ERR_1 = (
    rf"\s*(?:=|\\simeq|\\approx)\s*(?P<val>{_NUM})"
    rf"\s*\^\{{?\+?(?P<err_plus>\d+(?:\.\d+)?)\}}?"
    rf"\s*_\{{?-(?P<err_minus>\d+(?:\.\d+)?)\}}?"
)
_ASYM_ERR_2 = (
    rf"\s*(?:=|\\simeq|\\approx)\s*(?P<val>{_NUM})"
    rf"\s*_\{{?-(?P<err_minus>\d+(?:\.\d+)?)\}}?"
    rf"\s*\^\{{?\+?(?P<err_plus>\d+(?:\.\d+)?)\}}?"
)
_UPPER_NU = re.compile(
    r"(?:\\sum\s*m_\{?\\nu\}?|Σm_?ν|sum\s*m_?nu|M_\{?\\nu\}?)\s*(?:<|\\lt|\\leq)\s*(?P<val>\d+(?:\.\d+)?)\s*(?:\\,|\s|~)*(?:\\text\{eV\}|\\mathrm\{eV\}|eV)?",
    re.IGNORECASE,
)


def _safe_arxiv_slug(arxiv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", arxiv_id)


def compute_tension_sigma(
    value: float,
    error_plus: float,
    error_minus: float,
    ref_value: float,
    ref_error: float,
) -> Optional[float]:
    """Compute Gaussian tension in units of sigma between two measurements."""
    if ref_error <= 0 and error_plus <= 0 and error_minus <= 0:
        return None
    # Use asymmetric error pointing towards the reference value when available
    if value > ref_value:
        paper_err = error_minus if error_minus > 0 else error_plus
    else:
        paper_err = error_plus if error_plus > 0 else error_minus
    denom = math.sqrt(paper_err * paper_err + ref_error * ref_error)
    if denom <= 1e-12:
        return None
    return round(abs(value - ref_value) / denom, 2)


def classify_tension(tension_sigma: Optional[float]) -> str:
    """Classify tension magnitude into human-readable band."""
    if tension_sigma is None:
        return "reference_only"
    if tension_sigma < 1.5:
        return "consistent"
    if tension_sigma < 2.5:
        return "mild_tension"
    return "significant_tension"


def extract_parameter_constraints(text: str) -> List[Dict[str, Any]]:
    """Extract numerical cosmological parameter constraints and compare with Planck & DESI."""
    if not text:
        return []

    # Strip LaTeX inline math delimiters so regex matching is uniform
    cleaned = text.replace("$", " ")
    found: List[Dict[str, Any]] = []
    seen_keys: set[Tuple[str, float, float]] = set()

    for param_key, sym_pat, min_v, max_v in _PARAM_PATTERNS:
        bench = PLANCK_DESI_BENCHMARKS[param_key]
        for mode, suffix in (
            ("asym1", _ASYM_ERR_1),
            ("asym2", _ASYM_ERR_2),
            ("sym", _SYM_ERR),
        ):
            pattern = re.compile(rf"(?<![A-Za-z_]){sym_pat}{suffix}")
            for m in pattern.finditer(cleaned):
                try:
                    val = float(m.group("val"))
                    if mode == "sym":
                        err_p = float(m.group("err"))
                        err_m = err_p
                    else:
                        err_p = float(m.group("err_plus"))
                        err_m = float(m.group("err_minus"))
                except (ValueError, IndexError):
                    continue

                if not (min_v <= val <= max_v):
                    continue
                if err_p <= 0 or err_m <= 0 or err_p > (max_v - min_v):
                    continue

                dedup_key = (param_key, round(val, 4), round((err_p + err_m) / 2.0, 4))
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                # Grab short surrounding context snippet
                start = max(0, m.start() - 60)
                end = min(len(cleaned), m.end() + 60)
                context = re.sub(r"\s+", " ", cleaned[start:end]).strip()

                planck_ref = bench["planck"]
                desi_ref = bench["desi"]
                planck_tension = compute_tension_sigma(
                    val, err_p, err_m, planck_ref["value"], planck_ref["error"]
                )
                desi_tension = compute_tension_sigma(
                    val, err_p, err_m, desi_ref["value"], desi_ref["error"]
                )

                if abs(err_p - err_m) < 1e-6:
                    latex_repr = f"{bench['symbol']} = {val:g} \\pm {err_p:g}"
                else:
                    latex_repr = f"{bench['symbol']} = {val:g}^{{+{err_p:g}}}_{{-{err_m:g}}}"

                found.append(
                    {
                        "parameter": param_key,
                        "label": bench["label"],
                        "symbol": bench["symbol"],
                        "unit": bench["unit"],
                        "value": val,
                        "error_plus": err_p,
                        "error_minus": err_m,
                        "upper_limit": False,
                        "latex": latex_repr,
                        "context": context,
                        "planck_reference": planck_ref,
                        "desi_reference": desi_ref,
                        "planck_tension_sigma": planck_tension,
                        "desi_tension_sigma": desi_tension,
                        "planck_status": classify_tension(planck_tension),
                        "desi_status": classify_tension(desi_tension),
                        "plot_range": bench["range"],
                    }
                )

    # Neutrino mass upper limits
    for m in _UPPER_NU.finditer(cleaned):
        try:
            val = float(m.group("val"))
        except ValueError:
            continue
        if not (0.01 <= val <= 2.0):
            continue
        dedup_key = ("sum_m_nu", round(val, 4), 0.0)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        bench = PLANCK_DESI_BENCHMARKS["sum_m_nu"]
        start = max(0, m.start() - 60)
        end = min(len(cleaned), m.end() + 60)
        context = re.sub(r"\s+", " ", cleaned[start:end]).strip()
        found.append(
            {
                "parameter": "sum_m_nu",
                "label": bench["label"],
                "symbol": bench["symbol"],
                "unit": bench["unit"],
                "value": val,
                "error_plus": 0.0,
                "error_minus": 0.0,
                "upper_limit": True,
                "latex": rf"\sum m_\nu < {val:g}\,\mathrm{{eV}}",
                "context": context,
                "planck_reference": bench["planck"],
                "desi_reference": bench["desi"],
                "planck_tension_sigma": None,
                "desi_tension_sigma": None,
                "planck_status": "tighter_than_planck" if val < bench["planck"]["value"] else "consistent",
                "desi_status": "tighter_than_desi" if val < bench["desi"]["value"] else "consistent",
                "plot_range": bench["range"],
            }
        )

    # Sort by parameter priority (core cosmological parameters first), then tightest error bar
    priority = {k: i for i, k in enumerate(PLANCK_DESI_BENCHMARKS.keys())}
    found.sort(key=lambda c: (priority.get(c["parameter"], 99), c["error_plus"] + c["error_minus"]))
    return found


def _strip_tex_comments(tex: str) -> str:
    """Remove unescaped LaTeX % comments line-by-line."""
    lines = []
    for line in tex.splitlines():
        cleaned = re.sub(r"(?<!\\)%.*$", "", line)
        lines.append(cleaned)
    return "\n".join(lines)


def extract_latex_equations(tex_text: str, max_equations: int = 15) -> List[Dict[str, Any]]:
    """Extract LaTeX equation blocks from TeX source, prioritising cosmological parameter equations."""
    if not tex_text:
        return []

    clean_tex = _strip_tex_comments(tex_text)
    equations: List[Dict[str, Any]] = []
    seen_norm: set[str] = set()

    env_pattern = re.compile(
        r"\\begin\{(equation\*?|align\*?|eqnarray\*?|gather\*?|multline\*?)\}(.*?)\\end\{\1\}",
        re.DOTALL,
    )
    bracket_pattern = re.compile(r"\\\[(.*?)\\\]", re.DOTALL)

    candidates: List[Tuple[str, str]] = []
    for m in env_pattern.finditer(clean_tex):
        candidates.append((m.group(1), m.group(2)))
    for m in bracket_pattern.finditer(clean_tex):
        candidates.append(("display", m.group(1)))

    for env_name, body in candidates:
        label_match = re.search(r"\\label\{([^}]+)\}", body)
        label = label_match.group(1).strip() if label_match else None
        cleaned_body = re.sub(r"\\label\{[^}]+\}", "", body).strip()
        cleaned_body = re.sub(r"\s+", " ", cleaned_body)
        if len(cleaned_body) < 6 or len(cleaned_body) > 1200:
            continue

        norm_key = re.sub(r"\s+", "", cleaned_body)
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)

        cosmo_hits = sum(1 for pat in COSMO_EQUATION_PATTERNS if re.search(pat, cleaned_body))
        is_parameter_eq = cosmo_hits > 0
        equations.append(
            {
                "environment": env_name,
                "label": label,
                "latex": cleaned_body,
                "is_cosmological": is_parameter_eq,
                "relevance_score": cosmo_hits,
            }
        )

    # Sort cosmological/parameter equations first while keeping document order within ties
    equations.sort(key=lambda e: (-e["relevance_score"],))
    return equations[:max_equations]


def extract_balanced_braces(text: str, start_idx: int) -> str:
    """Extract content inside balanced { ... } starting at start_idx (pointing at '{')."""
    if start_idx >= len(text) or text[start_idx] != "{":
        return ""
    depth = 0
    chars: List[str] = []
    i = start_idx
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            if depth >= 1:
                chars.append(ch)
                chars.append(text[i + 1])
            i += 2
            continue
        if ch == "{":
            if depth >= 1:
                chars.append(ch)
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return "".join(chars)
            chars.append(ch)
        else:
            if depth >= 1:
                chars.append(ch)
        i += 1
    return "".join(chars)


def _clean_latex_caption(caption: str) -> str:
    """Turn a LaTeX figure caption into readable text while preserving inline math."""
    c = re.sub(r"\\label\{[^}]+\}", "", caption)
    c = re.sub(r"\\(?:textbf|textit|emph|text|mathrm|rm)\{([^}]*)\}", r"\1", c)
    c = re.sub(r"\\cite[a-z]*\{[^}]*\}", "[ref]", c)
    c = re.sub(r"\\ref\{([^}]*)\}", r"\1", c)
    c = c.replace(r"\%", "%").replace(r"\&", "&").replace("~", " ").replace("--", "–")
    c = re.sub(r"\s+", " ", c).strip()
    return c[:600]


def _rasterise_pdf_to_png(pdf_bytes: bytes, out_png_path: Path) -> bool:
    """Render page 1 of a vector PDF figure to PNG using pdftoppm when available."""
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm or not pdf_bytes or pdf_bytes[:4] != b"%PDF":
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="aura_fig_") as td:
            in_pdf = Path(td) / "fig.pdf"
            out_prefix = Path(td) / "page"
            in_pdf.write_bytes(pdf_bytes)
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", "150", "-f", "1", "-l", "1", "-singlefile", str(in_pdf), str(out_prefix)],
                capture_output=True,
                timeout=15,
                check=False,
            )
            rendered = Path(f"{out_prefix}.png")
            if proc.returncode == 0 and rendered.is_file() and rendered.stat().st_size > 0:
                out_png_path.parent.mkdir(parents=True, exist_ok=True)
                out_png_path.write_bytes(rendered.read_bytes())
                return True
    except Exception as exc:
        logger.debug(f"PDF figure rasterisation skipped: {exc}")
    return False


def is_contour_figure(caption: str, filename: str = "") -> bool:
    """Detect whether a figure is likely a cosmological parameter contour or constraint plot."""
    haystack = f"{caption} {filename}".lower()
    score = sum(1 for kw in CONTOUR_KEYWORDS if kw in haystack)
    return score >= 1


def extract_figures_from_tex(tex_text: str) -> List[Dict[str, Any]]:
    """Parse LaTeX figure environments for graphics paths, captions, and contour flags."""
    if not tex_text:
        return []

    clean_tex = _strip_tex_comments(tex_text)
    figures: List[Dict[str, Any]] = []
    fig_pattern = re.compile(r"\\begin\{(figure\*?)\}(.*?)\\end\{\1\}", re.DOTALL)

    for idx, m in enumerate(fig_pattern.finditer(clean_tex), start=1):
        body = m.group(2)
        img_matches = re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}", body)
        label_match = re.search(r"\\label\{([^}]+)\}", body)
        label = label_match.group(1).strip() if label_match else f"fig:{idx}"

        caption = ""
        cap_match = re.search(r"\\caption(?:\[[^\]]*\])?\s*\{", body)
        if cap_match:
            brace_pos = cap_match.end() - 1
            caption = _clean_latex_caption(extract_balanced_braces(body, brace_pos))

        if not img_matches and not caption:
            continue

        primary_path = img_matches[0].strip() if img_matches else ""
        contour = is_contour_figure(caption, primary_path)
        figures.append(
            {
                "index": idx,
                "label": label,
                "source_path": primary_path,
                "all_paths": [p.strip() for p in img_matches],
                "caption": caption,
                "is_contour": contour,
                "asset_filename": None,
                "format": Path(primary_path).suffix.lower().lstrip(".") if primary_path else "",
            }
        )

    # Prioritise contour/constraint figures at the top
    figures.sort(key=lambda f: (not f["is_contour"], f["index"]))
    return figures


def _resolve_tar_member(
    members: Dict[str, tarfile.TarInfo], requested_path: str
) -> Optional[Tuple[str, tarfile.TarInfo]]:
    """Resolve an \\includegraphics path against tar archive members."""
    if not requested_path:
        return None
    norm = requested_path.lstrip("./").replace("\\", "/")
    candidates = [norm]
    if not Path(norm).suffix:
        for ext in (".png", ".jpg", ".jpeg", ".webp", ".svg", ".pdf", ".eps"):
            candidates.append(norm + ext)

    # Direct match first
    for cand in candidates:
        if cand in members:
            return cand, members[cand]

    # Basename fallback match
    req_stem = Path(norm).stem.lower()
    for name, info in members.items():
        p = Path(name)
        if p.stem.lower() == req_stem and p.suffix.lower() in ALL_FIGURE_EXTENSIONS:
            return name, info
    return None


def extract_from_tarball(
    raw_bytes: bytes,
    arxiv_id: str,
    output_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Extract LaTeX source, equations, figures, and constraints from an arXiv e-print bundle."""
    tex_chunks: List[Tuple[int, str]] = []
    extracted_figures: List[Dict[str, Any]] = []
    saved_assets: Dict[str, str] = {}
    tar_members: Dict[str, tarfile.TarInfo] = {}

    if output_dir is not None:
        paper_fig_dir = output_dir / _safe_arxiv_slug(arxiv_id)
    else:
        paper_fig_dir = None

    # 1. Try opening as a tar archive (gzip, bz2, xz, or uncompressed tar)
    opened_tar = False
    try:
        with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
            opened_tar = True
            for info in tf.getmembers():
                if not info.isfile() or info.size <= 0 or info.size > MAX_TAR_FILE_BYTES:
                    continue
                clean_name = info.name.lstrip("./")
                if ".." in Path(clean_name).parts:
                    continue
                tar_members[clean_name] = info

            for name, info in tar_members.items():
                if name.lower().endswith(".tex"):
                    fobj = tf.extractfile(info)
                    if not fobj:
                        continue
                    data = fobj.read(MAX_TAR_FILE_BYTES)
                    text = data.decode("utf-8", errors="ignore")
                    prio = 0 if "\\documentclass" in text else 1
                    tex_chunks.append((prio, text))

            tex_chunks.sort(key=lambda item: item[0])
            combined_tex = "\n\n".join(chunk for _, chunk in tex_chunks)
            extracted_figures = extract_figures_from_tex(combined_tex)

            # Save web-displayable raster/SVG figure assets (and rasterise vector PDF figures to PNG)
            if paper_fig_dir is not None and extracted_figures:
                saved_count = 0
                for fig in extracted_figures:
                    if saved_count >= MAX_EXTRACTED_IMAGES:
                        break
                    resolved = _resolve_tar_member(tar_members, fig.get("source_path", ""))
                    if not resolved:
                        continue
                    member_name, member_info = resolved
                    ext = Path(member_name).suffix.lower()
                    fig["format"] = ext.lstrip(".")
                    if ext not in WEB_IMAGE_EXTENSIONS and ext != ".pdf":
                        continue
                    if member_name in saved_assets:
                        fig["asset_filename"] = saved_assets[member_name]
                        continue
                    fobj = tf.extractfile(member_info)
                    if not fobj:
                        continue
                    img_bytes = fobj.read(MAX_TAR_FILE_BYTES)
                    paper_fig_dir.mkdir(parents=True, exist_ok=True)
                    base_safe = re.sub(r"[^A-Za-z0-9._-]", "_", Path(member_name).name)
                    if ext == ".pdf":
                        png_fname = f"fig_{fig['index']}_{Path(base_safe).stem}.png"
                        if _rasterise_pdf_to_png(img_bytes, paper_fig_dir / png_fname):
                            saved_assets[member_name] = png_fname
                            fig["asset_filename"] = png_fname
                            fig["format"] = "png"
                            saved_count += 1
                        else:
                            pdf_fname = f"fig_{fig['index']}_{base_safe}"
                            (paper_fig_dir / pdf_fname).write_bytes(img_bytes)
                            saved_assets[member_name] = pdf_fname
                            fig["asset_filename"] = pdf_fname
                            saved_count += 1
                    else:
                        safe_fname = f"fig_{fig['index']}_{base_safe}"
                        (paper_fig_dir / safe_fname).write_bytes(img_bytes)
                        saved_assets[member_name] = safe_fname
                        fig["asset_filename"] = safe_fname
                        saved_count += 1
    except (tarfile.TarError, EOFError, OSError):
        opened_tar = False

    if not opened_tar:
        # 2. Try single gzipped .tex file or plain .tex file
        try:
            decoded = gzip.decompress(raw_bytes).decode("utf-8", errors="ignore")
        except (OSError, EOFError, gzip.BadGzipFile):
            decoded = raw_bytes.decode("utf-8", errors="ignore")
        combined_tex = decoded
        extracted_figures = extract_figures_from_tex(combined_tex)

    equations = extract_latex_equations(combined_tex)
    constraints = extract_parameter_constraints(combined_tex)

    return {
        "source_type": "arxiv_source" if opened_tar else "latex_text",
        "equations": equations,
        "figures": extracted_figures[:MAX_EXTRACTED_IMAGES],
        "constraints": constraints,
        "contour_planes": build_contour_comparisons(constraints),
        "tex_length": len(combined_tex),
    }


def extract_from_pdf(
    pdf_bytes: bytes,
    arxiv_id: str,
    output_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Extract embedded figures, equations, and parameter constraints from PDF bytes."""
    figures: List[Dict[str, Any]] = []
    pages_text: List[str] = []
    paper_fig_dir = (output_dir / _safe_arxiv_slug(arxiv_id)) if output_dir is not None else None

    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        saved_count = 0
        for page_num, page in enumerate(reader.pages, start=1):
            page_txt = page.extract_text() or ""
            pages_text.append(page_txt)

            # Find Figure captions on this page
            cap_matches = re.findall(
                r"(?:Figure|Fig\.)\s*(\d+)\s*[:.]\s*([^\n]{10,240})",
                page_txt,
                re.IGNORECASE,
            )
            page_caption = cap_matches[0][1].strip() if cap_matches else f"Extracted from page {page_num}"

            # Extract raster images embedded in PDF pages
            try:
                page_images = list(getattr(page, "images", []) or [])
            except Exception:
                page_images = []

            for img_idx, img in enumerate(page_images, start=1):
                if saved_count >= MAX_EXTRACTED_IMAGES:
                    break
                img_name = getattr(img, "name", f"page{page_num}_img{img_idx}.png")
                ext = Path(img_name).suffix.lower() or ".png"
                img_data = getattr(img, "data", b"")
                if not img_data or len(img_data) < 512:
                    continue
                asset_fname = None
                if paper_fig_dir is not None and ext in WEB_IMAGE_EXTENSIONS:
                    paper_fig_dir.mkdir(parents=True, exist_ok=True)
                    safe_fname = f"pdf_p{page_num}_{img_idx}_{re.sub(r'[^A-Za-z0-9._-]', '_', Path(img_name).name)}"
                    (paper_fig_dir / safe_fname).write_bytes(img_data)
                    asset_fname = safe_fname
                    saved_count += 1
                figures.append(
                    {
                        "index": len(figures) + 1,
                        "label": f"pdf:p{page_num}:{img_idx}",
                        "source_path": img_name,
                        "all_paths": [img_name],
                        "caption": page_caption,
                        "is_contour": is_contour_figure(page_caption, img_name),
                        "asset_filename": asset_fname,
                        "format": ext.lstrip("."),
                    }
                )
    except Exception as exc:
        logger.warning(f"PDF multimodal extraction warning for {arxiv_id}: {exc}")

    full_text = "\n".join(pages_text)
    constraints = extract_parameter_constraints(full_text)

    # Extract equation-like lines from PDF text as fallback when TeX source isn't available
    equations: List[Dict[str, Any]] = []
    seen_eq: set[str] = set()
    for line in full_text.splitlines():
        s = line.strip()
        if 8 <= len(s) <= 220 and "=" in s and re.search(r"(σ8|S8|Ωm|H0|w0|wa|fσ8|P\(k\)|ξ\(r\)|±|\+/-)", s):
            norm = re.sub(r"\s+", "", s)
            if norm not in seen_eq:
                seen_eq.add(norm)
                equations.append(
                    {
                        "environment": "pdf_text",
                        "label": None,
                        "latex": s,
                        "is_cosmological": True,
                        "relevance_score": 1,
                    }
                )
        if len(equations) >= 10:
            break

    figures.sort(key=lambda f: (not f["is_contour"], f["index"]))
    return {
        "source_type": "pdf",
        "equations": equations,
        "figures": figures[:MAX_EXTRACTED_IMAGES],
        "constraints": constraints,
        "tex_length": len(full_text),
    }


def _merge_constraints(
    primary: List[Dict[str, Any]], secondary: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Merge two constraint lists deduplicating by (parameter, rounded value)."""
    merged = list(primary)
    seen = {(c["parameter"], round(float(c["value"]), 3)) for c in primary}
    for c in secondary:
        key = (c["parameter"], round(float(c["value"]), 3))
        if key not in seen:
            seen.add(key)
            merged.append(c)
    priority = {k: i for i, k in enumerate(PLANCK_DESI_BENCHMARKS.keys())}
    merged.sort(key=lambda c: (priority.get(c["parameter"], 99), c["error_plus"] + c["error_minus"]))
    return merged


class MultimodalExtractor:
    """Orchestrates downloading, parsing, and caching multimodal paper artefacts."""

    def __init__(self, data_dir: Path, timeout: int = 20):
        self.data_dir = Path(data_dir)
        self.figures_dir = self.data_dir / "extracted_figures"
        self.figures_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout

    def _download_bytes(self, url: str) -> Optional[bytes]:
        try:
            resp = requests.get(
                url,
                timeout=self.timeout,
                headers={"User-Agent": "AURA-Research-Assistant/1.8 (+https://github.com/oscarhickman/aura)"},
            )
            if resp.status_code == 200 and resp.content:
                return resp.content
        except Exception as exc:
            logger.info(f"Multimodal fetch skipped for {url}: {exc}")
        return None

    def extract_paper(
        self,
        paper: Dict[str, Any],
        allow_network: bool = True,
        raw_source_bytes: Optional[bytes] = None,
        raw_pdf_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        """Extract figures, LaTeX equations, and cosmological parameter constraints for a paper."""
        arxiv_id = str(paper.get("arxiv_id", ""))
        abstract_text = f"{paper.get('title', '')}\n{paper.get('abstract', '')}"
        abstract_constraints = extract_parameter_constraints(abstract_text)

        result: Dict[str, Any] = {
            "arxiv_id": arxiv_id,
            "source_type": "abstract_only",
            "equations": extract_latex_equations(abstract_text),
            "figures": [],
            "constraints": abstract_constraints,
            "contour_planes": build_contour_comparisons(abstract_constraints),
            "benchmarks": PLANCK_DESI_BENCHMARKS,
        }

        # 1. Explicit source tarball bytes (for tests or pre-downloaded bundles)
        if raw_source_bytes is not None:
            tar_res = extract_from_tarball(raw_source_bytes, arxiv_id, self.figures_dir)
            result["source_type"] = tar_res["source_type"]
            result["equations"] = tar_res["equations"]
            result["figures"] = tar_res["figures"]
            result["constraints"] = _merge_constraints(tar_res["constraints"], abstract_constraints)
            result["contour_planes"] = build_contour_comparisons(result["constraints"])
            return result

        # 2. Explicit PDF bytes
        if raw_pdf_bytes is not None:
            pdf_res = extract_from_pdf(raw_pdf_bytes, arxiv_id, self.figures_dir)
            result["source_type"] = pdf_res["source_type"]
            result["equations"] = pdf_res["equations"]
            result["figures"] = pdf_res["figures"]
            result["constraints"] = _merge_constraints(pdf_res["constraints"], abstract_constraints)
            result["contour_planes"] = build_contour_comparisons(result["constraints"])
            return result

        # 3. Network fetch: prefer arXiv e-print source tarball, fall back to PDF
        if allow_network and arxiv_id and not arxiv_id.startswith(("s2:", "biorxiv-", "upload-")):
            eprint_url = f"https://arxiv.org/e-print/{arxiv_id}"
            src_bytes = self._download_bytes(eprint_url)
            if src_bytes:
                # arXiv sometimes returns a PDF directly from /e-print/ for PDF-only submissions
                if src_bytes[:4] == b"%PDF":
                    pdf_res = extract_from_pdf(src_bytes, arxiv_id, self.figures_dir)
                    result["source_type"] = pdf_res["source_type"]
                    result["equations"] = pdf_res["equations"]
                    result["figures"] = pdf_res["figures"]
                    result["constraints"] = _merge_constraints(pdf_res["constraints"], abstract_constraints)
                    result["contour_planes"] = build_contour_comparisons(result["constraints"])
                    return result
                tar_res = extract_from_tarball(src_bytes, arxiv_id, self.figures_dir)
                if tar_res["equations"] or tar_res["figures"] or tar_res["constraints"]:
                    result["source_type"] = tar_res["source_type"]
                    result["equations"] = tar_res["equations"]
                    result["figures"] = tar_res["figures"]
                    result["constraints"] = _merge_constraints(tar_res["constraints"], abstract_constraints)
                    result["contour_planes"] = build_contour_comparisons(result["constraints"])
                    return result

            pdf_url = paper.get("pdf_url") or f"https://arxiv.org/pdf/{arxiv_id}.pdf"
            pdf_bytes = self._download_bytes(pdf_url)
            if pdf_bytes and pdf_bytes[:4] == b"%PDF":
                pdf_res = extract_from_pdf(pdf_bytes, arxiv_id, self.figures_dir)
                result["source_type"] = pdf_res["source_type"]
                result["equations"] = pdf_res["equations"]
                result["figures"] = pdf_res["figures"]
                result["constraints"] = _merge_constraints(pdf_res["constraints"], abstract_constraints)
                result["contour_planes"] = build_contour_comparisons(result["constraints"])
                return result

        return result

    def get_figure_asset_path(self, arxiv_id: str, filename: str) -> Optional[Path]:
        """Safely resolve an extracted figure asset path inside figures_dir."""
        safe_name = Path(filename).name
        if not safe_name or safe_name != filename or ".." in filename:
            return None
        candidate = (self.figures_dir / _safe_arxiv_slug(arxiv_id) / safe_name).resolve()
        root = self.figures_dir.resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None
