"""Automated Journal Club Pack Generator (Markdown & PDF Slide Decks).

Synthesises selected or group-consensus papers into weekly departmental journal
club briefing slide decks exported in both Marp/Reveal.js Markdown (.md) and
dependency-free widescreen 16:9 PDF (.pdf) formats.
"""

from __future__ import annotations

import logging
import re
import textwrap
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .latex_export import generate_cite_key
from .multimodal import extract_parameter_constraints
from .timeutil import utcnow

logger = logging.getLogger(__name__)

# Clean ASCII transliteration table for PDF standard Type1 Helvetica fonts
_PDF_CHAR_MAP = {
    "\u2014": "--",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2022": "*",
    "\u2026": "...",
    "\u00b1": "+/-",
    "\u2264": "<=",
    "\u2265": ">=",
    "\u2248": "~",
    "\u2192": "->",
    "\u03c3": "sigma",
    "\u03a9": "Omega",
    "\u039b": "Lambda",
    "\u03bd": "nu",
    "\u03be": "xi",
    "\u0394": "Delta",
    "\u03a3": "Sigma",
    "\u2080": "_0",
    "\u2088": "_8",
    "\u2098": "_m",
    "\u2090": "_a",
    "\u209b": "_s",
    "\u207b": "^-",
    "\u00b9": "^1",
}


def _to_pdf_safe_text(text: str) -> str:
    """Convert Unicode text to safe WinAnsi/ASCII and escape PDF literal parentheses."""
    out = text or ""
    for src, dst in _PDF_CHAR_MAP.items():
        out = out.replace(src, dst)
    out = out.encode("ascii", errors="ignore").decode("ascii")
    out = out.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return out


class SimpleSlidePDFWriter:
    """Pure-Python PDF 1.4 16:9 widescreen slide deck writer (792 x 445 pt)."""

    PAGE_W = 792
    PAGE_H = 445

    def __init__(self) -> None:
        self.slides: List[Dict[str, Any]] = []

    def add_slide(
        self,
        title: str,
        subtitle: str = "",
        bullets: Optional[List[str]] = None,
        callout: str = "",
        footer: str = "AURA Journal Club Pack",
    ) -> None:
        self.slides.append(
            {
                "title": title,
                "subtitle": subtitle,
                "bullets": bullets or [],
                "callout": callout,
                "footer": footer,
            }
        )

    def _render_slide_stream(self, slide: Dict[str, Any], index: int, total: int) -> bytes:
        cmds: List[str] = []

        # Soft white canvas background
        cmds.append("0.98 0.99 1.00 rg")
        cmds.append(f"0 0 {self.PAGE_W} {self.PAGE_H} re f")

        # Top dark navy header bar
        cmds.append("0.06 0.09 0.16 rg")
        cmds.append(f"0 {self.PAGE_H - 78} {self.PAGE_W} 78 re f")

        # Indigo accent stripe below header
        cmds.append("0.39 0.40 0.95 rg")
        cmds.append(f"0 {self.PAGE_H - 82} {self.PAGE_W} 4 re f")

        # Header title (wrapped to max 2 lines)
        title_lines = textwrap.wrap(slide["title"], width=70)[:2]
        y_title = self.PAGE_H - 34 if len(title_lines) == 1 else self.PAGE_H - 28
        cmds.append("1 1 1 rg")
        for line in title_lines:
            cmds.append(f"BT /F2 17 Tf 36 {y_title} Td ({_to_pdf_safe_text(line)}) Tj ET")
            y_title -= 20

        # Subtitle inside header bar
        if slide.get("subtitle"):
            sub = slide["subtitle"][:110]
            cmds.append("0.75 0.82 0.96 rg")
            cmds.append(f"BT /F1 10 Tf 36 {self.PAGE_H - 68} Td ({_to_pdf_safe_text(sub)}) Tj ET")

        # Body bullet items
        y = self.PAGE_H - 110
        cmds.append("0.12 0.16 0.24 rg")
        for bullet in slide.get("bullets", []):
            wrapped = textwrap.wrap(bullet, width=96)
            for idx_line, line in enumerate(wrapped):
                if y < 95:
                    break
                prefix = "* " if idx_line == 0 else "  "
                font = "/F2" if idx_line == 0 and ":" in line[:34] else "/F1"
                cmds.append(f"BT {font} 11 Tf 42 {y} Td ({_to_pdf_safe_text(prefix + line)}) Tj ET")
                y -= 16
            y -= 6

        # Optional bottom callout box (e.g. discussion prompts or parameter comparison)
        callout = (slide.get("callout") or "").strip()
        if callout:
            callout_lines = textwrap.wrap(callout, width=94)[:3]
            box_h = 18 + 14 * len(callout_lines)
            box_y = 34
            cmds.append("0.93 0.95 0.99 rg")
            cmds.append(f"36 {box_y} {self.PAGE_W - 72} {box_h} re f")
            cmds.append("0.39 0.40 0.95 rg")
            cmds.append(f"36 {box_y} 4 {box_h} re f")
            cmds.append("0.15 0.19 0.30 rg")
            cy = box_y + box_h - 15
            for cline in callout_lines:
                cmds.append(f"BT /F1 10 Tf 48 {cy} Td ({_to_pdf_safe_text(cline)}) Tj ET")
                cy -= 14

        # Footer divider & text
        cmds.append("0.85 0.88 0.92 rg")
        cmds.append(f"36 24 {self.PAGE_W - 72} 1 re f")
        cmds.append("0.42 0.46 0.55 rg")
        footer_text = slide.get("footer") or "AURA Journal Club Pack"
        cmds.append(f"BT /F1 9 Tf 36 10 Td ({_to_pdf_safe_text(footer_text)}) Tj ET")
        page_label = f"Slide {index} / {total}"
        cmds.append(f"BT /F1 9 Tf {self.PAGE_W - 95} 10 Td ({_to_pdf_safe_text(page_label)}) Tj ET")

        return ("\n".join(cmds) + "\n").encode("ascii")

    def to_bytes(self) -> bytes:
        """Assemble a complete PDF 1.4 document with valid cross-reference table."""
        if not self.slides:
            self.add_slide("AURA Journal Club Pack", "No slides generated.")

        objects: List[bytes] = []

        # Object 1: Catalog, Object 2: Pages, Object 3: Font F1 (Helvetica), Object 4: Font F2 (Helvetica-Bold)
        page_obj_ids: List[int] = []
        total = len(self.slides)

        # Reserve slots 1..4
        objects.append(b"")  # placeholder for Catalog (1)
        objects.append(b"")  # placeholder for Pages (2)
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")  # 3
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")  # 4

        for idx, slide in enumerate(self.slides, start=1):
            stream = self._render_slide_stream(slide, idx, total)
            content_obj_id = len(objects) + 1
            objects.append(
                f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
                + stream
                + b"endstream"
            )
            page_obj_id = len(objects) + 1
            page_obj_ids.append(page_obj_id)
            objects.append(
                (
                    f"<< /Type /Page /Parent 2 0 R "
                    f"/MediaBox [0 0 {self.PAGE_W} {self.PAGE_H}] "
                    f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                    f"/Contents {content_obj_id} 0 R >>"
                ).encode("ascii")
            )

        kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
        objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
        objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_ids)} >>".encode("ascii")

        buf = bytearray()
        buf.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: List[int] = [0]

        for obj_num, body in enumerate(objects, start=1):
            offsets.append(len(buf))
            buf.extend(f"{obj_num} 0 obj\n".encode("ascii"))
            buf.extend(body)
            buf.extend(b"\nendobj\n")

        xref_offset = len(buf)
        buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        buf.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

        buf.extend(
            (
                f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
                f"startxref\n{xref_offset}\n%%EOF\n"
            ).encode("ascii")
        )
        return bytes(buf)


def _format_authors_short(authors: Any) -> str:
    if isinstance(authors, list):
        if not authors:
            return "Unknown Authors"
        if len(authors) <= 3:
            return ", ".join(str(a) for a in authors)
        return f"{authors[0]}, {authors[1]} et al."
    return str(authors or "Unknown Authors")


def _build_discussion_prompts(paper: Dict[str, Any], constraints: List[Dict[str, Any]]) -> List[str]:
    prompts: List[str] = []
    title_abs = f"{paper.get('title', '')} {paper.get('abstract', '')}".lower()

    if constraints:
        c0 = constraints[0]
        if c0.get("planck_tension_sigma") is not None:
            prompts.append(
                f"How robust is the reported {c0['label']} = {c0['value']} ({c0['planck_tension_sigma']} sigma vs Planck) to baryonic or prior-volume systematics?"
            )
        else:
            prompts.append(
                f"What systematic uncertainties dominate the reported {c0['label']} constraint?"
            )

    if any(k in title_abs for k in ("sbi", "simulation-based", "neural posterior", "likelihood-free")):
        prompts.append("Are the forward-model mocks sufficiently diverse to prevent simulation-to-data misspecification?")
    elif any(k in title_abs for k in ("hod", "semi-analytic", "galform", "subhalo", "galaxy formation")):
        prompts.append("How sensitive are the small-scale clustering predictions to assembly bias and orphan galaxy modelling?")
    else:
        prompts.append("What key methodological assumptions distinguish this analysis from standard baseline pipelines?")

    prompts.append("Which figures or datasets from this paper should we benchmark against our group's current pipeline?")
    return prompts[:3]


class JournalClubPackGenerator:
    """Builds weekly Markdown & PDF slide packs for departmental journal clubs."""

    def __init__(
        self,
        data_dir: Path,
        llm_runner: Optional[Callable[..., Optional[str]]] = None,
    ):
        self.data_dir = Path(data_dir)
        self.output_dir = self.data_dir / "journal_club"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.llm_runner = llm_runner

    def _synthesise_themes(
        self,
        papers: List[Dict[str, Any]],
        group_name: str,
    ) -> List[str]:
        """Generate 3-4 cross-paper thematic bullets using LLM if available, else deterministic synthesis."""
        if self.llm_runner is not None and papers:
            brief_list = "\n".join(
                f"- {p.get('title')} (arXiv:{p.get('arxiv_id')}): {(p.get('abstract') or '')[:260]}"
                for p in papers[:8]
            )
            prompt = (
                f"You are preparing a departmental journal club synthesis slide for {group_name}.\n"
                f"Given these papers:\n{brief_list}\n\n"
                "Return 4 concise bullet points (each starting with '- ') highlighting shared themes, "
                "methodological contrasts, and open questions for group discussion. Plain text only."
            )
            try:
                resp = self.llm_runner(prompt, max_tokens=450)
                if resp:
                    bullets = [
                        line.lstrip("-* ").strip()
                        for line in resp.splitlines()
                        if line.strip().startswith(("-", "*"))
                    ]
                    if bullets:
                        return bullets[:4]
            except Exception as exc:
                logger.info(f"Journal club LLM synthesis fallback triggered: {exc}")

        # Deterministic theme extraction fallback
        all_text = " ".join(f"{p.get('title', '')} {p.get('abstract', '')}" for p in papers).lower()
        themes: List[str] = [
            f"Curated {len(papers)} priority papers ranked for {group_name} discussion.",
        ]
        if any(k in all_text for k in ("sbi", "simulation-based", "neural posterior", "emulator")):
            themes.append("Simulation-based and emulator-accelerated inference methods feature prominently across this week's selection.")
        if any(k in all_text for k in ("desi", "euclid", "lsst", "planck", "boss")):
            themes.append("Direct relevance to Stage-IV survey pipelines (DESI, Euclid, Rubin LSST) and Planck/DESI tension tests.")
        if any(k in all_text for k in ("galform", "hod", "semi-analytic", "hydrodynamic", "clustering")):
            themes.append("Galaxy-halo connection and small-scale clustering systematics represent key recurring discussion points.")
        if len(themes) < 3:
            themes.append("Focus discussion on reproducibility, dataset coverage, and applicability to ongoing group projects.")
        return themes[:4]

    def generate_pack(
        self,
        papers: List[Dict[str, Any]],
        group_name: str = "Research Group",
        title: Optional[str] = None,
        week_label: Optional[str] = None,
        members_count: int = 0,
        slug_prefix: str = "group",
    ) -> Dict[str, Any]:
        """Generate both Marp Markdown and PDF slide decks and save them to disk."""
        if not papers:
            return {"ok": False, "error": "At least 1 paper is required to generate a Journal Club pack."}

        selected = papers[:10]
        now = utcnow()
        iso_year, iso_week, _ = now.isocalendar()
        resolved_week = week_label or f"{iso_year}-W{iso_week:02d}"
        resolved_title = title or f"{group_name} — Journal Club ({resolved_week})"
        date_str = now.strftime("%Y-%m-%d")

        # Build structured per-paper dossiers
        dossiers: List[Dict[str, Any]] = []
        used_keys: set[str] = set()
        for p in selected:
            constraints = extract_parameter_constraints(
                f"{p.get('title', '')}\n{p.get('abstract', '')}\n{p.get('summary', '')}"
            )
            cite_key = generate_cite_key(p, used_keys)
            used_keys.add(cite_key)
            summary = (p.get("summary") or "").strip()
            if not summary:
                abstract = re.sub(r"\s+", " ", (p.get("abstract") or "").strip())
                summary = abstract[:360] + ("..." if len(abstract) > 360 else "")
            dossiers.append(
                {
                    "paper": p,
                    "cite_key": cite_key,
                    "authors_short": _format_authors_short(p.get("authors", [])),
                    "summary": summary,
                    "constraints": constraints[:3],
                    "prompts": _build_discussion_prompts(p, constraints),
                }
            )

        themes = self._synthesise_themes(selected, group_name)

        # 1. Build Marp/Reveal.js Markdown Slide Deck
        md_slides: List[str] = []
        md_slides.append(
            "---\n"
            "marp: true\n"
            "theme: default\n"
            "paginate: true\n"
            "---\n\n"
            f"# {resolved_title}\n\n"
            f"**Group:** {group_name}  \n"
            f"**Date:** {date_str} ({resolved_week})  \n"
            f"**Selected Papers:** {len(selected)}"
            + (f" | **Group Members:** {members_count}" if members_count > 0 else "")
            + "\n\n*Generated automatically by AURA Research Intelligence*"
        )

        # Agenda slide
        agenda_rows = [
            "| # | Paper | Authors | Consensus | arXiv |",
            "|---|---|---|---|---|",
        ]
        for idx, d in enumerate(dossiers, start=1):
            p = d["paper"]
            c_pct = f"{p['consensus_percent']}%" if "consensus_percent" in p else (
                f"{int(round(float(p['score']) * 100))}%" if p.get("score") is not None else "Selected"
            )
            badge = f" ({p['consensus_badge']})" if p.get("consensus_badge") else ""
            short_title = (p.get("title") or "")[:64] + ("..." if len(p.get("title") or "") > 64 else "")
            agenda_rows.append(
                f"| {idx} | {short_title} | {d['authors_short']} | {c_pct}{badge} | `{p.get('arxiv_id', '')}` |"
            )
        md_slides.append("## Agenda & Group Consensus Overview\n\n" + "\n".join(agenda_rows))

        # Per-paper slides
        for idx, d in enumerate(dossiers, start=1):
            p = d["paper"]
            lines = [
                f"## Paper {idx}: {p.get('title', 'Untitled')}",
                f"**{d['authors_short']}** — `arXiv:{p.get('arxiv_id', '')}` ({str(p.get('published', ''))[:10]})",
                "",
            ]
            if p.get("consensus_badge"):
                sup_tag = " | Supervisor Endorsed" if p.get("supervisor_endorsed") else ""
                lines.append(
                    f"> **Group Consensus:** {p.get('consensus_percent', 0)}% ({p['consensus_badge']}{sup_tag}) "
                    f"— {p.get('rater_count', 0)} member vote(s)"
                )
                lines.append("")
            lines.append(f"### Summary\n{d['summary']}")
            if d["constraints"]:
                lines.append("\n### Extracted Cosmological Constraints")
                for c in d["constraints"]:
                    tension_bits = []
                    if c.get("planck_tension_sigma") is not None:
                        tension_bits.append(f"Planck 2018: {c['planck_tension_sigma']}σ")
                    if c.get("desi_tension_sigma") is not None:
                        tension_bits.append(f"DESI DR1: {c['desi_tension_sigma']}σ")
                    suffix = f" ({', '.join(tension_bits)})" if tension_bits else ""
                    lines.append(f"- `${c['latex']}$`{suffix}")
            lines.append("\n### Discussion Questions")
            for q in d["prompts"]:
                lines.append(f"- {q}")
            md_slides.append("\n".join(lines))

        # Synthesis slide
        md_slides.append(
            "## Cross-Paper Synthesis & Lab Takeaways\n\n"
            + "\n".join(f"- {t}" for t in themes)
        )

        # References slide
        ref_lines = ["## References & Quick Links", ""]
        for d in dossiers:
            p = d["paper"]
            url = p.get("url") or f"https://arxiv.org/abs/{p.get('arxiv_id', '')}"
            ref_lines.append(f"- **[{d['cite_key']}]** {d['authors_short']} — *{p.get('title', '')}* ({url})")
        md_slides.append("\n".join(ref_lines))

        markdown_content = "\n\n---\n\n".join(md_slides) + "\n"

        # 2. Build PDF Slide Deck
        pdf_writer = SimpleSlidePDFWriter()
        footer = f"{group_name} | Journal Club {resolved_week} | AURA"
        pdf_writer.add_slide(
            title=resolved_title,
            subtitle=f"{date_str} | {len(selected)} Selected Papers"
            + (f" | {members_count} Members" if members_count > 0 else ""),
            bullets=[
                f"{idx}. {d['paper'].get('title', '')[:88]} ({d['authors_short']})"
                for idx, d in enumerate(dossiers, start=1)
            ],
            callout="Prepared automatically from group consensus ratings and extracted cosmological parameter constraints.",
            footer=footer,
        )

        for idx, d in enumerate(dossiers, start=1):
            p = d["paper"]
            bullets = [
                f"Summary: {d['summary'][:260]}",
            ]
            if p.get("consensus_badge"):
                bullets.append(
                    f"Group Consensus: {p.get('consensus_percent', 0)}% ({p['consensus_badge']}, {p.get('rater_count', 0)} votes)"
                )
            for c in d["constraints"]:
                val_str = f"< {c['value']}" if c.get("upper_limit") else f"{c['value']} +/- {c['error_plus']}"
                t_str = f" (vs Planck: {c['planck_tension_sigma']} sigma)" if c.get("planck_tension_sigma") is not None else ""
                bullets.append(f"Constraint: {c['label']} = {val_str} {c.get('unit', '')}{t_str}".strip())
            pdf_writer.add_slide(
                title=f"Paper {idx}: {p.get('title', 'Untitled')}",
                subtitle=f"{d['authors_short']} | arXiv:{p.get('arxiv_id', '')} | {str(p.get('published', ''))[:10]}",
                bullets=bullets,
                callout=f"Discussion Prompt: {d['prompts'][0]}" if d["prompts"] else "",
                footer=footer,
            )

        pdf_writer.add_slide(
            title="Cross-Paper Synthesis & Discussion Themes",
            subtitle=f"{group_name} | Weekly Research Brief",
            bullets=themes,
            callout="Use AURA Comparative Matrix or Git/Overleaf Sync to export these citations directly to your thesis.",
            footer=footer,
        )

        pdf_bytes = pdf_writer.to_bytes()

        # 3. Persist files to data/journal_club/
        safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "_", slug_prefix)
        stamp = now.strftime("%Y%m%d_%H%M%S")
        md_filename = f"jc_{safe_prefix}_{resolved_week}_{stamp}.md"
        pdf_filename = f"jc_{safe_prefix}_{resolved_week}_{stamp}.pdf"
        (self.output_dir / md_filename).write_text(markdown_content, encoding="utf-8")
        (self.output_dir / pdf_filename).write_bytes(pdf_bytes)

        return {
            "ok": True,
            "title": resolved_title,
            "week_label": resolved_week,
            "paper_ids": [str(p.get("arxiv_id", "")) for p in selected],
            "papers_count": len(selected),
            "slide_count": len(pdf_writer.slides),
            "markdown_content": markdown_content,
            "markdown_filename": md_filename,
            "pdf_filename": pdf_filename,
            "pdf_size_bytes": len(pdf_bytes),
        }

    def get_pack_file_path(self, filename: str) -> Optional[Path]:
        """Safely resolve a journal club export file path."""
        if not filename:
            return None
        safe_name = Path(filename).name
        if safe_name != filename or ".." in filename:
            return None
        candidate = (self.output_dir / safe_name).resolve()
        root = self.output_dir.resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None
