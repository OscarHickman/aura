import os
import logging
from datetime import timedelta
import xml.etree.ElementTree as ElementTree
import requests
import yaml
from celery import Celery

from .recommender import RecommendationEngine
from .fetcher import ArxivSource, ADSSource
from .embedder import embed_papers_batch
from aura.timeutil import utcnow
from aura import __version__

logger = logging.getLogger(__name__)

# Load config
config_path = os.environ.get("AI_PAPERS_CONFIG", "config.yaml")
config: dict = {}
if os.path.exists(config_path):
    with open(config_path) as f:
        config = yaml.safe_load(f) or {}

celery_config = config.get("celery", {})
default_broker = "sqla+sqlite:///data/celerydb.sqlite"
default_backend = "db+sqlite:///data/celeryresults.sqlite"

# Ensure data directory exists
data_dir = config.get("data_dir", "data")
os.makedirs(data_dir, exist_ok=True)

broker_url = celery_config.get("broker_url", os.environ.get("CELERY_BROKER_URL", default_broker))
result_backend = celery_config.get("result_backend", os.environ.get("CELERY_RESULT_BACKEND", default_backend))

celery_app = Celery("aura_tasks", broker=broker_url, backend=result_backend)

celery_app.conf.update(
    task_track_started=True,
)


@celery_app.task
def worker_smoke_task():
    """Verify broker delivery, worker execution and result retrieval without changing user data."""
    return {"status": "ok", "version": __version__}


@celery_app.task(bind=True)
def fetch_papers_task(self, max_results=200, days_back=2, generate_summaries=False):
    """Orchestrates paper fetching in small batches using countdown retries."""
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )
    
    task_id = self.request.id
    engine.db.create_task_entry(task_id, "fetch_papers", status="RUNNING")
    engine.db.update_task_progress(task_id, progress=0, total=max_results, status="RUNNING")
    engine.close()
    
    # Trigger first batch page fetch task
    fetch_papers_page_task.delay(
        task_id=task_id,
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        max_results=max_results,
        days_back=days_back,
        generate_summaries=generate_summaries,
        start=0,
        new_papers_count=0
    )
    
    return {"status": "started", "task_id": task_id}

@celery_app.task(bind=True)
def fetch_papers_page_task(self, task_id, categories, max_results, days_back, generate_summaries, start, new_papers_count):
    """Fetches a single page of papers, saves to DB, then schedules the next page."""
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=categories,
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )
    
    try:
        # Build query
        cat_query = " OR ".join(f"cat:{cat}" for cat in categories)
        end_date = utcnow()
        start_date = end_date - timedelta(days=days_back)
        date_from = start_date.strftime("%Y%m%d")
        date_to = end_date.strftime("%Y%m%d")
        
        batch_size = min(max_results - start, 100)
        if batch_size <= 0:
            # Finish task
            engine.db.complete_task(task_id, status="SUCCESS", result={"new_papers": new_papers_count})
            engine.db.log_fetch(new_papers_count, categories)
            engine.close()
            return {"new_papers": new_papers_count}
            
        query = f"({cat_query}) AND submittedDate:[{date_from}0000 TO {date_to}2359]"
        params = {
            "search_query": query,
            "start": start,
            "max_results": batch_size,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
        
        engine.db.update_task_progress(task_id, progress=start, total=max_results)
        
        logger.info(f"Task {task_id}: Fetching arXiv papers start={start}, batch_size={batch_size}")
        source = ArxivSource()
        resp = requests.get(source.ARXIV_API_URL, params=params, timeout=30)
        resp.raise_for_status()
        
        root = ElementTree.fromstring(resp.text)
        entries = root.findall(f"{source.ATOM_NS}entry")
        
        # Fallback to simple if no entries on first page
        if not entries and start == 0:
            logger.info(f"Task {task_id}: Date-filtered fetch returned no papers, trying simple fetch")
            params_simple = {
                "search_query": cat_query,
                "start": start,
                "max_results": batch_size,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }
            resp = requests.get(source.ARXIV_API_URL, params=params_simple, timeout=30)
            resp.raise_for_status()
            root = ElementTree.fromstring(resp.text)
            entries = root.findall(f"{source.ATOM_NS}entry")
            
        papers = []
        for entry in entries:
            paper = source._parse_entry(entry)
            if paper:
                papers.append(paper)
                
        if not papers:
            engine.db.complete_task(task_id, status="SUCCESS", result={"new_papers": new_papers_count})
            engine.db.log_fetch(new_papers_count, categories)
            engine.close()
            return {"new_papers": new_papers_count}
            
        # Separate new vs existing
        existing_ids = set()
        papers_needing_summary = []
        for paper in papers:
            existing_paper = engine.db.get_paper(paper["arxiv_id"])
            if existing_paper:
                existing_ids.add(paper["arxiv_id"])
                if not existing_paper.get("summary"):
                    papers_needing_summary.append(paper)
                    
        new_papers = [p for p in papers if p["arxiv_id"] not in existing_ids]
        
        added_in_batch = 0
        if new_papers:
            embeddings = embed_papers_batch(new_papers, model_name=engine.embedding_model)
            summaries = None
            if generate_summaries:
                summaries = engine._generate_summaries_for_papers(new_papers)
            added_in_batch = engine.db.add_papers_batch(new_papers, embeddings, summaries)
            
        new_papers_count += added_in_batch
        
        if generate_summaries and papers_needing_summary:
            engine.generate_missing_summaries(limit=len(papers_needing_summary), include_failed=False)
            
        next_start = start + batch_size
        if next_start < max_results:
            # Politeness retry using countdown instead of time.sleep
            fetch_papers_page_task.apply_async(
                kwargs={
                    "task_id": task_id,
                    "categories": categories,
                    "max_results": max_results,
                    "days_back": days_back,
                    "generate_summaries": generate_summaries,
                    "start": next_start,
                    "new_papers_count": new_papers_count
                },
                countdown=3
            )
        else:
            engine.db.complete_task(task_id, status="SUCCESS", result={"new_papers": new_papers_count})
            engine.db.log_fetch(new_papers_count, categories)
            
    except Exception as e:
        logger.exception(f"Error in fetch_papers_page_task: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
    finally:
        engine.close()

@celery_app.task(bind=True)
def generate_missing_summaries_task(self, limit=50, include_failed=True):
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )
    
    task_id = self.request.id
    engine.db.create_task_entry(task_id, "summarize", status="RUNNING")
    
    def progress_callback(current, total):
        engine.db.update_task_progress(task_id, progress=current, total=total)
        
    try:
        result = engine.generate_missing_summaries(
            limit=limit,
            include_failed=include_failed,
            progress_callback=progress_callback
        )
        engine.db.complete_task(task_id, status="SUCCESS", result=result)
        return result
    except Exception as e:
        logger.exception(f"Error in generate_missing_summaries_task: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
        raise
    finally:
        engine.close()

@celery_app.task(bind=True)
def retrain_full_task(self, epochs=20, user_id=1):
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )

    task_id = self.request.id
    engine.db.create_task_entry(task_id, "retrain", status="RUNNING")

    def progress_callback(current, total):
        engine.db.update_task_progress(task_id, progress=current, total=total)

    try:
        result = engine.retrain_full(epochs=epochs, user_id=user_id, progress_callback=progress_callback)
        engine.db.complete_task(task_id, status="SUCCESS", result=result)
        return result
    except Exception as e:
        logger.exception(f"Error in retrain_full_task: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
        raise
    finally:
        engine.close()


@celery_app.task(bind=True)
def refresh_ads_metadata_task(self):
    """Refreshes NASA ADS metadata (citation count, read count, refereed) for all papers in the database."""
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )
    
    task_id = self.request.id
    engine.db.create_task_entry(task_id, "refresh_ads_metadata", status="RUNNING")
    
    try:
        # Get all papers
        papers = engine.db.get_all_papers_for_metadata_refresh()
        total_papers = len(papers)
        engine.db.update_task_progress(task_id, progress=0, total=total_papers, status="RUNNING")
        
        if not papers:
            engine.db.complete_task(task_id, status="SUCCESS", result={"updated_papers": 0})
            return {"updated_papers": 0}
            
        # Get ADS source
        ads_source = ADSSource()
        
        if not ads_source.api_key:
            logger.warning("NASA ADS API key not configured. Skipping daily metadata refresh task.")
            engine.db.complete_task(task_id, status="SUCCESS", result={"updated_papers": 0, "status": "skipped_no_api_key"})
            return {"updated_papers": 0, "status": "skipped_no_api_key"}
            
        batch_size = 50
        updated_count = 0
        
        # Batch papers for query
        for i in range(0, total_papers, batch_size):
            batch = papers[i:i + batch_size]
            logger.info(f"Task {task_id}: Fetching ADS metadata batch {i // batch_size + 1} for {len(batch)} papers.")
            
            # Fetch updated metadata from ADS
            updated_batch = ads_source.fetch_metadata_for_papers(batch)
            
            # Update database
            for p in updated_batch:
                matching_paper = None
                p_arxiv = p.get("arxiv_id")
                p_bibcode = p.get("bibcode")
                
                for bp in batch:
                    bp_arxiv = bp.get("arxiv_id")
                    bp_bibcode = bp.get("bibcode")
                    if bp_arxiv == p_arxiv:
                        matching_paper = bp
                        break
                    if bp_bibcode and bp_bibcode == p_bibcode:
                        matching_paper = bp
                        break
                    if p_arxiv and p_arxiv.startswith("ads:") and bp_bibcode == p_arxiv.split(":", 1)[1]:
                        matching_paper = bp
                        break
                
                if matching_paper:
                    success = engine.db.update_paper_ads_metadata(
                        arxiv_id=matching_paper["arxiv_id"],
                        bibcode=p_bibcode,
                        citation_count=p.get("citation_count", 0),
                        read_count=p.get("read_count", 0),
                        refereed=p.get("refereed", 0)
                    )
                    if success:
                        updated_count += 1
            
            engine.db.update_task_progress(task_id, progress=min(i + batch_size, total_papers), total=total_papers)
            
        # Refresh citation relationships for my_papers
        logger.info(f"Task {task_id}: Refreshing my_papers citations from ADS...")
        engine.refresh_my_papers_citations()
            
        engine.db.complete_task(task_id, status="SUCCESS", result={"updated_papers": updated_count})
        return {"updated_papers": updated_count}
        
    except Exception as e:
        logger.exception(f"Error in refresh_ads_metadata_task: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
        raise
    finally:
        engine.close()


@celery_app.task(bind=True)
def refresh_github_metadata_task(self, force=False):
    """Refreshes GitHub repository metadata (stars, last commit, language) for all papers with code."""
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )

    task_id = self.request.id
    engine.db.create_task_entry(task_id, "refresh_github_metadata", status="RUNNING")

    try:
        # Get all papers where has_code = 1
        cursor = engine.db.conn.execute("SELECT arxiv_id, abstract, title FROM papers WHERE has_code = 1")
        papers = cursor.fetchall()
        total_papers = len(papers)
        engine.db.update_task_progress(task_id, progress=0, total=total_papers, status="RUNNING")

        updated_count = 0
        from datetime import datetime, timedelta
        from aura.github import extract_github_url, fetch_github_metadata
        import time
        now = utcnow()

        for idx, paper in enumerate(papers):
            arxiv_id = paper["arxiv_id"]
            abstract = paper["abstract"]

            repo_url = extract_github_url(abstract)
            if repo_url:
                if not force:
                    existing_meta = engine.db.get_repo_metadata(arxiv_id)
                    if existing_meta:
                        try:
                            fetched_at = datetime.fromisoformat(existing_meta["fetched_at"])
                            if now - fetched_at < timedelta(hours=24):
                                continue
                        except Exception:
                            pass

                meta = fetch_github_metadata(repo_url)
                if meta:
                    success = engine.db.update_repo_metadata(
                        arxiv_id=arxiv_id,
                        repo_url=repo_url,
                        stars=meta.get("stars", 0),
                        last_commit=meta.get("last_commit"),
                        language=meta.get("language"),
                    )
                    if success:
                        updated_count += 1

            engine.db.update_task_progress(task_id, progress=idx + 1, total=total_papers)
            # Sleep slightly to respect GitHub API if unauthenticated
            if not os.environ.get("GITHUB_TOKEN"):
                time.sleep(1)

        engine.db.complete_task(task_id, status="SUCCESS", result={"updated_papers": updated_count})
        return {"updated_papers": updated_count}

    except Exception as e:
        logger.exception(f"Error in refresh_github_metadata_task: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
        raise
    finally:
        engine.close()


@celery_app.task(bind=True)
def extract_paper_multimodal_task(self, arxiv_id: str, allow_network: bool = True):
    """Background task to extract figures, LaTeX equations, and cosmological constraints."""
    from pathlib import Path
    from aura.multimodal import MultimodalExtractor

    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )
    task_id = self.request.id
    engine.db.create_task_entry(task_id, "extract_multimodal", status="RUNNING")
    try:
        paper = engine.db.get_paper(arxiv_id)
        if not paper:
            engine.db.complete_task(task_id, status="FAILURE", error="Paper not found")
            return {"ok": False, "error": "Paper not found"}
        extractor = MultimodalExtractor(data_dir=Path(engine.data_dir))
        res = extractor.extract_paper(paper, allow_network=allow_network)
        engine.db.save_paper_extraction(
            arxiv_id=arxiv_id,
            source_type=res["source_type"],
            equations=res["equations"],
            figures=res["figures"],
            constraints=res["constraints"],
        )
        summary = {
            "ok": True,
            "arxiv_id": arxiv_id,
            "source_type": res["source_type"],
            "constraints_count": len(res["constraints"]),
            "equations_count": len(res["equations"]),
            "figures_count": len(res["figures"]),
        }
        engine.db.complete_task(task_id, status="SUCCESS", result=summary)
        return summary
    except Exception as e:
        logger.exception(f"Error in extract_paper_multimodal_task for {arxiv_id}: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
        raise
    finally:
        engine.close()


@celery_app.task(bind=True)
def generate_weekly_journal_club_task(self, group_id: int | None = None, limit: int = 5, send_email: bool = False):
    """Generate weekly Journal Club PDF/Markdown packs for one or all research groups."""
    from pathlib import Path
    from aura.email_digest import send_journal_club_pack_email
    from aura.groups import GroupConsensusEngine
    from aura.journal_club import JournalClubPackGenerator

    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        sources_config=config.get("sources", {}),
    )
    task_id = self.request.id
    engine.db.create_task_entry(task_id, "weekly_journal_club", status="RUNNING")
    try:
        groups = [engine.db.get_group(group_id)] if group_id is not None else engine.db.get_all_groups()
        groups = [g for g in groups if g]
        generator = JournalClubPackGenerator(data_dir=Path(engine.data_dir))
        consensus_engine = GroupConsensusEngine(engine.db)
        created_packs = []

        for g in groups:
            gid = g["id"]
            feed = consensus_engine.get_consensus_feed(gid, limit=limit)
            papers = feed.get("papers", [])
            if not papers:
                continue
            pack = generator.generate_pack(
                papers=papers,
                group_name=g["name"],
                members_count=len(feed.get("members", [])),
                slug_prefix=f"group_{gid}",
            )
            if not pack.get("ok"):
                continue
            pack_id = engine.db.save_journal_club_pack(
                title=pack["title"],
                week_label=pack["week_label"],
                paper_ids=pack["paper_ids"],
                markdown_content=pack["markdown_content"],
                group_id=gid,
                markdown_filename=pack["markdown_filename"],
                pdf_filename=pack["pdf_filename"],
            )
            email_res = None
            if send_email:
                emails = [m["email"] for m in feed.get("members", []) if m.get("email")]
                pdf_path = generator.get_pack_file_path(pack["pdf_filename"])
                email_res = send_journal_club_pack_email(pack, g["name"], emails, pdf_path=pdf_path)
            created_packs.append({"group_id": gid, "pack_id": pack_id, "email": email_res})

        result = {"ok": True, "packs_created": len(created_packs), "packs": created_packs}
        engine.db.complete_task(task_id, status="SUCCESS", result=result)
        return result
    except Exception as e:
        logger.exception(f"Error in generate_weekly_journal_club_task: {e}")
        engine.db.complete_task(task_id, status="FAILURE", error=str(e))
        raise
    finally:
        engine.close()
