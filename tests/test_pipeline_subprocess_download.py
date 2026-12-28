from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import refresh_production_who_db
import run_full_who_pipeline


class PipelineSubprocessDownloadTests(unittest.TestCase):
    def test_build_download_subprocess_command_preserves_query_options(self) -> None:
        run_args = SimpleNamespace(
            terms=Path("/tmp/terms.yaml"),
            field="intervention",
            term="oncology_intervention_2024",
            title_term="",
            condition_term="",
            intervention_term="chemotherapy OR immunotherapy",
            date_start="01/01/2024",
            date_end="31/12/2024",
            recruitment_status="recruiting",
            headful=True,
            chrome_exe="/usr/bin/chromium",
            search_timeout_ms=180000,
            download_timeout_ms=900000,
        )
        cmd = run_full_who_pipeline.build_download_subprocess_command(
            run_args, result_json=Path("/tmp/result.json"), python_exe="/usr/bin/python3"
        )
        self.assertEqual(cmd[0], "/usr/bin/python3")
        self.assertIn("--download-only", cmd)
        self.assertIn("--headful", cmd)
        self.assertIn("--result-json", cmd)
        self.assertIn("/tmp/result.json", cmd)
        self.assertIn("oncology_intervention_2024", cmd)
        self.assertIn("01/01/2024", cmd)
        self.assertIn("31/12/2024", cmd)
        self.assertNotIn("--title-term", cmd)

    def test_download_xml_in_subprocess_reads_result_json(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            fake_script = Path(folder) / "fake_crawl.py"
            fake_xml = Path(folder) / "sample.xml"
            fake_xml.write_text("<Trials/>", encoding="utf-8")
            fake_script.write_text(
                "import argparse, json\n"
                "from pathlib import Path\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('--result-json', required=True)\n"
                "args, _ = p.parse_known_args()\n"
                f"Path(args.result_json).write_text(json.dumps({{'xml_path': {str(fake_xml)!r}, 'search': {{'total_trials': 12}}}}))\n",
                encoding="utf-8",
            )
            run_args = SimpleNamespace(
                terms=Path(folder) / "terms.yaml",
                field="intervention",
                term="oncology_intervention_2024",
                title_term="",
                condition_term="",
                intervention_term="immunotherapy",
                date_start="",
                date_end="",
                recruitment_status="recruiting",
                headful=False,
                chrome_exe="",
                search_timeout_ms=10000,
                download_timeout_ms=10000,
            )
            with mock.patch.object(run_full_who_pipeline, "CRAWL_SCRIPT", fake_script):
                xml_path, search_meta = run_full_who_pipeline.download_xml_in_subprocess(run_args)
            self.assertEqual(xml_path, fake_xml)
            self.assertEqual(search_meta["total_trials"], 12)

    def test_download_xml_in_subprocess_isolates_failure_and_allows_clean_retry(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            state_file = Path(folder) / "attempts.txt"
            fake_xml = Path(folder) / "retry_ok.xml"
            fake_xml.write_text("<Trials/>", encoding="utf-8")
            fake_script = Path(folder) / "flaky_crawl.py"
            fake_script.write_text(
                "import argparse, json, os, sys\n"
                "from pathlib import Path\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('--result-json', required=True)\n"
                "args, _ = p.parse_known_args()\n"
                f"state = Path({str(state_file)!r})\n"
                "pids = state.read_text().splitlines() if state.exists() else []\n"
                "pids.append(str(os.getpid()))\n"
                "state.write_text('\\n'.join(pids))\n"
                "if len(pids) == 1:\n"
                "    sys.stderr.write('simulated transient browser crash\\n')\n"
                "    sys.exit(1)\n"
                f"Path(args.result_json).write_text(json.dumps({{'xml_path': {str(fake_xml)!r}, 'search': {{'pid': os.getpid()}}}}))\n",
                encoding="utf-8",
            )
            run_args = SimpleNamespace(
                terms=Path(folder) / "terms.yaml",
                field="intervention",
                term="oncology_intervention_2024",
                title_term="",
                condition_term="",
                intervention_term="immunotherapy",
                date_start="",
                date_end="",
                recruitment_status="recruiting",
                headful=False,
                chrome_exe="",
                search_timeout_ms=10000,
                download_timeout_ms=10000,
            )
            with mock.patch.object(run_full_who_pipeline, "CRAWL_SCRIPT", fake_script):
                with self.assertRaisesRegex(RuntimeError, "simulated transient browser crash"):
                    run_full_who_pipeline.download_xml_in_subprocess(run_args)
                xml_path, search_meta = run_full_who_pipeline.download_xml_in_subprocess(run_args)

            pids = state_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(pids), 2)
            self.assertNotEqual(pids[0], pids[1])
            self.assertEqual(xml_path, fake_xml)
            self.assertEqual(str(search_meta["pid"]), pids[1])

    def test_can_resume_staging_checks_age_and_completed_runs(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            staging = Path(folder) / "who.next.db"
            self.assertFalse(refresh_production_who_db.can_resume_staging(staging, max_age_hours=24.0))

            conn = sqlite3.connect(staging)
            try:
                conn.execute("CREATE TABLE who_search_runs (search_id INTEGER PRIMARY KEY, term TEXT)")
                conn.commit()
                self.assertFalse(refresh_production_who_db.can_resume_staging(staging, max_age_hours=24.0))

                conn.execute("INSERT INTO who_search_runs (term) VALUES ('core_2024_q1')")
                conn.commit()
            finally:
                conn.close()

            self.assertTrue(refresh_production_who_db.can_resume_staging(staging, max_age_hours=24.0))
            self.assertFalse(refresh_production_who_db.can_resume_staging(staging, max_age_hours=0.0))

            # Make file 48h old -> should not auto-resume stale staging DB
            old_ts = staging.stat().st_mtime - 48 * 3600
            os.utime(staging, (old_ts, old_ts))
            self.assertFalse(refresh_production_who_db.can_resume_staging(staging, max_age_hours=24.0))

    def test_build_command_switches_between_reset_and_resume(self) -> None:
        args = SimpleNamespace(
            python="/opt/who/python",
            xvfb_run="xvfb-run",
            strategy=Path("/opt/who/strategy.yaml"),
            terms=Path("/opt/who/terms.yaml"),
            include_optional=False,
            headful=True,
        )
        fresh = refresh_production_who_db.build_command(args, Path("/tmp/next.db"), resume=False)
        resumed = refresh_production_who_db.build_command(args, Path("/tmp/next.db"), resume=True)
        self.assertIn("--reset", fresh)
        self.assertNotIn("--resume", fresh)
        self.assertIn("--resume", resumed)
        self.assertNotIn("--reset", resumed)

    def test_load_strategy_activates_2026_q4_and_skips_future_date_windows(self) -> None:
        strategy = ROOT / "config" / "who_search_strategy.yaml"
        dec_2026 = {s["term"] for s in run_full_who_pipeline.load_strategy(strategy, False, as_of=dt.date(2026, 12, 28))}
        self.assertIn("core_2026_q4", dec_2026)
        self.assertNotIn("core_2027_q1", dec_2026)
        self.assertNotIn("oncology_intervention_2027", dec_2026)

        jan_2027 = {s["term"] for s in run_full_who_pipeline.load_strategy(strategy, False, as_of=dt.date(2027, 1, 5))}
        self.assertIn("core_2026_q4", jan_2027)
        self.assertIn("core_2027_q1", jan_2027)
        self.assertIn("oncology_intervention_2027", jan_2027)
        self.assertNotIn("core_2027_q2", jan_2027)

    def test_title_condition_windows_cover_1900_through_2027_contiguously(self) -> None:
        strategy = ROOT / "config" / "who_search_strategy.yaml"
        searches = run_full_who_pipeline.load_strategy(strategy, False, as_of=dt.date(2027, 12, 31))
        tc = [s for s in searches if s["field"] == "title_condition"]
        ranges = [
            (
                run_full_who_pipeline.parse_who_date(s["date_start"]),
                run_full_who_pipeline.parse_who_date(s["date_end"]),
                s["term"],
            )
            for s in tc
        ]
        self.assertEqual(ranges[0][0], dt.date(1900, 1, 1))
        self.assertEqual(ranges[-1][1], dt.date(2027, 12, 31))
        for prev, curr in zip(ranges, ranges[1:]):
            self.assertEqual(
                prev[1] + dt.timedelta(days=1),
                curr[0],
                f"Gap or overlap between {prev[2]} ({prev[1]}) and {curr[2]} ({curr[0]})",
            )


if __name__ == "__main__":
    unittest.main()
