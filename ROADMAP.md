# AURA Development Roadmap

**Current Release:** `v1.8.1` — All strategic horizons from `v1.7.2` (On-Device Edge Embedding Inference, Multimodal Figure & Equation Extraction with 2D Planck/DESI contour comparison, Lab Group Shared Consensus Feed with differential role weightings, Automated Journal Club Pack Generator for PDF & Markdown slide decks, and Native iOS TestFlight CI/CD Packaging) have been implemented and verified across Python CI, mobile unit/contract tests, native Android and iOS (`macos-26` / Xcode 26) builds, and live Puppeteer MCP testing.

*Historical achievements and release logs are documented in [`ACHIEVEMENTS.md`](ACHIEVEMENTS.md).*

---

## Completed Strategic Horizons

- **On-Device Edge Embedding Inference**:
  - Backend manifest, PyTorch `PaperPreferenceNet` MLP weight distillation, prototype centroids, and optional ONNX head export (`aura/edge_inference.py`, `/api/edge/model-manifest`, `/api/edge/profile`, `/api/edge/export-onnx`, `python run.py export-edge`).
  - Mobile React Native ONNX Runtime engine with WordPiece tokenizer, attention-masked mean pooling, on-device MLP scoring, and zero-network local fallback (`mobile/src/services/edgeInference.ts`, integrated into `SettingsScreen` and `PaperDetailScreen`).
- **Multimodal Figure & Equation Extraction**:
  - arXiv e-print source tarball & PDF parser extracting LaTeX equation blocks, contour plots, and cosmological constraints ($\sigma_8, S_8, \Omega_m, H_0, w_0, w_a, n_s, f\sigma_8, \sum m_\nu$) with automated Gaussian tension comparison against Planck 2018 and DESI DR1 (`aura/multimodal.py`, `/api/papers/<id>/multimodal`, `/api/papers/<id>/figures/<filename>`, `python run.py extract-multimodal`).
  - Inline SVG Planck/DESI constraint comparison charts, KaTeX-rendered equation cards, and figure gallery in `paper_detail.html` and mobile `PaperDetailScreen`.
- **Lab Group Shared Consensus Feed**:
  - Differential role-weighted group affinity rankings (`supervisor: 2.0×`, `collaborator: 1.5×`, `postdoc: 1.4×`, `phd_student: 1.2×`, `member: 1.0×`, customisable per member) with inter-rater agreement metrics, consensus badges (`Strong Consensus`, `Supervisor Pick`, `Contested`, `Group Discovery`), and centroid-based group discovery (`aura/groups.py`, `/api/groups`, `/api/groups/<id>/consensus`, `/api/groups/<id>/members/<uid>/role`, upgraded `group_detail.html`).
- **Automated Journal Club Pack Generator**:
  - Weekly Marp/Reveal.js Markdown slide decks and dependency-free 16:9 widescreen PDF presentation decks synthesising selected/consensus papers, cosmological constraints, discussion prompts, and cross-paper themes (`aura/journal_club.py`, `/api/groups/<id>/journal-club`, `/api/journal-club/<pack_id>/download`, `python run.py journal-club`, interactive modal & pack history in `group_detail.html`).
- **Native iOS TestFlight Packaging**:
  - Automated `macos-26` (Xcode 26 / Swift 6.2+) `build-ios` job in `.github/workflows/deploy.yml` with deterministic build numbering, ephemeral keychain management, `ExportOptions.plist` generator (`mobile/scripts/generate-ios-export-options.js`), TestFlight upload via `xcrun altool`, and unsigned `iphonesimulator` verification fallback when Apple secrets are not yet configured.
  - iOS ATS home-server support in `mobile/plugins/withHomeServer.js`, iOS background modes & encryption compliance in `mobile/app.json`, and iOS JS bundle export gating in `.github/workflows/ci.yml`.

---

## Remaining External Operational Prerequisites

- **Apple Developer / App Store Connect Credentials**: Populate `IOS_DIST_CERT_BASE64`, `IOS_DIST_CERT_PASSWORD`, `IOS_PROVISIONING_PROFILE_BASE64`, `IOS_TEAM_ID`, and App Store Connect API key secrets in GitHub Actions to enable signed TestFlight uploads (see [`mobile/RELEASE.md`](mobile/RELEASE.md)).

---

## Non-Goals (Explicitly Out of Scope)

- **In-App PDF Annotation Editor:** AURA is an intelligence and discovery engine, not a canvas PDF annotation tool. Annotations belong in Zotero or native tablet readers synced via API.
- **Public Social Network:** AURA is a private, focused personal and research group intelligence platform without public follower feeds or social networking bloat.
- **Manuscript Authoring Suite:** Manuscript drafts belong in Overleaf or LaTeX editors; AURA provides exportable BibTeX and literature synthesis skeletons.
- **Archival Mirroring:** AURA indexes and caches metadata and embeddings, but defers full archival storage to arXiv, NASA ADS, and Semantic Scholar.
