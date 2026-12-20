import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("research", ROOT / ".github/scripts/update_research.py")
research = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(research)


class ScholarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "tests/fixtures/scholar.html").read_text()
        cls.catalog = json.loads((ROOT / "research/publications.json").read_text())

    def test_real_profile_counts_and_zero_citation_paper(self):
        snapshot = research.parse_scholar(self.html, self.catalog)
        self.assertEqual((snapshot["citations"], snapshot["h_index"], snapshot["i10_index"]), (236, 6, 6))
        self.assertEqual(len(snapshot["papers"]), 10)
        self.assertEqual(snapshot["papers"]["2osOgNQ5qMEC"]["citations"], 74)
        self.assertEqual(snapshot["papers"]["hqOjcs7Dif8C"]["citations"], 0)
        self.assertIn("cites=14608674073757441090", snapshot["papers"]["2osOgNQ5qMEC"]["cited_by_url"])

    def test_blocked_and_wrong_identity_are_rejected(self):
        for source in ("<h1>Sorry, unusual traffic</h1>", self.html.replace("Zhe Cao</div>", "Someone Else</div>")):
            with self.subTest(source=source[:40]), self.assertRaises(ValueError):
                research.parse_scholar(source, self.catalog)

    def test_partial_profile_is_rejected(self):
        source = self.html.replace("hqOjcs7Dif8C", "missing-paper")
        with self.assertRaisesRegex(ValueError, "partial list"):
            research.parse_scholar(source, self.catalog)

    def test_invalid_count_is_not_silently_zeroed(self):
        source = self.html.replace(">74</a>", ">unavailable</a>")
        self.assertNotEqual(source, self.html)
        with self.assertRaises(ValueError):
            research.parse_scholar(source, self.catalog)

    def test_only_research_block_is_updated(self):
        before, after = "existing intro\n", "\nexisting activity"
        text = before + research.START + "old" + research.END + after
        self.assertEqual(research.update_readme(text, "new"), before + research.START + "\nnew\n" + research.END + after)
        with self.assertRaises(ValueError):
            research.update_readme(text + research.START, "new")

    def test_render_groups_and_venue_badges(self):
        snapshot = research.parse_scholar(self.html, self.catalog)
        rendered = research.render(self.catalog, snapshot)
        self.assertIn("#### Accepted Conference & Workshop Papers (7)", rendered)
        self.assertIn("#### Preprints & Surveys (5)", rendered)
        self.assertIn("LVSG-Bench", rendered)
        self.assertIn("3D Coding", rendered)
        self.assertIn("b86b1d", rendered)  # Oral highlight badge
        self.assertIn("4b5d67", rendered)  # Workshop badge
        self.assertIn("573099", rendered)  # NeurIPS badge
        self.assertIn("992939", rendered)  # EMNLP badge

    def test_http_failure_preserves_successful_snapshot_and_date(self):
        snapshot = research.parse_scholar(self.html, self.catalog)
        snapshot["updated_utc"] = "2026-10-18"
        snapshot["fetched_at"] = "2026-10-18T00:00:00Z"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "research").mkdir()
            (root / "research/publications.json").write_text(json.dumps(self.catalog))
            cache = root / "research/scholar.json"
            cache.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n")
            readme = root / "README.md"
            readme.write_text(research.START + "\n" + research.render(self.catalog, snapshot) + "\n" + research.END)
            old_cache, old_readme = cache.read_bytes(), readme.read_bytes()
            blocked = HTTPError("https://scholar.google.com", 429, "rate limited", {}, None)
            with patch.object(research, "ROOT", root), patch.object(research, "urlopen", side_effect=blocked), patch.object(research, "time") as mock_time, patch("sys.argv", ["update_research.py"]):
                mock_time.sleep.return_value = None
                research.main()
            self.assertEqual(cache.read_bytes(), old_cache)
            self.assertEqual(readme.read_bytes(), old_readme)

    def test_citebeat_and_semantic_scholar_fusion(self):
        base = research.parse_scholar(self.html, self.catalog)
        base["updated_utc"] = "2026-11-23"
        base["fetched_at"] = "2026-11-23T00:00:00Z"

        cb_payload = {
            "schema": "citation.snapshot",
            "schemaVersion": 1,
            "generatedAt": "2026-12-08T08:00:00.000Z",
            "generator": {"name": "CiteBeat", "version": "0.5.0"},
            "source": {
                "provider": "scholar",
                "authorId": "p-Rt0KUAAAAJ",
                "fetchedAt": "2026-12-08T07:58:00.000Z",
            },
            "metrics": {"citations": 267, "hIndex": 7, "i10Index": 6, "paperCount": 10},
            "period": {"mode": "weekly", "startedAt": "2026-12-01T00:00:00.000Z", "citationDelta": 14},
            "papers": [
                {"id": "p-Rt0KUAAAAJ:zYLM7Y9cAGgC", "title": "T2AV-Compass: Towards Unified Evaluation for Text-to-Audio-Video Generation", "citations": 31, "delta": 3, "url": "https://scholar.google.com/citations?view_op=view_citation&citation_for_view=p-Rt0KUAAAAJ:zYLM7Y9cAGgC"},
                {"id": "p-Rt0KUAAAAJ:Y0pCki6q_DkC", "title": "The Latent Space: Foundation, Evolution, Mechanism, Ability, and Outlook", "citations": 48, "delta": 1, "url": "https://scholar.google.com/citations?view_op=view_citation&citation_for_view=p-Rt0KUAAAAJ:Y0pCki6q_DkC"},
            ],
            "trend": [{"at": "2026-12-08T07:58:00.000Z", "citations": 267}],
        }

        parsed = research.parse_citebeat(cb_payload, self.catalog, fallback_snapshot=base)
        s2_mock = {
            "updated_utc": "2026-12-08",
            "fetched_at": "2026-12-08T12:00:00Z",
            "total": 226,
            "papers": {
                "Y0pCki6q_DkC": {"s2_paper_id": "ac3f89", "s2_citations": 53, "s2_url": "https://www.semanticscholar.org/paper/ac3f89"},
                "zYLM7Y9cAGgC": {"s2_paper_id": "e2d3e1", "s2_citations": 29, "s2_url": "https://www.semanticscholar.org/paper/e2d3e1"},
            },
        }
        fused = research.fuse_snapshots(parsed, s2_mock, self.catalog, existing_snapshot=base)
        # The Latent Space took S2 (53 > GS 48), T2AV-Compass kept GS (31 > S2 29)
        self.assertEqual(fused["papers"]["Y0pCki6q_DkC"]["citations"], 53)
        self.assertEqual(fused["papers"]["Y0pCki6q_DkC"]["gs_citations"], 48)
        self.assertEqual(fused["papers"]["Y0pCki6q_DkC"]["s2_citations"], 53)
        self.assertEqual(fused["papers"]["zYLM7Y9cAGgC"]["citations"], 31)
        self.assertEqual(fused["source"], "Google Scholar + Semantic Scholar")

        public_json = research.build_public_citations_json(fused, self.catalog)
        self.assertEqual(public_json["source"]["provider"], "combined")
        self.assertEqual(public_json["metrics"]["gsCitations"], 267)
        self.assertIn("s2Citations", public_json["metrics"])

        # Rejects wrong Scholar user
        wrong_user = json.loads(json.dumps(cb_payload))
        wrong_user["source"]["authorId"] = "OTHER_USER"
        with self.assertRaises(ValueError):
            research.parse_citebeat(wrong_user, self.catalog, fallback_snapshot=base)

        # End-to-end run with Scholar 429 + mocked S2 batch succeeds and writes citations.json
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "research").mkdir()
            (root / "research/publications.json").write_text(json.dumps(self.catalog))
            (root / "research/scholar.json").write_text(json.dumps(base))
            (root / "research/citebeat.json").write_text(json.dumps(cb_payload))
            readme = root / "README.md"
            readme.write_text(research.START + "\nold\n" + research.END)
            blocked = HTTPError("https://scholar.google.com", 429, "rate limited", {}, None)
            with patch.object(research, "ROOT", root), \
                 patch.object(research, "urlopen", side_effect=blocked), \
                 patch.object(research, "fetch_semantic_scholar_batch", return_value=s2_mock), \
                 patch("sys.argv", ["update_research.py"]):
                research.main()
            self.assertTrue((root / "research/citations.json").exists())
            updated_pub = json.loads((root / "research/citations.json").read_text())
            self.assertEqual(updated_pub["source"]["provider"], "combined")
            updated_readme = readme.read_text()
            self.assertIn("Google Scholar + Semantic Scholar", updated_readme)
            self.assertIn("53", updated_readme)


if __name__ == "__main__":
    unittest.main()
