"""Paper ingestion framework with multiple source support."""

import logging
import os
import time
from datetime import datetime, timedelta
from typing import Optional, Any
from xml.etree import ElementTree
from abc import ABC, abstractmethod

import requests

import re
from aura.timeutil import utcnow

logger = logging.getLogger(__name__)

RETRY_DELAYS_SECONDS = (10, 30)
MAX_RETRY_AFTER_SECONDS = 60
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def _get_with_retry(url: str, params: dict[str, Any], timeout: int) -> requests.Response:
    """GET a URL, retrying rate limits, server errors and timeouts.

    Raises requests.RequestException if the last attempt also fails.
    """
    for delay in RETRY_DELAYS_SECONDS:
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            if resp.status_code not in RETRYABLE_STATUSES:
                resp.raise_for_status()
                return resp
            retry_after = str(resp.headers.get("Retry-After", ""))
            if retry_after.isdigit():
                delay = min(max(delay, int(retry_after)), MAX_RETRY_AFTER_SECONDS)
            reason = f"HTTP {resp.status_code}"
        except requests.Timeout:
            reason = "timeout"
        logger.warning(f"{url} failed ({reason}); retrying in {delay}s")
        time.sleep(delay)
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp


def detect_code_and_data(text: str) -> tuple[int, int]:
    """Scan text for code and data repository URLs. Returns (has_code, has_data)."""
    if not text:
        return 0, 0
        
    code_patterns = [
        r"github\.com/[\w\-\.]+/\w+",
        r"gitlab\.com/[\w\-\.]+/\w+",
        r"bitbucket\.org/[\w\-\.]+/\w+",
    ]
    
    data_patterns = [
        r"zenodo\.org/record/\d+",
        r"doi\.org/10.5281/zenodo\.\d+",
        r"figshare\.com/articles?/[\w\-\.]+/\d+",
        r"cds\.cern\.ch/record/\d+",
        r"datadryad\.org/stash/dataset/doi:\d+\.\d+/[\w\-\.]+",
        r"huggingface\.co/datasets/[\w\-\.]+/\w+",
    ]
    
    has_code = 1 if any(re.search(p, text, re.IGNORECASE) for p in code_patterns) else 0
    has_data = 1 if any(re.search(p, text, re.IGNORECASE) for p in data_patterns) else 0
    
    return has_code, has_data


class PaperSource(ABC):
    """Abstract Base Class defining the interface for paper sources."""
    
    @abstractmethod
    def fetch(self, categories: list[str], max_results: int = 200, days_back: int = 1) -> list[dict]:
        """Fetch recent papers."""
        pass
        
    @abstractmethod
    def fetch_simple(self, categories: list[str], max_results: int = 200) -> list[dict]:
        """Fetch papers without strict date filtering."""
        pass

    def fetch_by_id(self, paper_id: str) -> Optional[dict]:
        """Fetch a single paper by its ID (optional, returns None by default)."""
        return None


class PaperSourceRegistry:
    """Registry for discovering and loading PaperSource plugins."""
    
    _registered_sources: dict[str, type[PaperSource]] = {}

    @classmethod
    def register(cls, name: str, source_class: type[PaperSource]) -> None:
        """Manually register a paper source class."""
        cls._registered_sources[name] = source_class
        logger.info(f"Registered paper source: {name}")

    @classmethod
    def get_sources(cls) -> dict[str, type[PaperSource]]:
        """Get all registered paper sources, including discovered plugins."""
        sources = dict(cls._registered_sources)
        
        try:
            import sys
            if sys.version_info >= (3, 10):
                from importlib.metadata import entry_points
                discovered = entry_points(group="aura.sources")
            else:
                from importlib_metadata import entry_points
                discovered = entry_points().get("aura.sources", [])
                
            for ep in discovered:
                if ep.name not in sources:
                    try:
                        source_class = ep.load()
                        if issubclass(source_class, PaperSource):
                            sources[ep.name] = source_class
                            logger.info(f"Discovered plugin source: {ep.name}")
                        else:
                            logger.warning(f"Plugin '{ep.name}' is not a subclass of PaperSource")
                    except Exception as e:
                        logger.error(f"Failed to load entry point {ep.name}: {e}")
        except Exception as e:
            logger.error(f"Error discovering plugins: {e}")
            
        return sources


class ArxivSource(PaperSource):
    """Fetches papers from the arXiv API."""
    
    ARXIV_API_URL = "http://export.arxiv.org/api/query"
    ATOM_NS = "{http://www.w3.org/2005/Atom}"
    ARXIV_NS = "{http://arxiv.org/schemas/atom}"

    def fetch(
        self,
        categories: list[str],
        max_results: int = 200,
        days_back: int = 1,
    ) -> list[dict]:
        """Fetch recent papers from arXiv for given categories."""
        papers = []
        seen_ids = set()

        # Build category query
        cat_query = " OR ".join(f"cat:{cat}" for cat in categories)

        # Use submittedDate range for recent papers
        end_date = utcnow()
        start_date = end_date - timedelta(days=days_back)
        date_from = start_date.strftime("%Y%m%d")
        date_to = end_date.strftime("%Y%m%d")

        start = 0
        batch_size = min(max_results, 100)

        while start < max_results:
            query = f"({cat_query}) AND submittedDate:[{date_from}0000 TO {date_to}2359]"

            params: dict[str, Any] = {
                "search_query": query,
                "start": start,
                "max_results": batch_size,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }

            logger.info(f"Fetching arXiv papers: start={start}, batch_size={batch_size}")

            try:
                resp = _get_with_retry(self.ARXIV_API_URL, params=params, timeout=30)
            except requests.RequestException as e:
                logger.error(f"arXiv API request failed: {e}")
                break

            root = ElementTree.fromstring(resp.text)
            entries = root.findall(f"{self.ATOM_NS}entry")

            if not entries:
                break

            for entry in entries:
                paper = self._parse_entry(entry)
                if paper and paper["arxiv_id"] not in seen_ids:
                    seen_ids.add(paper["arxiv_id"])
                    papers.append(paper)

            start += batch_size

            # Be polite to arXiv API
            if start < max_results:
                time.sleep(3)

        logger.info(f"Fetched {len(papers)} papers total from arXiv")
        return papers

    def fetch_simple(
        self,
        categories: list[str],
        max_results: int = 200,
    ) -> list[dict]:
        """Simpler fetch that just gets the most recent papers without date filtering."""
        papers = []
        seen_ids = set()

        cat_query = " OR ".join(f"cat:{cat}" for cat in categories)

        start = 0
        batch_size = min(max_results, 100)

        while start < max_results:
            params: dict[str, Any] = {
                "search_query": cat_query,
                "start": start,
                "max_results": batch_size,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }

            logger.info(f"Fetching arXiv papers: start={start}, batch_size={batch_size}")

            try:
                resp = _get_with_retry(self.ARXIV_API_URL, params=params, timeout=30)
            except requests.RequestException as e:
                logger.error(f"arXiv API request failed: {e}")
                break

            root = ElementTree.fromstring(resp.text)
            entries = root.findall(f"{self.ATOM_NS}entry")

            if not entries:
                break

            for entry in entries:
                paper = self._parse_entry(entry)
                if paper and paper["arxiv_id"] not in seen_ids:
                    seen_ids.add(paper["arxiv_id"])
                    papers.append(paper)

            start += batch_size

            if start < max_results:
                time.sleep(3)

        logger.info(f"Fetched {len(papers)} papers total from arXiv")
        return papers

    def fetch_by_id(self, arxiv_id: str) -> Optional[dict]:
        """Fetch a single paper from arXiv by its ID."""
        params = {
            "id_list": arxiv_id
        }
        try:
            resp = requests.get(self.ARXIV_API_URL, params=params, timeout=15)
            resp.raise_for_status()
            root = ElementTree.fromstring(resp.text)
            entry = root.find(f"{self.ATOM_NS}entry")
            if entry is not None:
                return self._parse_entry(entry)
        except Exception as e:
            logger.error(f"Failed to fetch paper {arxiv_id} by ID: {e}")
        return None

    def _parse_entry(self, entry: ElementTree.Element) -> Optional[dict]:
        """Parse a single arXiv Atom entry into a paper dict."""
        try:
            id_elem = entry.find(f"{self.ATOM_NS}id")
            if id_elem is None or not id_elem.text:
                return None
            arxiv_id_raw = id_elem.text.strip()
            # Extract just the ID part: "http://arxiv.org/abs/2401.12345v1" -> "2401.12345"
            arxiv_id = arxiv_id_raw.split("/abs/")[-1]
            # Remove version suffix
            if "v" in arxiv_id:
                arxiv_id = arxiv_id.rsplit("v", 1)[0]

            title_elem = entry.find(f"{self.ATOM_NS}title")
            title = title_elem.text.strip() if (title_elem is not None and title_elem.text) else ""
            title = " ".join(title.split())  # Normalize whitespace

            summary_elem = entry.find(f"{self.ATOM_NS}summary")
            abstract = summary_elem.text.strip() if (summary_elem is not None and summary_elem.text) else ""
            abstract = " ".join(abstract.split())

            authors = []
            for author_elem in entry.findall(f"{self.ATOM_NS}author"):
                name_elem = author_elem.find(f"{self.ATOM_NS}name")
                if name_elem is not None and name_elem.text:
                    name = name_elem.text.strip()
                    authors.append(name)

            categories = []
            for cat_elem in entry.findall(f"{self.ARXIV_NS}primary_category"):
                categories.append(cat_elem.get("term"))
            for cat_elem in entry.findall(f"{self.ATOM_NS}category"):
                term = cat_elem.get("term")
                if term not in categories:
                    categories.append(term)

            pub_elem = entry.find(f"{self.ATOM_NS}published")
            published = pub_elem.text.strip() if (pub_elem is not None and pub_elem.text) else ""

            # Get URLs
            url = arxiv_id_raw
            pdf_url = ""
            for link in entry.findall(f"{self.ATOM_NS}link"):
                if link.get("title") == "pdf":
                    pdf_url = link.get("href", "")

            # Detect code/data
            has_code, has_data = detect_code_and_data(abstract)

            return {
                "arxiv_id": arxiv_id,
                "title": title,
                "abstract": abstract,
                "authors": authors,
                "categories": categories,
                "published": published,
                "url": url,
                "pdf_url": pdf_url,
                "source": "arxiv",
                "has_code": has_code,
                "has_data": has_data,
            }
        except (AttributeError, IndexError) as e:
            logger.warning(f"Failed to parse arXiv entry: {e}")
            return None


class SemanticScholarSource(PaperSource):
    """Fetches papers from the Semantic Scholar API."""

    S2_SEARCH_URL = "https://api.semanticscholar.org/graph/v1/paper/search"

    def fetch(
        self,
        categories: list[str],
        max_results: int = 100,
        days_back: int = 1,
    ) -> list[dict]:
        """Fetch papers from Semantic Scholar using category keywords."""
        # Semantic Scholar doesn't have strict categories like arXiv,
        # so we search by keywords based on categories.
        papers = []
        seen_ids = set()

        # Map some common arXiv categories to keywords
        query_map = {
            "astro-ph.CO": "Cosmology",
            "astro-ph.GA": "Galaxies",
            "astro-ph.SR": "Stars",
            "astro-ph.EP": "Exoplanets",
            "astro-ph.HE": "High Energy Astrophysics",
            "astro-ph.IM": "Astrophysical Instrumentation",
            "cs.LG": "Machine Learning",
            "cs.AI": "Artificial Intelligence",
            "cs.CV": "Computer Vision",
            "cs.CL": "Natural Language Processing",
        }

        keywords = [query_map.get(cat, cat) for cat in categories]
        search_query = " | ".join(keywords)

        params: dict[str, str | int] = {
            "query": search_query,
            "limit": min(max_results, 100),
            "fields": "externalIds,title,abstract,authors,year,publicationDate,url,citationCount,s2FieldsOfStudy",
        }

        logger.info(f"Fetching Semantic Scholar papers: query='{search_query}'")

        try:
            resp = requests.get(self.S2_SEARCH_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            
            for entry in data.get("data", []):
                paper = self._parse_entry(entry)
                if paper and paper["arxiv_id"] not in seen_ids:
                    seen_ids.add(paper["arxiv_id"])
                    papers.append(paper)
                    
        except requests.RequestException as e:
            logger.error(f"Semantic Scholar API request failed: {e}")

        logger.info(f"Fetched {len(papers)} papers total from Semantic Scholar")
        return papers

    def fetch_simple(self, categories: list[str], max_results: int = 100) -> list[dict]:
        """Simple fetch for Semantic Scholar (same as fetch for now)."""
        return self.fetch(categories, max_results=max_results)

    def _parse_entry(self, entry: dict) -> Optional[dict]:
        """Parse a Semantic Scholar API entry into a paper dict."""
        try:
            # We prefer papers that have an arXiv ID for consistency, 
            # but can fall back to S2 paperId if needed.
            ext_ids = entry.get("externalIds", {})
            arxiv_id = ext_ids.get("ArXiv")
            
            if not arxiv_id:
                # Use S2 ID as a fallback if no arXiv ID
                # We prefix it to avoid collisions with arXiv IDs
                arxiv_id = f"s2:{entry['paperId']}"

            authors = [a["name"] for a in entry.get("authors", [])]
            
            # Map S2 fields of study back to a categories list
            categories = [f["category"] for f in entry.get("s2FieldsOfStudy", [])]
            if not categories:
                categories = ["Unknown"]

            # Format published date
            pub_date = entry.get("publicationDate")
            if not pub_date:
                year = entry.get("year")
                pub_date = f"{year}-01-01" if year else utcnow().isoformat()[:10]

            abstract = entry.get("abstract", "No Abstract")
            has_code, has_data = detect_code_and_data(abstract)

            return {
                "arxiv_id": arxiv_id,
                "title": entry.get("title", "No Title"),
                "abstract": abstract,
                "authors": authors,
                "categories": categories,
                "published": pub_date,
                "url": entry.get("url", ""),
                "pdf_url": "", # S2 doesn't always provide PDF direct link
                "source": "semanticscholar",
                "citation_count": entry.get("citationCount", 0),
                "has_code": has_code,
                "has_data": has_data,
            }
        except Exception as e:
            logger.warning(f"Failed to parse Semantic Scholar entry: {e}")
            return None


class BiorxivSource(PaperSource):
    """Fetches papers from the bioRxiv API."""

    BIORXIV_API_URL = "https://api.biorxiv.org/details/biorxiv"

    def fetch(
        self,
        categories: list[str],
        max_results: int = 50,
        days_back: int = 1,
    ) -> list[dict]:
        """Fetch papers from bioRxiv."""
        papers: list[dict] = []
        seen_dois = set()

        end_date = utcnow()
        start_date = end_date - timedelta(days=days_back)
        
        date_from = start_date.strftime("%Y-%m-%d")
        date_to = end_date.strftime("%Y-%m-%d")

        # bioRxiv API is date-based: /details/biorxiv/YYYY-MM-DD/YYYY-MM-DD/cursor
        cursor = 0
        while len(papers) < max_results:
            url = f"{self.BIORXIV_API_URL}/{date_from}/{date_to}/{cursor}/json"
            logger.info(f"Fetching bioRxiv papers: {url}")

            try:
                resp = requests.get(url, timeout=30)
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                logger.error(f"bioRxiv API request failed: {e}")
                break

            collection = data.get("collection", [])
            if not collection:
                break

            for entry in collection:
                # Filter by category if possible
                paper_cat = entry.get("category", "").lower()
                
                # If categories are provided, check if this paper matches any of them
                if categories:
                    match = False
                    for cat in categories:
                        if cat.lower() in paper_cat or paper_cat in cat.lower():
                            match = True
                            break
                    if not match:
                        continue

                paper = self._parse_entry(entry)
                if paper and paper["arxiv_id"] not in seen_dois:
                    seen_dois.add(paper["arxiv_id"])
                    papers.append(paper)
                    if len(papers) >= max_results:
                        break
            
            cursor += len(collection)
            if len(collection) < 100:
                break
            
            # Be polite
            time.sleep(1)

        return papers

    def fetch_simple(self, categories: list[str], max_results: int = 50) -> list[dict]:
        """Simple fetch for bioRxiv (last 7 days)."""
        return self.fetch(categories, max_results=max_results, days_back=7)

    def _parse_entry(self, entry: dict) -> Optional[dict]:
        """Parse a bioRxiv entry into a paper dict."""
        try:
            doi = entry.get("doi")
            if not doi:
                return None
                
            # Clean ID for database
            clean_id = doi.replace("/", "-")
            
            # Authors (bioRxiv returns a comma-separated string)
            authors_str = entry.get("authors", "")
            authors = [a.strip() for a in authors_str.split(",") if a.strip()]

            abstract = entry.get("abstract", "No Abstract")
            has_code, has_data = detect_code_and_data(abstract)

            return {
                "arxiv_id": f"biorxiv-{clean_id}",
                "title": entry.get("title", "No Title"),
                "abstract": abstract,
                "authors": authors,
                "categories": [entry.get("category", "bioRxiv")],
                "published": entry.get("date", ""),
                "url": f"https://doi.org/{doi}",
                "pdf_url": f"https://www.biorxiv.org/content/{doi}.full.pdf",
                "source": "biorxiv",
                "citation_count": 0,
                "has_code": has_code,
                "has_data": has_data,
            }
        except Exception as e:
            logger.warning(f"Failed to parse bioRxiv entry: {e}")
            return None


class RSSSource(PaperSource):
    """Fetches papers from generic journal RSS feeds."""

    def __init__(self, feed_urls: list[str] | None = None):
        self.feed_urls = feed_urls or []

    def fetch(
        self,
        categories: list[str],
        max_results: int = 100,
        days_back: int = 7,
    ) -> list[dict]:
        """Fetch papers from configured RSS feeds."""
        import feedparser

        papers: list[dict] = []
        seen_ids = set()
        
        cutoff_date = utcnow() - timedelta(days=days_back)

        for url in self.feed_urls:
            logger.info(f"Fetching RSS feed: {url}")
            try:
                feed = feedparser.parse(url)
                for entry in feed.entries:
                    if len(papers) >= max_results:
                        break
                        
                    paper = self._parse_entry(entry, feed.feed.get("title", "RSS Feed"))
                    if not paper:
                        continue
                        
                    # Basic date filtering
                    try:
                        pub_date = datetime.fromisoformat(paper["published"].replace("Z", "+00:00"))
                        if pub_date.replace(tzinfo=None) < cutoff_date:
                            continue
                    except (ValueError, TypeError):
                        pass

                    if paper["arxiv_id"] not in seen_ids:
                        seen_ids.add(paper["arxiv_id"])
                        papers.append(paper)
            except Exception as e:
                logger.error(f"Failed to fetch RSS feed {url}: {e}")

        logger.info(f"Fetched {len(papers)} papers total from RSS feeds")
        return papers

    def fetch_simple(self, categories: list[str], max_results: int = 100) -> list[dict]:
        """Simple fetch without date filtering."""
        return self.fetch(categories, max_results=max_results, days_back=365)

    def _parse_entry(self, entry: Any, feed_title: str) -> Optional[dict]:
        """Parse an RSS entry into a paper dict."""
        try:
            # RSS feeds don't have stable IDs like arXiv. 
            # We use the link as a unique ID if nothing better exists.
            guid = entry.get("id") or entry.get("link")
            if not guid:
                return None
                
            # Clean up ID for database (replace / with -)
            clean_id = guid.replace("http://", "").replace("https://", "").replace("/", "-")
            
            # Authors parsing (format varies wildly in RSS)
            authors = []
            if "authors" in entry:
                authors = [a.get("name") for a in entry.authors if a.get("name")]
            elif "author" in entry:
                authors = [entry.author]
            
            # Published date
            published = ""
            if "published_parsed" in entry:
                published = time.strftime("%Y-%m-%dT%H:%M:%SZ", entry.published_parsed)
            elif "updated_parsed" in entry:
                published = time.strftime("%Y-%m-%dT%H:%M:%SZ", entry.updated_parsed)

            abstract = entry.get("summary") or entry.get("description", "No Abstract")
            has_code, has_data = detect_code_and_data(abstract)

            return {
                "arxiv_id": clean_id,
                "title": entry.get("title", "No Title"),
                "abstract": abstract,
                "authors": authors,
                "categories": [feed_title],
                "published": published,
                "url": entry.get("link", ""),
                "pdf_url": "",
                "source": "rss",
                "has_code": has_code,
                "has_data": has_data,
            }
        except Exception as e:
            logger.warning(f"Failed to parse RSS entry: {e}")
            return None


class ADSSource(PaperSource):
    """Fetches papers and metadata from the NASA ADS API."""

    ADS_API_URL = "https://api.adsabs.harvard.edu/v1/search/query"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("ADS_API_KEY") or os.environ.get("NASA_ADS_API_KEY")
        if not self.api_key:
            try:
                from .config import load_config_file
                config = load_config_file()
                self.api_key = config.get("ads_api_key") or config.get("sources", {}).get("ads", {}).get("api_key")
            except Exception:
                pass

    def fetch(
        self,
        categories: list[str],
        max_results: int = 100,
        days_back: int = 2,
    ) -> list[dict]:
        """Fetch papers from NASA ADS for the specified categories."""
        if not self.api_key:
            logger.warning("NASA ADS API key not configured. Skipping ADS fetch.")
            return []

        papers = []
        seen_ids = set()

        cat_query = " OR ".join(f'"{cat}"' for cat in categories)
        start_date = utcnow() - timedelta(days=days_back)
        date_str = start_date.strftime("%Y-%m")

        query = f'arxiv_class:({cat_query}) AND pubdate:[{date_str} TO *]'

        headers = {
            "Authorization": f"Bearer {self.api_key}"
        }
        params: dict[str, Any] = {
            "q": query,
            "fl": "identifier,bibcode,title,abstract,author,pubdate,citation_count,read_count,property,arxiv_class",
            "rows": min(max_results, 100),
            "sort": "date desc"
        }

        logger.info(f"Fetching NASA ADS papers: query='{query}'")

        try:
            resp = requests.get(self.ADS_API_URL, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()

            docs = data.get("response", {}).get("docs", [])
            for doc in docs:
                paper = self._parse_entry(doc)
                if paper and paper["arxiv_id"] not in seen_ids:
                    seen_ids.add(paper["arxiv_id"])
                    papers.append(paper)

        except requests.RequestException as e:
            logger.error(f"NASA ADS API request failed: {e}")

        logger.info(f"Fetched {len(papers)} papers total from NASA ADS")
        return papers

    def fetch_simple(self, categories: list[str], max_results: int = 100) -> list[dict]:
        """Simple fetch without date constraint."""
        return self.fetch(categories, max_results=max_results, days_back=365)

    def _parse_entry(self, doc: dict) -> Optional[dict]:
        """Parse an ADS API document into a paper dict."""
        try:
            arxiv_id = None
            for ident in doc.get("identifier", []):
                if ident.lower().startswith("arxiv:"):
                    arxiv_id = ident.split(":", 1)[1].strip()
                    break

            if not arxiv_id:
                bibcode = doc.get("bibcode")
                if bibcode:
                    arxiv_id = f"ads:{bibcode}"
                else:
                    return None

            authors = doc.get("author", [])
            
            pub_date = doc.get("pubdate")
            if pub_date:
                pub_date = pub_date.replace("-00", "-01")
            else:
                pub_date = utcnow().isoformat()[:10]

            properties = doc.get("property", [])
            is_refereed = 1 if any(p.lower() == "refereed" for p in properties) else 0

            title_val = doc.get("title", ["No Title"])
            title = title_val[0] if isinstance(title_val, list) and title_val else title_val
            if not isinstance(title, str):
                title = "No Title"

            abstract = doc.get("abstract", "No Abstract")
            has_code, has_data = detect_code_and_data(abstract)

            categories = doc.get("arxiv_class", [])
            if not categories:
                categories = ["Unknown"]

            return {
                "arxiv_id": arxiv_id,
                "title": title,
                "abstract": abstract,
                "authors": authors,
                "categories": categories,
                "published": pub_date,
                "url": f"https://ui.adsabs.harvard.edu/abs/{doc.get('bibcode')}" if doc.get("bibcode") else "",
                "pdf_url": "",
                "source": "ads",
                "bibcode": doc.get("bibcode"),
                "citation_count": doc.get("citation_count", 0),
                "read_count": doc.get("read_count", 0),
                "refereed": is_refereed,
                "has_code": has_code,
                "has_data": has_data,
            }
        except Exception as e:
            logger.warning(f"Failed to parse NASA ADS document: {e}")
            return None

    def fetch_metadata_for_papers(self, papers: list[dict]) -> list[dict]:
        """Fetch updated metadata for a list of papers from ADS."""
        if not self.api_key:
            logger.warning("NASA ADS API key not configured. Skipping metadata fetch.")
            return []

        # Construct query terms
        terms = []
        for paper in papers:
            bibcode = paper.get("bibcode")
            arxiv_id = paper.get("arxiv_id")
            if bibcode:
                terms.append(f'bibcode:"{bibcode}"')
            elif arxiv_id:
                if arxiv_id.startswith("ads:"):
                    b = arxiv_id.split(":", 1)[1]
                    terms.append(f'bibcode:"{b}"')
                elif arxiv_id.startswith("arXiv:") or arxiv_id.startswith("arxiv:"):
                    terms.append(f'identifier:"{arxiv_id}"')
                elif ":" not in arxiv_id and not arxiv_id.startswith("biorxiv-"):
                    # Regular arXiv ID, e.g. 2401.00001
                    terms.append(f'identifier:"arXiv:{arxiv_id}"')

        if not terms:
            return []

        # Combine terms into a single OR query
        query = " OR ".join(terms)

        headers = {
            "Authorization": f"Bearer {self.api_key}"
        }
        params: dict[str, Any] = {
            "q": query,
            "fl": "identifier,bibcode,title,abstract,author,pubdate,citation_count,read_count,property,arxiv_class",
            "rows": len(terms),
        }

        logger.info(f"Fetching metadata for {len(terms)} papers from NASA ADS")
        
        updated_papers = []
        try:
            resp = requests.get(self.ADS_API_URL, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()

            docs = data.get("response", {}).get("docs", [])
            for doc in docs:
                paper_data = self._parse_entry(doc)
                if paper_data:
                    updated_papers.append(paper_data)

        except requests.RequestException as e:
            logger.error(f"NASA ADS API request for metadata failed: {e}")

        return updated_papers

    def fetch_citations_for_identifier(self, identifier: str) -> list[dict]:
        """Fetch papers from ADS that cite a given identifier (arxiv_id, doi, or bibcode)."""
        if not self.api_key:
            logger.warning("NASA ADS API key not configured. Skipping citation fetch.")
            return []

        # Formulate query
        if identifier.startswith("10."):
            # DOI
            query = f'citations(doi:"{identifier}")'
        elif identifier.startswith("ads:") or len(identifier) == 19:
            bib = identifier.split(":", 1)[1] if identifier.startswith("ads:") else identifier
            query = f'citations(bibcode:"{bib}")'
        else:
            arxiv = identifier
            if arxiv.lower().startswith("arxiv:"):
                arxiv = arxiv.split(":", 1)[1]
            query = f'citations(identifier:"arXiv:{arxiv}")'

        headers = {
            "Authorization": f"Bearer {self.api_key}"
        }
        params: dict[str, Any] = {
            "q": query,
            "fl": "identifier,bibcode,title,abstract,author,pubdate,citation_count,read_count,property,arxiv_class",
            "rows": 200,
            "sort": "date desc"
        }

        logger.info(f"Fetching citing papers from NASA ADS: query='{query}'")
        papers = []
        try:
            resp = requests.get(self.ADS_API_URL, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            docs = data.get("response", {}).get("docs", [])
            for doc in docs:
                paper = self._parse_entry(doc)
                if paper:
                    papers.append(paper)
        except requests.RequestException as e:
            logger.error(f"NASA ADS API citation fetch failed: {e}")
        return papers

    def fetch_paper_by_identifier(self, identifier: str) -> Optional[dict]:
        """Fetch metadata for a single paper by arxiv_id, doi, or bibcode from ADS."""
        if not self.api_key:
            return None
        
        if identifier.startswith("10."):
            query = f'doi:"{identifier}"'
        elif identifier.startswith("ads:") or len(identifier) == 19:
            bib = identifier.split(":", 1)[1] if identifier.startswith("ads:") else identifier
            query = f'bibcode:"{bib}"'
        else:
            arxiv = identifier
            if arxiv.lower().startswith("arxiv:"):
                arxiv = arxiv.split(":", 1)[1]
            query = f'identifier:"arXiv:{arxiv}"'

        headers = {
            "Authorization": f"Bearer {self.api_key}"
        }
        params: dict[str, Any] = {
            "q": query,
            "fl": "identifier,bibcode,title,abstract,author,pubdate,citation_count,read_count,property,arxiv_class",
            "rows": 1,
        }

        try:
            resp = requests.get(self.ADS_API_URL, params=params, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            docs = data.get("response", {}).get("docs", [])
            if docs:
                return self._parse_entry(docs[0])
        except Exception as e:
            logger.error(f"Failed to fetch paper by identifier {identifier}: {e}")
        return None


# Register core sources statically
PaperSourceRegistry.register("arxiv", ArxivSource)
PaperSourceRegistry.register("semantic_scholar", SemanticScholarSource)
PaperSourceRegistry.register("biorxiv", BiorxivSource)
PaperSourceRegistry.register("rss", RSSSource)
PaperSourceRegistry.register("ads", ADSSource)

