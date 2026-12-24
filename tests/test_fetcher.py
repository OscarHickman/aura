import unittest
from unittest.mock import patch, Mock
from xml.etree import ElementTree

import requests

from aura import fetcher


SAMPLE_XML = """<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns='http://www.w3.org/2005/Atom' xmlns:arxiv='http://arxiv.org/schemas/atom'>
  <entry>
    <id>http://arxiv.org/abs/2401.12345v1</id>
    <title>  Test   Paper  </title>
    <summary>  Summary text   here. </summary>
    <author><name>Alice</name></author>
    <author><name>Bob</name></author>
    <arxiv:primary_category term='astro-ph.CO'/>
    <category term='astro-ph.CO'/>
    <category term='astro-ph.GA'/>
    <published>2026-01-01T00:00:00Z</published>
    <link title='pdf' href='http://arxiv.org/pdf/2401.12345v1'/>
  </entry>
</feed>
"""


class _Resp:
    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


class TestFetcher(unittest.TestCase):
    def setUp(self):
        self.source = fetcher.ArxivSource()

    def test_parse_entry(self):
        root = ElementTree.fromstring(SAMPLE_XML)
        entry = root.find(f"{self.source.ATOM_NS}entry")
        parsed = self.source._parse_entry(entry)

        self.assertEqual(parsed["arxiv_id"], "2401.12345")
        self.assertEqual(parsed["title"], "Test Paper")
        self.assertIn("astro-ph.CO", parsed["categories"])
        self.assertEqual(parsed["authors"], ["Alice", "Bob"])

    @patch("aura.fetcher.time.sleep")
    @patch("aura.fetcher.requests.get")
    def test_fetch_papers_success(self, mock_get, _mock_sleep):
        mock_get.return_value = _Resp(SAMPLE_XML)
        papers = self.source.fetch(["astro-ph.CO"], max_results=1, days_back=1)

        self.assertEqual(len(papers), 1)
        self.assertEqual(papers[0]["arxiv_id"], "2401.12345")

    @patch(
        "aura.fetcher.requests.get", side_effect=requests.RequestException("boom")
    )
    def test_fetch_papers_handles_request_exception(self, _mock_get):
        papers = self.source.fetch(["astro-ph.CO"], max_results=1, days_back=1)
        self.assertEqual(papers, [])

    @patch("aura.fetcher.time.sleep")
    @patch("aura.fetcher.requests.get")
    def test_fetch_papers_simple_builds_category_query(self, mock_get, _mock_sleep):
        mock_get.return_value = _Resp(SAMPLE_XML)

        self.source.fetch_simple(["astro-ph.CO", "astro-ph.GA"], max_results=1)

        _, kwargs = mock_get.call_args
        query = kwargs["params"]["search_query"]
        self.assertIn("cat:astro-ph.CO", query)
        self.assertIn("cat:astro-ph.GA", query)


class TestADSSource(unittest.TestCase):
    def setUp(self):
        self.source = fetcher.ADSSource(api_key="test_key")

    def test_parse_entry_arxiv(self):
        doc = {
            "identifier": ["arXiv:2401.12345", "ads:123"],
            "bibcode": "2026Test...123P",
            "author": ["Alice", "Bob"],
            "pubdate": "2026-01-00",
            "title": ["Test Paper"],
            "abstract": "An abstract about a code repository at https://github.com/user/repo here.",
            "arxiv_class": ["astro-ph.CO"],
            "citation_count": 5,
            "read_count": 10,
            "property": ["refereed", "other"]
        }
        parsed = self.source._parse_entry(doc)
        self.assertEqual(parsed["arxiv_id"], "2401.12345")
        self.assertEqual(parsed["title"], "Test Paper")
        self.assertEqual(parsed["bibcode"], "2026Test...123P")
        self.assertEqual(parsed["citation_count"], 5)
        self.assertEqual(parsed["read_count"], 10)
        self.assertEqual(parsed["refereed"], 1)
        self.assertEqual(parsed["has_code"], True)

    def test_parse_entry_non_arxiv(self):
        doc = {
            "bibcode": "2026Test...123P",
            "author": ["Alice"],
            "pubdate": "2026-01-01",
            "title": "Test Title",
            "abstract": "No keywords.",
            "property": ["not-refereed"]
        }
        parsed = self.source._parse_entry(doc)
        self.assertEqual(parsed["arxiv_id"], "ads:2026Test...123P")
        self.assertEqual(parsed["refereed"], 0)

    @patch("aura.fetcher.requests.get")
    def test_fetch_papers_success(self, mock_get):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "response": {
                "docs": [
                    {
                        "identifier": ["arXiv:2401.12345"],
                        "bibcode": "2026Test...123P",
                        "author": ["Alice"],
                        "pubdate": "2026-01-01",
                        "title": ["Test Paper"],
                        "abstract": "Abstract",
                        "arxiv_class": ["astro-ph.CO"],
                        "citation_count": 2,
                        "read_count": 4,
                        "property": []
                    }
                ]
            }
        }
        mock_get.return_value = mock_resp
        
        papers = self.source.fetch(["astro-ph.CO"], max_results=1, days_back=10)
        self.assertEqual(len(papers), 1)
        self.assertEqual(papers[0]["arxiv_id"], "2401.12345")
        self.assertEqual(papers[0]["read_count"], 4)

    @patch("aura.fetcher.requests.get")
    def test_fetch_metadata_for_papers(self, mock_get):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "response": {
                "docs": [
                    {
                        "identifier": ["arXiv:2401.12345"],
                        "bibcode": "2026Test...123P",
                        "author": ["Alice"],
                        "pubdate": "2026-01-01",
                        "title": ["Test Paper"],
                        "abstract": "Abstract",
                        "arxiv_class": ["astro-ph.CO"],
                        "citation_count": 25,
                        "read_count": 100,
                        "property": ["refereed"]
                    }
                ]
            }
        }
        mock_get.return_value = mock_resp
        
        papers_input = [{"arxiv_id": "2401.12345", "bibcode": None}]
        updated = self.source.fetch_metadata_for_papers(papers_input)
        
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]["arxiv_id"], "2401.12345")
        self.assertEqual(updated[0]["citation_count"], 25)
        self.assertEqual(updated[0]["read_count"], 100)
        self.assertEqual(updated[0]["refereed"], 1)


class TestPaperSourceRegistry(unittest.TestCase):
    def test_core_sources_registered(self):
        sources = fetcher.PaperSourceRegistry.get_sources()
        self.assertIn("arxiv", sources)
        self.assertIn("semantic_scholar", sources)
        self.assertIn("biorxiv", sources)
        self.assertIn("rss", sources)
        self.assertIn("ads", sources)
        
        self.assertTrue(issubclass(sources["arxiv"], fetcher.PaperSource))
        self.assertTrue(issubclass(sources["ads"], fetcher.PaperSource))

    @patch("importlib.metadata.entry_points")
    def test_plugin_discovery(self, mock_entry_points):
        mock_ep = Mock()
        mock_ep.name = "custom_test_source"
        mock_ep.value = "my_module:MySource"
        
        class MyMockSource(fetcher.PaperSource):
            def fetch(self, categories, max_results=200, days_back=1):
                return []
            def fetch_simple(self, categories, max_results=200):
                return []
            
        mock_ep.load.return_value = MyMockSource
        
        with patch("sys.version_info", (3, 10, 0)):
            mock_entry_points.return_value = [mock_ep]
            sources = fetcher.PaperSourceRegistry.get_sources()
            
        self.assertIn("custom_test_source", sources)
        self.assertEqual(sources["custom_test_source"], MyMockSource)


if __name__ == "__main__":
    unittest.main()
