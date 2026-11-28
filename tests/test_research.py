import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from harness.research import best_chunks, parse_json_list, run_research, summarize_for_model

PAGE_A = ("The Example Institute reported that average battery cell cost fell to 115 dollars per kilowatt hour in 2024. " * 3
          + "Unrelated filler text about gardening and weather patterns. " * 20)
PAGE_B = ("Analysts at Sample Research said that supply constraints could raise lithium prices again by late next year. " * 3
          + "More filler about something else entirely. " * 20)


def make_fakes(llm_script=None):
    calls = {"search": [], "fetch": [], "llm": []}
    pages = {"https://a.example/x": PAGE_A, "https://b.example/y": PAGE_B,
             "https://a.example/z": PAGE_A, "https://a.example/w": PAGE_A}

    async def search(query, n):
        calls["search"].append(query)
        return [{"title": "A", "url": "https://a.example/x"}, {"title": "B", "url": "https://b.example/y"},
                {"title": "A2", "url": "https://a.example/z"}, {"title": "A3", "url": "https://a.example/w"},
                {"title": "dup", "url": "https://www.a.example/x/"}]

    async def fetch(url):
        calls["fetch"].append(url)
        return pages.get(url, "")

    async def llm(system, user, max_tokens):
        calls["llm"].append(system[:30])
        if llm_script:
            return llm_script(system, user)
        if system.startswith("Return ONLY a JSON array of web search queries"):
            return '```json\n["battery cost 2024", "lithium price outlook"]\n```'
        if system.startswith("Extract facts"):
            if "Example Institute" in user:
                return json.dumps([
                    {"claim": "Cell cost fell to $115/kWh in 2024", "quote": "average battery cell cost fell to 115 dollars per kilowatt hour in 2024"},
                    {"claim": "Cells are free", "quote": "the institute said batteries will soon cost nothing at all to make"}])
            return json.dumps([{"claim": "Lithium prices may rise", "quote": "supply constraints could raise lithium prices again by late next year"}])
        if system.startswith("Return ONLY a JSON array of search queries"):
            return "[]"
        return "Cell costs fell sharply [S1]. Lithium may rebound [S2]. Another claim [S9]."
    return search, fetch, llm, calls


class ResearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "run"

    async def test_end_to_end_keeps_only_verified_claims(self):
        search, fetch, llm, calls = make_fakes()
        r = await run_research("battery cost and lithium price outlook", search=search, fetch=fetch, llm=llm,
                               out_dir=self.out, rounds=2)
        claims = [c["claim"] for c in r["claims"]]
        self.assertIn("Cell cost fell to $115/kWh in 2024", claims)
        self.assertIn("Lithium prices may rise", claims)
        self.assertNotIn("Cells are free", claims)                       # fabricated quote rejected
        self.assertEqual((r["stats"]["claims_verified"], r["stats"]["claims_rejected"], r["stats"]["claims_duplicate"]), (2, 2, 1))
        # per-domain cap of 2 and URL de-duplication (www./trailing slash variant of /x)
        self.assertEqual(sorted(calls["fetch"]), ["https://a.example/x", "https://a.example/z", "https://b.example/y"])
        report = (self.out / "report.md").read_text()
        self.assertIn("## Verified claims (with quotes)", report)
        self.assertIn("WARNING: report cites sources that do not exist: S9", report)   # bad citation flagged
        self.assertTrue((self.out / "sources.json").exists())
        self.assertTrue((self.out / "sources" / "S1.txt").exists())
        # model gave [] follow-ups, so a second round must not run
        self.assertEqual(len(calls["search"]), 2)

    async def test_slow_planner_respects_deadline(self):
        search, fetch, _, calls = make_fakes()
        async def slow(*args):
            await asyncio.sleep(10)
        result = await asyncio.wait_for(run_research("q", search=search, fetch=fetch, llm=slow,
                                        out_dir=self.out, max_seconds=0.05), 2)
        self.assertTrue(result["stats"]["deadline_hit"])
        self.assertEqual(calls["fetch"], [])

    async def test_followup_round_runs_when_model_asks(self):
        def script(system, user):
            if system.startswith("Return ONLY a JSON array of web search queries"):
                return '["q1"]'
            if system.startswith("Return ONLY a JSON array of search queries"):
                return '["q2"]'
            if system.startswith("Extract facts"):
                return "[]"
            return "ok"
        search, fetch, llm, calls = make_fakes(script)
        await run_research("q", search=search, fetch=fetch, llm=llm, out_dir=self.out, rounds=2)
        self.assertEqual(calls["search"], ["q1", "q2"])

    async def test_empty_model_output_falls_back_and_is_counted(self):
        search, fetch, llm, _ = make_fakes(lambda s, u: "")
        r = await run_research("battery", search=search, fetch=fetch, llm=llm, out_dir=self.out, rounds=1)
        self.assertGreater(r["stats"]["llm_failures"], 0)
        self.assertIn("No claim could be verified", r["report"])
        self.assertEqual(r["claims"], [])

    async def test_llm_exception_does_not_crash(self):
        def boom(s, u):
            raise ConnectionError("endpoint down")
        search, fetch, llm, _ = make_fakes(boom)
        r = await run_research("battery", search=search, fetch=fetch, llm=llm, out_dir=self.out, rounds=1)
        self.assertGreater(r["stats"]["llm_failures"], 0)
        self.assertTrue(Path(r["report_path"]).exists())

    async def test_time_limit_is_reported_not_hung(self):
        search, fetch, llm, calls = make_fakes()
        r = await run_research("battery", search=search, fetch=fetch, llm=llm, out_dir=self.out, max_seconds=0)
        self.assertTrue(r["stats"]["deadline_hit"])
        self.assertEqual(calls["fetch"], [])
        self.assertIn("time limit reached: True", r["report"])

    async def test_search_and_fetch_failures_are_survivable(self):
        async def bad_search(q, n):
            raise RuntimeError("rate limited")
        _, fetch, llm, _ = make_fakes()
        r = await run_research("battery", search=bad_search, fetch=fetch, llm=llm, out_dir=self.out, rounds=1)
        self.assertEqual(r["sources"], [])
        self.assertGreater(r["stats"]["search_failures"], 0)
        self.assertIn("search errors:", r["report"])
        self.assertTrue(Path(r["report_path"]).exists())

    def test_summary_is_short_and_points_to_the_rest(self):
        result = {"report_path": "/x/report.md", "report": "\n".join(f"line {i} " + "w" * 60 for i in range(500)),
                  "sources": [], "stats": {"claims_verified": 3, "claims_rejected": 1, "deadline_hit": False}}
        out = summarize_for_model(result)
        self.assertLess(len(out), 3500)
        self.assertIn("start_line=", out)
        self.assertIn("UNTRUSTED", out)

    def test_parse_json_list(self):
        self.assertEqual(parse_json_list('Sure! ```json\n["a","b"]\n``` done'), ["a", "b"])
        self.assertEqual(parse_json_list("not json"), [])
        self.assertEqual(parse_json_list('["a", '), [])
        self.assertEqual(parse_json_list('{"a": 1}'), [])

    def test_best_chunks_prefers_relevant_text(self):
        text = "filler " * 2000 + "lithium price outlook details " * 50 + "filler " * 2000
        picked = best_chunks(text, {"lithium", "price"}, size=3000, take=1)
        self.assertIn("lithium", picked)


if __name__ == "__main__":
    unittest.main()
