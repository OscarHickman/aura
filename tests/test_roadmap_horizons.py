"""Comprehensive tests for all Strategic Roadmap Horizons:
1. Multimodal Figure & LaTeX Equation Extraction + Planck/DESI Contour Comparison
2. Lab Group Shared Consensus Feed & Differential Role Weighting
3. Automated Journal Club Pack Generator (Markdown & PDF Slide Decks)
4. On-Device Edge Embedding Inference (Manifest, MLP Weight Distillation & Numerical Parity)
5. Native iOS TestFlight Packaging Configuration
"""

import io
import json
import math
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import torch
import yaml
from pypdf import PdfReader
from werkzeug.security import generate_password_hash

from aura.edge_inference import (
    build_edge_model_manifest,
    build_user_edge_profile,
    export_preference_mlp_weights,
)
from aura.groups import GroupConsensusEngine
from aura.journal_club import JournalClubPackGenerator, SimpleSlidePDFWriter
from aura.model import PreferenceModel
from aura.multimodal import (
    MultimodalExtractor,
    extract_from_pdf,
    extract_latex_equations,
    extract_parameter_constraints,
)
from aura.recommender import RecommendationEngine
from aura.web.app import create_app


# Minimal valid 1x1 PNG bytes for tarball figure asset testing
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_sample_arxiv_tarball() -> bytes:
    tex = r"""
\documentclass{article}
\begin{document}
\section{Cosmological Constraints}
Using simulation-based inference on DESI LRG clustering, we obtain
$S_8 = 0.782^{+0.015}_{-0.012}$, $\sigma_8 = 0.805 \pm 0.018$, $\Omega_m = 0.309 \pm 0.009$,
$H_0 = 68.1 \pm 0.8$, and $\sum m_\nu < 0.068\,\mathrm{eV}$.

\begin{equation}
\label{eq:s8_def}
S_8 \equiv \sigma_8 \left(\frac{\Omega_m}{0.3}\right)^{0.5}
\end{equation}

\begin{align}
\label{eq:pk_model}
P(k, \mu) &= (b_1 + f \mu^2)^2 P_{\mathrm{lin}}(k) + P_{\mathrm{shot}}
\end{align}

\begin{figure}
\includegraphics[width=\linewidth]{figs/planck_desi_contours}
\caption{Marginalised 68\% and 95\% posterior contours in the $\Omega_m$--$S_8$ plane compared against Planck 2018 and DESI DR1.}
\label{fig:contours}
\end{figure}

\begin{figure}
\includegraphics{figs/pipeline_diagram.png}
\caption{Overview of the neural posterior estimation workflow.}
\label{fig:workflow}
\end{figure}
\end{document}
"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tex_bytes = tex.encode("utf-8")
        info = tarfile.TarInfo(name="main.tex")
        info.size = len(tex_bytes)
        tf.addfile(info, io.BytesIO(tex_bytes))

        for fname in ("figs/planck_desi_contours.png", "figs/pipeline_diagram.png"):
            img_info = tarfile.TarInfo(name=fname)
            img_info.size = len(TINY_PNG)
            tf.addfile(img_info, io.BytesIO(TINY_PNG))

        # Include a path-traversal member to ensure it is ignored safely
        evil = tarfile.TarInfo(name="../escape.tex")
        evil.size = 4
        tf.addfile(evil, io.BytesIO(b"evil"))

    return buf.getvalue()


class TestRoadmapHorizons(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.engine = RecommendationEngine(
            categories=["astro-ph.CO", "astro-ph.GA"],
            data_dir=str(self.data_dir),
        )

        # Create admin/supervisor + collaborator + phd student users
        pw_hash = generate_password_hash("StrongPass123!")
        self.uid_supervisor = self.engine.db.create_user(
            "supervisor@durham.ac.uk", pw_hash, is_admin=True
        )
        self.uid_collab = self.engine.db.create_user(
            "collab@durham.ac.uk", pw_hash, is_admin=False
        )
        self.uid_student = self.engine.db.create_user(
            "student@durham.ac.uk", pw_hash, is_admin=False
        )

        self.paper_sbi = {
            "arxiv_id": "2601.10001",
            "title": "Simulation-Based Inference of S_8 and sigma_8 from DESI DR1 Galaxy Clustering",
            "abstract": (
                "We constrain cosmological parameters using neural posterior estimation on small-scale "
                "clustering mocks, finding S_8 = 0.785 +/- 0.016, sigma_8 = 0.808 +/- 0.014, "
                "Omega_m = 0.308 +/- 0.008, and H_0 = 68.4 +/- 0.7 km/s/Mpc."
            ),
            "authors": ["Oscar Hickman", "Carlton Baugh", "Sownak Bose"],
            "categories": ["astro-ph.CO"],
            "published": "2026-10-12T00:00:00Z",
            "url": "https://arxiv.org/abs/2601.10001",
            "pdf_url": "https://arxiv.org/pdf/2601.10001.pdf",
        }
        self.paper_sam = {
            "arxiv_id": "2601.10002",
            "title": "GALFORM Semi-Analytic Galaxy Formation Calibrated on Euclid and DESI",
            "abstract": (
                "Calibrating merger clock physics and orphan galaxies in GALFORM for Stage-IV "
                "galaxy clustering with w_0 = -0.85 +/- 0.07."
            ),
            "authors": ["Carlton Baugh", "Oscar Hickman"],
            "categories": ["astro-ph.CO", "astro-ph.GA"],
            "published": "2026-10-14T00:00:00Z",
            "url": "https://arxiv.org/abs/2601.10002",
        }
        self.paper_mg = {
            "arxiv_id": "2601.10003",
            "title": "Testing Modified Gravity Screening with Redshift-Space Distortions",
            "abstract": "Constraining f(R) and nDGP screening scales with f sigma_8 = 0.455 +/- 0.022.",
            "authors": ["Baojiu Li"],
            "categories": ["astro-ph.CO"],
            "published": "2026-10-15T00:00:00Z",
            "url": "https://arxiv.org/abs/2601.10003",
        }

        rng = np.random.default_rng(42)
        base_vec = rng.standard_normal(384).astype(np.float32)
        base_vec /= np.linalg.norm(base_vec)
        vec2 = base_vec + 0.15 * rng.standard_normal(384).astype(np.float32)
        vec2 /= np.linalg.norm(vec2)
        vec3 = -base_vec + 0.2 * rng.standard_normal(384).astype(np.float32)
        vec3 /= np.linalg.norm(vec3)

        self.engine.db.add_paper(self.paper_sbi, embedding=base_vec)
        self.engine.db.add_paper(self.paper_sam, embedding=vec2)
        self.engine.db.add_paper(self.paper_mg, embedding=vec3)

        with patch("aura.web.app.RecommendationEngine", return_value=self.engine):
            self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()

    def tearDown(self):
        self.engine.close()
        self.temp_dir.cleanup()

    def _login(self, email: str, password: str = "StrongPass123!"):
        resp = self.client.post(
            "/api/auth/login",
            json={"email": email, "password": password},
        )
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()["token"]

    # ------------------------------------------------------------------
    # 1. Multimodal Figure & Equation Extraction
    # ------------------------------------------------------------------

    def test_parameter_constraints_and_tensions(self):
        text = (
            r"We find $S_8 = 0.782^{+0.015}_{-0.012}$, $\sigma_8 = 0.811 \pm 0.008$, "
            r"$H_0 = 73.0 \pm 1.0$, and $\sum m_\nu < 0.065\,\mathrm{eV}$."
        )
        constraints = extract_parameter_constraints(text)
        by_param = {c["parameter"]: c for c in constraints}
        self.assertIn("S_8", by_param)
        self.assertIn("sigma_8", by_param)
        self.assertIn("H_0", by_param)
        self.assertIn("sum_m_nu", by_param)

        # S_8=0.782 (+0.015/-0.012) vs Planck 0.832 +/- 0.013 -> ~2.52 sigma tension
        self.assertGreater(by_param["S_8"]["planck_tension_sigma"], 2.0)
        # H_0=73.0 +/- 1.0 vs Planck 67.36 +/- 0.54 -> >4.5 sigma significant tension
        self.assertEqual(by_param["H_0"]["planck_status"], "significant_tension")
        # sigma_8=0.811 +/- 0.008 vs Planck 0.8111 +/- 0.006 -> consistent
        self.assertEqual(by_param["sigma_8"]["planck_status"], "consistent")
        # Neutrino upper limit tighter than DESI 0.072 eV
        self.assertTrue(by_param["sum_m_nu"]["upper_limit"])
        self.assertEqual(by_param["sum_m_nu"]["desi_status"], "tighter_than_desi")

    def test_tarball_multimodal_extraction_and_api(self):
        tar_bytes = _make_sample_arxiv_tarball()
        extractor = MultimodalExtractor(data_dir=self.data_dir)
        res = extractor.extract_paper(self.paper_sbi, allow_network=False, raw_source_bytes=tar_bytes)

        self.assertEqual(res["source_type"], "arxiv_source")
        self.assertGreaterEqual(len(res["equations"]), 2)
        self.assertTrue(any("S_8" in eq["latex"] for eq in res["equations"]))
        self.assertEqual(len(res["figures"]), 2)
        # Contour plot should be prioritised first with saved PNG asset
        self.assertTrue(res["figures"][0]["is_contour"])
        self.assertIsNotNone(res["figures"][0]["asset_filename"])

        # Persist & serve via Flask API
        self.engine.db.save_paper_extraction(
            arxiv_id=self.paper_sbi["arxiv_id"],
            source_type=res["source_type"],
            equations=res["equations"],
            figures=res["figures"],
            constraints=res["constraints"],
        )

        token = self._login("supervisor@durham.ac.uk")
        headers = {"Authorization": f"Bearer {token}"}

        api_res = self.client.get(f"/api/papers/{self.paper_sbi['arxiv_id']}/multimodal", headers=headers)
        self.assertEqual(api_res.status_code, 200)
        payload = api_res.get_json()
        self.assertTrue(payload["cached"])
        self.assertEqual(len(payload["figures"]), 2)

        # Serve extracted PNG figure asset
        fname = payload["figures"][0]["asset_filename"]
        with self.client.get(
            f"/api/papers/{self.paper_sbi['arxiv_id']}/figures/{fname}", headers=headers
        ) as img_resp:
            self.assertEqual(img_resp.status_code, 200)
            self.assertEqual(img_resp.data[:4], b"\x89PNG")

        # Path traversal attempt must fail with 404
        evil_resp = self.client.get(
            f"/api/papers/{self.paper_sbi['arxiv_id']}/figures/../../papers.db", headers=headers
        )
        self.assertEqual(evil_resp.status_code, 404)

    def test_pdf_fallback_extraction_and_latex_extractor(self):
        pdf = SimpleSlidePDFWriter()
        pdf.add_slide(
            title="DESI Cosmology",
            subtitle="Figure 1: Posterior contours for S_8 = 0.790 +/- 0.015",
            bullets=["sigma_8 = 0.812 +/- 0.011", "Omega_m = 0.305 +/- 0.010"],
        )
        pdf_res = extract_from_pdf(pdf.to_bytes(), "2601.99999", output_dir=self.data_dir / "extracted_figures")
        self.assertEqual(pdf_res["source_type"], "pdf")
        params = {c["parameter"] for c in pdf_res["constraints"]}
        self.assertIn("sigma_8", params)
        self.assertIn("Omega_m", params)

        eqs = extract_latex_equations(r"\[ P(k) = b^2 P_{\mathrm{m}}(k) \]")
        self.assertEqual(len(eqs), 1)
        self.assertTrue(eqs[0]["is_cosmological"])

    # ------------------------------------------------------------------
    # 2. Lab Group Shared Consensus Feed & Differential Weighting
    # ------------------------------------------------------------------

    def test_group_consensus_differential_weights_and_api(self):
        gid = self.engine.db.create_group("Durham Cosmology Lab", "ICC Galaxy Formation & SBI")
        self.assertIsNotNone(gid)
        self.engine.db.add_group_member(gid, self.uid_supervisor, role="supervisor")  # 2.0x
        self.engine.db.add_group_member(gid, self.uid_collab, role="collaborator")    # 1.5x
        self.engine.db.add_group_member(gid, self.uid_student, role="phd_student")    # 1.2x

        # Paper 1: Strong consensus (supervisor 5, collaborator 5, student 4)
        self.engine.db.rate_paper(self.paper_sbi["arxiv_id"], 5, user_id=self.uid_supervisor)
        self.engine.db.rate_paper(self.paper_sbi["arxiv_id"], 5, user_id=self.uid_collab)
        self.engine.db.rate_paper(self.paper_sbi["arxiv_id"], 4, user_id=self.uid_student)

        # Paper 2: Contested (supervisor 5 vs student 1) -> weighted still > 3 because supervisor is 2.0x vs 1.2x
        self.engine.db.rate_paper(self.paper_sam["arxiv_id"], 5, user_id=self.uid_supervisor)
        self.engine.db.rate_paper(self.paper_sam["arxiv_id"], 1, user_id=self.uid_student)

        consensus = GroupConsensusEngine(self.engine.db).get_consensus_feed(gid, limit=10)
        self.assertTrue(consensus["ok"])
        self.assertAlmostEqual(consensus["total_group_weight"], 4.7, places=2)

        papers = consensus["papers"]
        self.assertGreaterEqual(len(papers), 2)
        self.assertEqual(papers[0]["arxiv_id"], self.paper_sbi["arxiv_id"])
        self.assertEqual(papers[0]["consensus_badge"], "Strong Consensus")
        self.assertTrue(papers[0]["supervisor_endorsed"])

        by_id = {p["arxiv_id"]: p for p in papers}
        self.assertEqual(by_id[self.paper_sam["arxiv_id"]]["consensus_badge"], "Contested")
        # Supervisor (2.0x -> 1.0) + student (1.2x -> 0.0) => weighted mean 2.0/3.2 = 0.625 => weighted_rating 3.5
        self.assertAlmostEqual(by_id[self.paper_sam["arxiv_id"]]["weighted_rating"], 3.5, places=1)

        # Test API endpoints & role update
        token = self._login("supervisor@durham.ac.uk")
        headers = {"Authorization": f"Bearer {token}"}

        r_list = self.client.get("/api/groups", headers=headers)
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.get_json()["all_groups"]), 1)

        r_cons = self.client.get(f"/api/groups/{gid}/consensus?sort=contested", headers=headers)
        self.assertEqual(r_cons.status_code, 200)
        self.assertEqual(r_cons.get_json()["papers"][0]["arxiv_id"], self.paper_sam["arxiv_id"])

        r_role = self.client.put(
            f"/api/groups/{gid}/members/{self.uid_student}/role",
            headers=headers,
            json={"role": "postdoc", "weight": 1.6},
        )
        self.assertEqual(r_role.status_code, 200)
        members = self.engine.db.get_group_members(gid)
        student_row = next(m for m in members if m["id"] == self.uid_student)
        self.assertEqual(student_row["role"], "postdoc")
        self.assertAlmostEqual(student_row["weight"], 1.6, places=2)

    # ------------------------------------------------------------------
    # 3. Automated Journal Club Pack Generator (Markdown & PDF Slides)
    # ------------------------------------------------------------------

    def test_journal_club_pack_generation_and_download(self):
        gid = self.engine.db.create_group("Durham Journal Club", "Weekly astro-ph.CO briefing")
        self.engine.db.add_group_member(gid, self.uid_supervisor, role="supervisor")
        self.engine.db.rate_paper(self.paper_sbi["arxiv_id"], 5, user_id=self.uid_supervisor)
        self.engine.db.rate_paper(self.paper_sam["arxiv_id"], 4, user_id=self.uid_supervisor)

        token = self._login("supervisor@durham.ac.uk")
        headers = {"Authorization": f"Bearer {token}"}

        resp = self.client.post(
            f"/api/groups/{gid}/journal-club",
            headers=headers,
            json={
                "title": "Durham Cosmology Weekly Briefing",
                "week_label": "2026-W42",
                "arxiv_ids": [self.paper_sbi["arxiv_id"], self.paper_sam["arxiv_id"]],
            },
        )
        self.assertEqual(resp.status_code, 200)
        pack = resp.get_json()
        self.assertTrue(pack["ok"])
        self.assertEqual(pack["papers_count"], 2)
        self.assertEqual(pack["slide_count"], 4)  # Cover + 2 papers + Synthesis
        self.assertIn("marp: true", pack["markdown_content"])
        self.assertIn("S_8", pack["markdown_content"])

        # Download PDF and verify with pypdf PdfReader
        with self.client.get(pack["pdf_url"], headers=headers) as pdf_resp:
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertEqual(pdf_resp.mimetype, "application/pdf")
            reader = PdfReader(io.BytesIO(pdf_resp.data))
            self.assertEqual(len(reader.pages), 4)
            page0_text = reader.pages[0].extract_text() or ""
            self.assertIn("Durham Cosmology Weekly Briefing", page0_text)

        # Download Markdown slide deck
        with self.client.get(pack["markdown_url"], headers=headers) as md_resp:
            self.assertEqual(md_resp.status_code, 200)
            self.assertIn("Cross-Paper Synthesis", md_resp.data.decode("utf-8"))

        # History endpoint lists the saved pack
        hist_resp = self.client.get(f"/api/groups/{gid}/journal-club", headers=headers)
        self.assertEqual(hist_resp.status_code, 200)
        self.assertEqual(hist_resp.get_json()["total"], 1)

    # ------------------------------------------------------------------
    # 4. On-Device Edge Embedding Inference (Backend & Weight Parity)
    # ------------------------------------------------------------------

    def test_edge_inference_mlp_parity_and_api(self):
        model = PreferenceModel(self.data_dir / "edge_test.pt", embedding_dim=384)
        rng = np.random.default_rng(7)
        pos_emb = rng.standard_normal(384).astype(np.float32)
        pos_emb /= np.linalg.norm(pos_emb)
        neg_emb = -pos_emb
        model.train_step([pos_emb, neg_emb], [1.0, 0.0], epochs=5)

        layers = export_preference_mlp_weights(model, decimals=6)
        self.assertGreaterEqual(len(layers), 2)

        # Pure-Python forward pass using exported JSON weights must match PyTorch eval()
        test_vec = rng.standard_normal(384).astype(np.float32)
        test_vec /= np.linalg.norm(test_vec)
        model.model.eval()
        with torch.no_grad():
            pt_score = float(model.model(torch.tensor(test_vec).unsqueeze(0)).item())

        cur = test_vec.tolist()
        for layer in layers:
            w = np.asarray(layer["weight"], dtype=np.float64)
            b = np.asarray(layer["bias"], dtype=np.float64)
            out = w @ np.asarray(cur, dtype=np.float64) + b
            if layer["activation"] == "relu":
                out = np.maximum(0.0, out)
            elif layer["activation"] == "sigmoid":
                out = 1.0 / (1.0 + np.exp(-out))
            cur = out.tolist()
        exported_score = float(cur[0])
        self.assertTrue(math.isclose(pt_score, exported_score, abs_tol=1e-4))

        # Test Flask Edge API endpoints
        self.engine.rate_paper(self.paper_sbi["arxiv_id"], 5, user_id=self.uid_supervisor)
        self.engine.rate_paper(self.paper_mg["arxiv_id"], 0, user_id=self.uid_supervisor)

        token = self._login("supervisor@durham.ac.uk")
        headers = {"Authorization": f"Bearer {token}"}

        m_resp = self.client.get("/api/edge/model-manifest", headers=headers)
        self.assertEqual(m_resp.status_code, 200)
        manifest = m_resp.get_json()
        self.assertEqual(manifest["runtime"], "onnxruntime-react-native")
        self.assertEqual(manifest["embedding_model"]["embedding_dim"], 384)

        p_resp = self.client.get("/api/edge/profile", headers=headers)
        self.assertEqual(p_resp.status_code, 200)
        profile = p_resp.get_json()
        self.assertEqual(profile["embedding_dim"], 384)
        self.assertIsNotNone(profile["positive_centroid"])
        self.assertGreater(len(profile["mlp_layers"]), 0)
        self.assertGreater(len(profile["positive_terms"]), 0)

    # ------------------------------------------------------------------
    # 5. Native iOS TestFlight Packaging Configuration Validation
    # ------------------------------------------------------------------

    def test_ios_testflight_workflow_and_app_config(self):
        repo_root = Path(__file__).resolve().parents[1]
        deploy_yml = yaml.safe_load((repo_root / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
        self.assertIn("build-ios", deploy_yml["jobs"])
        ios_job = deploy_yml["jobs"]["build-ios"]
        self.assertIn("macos", ios_job["runs-on"])
        step_names = [s.get("name", "") for s in ios_job["steps"]]
        self.assertTrue(any("TestFlight" in name for name in step_names))
        self.assertTrue(any("Clean up ephemeral Apple signing credentials" in name for name in step_names))

        app_json = json.loads((repo_root / "mobile/app.json").read_text(encoding="utf-8"))
        ios_cfg = app_json["expo"]["ios"]
        self.assertEqual(ios_cfg["bundleIdentifier"], "com.oscarhickman.aura")
        self.assertFalse(ios_cfg["infoPlist"]["ITSAppUsesNonExemptEncryption"])
        self.assertIn("audio", ios_cfg["infoPlist"]["UIBackgroundModes"])
        self.assertIn("remote-notification", ios_cfg["infoPlist"]["UIBackgroundModes"])

        # Ensure JournalClubPackGenerator handles empty paper list cleanly
        jc = JournalClubPackGenerator(data_dir=self.data_dir)
        empty_res = jc.generate_pack([])
        self.assertFalse(empty_res["ok"])

        # Ensure Edge profile builder handles untrained user cleanly
        untrained = build_user_edge_profile(self.engine, user_id=self.uid_student)
        self.assertEqual(untrained["total_trained"], 0)
        self.assertEqual(untrained["mlp_layers"], [])

        # Ensure build_edge_model_manifest works for mpnet too
        mpnet_manifest = build_edge_model_manifest("all-mpnet-base-v2", embedding_dim=768, onnx_head_available=True)
        self.assertEqual(mpnet_manifest["embedding_model"]["embedding_dim"], 768)
        self.assertEqual(mpnet_manifest["preference_head"]["format"], "onnx")

    def test_pdf_figure_rasterisation_and_2d_contours(self):
        """Verify PDF figures inside arXiv tarballs rasterise to PNG and 2D contour planes populate."""
        pdf_fig = SimpleSlidePDFWriter()
        pdf_fig.add_slide("Omega_m vs S_8 Posterior Contours", "Planck 2018 vs DESI DR1")
        pdf_bytes = pdf_fig.to_bytes()

        tex = r"""
\documentclass{article}
\begin{document}
We find $S_8 = 0.785 \pm 0.015$, $\sigma_8 = 0.808 \pm 0.012$, and $\Omega_m = 0.306 \pm 0.009$.
\begin{figure}
\includegraphics{figs/contours_vector.pdf}
\caption{68\% and 95\% contours in the $\Omega_m$--$S_8$ plane.}
\label{fig:vec_contours}
\end{figure}
\end{document}
"""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            tb = tex.encode("utf-8")
            ti = tarfile.TarInfo("paper.tex")
            ti.size = len(tb)
            tf.addfile(ti, io.BytesIO(tb))

            pi = tarfile.TarInfo("figs/contours_vector.pdf")
            pi.size = len(pdf_bytes)
            tf.addfile(pi, io.BytesIO(pdf_bytes))

        extractor = MultimodalExtractor(data_dir=self.data_dir)
        res = extractor.extract_paper(self.paper_sbi, allow_network=False, raw_source_bytes=buf.getvalue())
        self.assertEqual(len(res["figures"]), 1)
        fig = res["figures"][0]
        self.assertTrue(fig["is_contour"])
        self.assertIsNotNone(fig["asset_filename"])
        # Caption should have cleaned \% -> % and -- -> en-dash
        self.assertIn("68% and 95%", fig["caption"])
        # 2D contour planes must include Omega_m_S_8 and Omega_m_sigma_8
        plane_ids = {p["id"] for p in res["contour_planes"]}
        self.assertIn("Omega_m_S_8", plane_ids)
        self.assertIn("Omega_m_sigma_8", plane_ids)
        # If pdftoppm is present, asset should be rasterised to a valid PNG
        asset_path = extractor.get_figure_asset_path(self.paper_sbi["arxiv_id"], fig["asset_filename"])
        self.assertIsNotNone(asset_path)
        if fig["format"] == "png":
            self.assertEqual(asset_path.read_bytes()[:4], b"\x89PNG")

    def test_member_email_invite_pack_email_and_edge_onnx_download(self):
        """Verify adding member by email, pack preview/email/delete, ONNX download, and OpenAPI spec."""
        gid = self.engine.db.create_group("Durham SBI Lab", "Simulation-based inference group")
        self.engine.db.add_group_member(gid, self.uid_supervisor, role="supervisor")
        self.engine.db.rate_paper(self.paper_sbi["arxiv_id"], 5, user_id=self.uid_supervisor)

        token = self._login("supervisor@durham.ac.uk")
        headers = {"Authorization": f"Bearer {token}"}

        # Add member by email
        r_add = self.client.post(
            f"/api/groups/{gid}/members",
            headers=headers,
            json={"email": "collab@durham.ac.uk", "role": "collaborator"},
        )
        self.assertEqual(r_add.status_code, 200)
        self.assertEqual(r_add.get_json()["status"], "ok")

        # Generate a journal club pack, preview it, email it (mocked SMTP), and delete it
        r_gen = self.client.post(
            f"/api/groups/{gid}/journal-club",
            headers=headers,
            json={"title": "SBI Weekly Deck", "limit": 2},
        )
        self.assertEqual(r_gen.status_code, 200)
        pack_id = r_gen.get_json()["id"]

        r_prev = self.client.get(f"/api/journal-club/{pack_id}", headers=headers)
        self.assertEqual(r_prev.status_code, 200)
        self.assertIn("SBI Weekly Deck", r_prev.get_json()["title"])

        with patch("aura.email_digest.load_email_config", return_value={
            "smtp_host": "smtp.test", "smtp_port": 587, "smtp_username": "u",
            "smtp_password": "p", "from_email": "aura@durham.ac.uk", "to_email": "a@b.c",
            "use_tls": True, "use_ssl": False,
        }), patch("aura.email_digest.smtplib.SMTP") as mock_smtp:
            r_mail = self.client.post(f"/api/groups/{gid}/journal-club/{pack_id}/email", headers=headers, json={})
            self.assertEqual(r_mail.status_code, 200)
            self.assertEqual(r_mail.get_json()["sent_count"], 2)
            self.assertTrue(mock_smtp.called)

        r_del = self.client.delete(f"/api/journal-club/{pack_id}", headers=headers)
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(self.client.get(f"/api/journal-club/{pack_id}", headers=headers).status_code, 404)

        # Edge ONNX binary download endpoint (404 before file exists, 200 when present)
        self.assertEqual(self.client.get("/api/edge/preference.onnx", headers=headers).status_code, 404)
        onnx_file = self.data_dir / "edge" / f"preference_user_{self.uid_supervisor}.onnx"
        onnx_file.parent.mkdir(parents=True, exist_ok=True)
        onnx_file.write_bytes(b"ONNX_DUMMY_BINARY")
        with self.client.get("/api/edge/preference.onnx", headers=headers) as r_onnx:
            self.assertEqual(r_onnx.status_code, 200)
            self.assertEqual(r_onnx.data, b"ONNX_DUMMY_BINARY")

        # OpenAPI spec documents all new endpoints
        repo_root = Path(__file__).resolve().parents[1]
        openapi = json.loads((repo_root / "aura/web/static/openapi.json").read_text(encoding="utf-8"))
        for ep in (
            "/api/papers/{arxiv_id}/multimodal",
            "/api/edge/model-manifest",
            "/api/edge/profile",
            "/api/edge/preference.onnx",
            "/api/groups/{group_id}/consensus",
            "/api/groups/{group_id}/journal-club",
            "/api/journal-club/{pack_id}/download",
        ):
            self.assertIn(ep, openapi["paths"])


if __name__ == "__main__":
    unittest.main()
