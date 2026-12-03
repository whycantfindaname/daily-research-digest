"""Focused lifecycle tests; fake transports never represent live integrations."""
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta, timezone
import unittest
from unittest.mock import MagicMock, Mock, patch

from devtools import daily_research_digest as digest


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = {"report_dir": str(root / "reports"), "evidence_dir": str(root / "evidence"), "log_dir": str(root / "logs"), "lock_dir": str(root / "locks"), "scholaraio_config": str(root / "library/config.yaml"), "scholaraio_source": str(root / "source"), "sources": ["papers", "web"], "observation_minutes": {"daily": 30, "weekly": 60}, "config_path": str(root / "config.json"), "skill_python": "/fake/skill-python", "smart_search": "/fake/search", "scholaraio": "/fake/scholar", "lark_cli": "/fake/lark", "call_timeout_seconds": 2, "notification": {"enabled": True, "identity": "bot", "receive_id": "ou_user"}, "context_files": []}
        self.state = digest.initial_state(self.config, "2026-10-08")
        self.runner = digest.Runner(self.config, self.state)

    def cover(self):
        self.state["coverage"] = {f"{source}:{topic}:{facet}": True for source in self.config["sources"] for topic in digest.TOPICS for facet in digest.FACETS}
        self.state["coverage"].update({"weekly:" + topic: True for topic in digest.TOPICS})

    def candidate(self, version="2501.11561v1"):
        item = {"url": "https://arxiv.org/abs/" + version, "title": "Same title", "version": version, "doi": "", "sources": [], "channels": ["papers"], "topics": ["R1"], "reads": [], "summary": "abstract"}
        key, _ = digest.identity(item)
        item["identity"] = key
        candidate_id = key + "@" + version
        self.state["candidates"][candidate_id] = item
        return candidate_id, item

    def library_record(self, version="2501.11561v1"):
        folder = self.runner.library / "Paper"
        folder.mkdir(parents=True, exist_ok=True)
        record = {"id": "uuid-1", "title": "Same title", "ids": {"arxiv": "2501.11561"}, "source_version": version, "source_url": "https://arxiv.org/pdf/" + version}
        digest.write_json(folder / "meta.json", record)
        (folder / "paper.md").write_text("Canonical body", encoding="utf-8")
        (folder / "notes.md").write_text("Manual notes", encoding="utf-8")
        return folder

    def test_repeated_launch_is_single_process(self):
        with patch.object(digest.subprocess, "Popen", return_value=Mock(pid=os.getpid())) as spawn:
            first = digest.start(self.config, "2026-10-08")
            second = digest.start(self.config, "2026-10-08")
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertTrue(second["active"])
        self.assertEqual(spawn.call_count, 1)

    def test_completed_launch_stays_quiet(self):
        self.state["status"] = "completed"
        self.runner.save()
        with patch.object(digest.subprocess, "Popen") as spawn:
            result = digest.start(self.config, self.state["date"])
        self.assertEqual(result["status"], "completed")
        spawn.assert_not_called()

    def test_pid_reuse_does_not_prove_active(self):
        self.state.update(pid=os.getpid(), process_birth="different-boot:123", status="running")
        self.runner.save()
        self.assertEqual(digest.public_status(self.config, self.state["date"])["status"], "interrupted")

    def test_identity_preserves_versions_without_title_merge(self):
        first = digest.identity({"url": "https://arxiv.org/pdf/2501.11561v1"})
        second = digest.identity({"url": "https://arxiv.org/abs/2501.11561v3"})
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])
        self.assertNotEqual(digest.identity({"title": "X", "doi": "10.1/a"})[0], digest.identity({"title": "X", "doi": "10.1/b"})[0])

    def test_url_identity_drops_tracking_only(self):
        self.assertEqual(digest.identity({"url": "https://example.org/a?utm_source=x&q=1#p"})[0], "url:https://example.org/a?q=1")

    def test_web_reference_arxiv_does_not_replace_its_source_identity(self):
        paper = self.library_record()
        url = "https://huggingface.co/datasets/owner/dataset"
        folder = self.runner.library / "Dataset"
        folder.mkdir()
        row = {"id": "dataset-uuid", "source_type": "web", "source_url": url, "ids": {"arxiv": "2501.11561"}}
        digest.write_json(folder / "meta.json", row)
        (folder / "paper.md").write_text("Dataset card references the separate paper")
        self.assertEqual(digest.identity(row), ("url:" + url, ""))
        candidate = {"url": url, "identity": "url:" + url, "version": ""}
        self.state["candidates"]["dataset"] = candidate
        self.runner.call = Mock(return_value="Added")
        receipt = self.runner.ingest_one({"candidate_id": "dataset", "doi": ""})
        self.assertEqual(receipt["status"], "existing")
        self.assertEqual(receipt["id"], "dataset-uuid")
        self.assertEqual(receipt["version"], "")
        self.assertEqual(self.runner.call.call_args.args[0][1:3], ["ws", "add"])
        self.assertEqual(self.runner.lookup({"arxiv_id": "2501.11561"})["id"], "uuid-1")
        self.assertEqual((paper / "notes.md").read_text(), "Manual notes")

    def test_source_failure_keeps_its_watermark(self):
        self.cover()
        self.state["analysis"] = {"overview": "", "items": []}
        self.state["source_completion"] = {"papers": True, "web": True}
        digest.write_json(Path(self.config["report_dir"]) / ".watermarks.json", {"papers": "2026-10-04", "web": "2026-10-03"})
        self.state["actions"]["failure"] = {"status": "failed", "source": "web"}
        self.runner.watermarks()
        actual = digest.read_json(Path(self.config["report_dir"]) / ".watermarks.json")
        self.assertEqual(actual["papers"], "2026-10-08")
        self.assertEqual(actual["web"], "2026-10-03")
        self.assertNotIn("weekly", actual)

    def test_first_window_and_overlap(self):
        self.assertEqual(self.state["windows"]["papers"]["start"], "2026-10-01")
        digest.write_json(Path(self.config["report_dir"]) / ".watermarks.json", {"papers": "2026-10-07"})
        resumed = digest.initial_state(self.config, "2026-10-08")
        self.assertEqual(resumed["windows"]["papers"]["start"], "2026-10-05")
        self.assertEqual(resumed["windows"]["web"]["start"], "2026-10-01")

    def test_crash_after_ingest_reconciles_real_identity(self):
        key, _ = self.candidate()
        folder = self.library_record()
        self.runner.call = Mock(return_value="Added")
        receipt = self.runner.ingest_one({"candidate_id": key, "doi": ""})
        self.assertEqual(receipt["status"], "existing")
        self.assertEqual(receipt["id"], "uuid-1")
        self.assertNotIn("ingest", self.runner.call.call_args.args[0])
        self.assertEqual((folder / "notes.md").read_text(), "Manual notes")

    def test_new_version_keeps_canonical_notes_and_uuid(self):
        key, candidate = self.candidate("2501.11561v3")
        folder = self.library_record()
        pdf = self.runner.work / "new.pdf"
        pdf.write_bytes(b"version3")
        body = self.runner.work / "new.md"
        body.write_text("Version three body", encoding="utf-8")
        candidate.update(pdf_path=str(pdf), reads=[{"path": str(body), "pdf_path": str(pdf)}])
        self.runner.call = Mock(return_value="Added")
        first = self.runner.ingest_one({"candidate_id": key, "doi": "", "evidence": [{"path": str(body)}]})
        second = self.runner.ingest_one({"candidate_id": key, "doi": "", "evidence": [{"path": str(body)}]})
        self.assertEqual(first["id"], second["id"])
        self.assertEqual((folder / "paper.md").read_text(), "Canonical body")
        self.assertEqual((folder / "notes.md").read_text(), "Manual notes")
        self.assertEqual((folder / "versions/2501.11561v3/paper.md").read_text(), "Version three body")
        self.assertEqual(len(list(self.runner.library.glob("*/meta.json"))), 1)

    def test_manual_report_edit_is_preserved(self):
        self.runner.report()
        report = Path(self.state["report_path"])
        report.write_text("My manual changes", encoding="utf-8")
        self.runner.report()
        self.assertEqual(report.read_text(), "My manual changes")
        self.assertNotEqual(Path(self.state["report_path"]), report)
        self.assertEqual(self.state["report_status"], "manual_edit_preserved")

    def test_machine_report_changes_keep_old_revision(self):
        self.runner.report()
        first = Path(self.state["report_path"]).read_text()
        self.state["stop_reason"] = "New evidence"
        self.runner.report()
        self.assertIn(first, [path.read_text() for path in (self.runner.work / "report-versions").glob("*.md")])

    def test_sent_notification_never_resends(self):
        self.state["report_path"] = "/reports/day.md"
        self.runner.call = Mock(return_value=json.dumps({"ok": True, "data": {"message_id": "om_1", "chat_id": "oc_1"}}))
        self.runner.notify()
        self.runner.notify()
        self.assertEqual(self.runner.call.call_count, 1)
        self.assertEqual(self.state["notification_status"], "sent")
        self.assertIn("research-digest-2026-10-08", self.runner.call.call_args.args[0])

    def test_unknown_notification_without_chat_never_resends(self):
        self.state.update(notification_status="unknown", notification_key="research-digest-2026-10-08")
        self.runner.call = Mock()
        self.runner.notify()
        self.runner.call.assert_not_called()
        self.assertEqual(self.state["notification_status"], "unknown")

    def test_crash_after_send_recovers_persisted_receipt(self):
        self.state.update(notification_status="sending", notification_key="key")
        digest.write_json(self.runner.logs / "0001-lark-send.command.json", {"argv": ["lark", "key"]})
        digest.write_json(self.runner.logs / "0001-lark-send.stdout", {"ok": True, "data": {"message_id": "om_saved"}})
        self.runner.call = Mock()
        self.runner.notify()
        self.runner.call.assert_not_called()
        self.assertEqual(self.state["message_id"], "om_saved")

    def test_notification_timeout_is_unknown(self):
        self.state["report_path"] = "/reports/day.md"
        self.runner.call = Mock(side_effect=digest.CallError("timeout"))
        self.runner.notify()
        self.runner.notify()
        self.assertEqual(self.runner.call.call_count, 1)
        self.assertEqual(self.state["notification_status"], "unknown")

    def test_no_progress_stops_after_coverage(self):
        self.cover()
        self.runner.context = Mock(return_value={})
        plan = {"searches": [], "reads": [], "stop": True, "completed_sources": ["papers", "web"], "stop_reason": "覆盖后仅有重复材料"}
        self.runner.model = Mock(side_effect=[plan, {"overview": "无新发现", "items": []}])
        self.runner.research()
        self.assertEqual(self.state["research_status"], "completed")
        self.assertEqual(self.runner.model.call_count, 2)

    def test_no_progress_without_coverage_is_partial(self):
        self.runner.context = Mock(return_value={})
        plan = {"searches": [], "reads": [], "stop": True, "stop_reason": "来源不可用"}
        self.runner.model = Mock(side_effect=[plan, {"overview": "覆盖缺口", "items": []}])
        self.runner.research()
        self.assertEqual(self.state["research_status"], "partial")

    def test_more_useful_rounds_are_not_cut_by_observation(self):
        self.cover()
        self.runner.context = Mock(return_value={})
        self.runner.started -= 7200
        action = {"query": "new", "source": "papers", "topic": "R1", "facet": "mechanism", "historical": False}
        def searching(value):
            self.state["actions"][value["query"]] = {"status": "success"}
            self.state["candidates"][value["query"]] = {"reads": []}
        self.runner.search = searching
        self.runner.model = Mock(side_effect=[{"searches": [action], "reads": [], "stop": False, "stop_reason": "new useful work"}, {"searches": [], "reads": [], "stop": True, "completed_sources": ["papers", "web"], "stop_reason": "dwindling"}, {"overview": "", "items": []}])
        self.runner.research()
        self.assertEqual(self.runner.model.call_count, 3)

    def test_failed_search_not_treated_as_no_articles(self):
        self.runner.call = Mock(return_value='{"ok":false,"error":"quota"}')
        self.runner.search({"source": "web", "topic": "R1", "facet": "neighbor", "query": "IQA", "historical": False})
        self.assertFalse(self.state["coverage"])
        self.assertEqual(next(iter(self.state["actions"].values()))["status"], "failed")

    def test_timeout_kills_only_owned_process_group_and_keeps_log(self):
        self.config["call_timeout_seconds"] = 0.05
        with self.assertRaises(digest.CallError):
            self.runner.call(["/bin/sleep", "3"], "timeout")
        self.assertTrue(list(self.runner.logs.glob("*.receipt.json")))

    def test_child_env_clears_only_task_identity(self):
        with patch.dict(os.environ, {"TRELLIS_CONTEXT_ID": "other", "HTTPS_PROXY": "http://proxy"}):
            env = digest.child_environment(self.config)
        self.assertNotIn("TRELLIS_CONTEXT_ID", env)
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy")

    def test_unknown_notification_reconciles_paginated_chat(self):
        self.state.update(notification_status="unknown", notification_key="key", chat_id="oc_1", notification_started_at="2026-10-08T01:00:00Z", notification_text="precise reminder", notification_error="old timeout", errors=["old timeout"])
        self.runner.call = Mock(side_effect=[json.dumps({"ok": True, "data": {"items": [], "has_more": True, "page_token": "next"}}), json.dumps({"ok": True, "data": {"items": [{"message_id": "om_2", "body": {"content": '{"text":"precise reminder"}'}}], "has_more": False}})])
        self.runner.notify()
        self.assertEqual(self.state["message_id"], "om_2")
        self.assertEqual(self.state["errors"], [])
        self.assertEqual(self.runner.call.call_count, 2)
        self.assertIn("--page-token", self.runner.call.call_args.args[0])
        self.assertNotIn("+messages-send", self.runner.call.call_args.args[0])

    def test_empty_model_output_cannot_be_success(self):
        self.config.update(codex="/fake/codex", model="gpt-5.4", model_call_timeout_seconds=2)
        self.runner.call = Mock(return_value='{"type":"turn.completed","usage":{"input_tokens":0,"output_tokens":0}}\n')
        with self.assertRaises(digest.CallError):
            self.runner.model("plan", {})
        self.assertEqual(self.runner.call.call_count, 2)

    def test_model_schema_and_invocation_use_external_cwd(self):
        self.config.update(codex="/fake/codex", model="gpt-5.4", model_call_timeout_seconds=2)
        value = {"searches": [], "reads": [], "stop": True, "completed_sources": ["papers", "web"], "stop_reason": "covered"}
        def transport(argv, *args, **kwargs):
            digest.write_json(Path(argv[argv.index("--output-last-message") + 1]), value)
            return '{"type":"turn.completed"}\n'
        self.runner.call = Mock(side_effect=transport)
        self.assertEqual(self.runner.model("plan", {}), value)
        argv = self.runner.call.call_args.args[0]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertTrue(argv[argv.index("-C") + 1].startswith(self.config["lock_dir"]))
        self.assertEqual(argv[-1], "-")

    def test_historical_search_does_not_claim_recent_window(self):
        self.runner.call = Mock(return_value='{"ok":true,"results":[]}')
        self.runner.search({"source": "papers", "topic": "R1", "facet": "neighbor", "query": "classical", "historical": True})
        self.assertNotIn("papers:R1:neighbor", self.state["coverage"])
        self.assertTrue(self.state["coverage"]["weekly:R1"])

    def test_adoption_after_abstract_read_uses_verified_full_pdf_body(self):
        _, candidate = self.candidate()
        abstract = self.runner.work / "abstract.md"
        full = self.runner.work / "full.md"
        pdf = self.runner.work / "full.pdf"
        abstract.write_text("Only abstract", encoding="utf-8")
        full.write_text("Methods and experiments", encoding="utf-8")
        pdf.write_bytes(b"PDF")
        candidate["reads"] = [{"path": str(abstract), "pdf_path": None}, {"path": str(full), "pdf_path": str(pdf)}]
        adopted = self.runner.adopted_read(candidate, {"evidence": [{"path": str(abstract)}, {"path": str(full)}]})
        self.assertEqual(adopted["path"], str(full))
        self.assertEqual(adopted["pdf_path"], str(pdf))

    def test_adopted_body_moves_to_shared_owner_with_live_references(self):
        key, candidate = self.candidate()
        source = self.runner.evidence / "read-1/source.md"
        source.parent.mkdir(parents=True)
        source.write_text("Canonical body", encoding="utf-8")
        folder = self.library_record()
        candidate["reads"] = [{"path": str(source), "pdf_path": None, "images": []}, {"path": str(source), "pdf_path": None, "images": []}]
        item = {"candidate_id": key, "evidence": [{"path": str(source)}]}
        self.runner.handoff_source(item, {"readable_path": str(folder / "paper.md")})
        self.assertFalse(source.exists())
        self.assertEqual(item["evidence"][0]["path"], str(folder / "paper.md"))
        self.assertTrue(all(Path(read["path"]).exists() for read in candidate["reads"]))

    def test_existing_manual_notes_feed_analysis_with_version_scope(self):
        key, candidate = self.candidate()
        folder = self.library_record()
        self.runner.call = Mock(return_value="Verified canonical v1")
        assessment = {"items": [{"candidate_id": key, "curated": False, "read_level": "key_body", "evidence": [{"path": str(folder / "paper.md")}], "figures_required": False}]}
        self.runner.model = Mock(return_value=assessment)
        self.runner.read({"candidate_id": key, "url": "", "pages": [], "reason": "Read known method"})
        payload = self.runner.model.call_args.args[1]
        self.assertEqual(payload["existing_library_notes"]["content"], "Manual notes")
        self.assertEqual(payload["existing_library_notes"]["canonical_version"], "2501.11561v1")
        self.assertEqual(payload["verified_library_identity"], "Verified canonical v1")
        self.assertEqual((folder / "notes.md").read_text(), "Manual notes")


    def test_manual_revision_edit_is_preserved(self):
        self.runner.report()
        original = Path(self.state["report_path"])
        original.write_text("Manual original", encoding="utf-8")
        self.runner.report()
        revision = Path(self.state["report_path"])
        revision.write_text("Manual revision", encoding="utf-8")
        self.state["stop_reason"] = "Another machine update"
        self.runner.report()
        self.assertEqual(revision.read_text(), "Manual revision")
        self.assertEqual(original.read_text(), "Manual original")
        self.assertNotEqual(Path(self.state["report_path"]), revision)

    def test_partial_without_source_stop_does_not_advance_watermark(self):
        self.cover()
        self.state.update(research_status="partial", analysis={"overview": "", "items": []}, source_completion={})
        self.runner.watermarks()
        self.assertEqual(digest.read_json(Path(self.config["report_dir"]) / ".watermarks.json"), {})

    def test_source_completion_can_advance_independently(self):
        self.cover()
        self.state.update(research_status="partial", analysis={"overview": "", "items": []}, source_completion={"papers": True})
        self.state["actions"]["web-failed"] = {"source": "web", "status": "failed"}
        self.runner.watermarks()
        self.assertEqual(digest.read_json(Path(self.config["report_dir"]) / ".watermarks.json"), {"papers": "2026-10-08"})

    def test_partial_attempt_resumes_only_failed_research_actions(self):
        self.state.update(research_status="partial", analysis={"overview": "", "items": []})
        self.state["actions"] = {"good": {"status": "success"}, "bad": {"status": "failed", "error": "quota"}}
        self.state["errors"] = ["quota"]
        def research():
            self.assertEqual(self.state["actions"], {"good": {"status": "success"}})
            self.assertNotIn("quota", self.state["errors"])
            self.state.update(research_status="completed", analysis={"overview": "", "items": []})
        self.runner.research = Mock(side_effect=research)
        self.runner.ingest = Mock()
        self.runner.notify = Mock()
        self.runner.execute()
        self.runner.research.assert_called_once()

    def test_shared_machine_assessment_preserves_manual_notes(self):
        key, candidate = self.candidate()
        folder = self.library_record()
        body = folder / "paper.md"
        candidate["reads"] = [{"path": str(body), "pdf_path": None, "images": [], "version": candidate["version"]}]
        item = {"candidate_id": key, "curated": True, "doi": "", "evidence": [{"path": str(body)}]}
        self.state["analysis"] = {"items": [item]}
        self.runner.call = Mock(return_value="Added")
        self.runner.ingest()
        receipt = self.state["ingest"][key]
        self.assertTrue(Path(receipt["assessment_path"]).exists())
        assessment = digest.read_json(Path(receipt["assessment_path"]))
        self.assertEqual(assessment["version"], candidate["version"])
        self.assertEqual(assessment["analysis"], item)
        self.assertEqual((folder / "notes.md").read_text(), "Manual notes")



    def test_unversioned_arxiv_cannot_claim_existing_version(self):
        key, _ = self.candidate("2501.11561")
        folder = self.library_record()
        self.runner.call = Mock()
        receipt = self.runner.ingest_one({"candidate_id": key, "doi": ""})
        self.assertEqual(receipt["status"], "version_pending")
        self.runner.call.assert_not_called()
        self.assertEqual((folder / "paper.md").read_text(), "Canonical body")

    def test_source_completion_withdrawn_after_new_evidence(self):
        self.cover()
        self.state["source_completion"] = {"papers": True}
        self.runner.context = Mock(return_value={})
        action = {"query": "new", "source": "papers", "topic": "R1", "facet": "mechanism", "historical": False}
        def searching(value):
            self.state["actions"]["new"] = {"status": "success", "source": "papers"}
            self.state["candidates"]["new"] = {"reads": [], "channels": ["papers"]}
        self.runner.search = searching
        self.runner.model = Mock(side_effect=[
            {"searches": [action], "reads": [], "stop": False, "completed_sources": ["papers"], "stop_reason": "still progress"},
            {"searches": [], "reads": [], "stop": False, "completed_sources": [], "stop_reason": "not complete"},
            {"overview": "", "items": []},
        ])
        self.runner.research()
        self.assertEqual(self.state["source_completion"], {})
        self.runner.watermarks()
        self.assertEqual(digest.read_json(Path(self.config["report_dir"]) / ".watermarks.json"), {})

    def test_plan_can_complete_one_source_with_other_unfinished(self):
        self.cover()
        self.runner.context = Mock(return_value={})
        self.runner.model = Mock(side_effect=[
            {"searches": [], "reads": [], "stop": False, "completed_sources": ["papers"], "stop_reason": "web still pending"},
            {"overview": "", "items": []},
        ])
        self.runner.research()
        self.assertEqual(self.state["research_status"], "partial")
        self.runner.watermarks()
        self.assertEqual(digest.read_json(Path(self.config["report_dir"]) / ".watermarks.json"), {"papers": "2026-10-08"})

    def test_notification_only_recovery_reuses_completed_research(self):
        self.state.update(research_status="completed", analysis={"overview": "", "items": []})
        self.runner.research = Mock()
        self.runner.ingest = Mock()
        self.runner.notify = Mock()
        self.runner.execute()
        self.runner.research.assert_not_called()

    def test_failed_retry_keeps_old_analysis_as_previous_attempt_only(self):
        old = {"overview": "previous", "items": []}
        self.state.update(research_status="partial", analysis=old)
        self.runner.research = Mock(side_effect=digest.CallError("still unavailable"))
        self.runner.ingest = Mock()
        self.runner.notify = Mock()
        self.runner.execute()
        self.assertIsNone(self.state["analysis"])
        self.assertEqual(self.state["research_status"], "failed")
        history = self.state["previous_attempts"][-1]
        self.assertEqual(digest.read_json(Path(history["analysis_path"])), old)



    def test_default_date_start_and_status_without_zoneinfo(self):
        from datetime import datetime, timezone
        fixed = datetime(2026, 10, 8, 0, 15, tzinfo=timezone.utc)
        with patch.object(digest, "datetime") as clock, patch.object(digest, "load_config", return_value=self.config), patch.object(digest, "start", return_value={}) as starting, patch.object(digest, "public_status", return_value={}) as status, patch("builtins.print"):
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            for command in ("start", "status"):
                with patch("sys.argv", ["digest", command]):
                    digest.main()
            starting.assert_called_once_with(self.config, "2026-10-08")
            status.assert_called_once_with(self.config, "2026-10-08")

    def test_scholar_ingest_cli_without_explicit_date(self):
        with patch.object(digest, "load_config", return_value=self.config), patch.object(digest, "scholar_ingest") as ingesting, patch("sys.argv", ["digest", "scholar-ingest", "--inbox", "/fixture/inbox"]):
            digest.main()
        ingesting.assert_called_once_with(self.config, Path("/fixture/inbox"))



    def previous_day(self, candidate, assessment, ingest=None):
        prior = digest.initial_state(self.config, "2026-10-07")
        prior.update(report_status="written", report_path="/reports/2026-10-07.md", analysis={"overview": "previous", "items": [assessment]} if assessment else None)
        prior["candidates"] = {"prior-key": candidate}
        prior["ingest"] = {"prior-key": ingest or {}}
        if assessment:
            assessment["candidate_id"] = "prior-key"
        digest.write_json(digest.state_file(self.config, prior["date"]), prior)

    def test_large_include_text_is_not_repeated_in_decision_input(self):
        marker = "Methods and experiments " * 140000
        self.runner.call = Mock(return_value=json.dumps({"ok": True, "results": [{"url": "https://example.org/paper", "title": "Paper", "text": marker}]}))
        self.runner.search({"source": "papers", "topic": "R1", "facet": "mechanism", "query": "quality", "historical": False})
        candidate = next(iter(self.state["candidates"].values()))
        self.assertEqual(len(candidate["summary"]), 1200)
        evidence = digest.read_json(Path(candidate["sources"][0]))
        self.assertEqual(evidence["response"]["results"][0]["text"], marker)
        candidate["summary"] = marker  # Restore the exact old-production input shape.
        pages = self.runner.decision_pages({}, self.state["candidates"], self.state["actions"])
        self.assertLess(len(json.dumps(pages, ensure_ascii=False)), self.runner.prompt_limit())

    def test_decision_pagination_visits_every_candidate_before_stop(self):
        self.config["model_input_characters"] = 16000
        for number in range(8):
            self.state["candidates"][str(number)] = {"title": str(number), "summary": "x" * 3000, "reads": []}
        pages = self.runner.decision_pages({}, self.state["candidates"])
        self.assertGreater(len(pages), 1)
        self.assertEqual({key for page in pages for key in page["candidates"]}, set(self.state["candidates"]))
        self.cover()
        self.runner.context = Mock(return_value={})
        def model(stage, payload, images=None):
            if stage == "plan":
                last = payload["decision_page"]["number"] == payload["decision_page"]["total"]
                return {"searches": [], "reads": [], "stop": not last, "completed_sources": [] if last else ["papers", "web"], "stop_reason": "last page has pending evidence"}
            self.assertNotIn("state", payload)
            return {"overview": "pending", "items": []}
        self.runner.model = model
        self.runner.research()
        self.assertEqual(self.state["research_status"], "partial")
        self.assertEqual(self.state["source_completion"], {})

    def test_oversized_model_call_fails_before_transport(self):
        self.config.update(codex="/fake/codex", model="gpt-5.4", model_call_timeout_seconds=2)
        self.runner.call = Mock()
        with self.assertRaisesRegex(digest.CallError, "no model call attempted"):
            self.runner.model("plan", {"body": "x" * 1100000})
        self.runner.call.assert_not_called()

    def test_complete_body_segments_are_read_and_merged_without_truncation(self):
        key, candidate = self.candidate()
        body = self.runner.work / "large.md"
        content = "Methods\n" + "Evidence中" * 30000 + "\nConclusions end marker"
        body.write_text(content, encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "url": candidate["url"], "images": []}]
        assessment = {"candidate_id": key, "curated": False, "read_level": "key_body", "evidence": [{"path": str(body)}], "figures_required": False}
        payloads = []
        def model(stage, payload, images=None):
            payloads.append(payload)
            return {"overview": "actual supplied segment", "items": [assessment]}
        self.runner.model = model
        result = self.runner.body_assessment(key, body, candidate["url"], "Read methods", {}, "", [])
        individual = [payload for payload in payloads if payload["mode"] == "individual_body_read"]
        self.assertGreater(len(individual), 1)
        self.assertEqual("".join(payload["bodies"][0]["content"] for payload in individual), content)
        self.assertEqual(payloads[-1]["mode"], "merge_reading_segments")
        self.assertEqual(payloads[-1]["complete_source_characters"], len(content))
        self.assertEqual(result["items"], [assessment])

    def test_reported_same_version_filtered_but_new_and_bare_versions_remain(self):
        _, prior = self.candidate()
        self.previous_day(prior, {"read_level": "key_body", "curated": True}, {"status": "added"})
        _, same = self.candidate()
        self.runner.apply_history(same)
        self.assertEqual(same["history_status"], "already_reported")
        _, newer = self.candidate("2501.11561v3")
        self.runner.apply_history(newer)
        self.assertEqual(newer["history_status"], "new_version")
        self.assertEqual(newer["previous_version"], "2501.11561v1")
        _, bare = self.candidate("2501.11561")
        self.runner.apply_history(bare)
        self.assertEqual(bare["history_status"], "verify_latest_version")

    def test_old_pending_ingest_is_continuation_with_saved_body(self):
        _, prior = self.candidate()
        body = self.runner.work / "previous.md"
        body.write_text("previous verified methods", encoding="utf-8")
        prior["reads"] = [{"path": str(body), "images": []}]
        self.previous_day(prior, {"read_level": "key_body", "curated": True}, {"status": "failed"})
        _, current = self.candidate()
        self.runner.apply_history(current)
        self.assertEqual(current["history_status"], "continuation")
        self.assertEqual(current["reads"][0]["path"], str(body))
        self.assertEqual(current["previous_report"], "/reports/2026-10-07.md")

    def test_failed_report_preserves_unevaluated_facts_and_source_completion(self):
        self.cover()
        self.candidate()
        self.state["research_status"] = "failed"
        rendered = self.runner.render()
        self.assertIn("查询维度已触及 12/12；研究完成：未完成", rendered)
        self.assertIn("未完成篇级评估 1", rendered)
        self.assertIn("尚未完成评估", rendered)
        self.assertNotIn("本次没有满足该层级", rendered)

    def test_report_keeps_item_history_evidence_and_receipt_trace_without_mutation(self):
        self.cover()
        first_key, first = self.candidate("2501.11561v2")
        second_key, second = self.candidate("2501.11561v1")
        first.update(title="First paper", url="https://example.org/wrapper-a", original_url="https://arxiv.org/pdf/2501.11561v2", previous_report="/reports/prior-day.md", previous_version="2501.11561v1", history_status="new_version")
        first["reads"] = [{"url": first["original_url"], "path": "/library/v2/paper.md", "assessment": {"read_level": "key_body"}}]
        second.update(title="Second paper", url="https://example.org/wrapper-b", original_url="https://arxiv.org/pdf/2501.11561v1")
        second["reads"] = [{"url": second["original_url"], "path": "/evidence/failed.md"}]
        common = {"topics": ["R3"], "authors": ["Author"], "published_at": "2026-10-01", "source_type": "paper", "read_level": "key_body", "explanation": "Mechanism and controlled experiment", "relevance": "Teacher and student conditions", "conditions": "v2更新日期；首发日期未核实", "quality_reason": "Verified methods"}
        items = [{**common, "candidate_id": key, "focus": focused, "curated": focused, "change_summary": "Verified v2 difference" if focused else "", "evidence": [{"path": f"/evidence/{key}.md", "url": candidate["original_url"] if focused else candidate["url"], "location": "Methods and Table 2"}]} for key, candidate, focused in ((first_key, first, True), (second_key, second, False))]
        self.state.update(analysis={"overview": "Research overview", "items": items}, research_status="completed", source_completion={"papers": True, "web": False}, stop_reason="Diminishing useful findings")
        self.state["ingest"] = {first_key: {"status": "version_added", "id": "uuid-versioned", "version": first["version"], "readable_path": "/library/v2/paper.md", "assessment_path": "/library/v2/assessment.json", "native": {"opaque": "RAW_RECEIPT_ONLY_IN_STATE"}}, second_key: {"status": "failed", "reason": "Readable body unavailable"}}
        before = json.loads(json.dumps(self.state))
        rendered = self.runner.render()
        self.assertEqual(self.state, before)
        positions = [rendered.index(text) for text in ("Research overview", "## 重点材料", "### [First paper]", "## 其他候选", "### [Second paper]", "## 覆盖与停止依据", "## 故障", "## 运行证据")]
        self.assertEqual(positions, sorted(positions))
        first_section = rendered[positions[2]:positions[3]]
        self.assertIn(first["previous_report"], first_section)
        self.assertIn("Verified v2 difference", first_section)
        self.assertIn(f"[First paper]({first['original_url']})", first_section)
        self.assertIn(first["url"], first_section)
        self.assertIn(f"[Second paper]({second['url']})", rendered)
        self.assertNotIn(f"[Second paper]({second['original_url']})", rendered)
        for item in items:
            for field in ("explanation", "relevance", "conditions", "quality_reason"):
                self.assertIn(item[field], rendered)
            for value in item["evidence"][0].values():
                self.assertIn(value, rendered)
        for field in ("id", "version", "readable_path", "assessment_path"):
            self.assertIn(self.state["ingest"][first_key][field], first_section)
        self.assertIn("Readable body unavailable", rendered)
        self.assertIn(str(self.runner.path), rendered)
        self.assertNotIn("RAW_RECEIPT_ONLY_IN_STATE", rendered)
        self.assertNotIn("发表日期", rendered)
        first["reads"][0].pop("assessment")
        self.assertIn(f"[First paper]({first['url']})", self.runner.render())

    def test_report_missing_selected_receipt_remains_pending(self):
        key, _ = self.candidate()
        self.state["analysis"] = {"overview": "Preview", "items": [{"candidate_id": key, "focus": True, "curated": True, "topics": ["R1"], "authors": [], "published_at": "", "source_type": "paper", "read_level": "key_body", "explanation": "Body judgment", "relevance": "Specific connection", "conditions": "Unverified figures remain limited", "quality_reason": "Body only", "evidence": []}]}
        rendered = self.runner.render()
        self.assertIn("尚无成功收录回执", rendered)
        self.assertNotIn("新增入库", rendered)
        self.assertEqual(self.state["ingest"], {})

    def test_sent_partial_notification_gets_exactly_one_completion_update(self):
        self.state["report_path"] = "/reports/day.md"
        self.runner.call = Mock(side_effect=[json.dumps({"ok": True, "data": {"message_id": "om_partial", "chat_id": "oc_1"}}), json.dumps({"ok": True, "data": {"message_id": "om_complete", "chat_id": "oc_1"}})])
        self.runner.notify()
        self.state.update(research_status="completed", errors=[])
        self.runner.notify()
        self.runner.notify()
        self.assertEqual(self.runner.call.call_count, 2)
        self.assertEqual(self.state["notification_history"][0]["message_id"], "om_partial")
        self.assertEqual(self.state["message_id"], "om_complete")
        self.assertIn("research-digest-2026-10-08-complete", self.runner.call.call_args.args[0])

    def test_unknown_partial_receipt_is_reconciled_before_completion_update(self):
        self.state.update(report_path="/reports/day.md", research_status="completed", notification_status="unknown", notification_key="research-digest-2026-10-08", notification_text="Daily Research 部分完成", notification_started_at="2026-10-08T01:00:00Z", chat_id="oc_1")
        self.runner.call = Mock(side_effect=[json.dumps({"ok": True, "data": {"items": [{"message_id": "om_partial", "body": {"content": '{"text":"Daily Research 部分完成"}'}}], "has_more": False}}), json.dumps({"ok": True, "data": {"message_id": "om_complete", "chat_id": "oc_1"}})])
        self.runner.notify()
        self.assertEqual(self.runner.call.call_count, 2)
        self.assertEqual(self.state["notification_history"][0]["message_id"], "om_partial")
        self.assertEqual(self.state["message_id"], "om_complete")

    def test_today_resumed_report_becomes_tomorrow_history(self):
        key, candidate = self.candidate()
        self.state.update(report_status="written", report_path="/reports/today.md", analysis={"overview": "completed after resume", "items": [{"candidate_id": key, "read_level": "key_body", "curated": True}]}, research_status="completed", status="completed", ingest={key: {"status": "added"}})
        self.runner.save()
        tomorrow = digest.Runner(self.config, digest.initial_state(self.config, "2026-10-09"))
        current = dict(candidate)
        tomorrow.apply_history(current)
        self.assertEqual(current["history_status"], "already_reported")
        self.assertEqual(current["previous_report"], "/reports/today.md")

    def test_verified_original_aliases_merge_without_title_matching(self):
        key, candidate = self.candidate("2501.11561v3")
        wrapper = {**candidate, "url": "https://exa.ai/library/publication/wrapper", "arxiv_id": "2501.11561"}
        unrelated = {**candidate, "identity": "doi:10.1234/different", "version": "", "doi": "10.1234/different", "arxiv_id": "", "url": "https://doi.org/10.1234/different"}
        self.state["candidates"].update(wrapper=wrapper, unrelated=unrelated)
        body = self.runner.work / "methods.md"
        body.write_text("Methods and experiments", encoding="utf-8")
        items = []
        for candidate_id, row in self.state["candidates"].items():
            row["reads"] = [{"path": str(body), "images": []}]
            item = {"candidate_id": candidate_id, "read_level": "key_body", "curated": False, "focus": False, "figures_required": False, "evidence": [{"path": str(body)}]}
            row["assessment"] = item
            items.append(item)
        self.cover()
        self.runner.context = Mock(return_value={})
        self.runner.model = Mock(side_effect=[{"searches": [], "reads": [], "stop": True, "completed_sources": ["papers", "web"], "stop_reason": "verified originals"}, {"overview": "two independent identities", "items": items}])
        self.runner.research()
        self.assertEqual(len(self.state["analysis"]["items"]), 2)
        self.assertEqual({item["candidate_id"] for item in self.state["analysis"]["items"]}, {key, "unrelated"})

    def test_wrapper_pdf_read_verifies_original_arxiv_identity_and_version(self):
        import io
        key, candidate = self.candidate("")
        candidate.update(url="https://exa.ai/library/publication/wrapper", identity="url:https://exa.ai/library/publication/wrapper", arxiv_id="")
        page = Mock(number=0)
        page.get_text.return_value = "arXiv:2501.11561v3 Methods and experiments"
        document = MagicMock()
        document.__enter__.return_value = document
        document.__iter__.return_value = iter([page])
        fake_fitz = Mock(open=Mock(return_value=document))
        self.runner.lookup = Mock(return_value=None)
        self.runner.model = lambda stage, payload, images=None: {"items": [{"candidate_id": key, "curated": False, "read_level": "key_body", "evidence": [{"path": candidate["reads"][-1]["path"]}], "figures_required": False}]}
        with patch.dict("sys.modules", {"fitz": fake_fitz}), patch.object(digest, "urlopen", return_value=io.BytesIO(b"fixture-pdf")):
            self.runner.read({"candidate_id": key, "url": "https://arxiv.org/pdf/2501.11561", "pages": [], "reason": "Verify original"})
        self.assertEqual(digest.identity(candidate), ("arxiv:2501.11561", "2501.11561v3"))
        self.assertEqual(candidate["arxiv_id"], "2501.11561")

    def test_bare_pdf_body_then_same_bare_url_figures_pins_verified_version(self):
        import io
        key, candidate = self.candidate("2501.11561")
        url = "https://arxiv.org/pdf/2501.11561"
        page = Mock(number=0)
        page.get_text.return_value = "arXiv:2501.11561v3 Methods and experiments"
        page.get_pixmap.return_value.save.side_effect = lambda path: Path(path).write_bytes(b"fixture-image")
        document = MagicMock()
        document.__enter__.return_value = document
        document.__iter__.side_effect = lambda: iter([page])
        document.__len__.return_value = 1
        document.__getitem__.return_value = page
        fake_fitz = Mock(open=Mock(return_value=document))
        self.runner.lookup = Mock(return_value=None)
        def assessment(stage, payload, images=None):
            return {"items": [{"candidate_id": key, "curated": False, "read_level": "body_and_figures" if images else "key_body", "evidence": [{"path": candidate["reads"][-1]["path"]}], "figures_required": bool(images)}]}
        self.runner.model = assessment
        with patch.dict("sys.modules", {"fitz": fake_fitz}), patch.object(digest, "urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(b"fixture-pdf")) as fetch:
            self.runner.read({"candidate_id": key, "url": url, "pages": [], "reason": "Read body"})
            self.assertEqual(candidate["version"], "2501.11561v3")
            self.runner.read({"candidate_id": key, "url": url, "pages": [1], "reason": "Read influential figure"})
            self.assertEqual(fetch.call_args.args[0].full_url, "https://arxiv.org/pdf/2501.11561v3")
            self.assertTrue(candidate["reads"][-1]["images"])
            self.assertTrue(all(action["status"] == "success" for action in self.state["actions"].values()))
            with self.assertRaises(ValueError):
                self.runner.read({"candidate_id": key, "url": "https://arxiv.org/pdf/2501.11561v1", "pages": [1], "reason": "Wrong version"})





    def test_segment_assessments_do_not_write_into_shared_body_directory(self):
        key, candidate = self.candidate()
        folder = self.library_record()
        body = folder / "paper.md"
        sentinel = folder / "segment-1-assessment.json"
        sentinel.write_text("previous owner's assessment", encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "images": []}]
        item = {"candidate_id": key, "curated": False, "read_level": "key_body", "evidence": [{"path": str(body)}]}
        self.runner.model = Mock(return_value={"overview": "", "items": [item]})
        self.runner.body_assessment(key, body, candidate["url"], "Methods", {}, "", [])
        self.assertEqual(sentinel.read_text(), "previous owner's assessment")
        records = list(self.runner.evidence.glob("reading-*/segment-1-assessment.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(digest.read_json(records[0])["source_path"], str(body))

    def test_pending_selected_ingest_carried_without_search_hit_or_new_recommendation(self):
        key, prior = self.candidate()
        body = self.runner.work / "previous-curated.md"
        body.write_text("actually read methods", encoding="utf-8")
        prior["reads"] = [{"path": str(body), "images": []}]
        item = {"candidate_id": key, "curated": True, "focus": True, "read_level": "key_body", "figures_required": False, "quality_reason": "Useful", "curation_criteria": {"specific_connection": True, "key_body_checked": True, "reusable_value": True, "verifiable_identity": True}, "evidence": [{"path": str(body)}], "change_summary": ""}
        self.previous_day(prior, item, {"status": "failed"})
        self.state["candidates"] = {}
        self.runner.context = Mock(return_value={})
        plan = {"searches": [], "reads": [], "stop": True, "completed_sources": [], "stop_reason": "No new material"}
        self.runner.model = Mock(side_effect=[plan, {"overview": "", "items": []}])
        self.runner.research()
        self.assertIn(key, self.state["candidates"])
        self.assertTrue(self.state["candidates"][key]["pending_ingest"])
        self.assertEqual(len(self.state["analysis"]["items"]), 1)
        self.assertEqual(self.state["analysis"]["items"][0]["candidate_id"], key)
        self.assertTrue(self.state["analysis"]["items"][0]["curated"])
        self.assertFalse(self.state["analysis"]["items"][0]["focus"])
        self.assertEqual(self.state["candidates"][key]["previous_report"], "/reports/2026-10-07.md")

    def test_prior_failed_read_automatically_retries_without_search_hit(self):
        key, prior = self.candidate()
        self.previous_day(prior, None)
        path = digest.state_file(self.config, "2026-10-07")
        saved = digest.read_json(path)
        url = "https://arxiv.org/pdf/2501.11561v1"
        saved["actions"]["read:prior-key:" + url + ":[2]"] = {"status": "failed", "error": "timeout", "channels": ["papers"]}
        digest.write_json(path, saved)
        self.state["candidates"] = {}
        self.runner.context = Mock(return_value={})
        plan = {"searches": [], "reads": [], "stop": True, "completed_sources": [], "stop_reason": "No new material"}
        self.runner.model = Mock(side_effect=[plan, plan, {"overview": "", "items": []}])
        def read(action):
            self.assertEqual(action["candidate_id"], key)
            self.assertEqual(action["url"], url)
            self.assertEqual(action["pages"], [2])
            self.state["candidates"][key].pop("pending_reads")
            self.state["actions"]["read:carried"] = {"status": "success", "candidate_id": key}
        self.runner.read_articles = Mock(side_effect=lambda actions: read(actions[0]))
        self.runner.research()
        self.runner.read_articles.assert_called_once()
        self.assertEqual(self.state["candidates"][key]["history_status"], "continuation")

    def test_weak_unassessed_history_not_forced_into_daily_read_queue(self):
        _, prior = self.candidate()
        self.previous_day(prior, None)
        self.state["candidates"] = {}
        self.runner.carry_pending()
        self.assertEqual(self.state["candidates"], {})

    def test_synthesis_cannot_upgrade_summary_body_assessment(self):
        key, candidate = self.candidate()
        body = self.runner.work / "read-but-inadequate.md"
        body.write_text("abstract only", encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "images": []}]
        candidate["assessment"] = {"candidate_id": key, "read_level": "search_summary", "curated": False}
        plan = {"searches": [], "reads": [], "stop": False, "completed_sources": [], "stop_reason": "incomplete"}
        item = {"candidate_id": key, "read_level": "key_body", "curated": False, "evidence": [{"path": str(body)}]}
        self.runner.context = Mock(return_value={})
        self.runner.model = Mock(side_effect=[plan, {"overview": "", "items": [item]}])
        with self.assertRaisesRegex(ValueError, "exceeds its actual body assessment"):
            self.runner.research()

    def test_synthesis_cannot_invent_delta_or_curated_decision(self):
        key, candidate = self.candidate()
        body = self.runner.work / "checked.md"
        body.write_text("methods", encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "images": []}]
        candidate["assessment"] = {"candidate_id": key, "read_level": "key_body", "curated": False, "change_summary": "Actual paragraph changed"}
        plan = {"searches": [], "reads": [], "stop": False, "completed_sources": [], "stop_reason": "incomplete"}
        item = {"candidate_id": key, "read_level": "key_body", "curated": False, "evidence": [{"path": str(body)}], "change_summary": "Unsupported changed scores"}
        self.runner.context = Mock(return_value={})
        self.runner.model = Mock(side_effect=[plan, {"overview": "", "items": [item]}])
        self.runner.research()
        self.assertEqual(self.state["analysis"]["items"][0]["change_summary"], "Actual paragraph changed")
        item["curated"] = True
        self.runner.model = Mock(side_effect=[plan, {"overview": "", "items": [item]}])
        with self.assertRaisesRegex(ValueError, "curation must be supported"):
            self.runner.research()

    def test_segment_merge_cannot_switch_to_another_known_candidate(self):
        key, candidate = self.candidate()
        other, second = self.candidate("2502.12345v1")
        body = self.runner.work / "multi.md"
        body.write_text("methods " * 16000, encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "images": []}]
        second["reads"] = [{"path": str(body), "images": []}]
        def model(stage, payload, images=None):
            chosen = other if payload["mode"] == "merge_reading_segments" else key
            return {"overview": "", "items": [{"candidate_id": chosen, "curated": False, "read_level": "key_body", "evidence": [{"path": str(body)}]}]}
        self.runner.model = model
        with self.assertRaisesRegex(ValueError, "exactly its supplied candidate"):
            self.runner.body_assessment(key, body, candidate["url"], "methods", {}, "", [])

    def test_declared_read_survives_interrupt_before_execution(self):
        key, candidate = self.candidate()
        request = {"candidate_id": key, "url": candidate["url"], "pages": [], "reason": "Read methods"}
        plan = {"searches": [], "reads": [request], "stop": False, "completed_sources": [], "stop_reason": "read"}
        self.runner.context = Mock(return_value={})
        self.runner.model = Mock(return_value=plan)
        self.runner.read_articles = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.runner.research()
        saved = digest.read_json(digest.state_file(self.config, self.state["date"]))
        self.assertEqual(saved["candidates"][key]["pending_reads"], [request])


    def test_verified_web_delta_survives_partial_resume_and_final_doi_lookup(self):
        candidate = {"url": "https://example.org/method", "title": "Method", "version": "", "doi": "10.123/x", "sources": [], "channels": ["web"], "topics": ["R1"], "reads": [], "published_at": "2026-10-07"}
        candidate["identity"] = digest.identity(candidate)[0]
        old_body = self.runner.work / "old.md"
        old_body.write_text("old method", encoding="utf-8")
        candidate["reads"] = [{"path": str(old_body), "images": []}]
        self.previous_day(candidate, {"read_level": "key_body", "curated": False})
        key = candidate["identity"] + "@"
        new_body = self.runner.work / "new.md"
        new_body.write_text("new checked method", encoding="utf-8")
        assessment = {"candidate_id": key, "curated": False, "read_level": "key_body", "doi": "10.123/x", "change_summary": "Verified added method", "evidence": [{"path": str(new_body)}]}
        current = {**candidate, "published_at": "2026-10-08", "history_status": "verified_update", "assessment": assessment, "reads": [{"path": str(new_body), "images": [], "assessment": assessment}]}
        self.state["candidates"] = {key: current}
        self.runner.context = Mock(return_value={})
        plan = {"searches": [], "reads": [], "stop": False, "completed_sources": [], "stop_reason": "other source pending"}
        self.runner.model = Mock(side_effect=[plan, {"overview": "", "items": [{**assessment, "change_summary": "fabricated score"}]}])
        self.runner.research()
        self.assertEqual(current["history_status"], "verified_update")
        self.assertEqual(self.state["analysis"]["items"][0]["change_summary"], "Verified added method")


    def test_multiple_declared_reads_survive_interruption_as_a_queue(self):
        key, candidate = self.candidate()
        requests = [{"candidate_id": key, "url": candidate["url"], "pages": pages, "reason": "Read scope"} for pages in ([], [2])]
        plan = {"searches": [], "reads": requests, "stop": False, "completed_sources": [], "stop_reason": "read"}
        self.runner.context = Mock(return_value={})
        self.runner.model = Mock(return_value=plan)
        self.runner.read_articles = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.runner.research()
        saved = digest.read_json(digest.state_file(self.config, self.state["date"]))
        self.assertEqual(saved["candidates"][key]["pending_reads"], requests)


    def test_reported_version_read_suppression_discharges_declared_queue(self):
        key, candidate = self.candidate()
        request = {"candidate_id": key, "url": candidate["url"], "pages": [], "reason": "Repeated material"}
        candidate.update(history_status="already_reported", pending_reads=[request], pending_read=request)
        self.runner.call = Mock()
        self.runner.read(request)
        self.assertEqual(candidate["pending_reads"], [])
        self.assertNotIn("pending_read", candidate)
        self.runner.call.assert_not_called()


    def test_reported_summary_ignores_only_current_read_intent(self):
        _, prior = self.candidate()
        self.previous_day(prior, {"read_level": "search_summary", "curated": False})
        key, current = self.candidate()
        request = {"candidate_id": key, "url": current["url"], "pages": [], "reason": "Current newly declared intent"}
        current.update(pending_read=request, pending_reads=[request])
        self.runner.apply_history(current)
        self.assertEqual(current["history_status"], "already_reported")
        self.runner.call = Mock()
        self.runner.read(request)
        self.runner.call.assert_not_called()
        self.assertEqual(current["pending_reads"], [])

    def test_unreported_weak_hit_is_not_automatically_a_continuation(self):
        _, prior = self.candidate()
        self.previous_day(prior, None)
        _, current = self.candidate()
        self.runner.apply_history(current)
        self.assertNotIn("history_status", current)
        self.state["candidates"] = {}
        self.runner.carry_pending()
        self.assertEqual(self.state["candidates"], {})

    def test_only_explicit_historical_work_continues(self):
        _, prior = self.candidate()
        request = {"url": prior["url"], "pages": [2], "reason": "Historical intent"}
        for kind in ("request", "failed", "figures", "ingest"):
            with self.subTest(kind=kind):
                historical = {**prior, "reads": []}
                assessment = {"read_level": "key_body", "curated": kind == "ingest", "figures_required": kind == "figures"}
                actions = {}
                if kind == "request":
                    historical["pending_reads"] = [request]
                if kind == "failed":
                    actions["read:prior-key:" + prior["url"] + ":[2]"] = {"status": "failed", "request": request}
                row = {"candidate_id": "prior-key", "candidate": historical, "assessment": assessment, "actions": actions, "reported": True, "report": "/reports/prior.md", "ingest": {"status": "failed"} if kind == "ingest" else {}}
                self.runner.history = Mock(return_value=[row])
                _, current = self.candidate()
                self.runner.apply_history(current)
                self.assertEqual(current["history_status"], "continuation")

    def test_bare_arxiv_verifies_before_old_version_suppression(self):
        import io
        _, prior = self.candidate()
        self.previous_day(prior, {"read_level": "key_body", "curated": False})
        for version in ("2501.11561v1", "2501.11561v3"):
            with self.subTest(version=version):
                self.runner = digest.Runner(self.config, self.state)
                key, candidate = self.candidate("2501.11561")
                self.runner.apply_history(candidate)
                self.assertEqual(candidate["history_status"], "verify_latest_version")
                request = {"candidate_id": key, "url": "https://arxiv.org/pdf/2501.11561", "pages": [], "reason": "Verify latest"}
                candidate["pending_reads"] = [request]
                self.state["actions"] = {}
                page = Mock(number=0)
                page.get_text.return_value = "arXiv:" + version + " Methods and experiments"
                document = MagicMock()
                document.__enter__.return_value = document
                document.__iter__.return_value = iter([page])
                self.runner.lookup = Mock(return_value=None)
                self.runner.model = Mock(side_effect=lambda *args, **kwargs: {"items": [{"candidate_id": key, "curated": False, "read_level": "key_body", "figures_required": False, "evidence": [{"path": candidate["reads"][-1]["path"]}]}]})
                with patch.dict("sys.modules", {"fitz": Mock(open=Mock(return_value=document))}), patch.object(digest, "urlopen", return_value=io.BytesIO(b"fixture-pdf")):
                    self.runner.read(request)
                self.assertEqual(candidate["version"], version)
                if version.endswith("v1"):
                    self.runner.model.assert_not_called()
                    self.assertEqual(candidate["history_status"], "already_reported")
                else:
                    self.runner.model.assert_called_once()
                    self.assertEqual(candidate["history_status"], "new_version")
                self.assertEqual(candidate["pending_reads"], [])
                self.assertNotIn("pending_read", candidate)

    def test_unchanged_web_body_discharges_new_queue(self):
        body = self.runner.work / "prior-web.md"
        body.write_text("Original technical evidence", encoding="utf-8")
        prior = {"identity": "url:https://example.org/method", "url": "https://example.org/method", "version": "", "published_at": "2026-10-07", "sources": [], "reads": [{"path": str(body), "images": []}], "channels": ["web"]}
        self.previous_day(prior, {"read_level": "key_body", "curated": False})
        key = prior["identity"] + "@"
        current = {**prior, "reads": [], "published_at": "2026-10-08"}
        self.state["candidates"] = {key: current}
        self.runner.apply_history(current)
        request = {"candidate_id": key, "url": current["url"], "pages": [], "reason": "Verify hinted update"}
        current["pending_reads"] = [request]
        self.runner.lookup = Mock(return_value=None)
        self.runner.call = Mock(return_value=json.dumps({"ok": True, "content": body.read_text()}))
        self.runner.model = Mock()
        self.runner.read(request)
        self.runner.model.assert_not_called()
        self.assertEqual(current["history_status"], "already_reported")
        self.assertEqual(current["pending_reads"], [])
        self.assertNotIn("pending_read", current)

    def test_web_date_hint_does_not_cancel_historical_necessary_figures(self):
        prior = {"identity": "url:https://example.org/method", "url": "https://example.org/method", "version": "", "published_at": "2026-10-07", "sources": [], "reads": []}
        self.previous_day(prior, {"read_level": "key_body", "figures_required": True, "curated": False})
        current = {**prior, "published_at": "2026-10-08"}
        self.runner.apply_history(current)
        self.assertEqual(current["history_status"], "continuation")

    def test_individual_and_merge_keep_documents_notes_and_delta_without_catalog(self):
        key, candidate = self.candidate("2501.11561v3")
        content = "Current methods and experiments\n" * 4500
        old_content = "Prior version evidence\n" * 4500
        body = self.runner.work / "current.md"
        old_body = self.runner.work / "prior.md"
        body.write_text(content, encoding="utf-8")
        old_body.write_text(old_content, encoding="utf-8")
        candidate.update(history_status="new_version", previous_body_path=str(old_body), reads=[{"path": str(body), "images": []}])
        context = {"current-status": "Complete current research doc 中", "research-map": "Complete map", "library_metadata": [{"id": "library-id", "title": "Other paper"}], "shared_refs": [{"id": "library-id"}]}
        digest.write_json(self.runner.work / "research-context.json", context)
        notes = {"path": "/prior/notes.md", "content": "Manual version-qualified notes", "canonical_version": "2501.11561v1", "adopted_version": "2501.11561v3", "scope": "v1 conclusions require v3 rechecking"}
        payloads = []
        assessment = {"candidate_id": key, "curated": False, "read_level": "key_body", "figures_required": False, "evidence": [{"path": str(body)}]}
        self.runner.model = lambda stage, payload, images=None: payloads.append(payload) or {"items": [assessment]}
        self.runner.body_assessment(key, body, candidate["url"], "Inspect delta", notes, "Verified actual UUID", [])
        for payload in payloads:
            self.assertEqual(payload["research_context"], {"current-status": context["current-status"], "research-map": context["research-map"]})
            self.assertEqual(payload["candidates"][key]["version"], "2501.11561v3")
            self.assertEqual(payload["existing_library_notes"]["canonical_version"], "2501.11561v1")
            self.assertEqual(payload["verified_library_identity"], "Verified actual UUID")
            self.assertLess(len(json.dumps(payload, ensure_ascii=False)), self.runner.prompt_limit() - 3000)
        individuals = [payload for payload in payloads if payload["mode"] == "individual_body_read"]
        self.assertEqual("".join(payload["bodies"][0]["content"] for payload in individuals), content)
        self.assertEqual("".join(payload["previous_body_segment"]["content"] for payload in individuals), old_content)
        self.assertEqual(payloads[-1]["existing_library_notes"], notes)
        planning = self.runner.decision_pages({"research_context": context}, self.state["candidates"])[0]
        self.assertIn("library_metadata", planning["research_context"])
        self.assertIn("shared_refs", planning["research_context"])
        self.assertEqual(digest.read_json(self.runner.work / "research-context.json"), context)


    def test_bare_arxiv_notes_are_qualified_by_resolved_actual_version(self):
        import io
        key, candidate = self.candidate("2501.11561")
        self.library_record("2501.11561v1")
        self.runner.call = Mock(return_value="Verified existing UUID")
        page = Mock(number=0)
        page.get_text.return_value = "arXiv:2501.11561v3 Methods and experiments"
        document = MagicMock()
        document.__enter__.return_value = document
        document.__iter__.return_value = iter([page])
        supplied = []
        def model(stage, payload, images=None):
            supplied.append(payload)
            return {"items": [{"candidate_id": key, "curated": False, "read_level": "key_body", "figures_required": False, "evidence": [{"path": candidate["reads"][-1]["path"]}]}]}
        self.runner.model = model
        with patch.dict("sys.modules", {"fitz": Mock(open=Mock(return_value=document))}), patch.object(digest, "urlopen", return_value=io.BytesIO(b"fixture-pdf")):
            self.runner.read({"candidate_id": key, "url": "https://arxiv.org/pdf/2501.11561", "pages": [], "reason": "Verify latest"})
        self.assertEqual(candidate["version"], "2501.11561v3")
        self.assertEqual(supplied[0]["existing_library_notes"]["adopted_version"], "2501.11561v3")
        self.assertEqual(supplied[0]["existing_library_notes"]["canonical_version"], "2501.11561v1")
        self.assertEqual(supplied[0]["existing_library_notes"]["content"], "Manual notes")
        self.assertIn("version qualifications", supplied[0]["existing_library_notes"]["scope"])

    def test_previous_body_ranges_stay_valid_when_current_version_is_longer(self):
        key, candidate = self.candidate("2501.11561v3")
        body = self.runner.work / "long-current.md"
        old_body = self.runner.work / "short-prior.md"
        content = "Current technical evidence " * 6000
        old_content = "Old method"
        body.write_text(content, encoding="utf-8")
        old_body.write_text(old_content, encoding="utf-8")
        candidate.update(history_status="new_version", previous_body_path=str(old_body), reads=[{"path": str(body), "images": []}])
        payloads = []
        assessment = {"candidate_id": key, "curated": False, "read_level": "key_body", "evidence": [{"path": str(body)}]}
        self.runner.model = lambda stage, payload, images=None: payloads.append(payload) or {"items": [assessment]}
        self.runner.body_assessment(key, body, candidate["url"], "Compare versions", {}, "", [])
        individual = [payload for payload in payloads if payload["mode"] == "individual_body_read"]
        self.assertGreater(len(individual), 1)
        self.assertEqual("".join(payload["bodies"][0]["content"] for payload in individual), content)
        self.assertEqual("".join(payload["previous_body_segment"]["content"] for payload in individual), old_content)
        for payload in individual:
            start, end = payload["previous_body_segment"]["character_range"]
            self.assertLessEqual(0, start)
            self.assertLessEqual(start, end)
            self.assertLessEqual(end, len(old_content))
            self.assertEqual(end - start, len(payload["previous_body_segment"]["content"]))


    def test_bare_body_repetition_reuses_completed_read_but_new_figure_pages_continue(self):
        import io
        key, candidate = self.candidate("2501.11561")
        self.runner.lookup = Mock(return_value=None)
        page = Mock(number=0)
        page.get_text.return_value = "arXiv:2501.11561v1 Actual methods and experiments"
        page.get_pixmap.return_value.save.side_effect = lambda path: Path(path).write_bytes(b"supplied fixture image")
        document = MagicMock()
        document.__enter__.return_value = document
        document.__iter__.side_effect = lambda: iter([page])
        document.__len__.return_value = 2
        document.__getitem__.return_value = page
        def model(stage, payload, images=None):
            return {"items": [{"candidate_id": key, "curated": False, "read_level": "body_and_figures" if images else "key_body", "figures_required": False, "evidence": [{"path": candidate["reads"][-1]["path"]}]}]}
        self.runner.model = Mock(side_effect=model)
        request = {"candidate_id": key, "url": "https://arxiv.org/pdf/2501.11561", "pages": [], "reason": "Read methods"}
        with patch.dict("sys.modules", {"fitz": Mock(open=Mock(return_value=document), Matrix=Mock())}), patch.object(digest, "urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(b"fixture-pdf")) as fetching:
            self.runner.read(request)
            original = next(iter(self.state["actions"]))
            self.runner.read(request)
            self.assertEqual(fetching.call_count, 1)
            self.assertEqual(self.runner.model.call_count, 1)
            canonical = "read:" + key + ":https://arxiv.org/pdf/2501.11561v1:[]"
            self.assertEqual(self.state["actions"][canonical]["reused_from_action"], original)
            self.assertEqual(self.state["actions"][original]["status"], "success")
            figure = {**request, "pages": [1], "reason": "Verify important figure"}
            self.runner.read(figure)
            self.assertEqual(fetching.call_count, 2)
            self.assertEqual(self.runner.model.call_count, 2)
            self.runner.read({**figure, "url": "https://arxiv.org/abs/2501.11561v1"})
            self.assertEqual(fetching.call_count, 2)
            self.assertEqual(self.runner.model.call_count, 2)
            self.runner.read({**figure, "pages": [2]})
            self.assertEqual(fetching.call_count, 3)
            self.assertEqual(self.runner.model.call_count, 3)

    def test_interrupted_download_without_assessment_cannot_be_reused(self):
        key, candidate = self.candidate()
        body = self.runner.work / "interrupted.md"
        body.write_text("Downloaded but not actually assessed", encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "url": candidate["url"], "version": candidate["version"], "images": []}]
        original = "read:" + key + ":" + candidate["url"] + ":[]"
        self.state["actions"][original] = {"status": "failed", "candidate_id": key}
        request = {"candidate_id": key, "url": "https://arxiv.org/pdf/2501.11561v1", "pages": [], "reason": "Finish interrupted reading"}
        self.assertFalse(self.runner.reuse_completed_read(key, request, "new-read"))
        self.assertNotIn("new-read", self.state["actions"])

    def test_other_actual_version_assessment_cannot_be_reused(self):
        key, candidate = self.candidate("2501.11561v3")
        body = self.runner.work / "old-assessed.md"
        body.write_text("Assessed v1 methods", encoding="utf-8")
        url = "https://arxiv.org/pdf/2501.11561v1"
        candidate["reads"] = [{"path": str(body), "url": url, "version": "2501.11561v1", "images": [], "assessment": {"candidate_id": key, "read_level": "key_body"}}]
        self.state["actions"]["read:" + key + ":" + url + ":[]"] = {"status": "success", "candidate_id": key}
        request = {"candidate_id": key, "url": candidate["url"], "pages": [], "reason": "Read actual v3"}
        self.assertFalse(self.runner.reuse_completed_read(key, request, "v3-read"))
        self.assertNotIn("v3-read", self.state["actions"])


    def test_curated_body_and_supplied_png_evidence_are_accepted(self):
        key, candidate = self.candidate()
        body = self.runner.work / "body.md"
        page = self.runner.work / "page-3.png"
        body.write_text("Actually supplied method evidence", encoding="utf-8")
        page.write_bytes(b"supplied page fixture")
        candidate["reads"] = [{"path": str(body), "images": [str(page)]}]
        item = {"candidate_id": key, "curated": True, "read_level": "body_and_figures", "figures_required": True, "curation_criteria": {"specific_connection": True, "key_body_checked": True, "reusable_value": True, "verifiable_identity": True}, "evidence": [{"path": str(body)}, {"path": str(page)}]}
        self.runner.validate_analysis({"items": [item]})

    def test_other_candidate_and_existing_but_unsupplied_png_evidence_are_rejected(self):
        key, candidate = self.candidate()
        _, other = self.candidate("2502.12345v1")
        body = self.runner.work / "own-body.md"
        supplied = self.runner.work / "page-3.png"
        foreign = self.runner.work / "other-page-3.png"
        unprovided = self.runner.work / "page-4.png"
        body.write_text("Own evidence", encoding="utf-8")
        for page in (supplied, foreign, unprovided):
            page.write_bytes(b"image fixture")
        candidate["reads"] = [{"path": str(body), "images": [str(supplied)]}]
        other["reads"] = [{"path": str(body), "images": [str(foreign)]}]
        for path in (foreign, unprovided):
            with self.subTest(path=str(path)):
                item = {"candidate_id": key, "curated": False, "read_level": "body_and_figures", "evidence": [{"path": str(path)}]}
                with self.assertRaisesRegex(ValueError, "outside this candidate"):
                    self.runner.validate_analysis({"items": [item]})

    def test_png_evidence_does_not_replace_curated_body_evidence(self):
        key, candidate = self.candidate()
        body = self.runner.work / "body.md"
        page = self.runner.work / "page-3.png"
        body.write_text("Actual body", encoding="utf-8")
        page.write_bytes(b"supplied page fixture")
        candidate["reads"] = [{"path": str(body), "images": [str(page)]}]
        item = {"candidate_id": key, "curated": True, "read_level": "body_and_figures", "figures_required": True, "curation_criteria": {"specific_connection": True, "key_body_checked": True, "reusable_value": True, "verifiable_identity": True}, "evidence": [{"path": str(page)}]}
        with self.assertRaisesRegex(ValueError, "cite its actually read body"):
            self.runner.validate_analysis({"items": [item]})


    def web_image_candidate(self):
        key, candidate = self.candidate("")
        candidate.update(identity="url:https://example.org/method", url="https://example.org/method", version="", arxiv_id="", reads=[])
        first = "https://example.org/image/pipeline.png"
        second = "https://example.org/image/benchmark.png"
        content = f"Methods and experiments\n![Pipeline]({first})\n![Benchmark]({second})"
        self.runner.lookup = Mock(return_value=None)
        self.runner.call = Mock(return_value=json.dumps({"ok": True, "url": candidate["url"], "content": content}))
        def analyze(stage, payload, images=None):
            read = candidate["reads"][-1]
            return {"items": [{"candidate_id": key, "curated": False, "read_level": "body_and_figures" if images else "key_body", "figures_required": bool(images), "evidence": [{"path": read["path"]}, *[{"path": path} for path in images or []]]}]}
        self.runner.model = Mock(side_effect=analyze)
        return key, candidate, first, second, content

    def test_body_success_does_not_skip_web_image_and_new_image_requests(self):
        import io
        key, candidate, first, second, content = self.web_image_candidate()
        body = self.runner.work / "old-body.md"
        body.write_text(content, encoding="utf-8")
        candidate["reads"] = [{"path": str(body), "url": candidate["url"], "images": []}]
        plain = {"candidate_id": key, "url": candidate["url"], "pages": [], "reason": "Already read body"}
        self.state["actions"][digest.read_token(key, candidate["url"], [])] = {"status": "success"}
        self.runner.read(plain)  # Legacy request has no image_urls.
        self.runner.call.assert_not_called()
        fake_fitz = Mock(Pixmap=Mock(return_value=Mock(width=128, height=64)))
        request = {**plain, "image_urls": [first], "reason": "Inspect pipeline"}
        with patch.dict("sys.modules", {"fitz": fake_fitz}), patch.object(digest, "urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(b"image-fixture")) as fetch:
            self.runner.read(request)
            self.runner.read(request)
            self.assertEqual(self.runner.model.call_count, 1)
            self.assertEqual(fetch.call_count, 1)
            self.runner.read({**request, "image_urls": [second]})
            self.assertEqual(self.runner.model.call_count, 2)
            self.assertEqual(fetch.call_count, 2)
        read = candidate["reads"][-1]
        self.assertEqual(read["image_sources"][0]["url"], second)
        self.assertTrue(Path(read["images"][0]).exists())
        self.assertEqual(self.runner.model.call_args.kwargs["images"], read["images"])
        self.assertEqual(set(self.runner.candidate_view(key, candidate)["available_image_urls"]), {first, second})
        self.assertIn(digest.read_token(key, candidate["url"], [], [first]), self.state["actions"])
        self.assertIn(digest.read_token(key, candidate["url"], [], [second]), self.state["actions"])
        self.assertEqual(self.state["actions"][digest.read_token(key, candidate["url"], [], [second])]["image_urls"], [second])

    def test_arxiv_successful_body_cannot_reuse_missing_web_image_scope(self):
        key, candidate = self.candidate()
        body = self.runner.work / "known-arxiv.md"
        body.write_text("Verified methods", encoding="utf-8")
        url = "https://arxiv.org/pdf/2501.11561v1"
        candidate["reads"] = [{"url": url, "path": str(body), "version": "2501.11561v1", "pages": [], "images": [], "assessment": {"read_level": "key_body"}}]
        self.state["actions"][digest.read_token(key, url, [])] = {"status": "success"}
        action = {"candidate_id": key, "url": url, "pages": [], "image_urls": ["https://example.org/image/pipeline.png"], "reason": "Need actual image"}
        self.assertFalse(self.runner.reuse_completed_read(key, action, "image-request"))
        self.assertNotIn("image-request", self.state["actions"])

    def test_image_download_and_decode_failure_remain_pending_without_claim(self):
        import io
        for kind in ("download", "decode"):
            with self.subTest(kind=kind):
                self.runner = digest.Runner(self.config, self.state)
                self.state["actions"] = {}
                key, candidate, first, _, _ = self.web_image_candidate()
                request = {"candidate_id": key, "url": candidate["url"], "pages": [], "image_urls": [first], "reason": "Read necessary image"}
                fake_fitz = Mock(Pixmap=Mock(side_effect=ValueError("invalid PNG")))
                fetcher = Mock(side_effect=OSError("network timeout")) if kind == "download" else Mock(side_effect=lambda *args, **kwargs: io.BytesIO(b"not-a-png"))
                with patch.dict("sys.modules", {"fitz": fake_fitz}), patch.object(digest, "urlopen", fetcher):
                    self.runner.read(request)
                self.runner.model.assert_not_called()
                self.assertEqual(candidate["reads"], [])
                self.assertEqual(candidate["pending_read"], request)
                action = self.state["actions"][digest.read_token(key, candidate["url"], [], [first])]
                self.assertEqual(action["status"], "failed")
                self.assertEqual(action["request"]["image_urls"], [first])

    def test_image_request_must_be_present_in_acquired_source(self):
        key, candidate, _, _, _ = self.web_image_candidate()
        request = {"candidate_id": key, "url": candidate["url"], "pages": [], "image_urls": ["https://example.org/image/invented.png"], "reason": "Unknown image"}
        with patch.dict("sys.modules", {"fitz": Mock()}), patch.object(digest, "urlopen") as fetch:
            self.runner.read(request)
        fetch.assert_not_called()
        self.runner.model.assert_not_called()
        self.assertEqual(next(iter(self.state["actions"].values()))["status"], "failed")

    def test_relative_source_images_and_request_identity(self):
        body = '![Pipeline](image/pipeline.png) <img src="/image/benchmark.png">'
        self.assertEqual(digest.source_image_urls(body, "https://example.org/project/"), ["https://example.org/image/benchmark.png", "https://example.org/project/image/pipeline.png"])
        first = "https://example.org/a.png"
        second = "https://example.org/b.png"
        self.assertEqual(digest.read_token("paper", "https://example.org/", [], [first, second]), digest.read_token("paper", "https://example.org/", [], [second, first, first]))
        self.assertNotEqual(digest.read_token("paper", "https://example.org/", [], [first]), digest.read_token("paper", "https://example.org/", [], []))

    def test_adopted_web_image_provenance_and_evidence_follow_shared_owner(self):
        key, candidate = self.candidate()
        folder = self.runner.evidence / "read-50"
        folder.mkdir()
        body = folder / "source.md"
        image = folder / "read-50-image-1.png"
        body.write_text("Canonical body", encoding="utf-8")
        image.write_bytes(b"actual supplied image fixture")
        source = {"url": "https://example.org/a.png", "path": str(image), "width": 128, "height": 64}
        candidate["reads"] = [{"path": str(body), "images": [str(image)], "image_urls": [source["url"]], "image_sources": [source]}]
        library = self.library_record()
        item = {"candidate_id": key, "evidence": [{"path": str(body)}, {"path": str(image)}]}
        self.runner.handoff_source(item, {"readable_path": str(library / "paper.md")})
        self.assertTrue(Path(item["evidence"][1]["path"]).exists())
        self.assertEqual(source["path"], item["evidence"][1]["path"])
        self.assertFalse(image.exists())
        self.assertEqual(digest.read_json(Path(source["path"]).parent / "web-images.json")[0]["url"], source["url"])


    def test_images_with_already_shared_body_are_handed_off_without_touching_notes(self):
        key, candidate = self.candidate()
        library = self.library_record()
        shared = library / "paper.md"
        folder = self.runner.evidence / "read-shared"
        folder.mkdir()
        image = folder / "read-shared-image-1.png"
        image.write_bytes(b"supplied image")
        source = {"url": "https://example.org/pipeline.png", "path": str(image), "source_base_url": "https://example.org/", "width": 10, "height": 10}
        candidate["reads"] = [{"path": str(shared), "images": [str(image)], "image_urls": [source["url"]], "image_sources": [source]}]
        item = {"candidate_id": key, "evidence": [{"path": str(shared)}, {"path": str(image)}]}
        receipt = {"id": "uuid-1", "version": "2501.11561v1", "readable_path": str(shared)}
        self.runner.handoff_source(item, receipt)
        self.runner.save_machine_assessment(item, receipt)
        provenance = shared.parent / "daily-research-digest" / self.state["run_id"]
        self.assertTrue(Path(item["evidence"][1]["path"]).is_relative_to(provenance))
        self.assertTrue(Path(item["evidence"][1]["path"]).exists())
        self.assertFalse(image.exists())
        self.assertEqual(source["path"], item["evidence"][1]["path"])
        self.assertEqual((library / "notes.md").read_text(), "Manual notes")
        self.assertEqual(shared.read_text(), "Canonical body")
        saved = digest.read_json(Path(receipt["assessment_path"]))
        self.assertEqual(saved["read_scopes"][0]["image_sources"][0]["path"], source["path"])

    def test_save_machine_assessment_writes_paper_dir_deep_read(self):
        from devtools.daily_research_report import DEEP_READ_SECTIONS
        key, candidate = self.candidate()
        library = Path(self.temp.name) / "library" / "Author-2026-DeepReadPaper"
        library.mkdir(parents=True)
        shared = library / "paper.md"
        shared.write_text("Canonical body", encoding="utf-8")
        (library / "notes.md").write_text("Manual notes", encoding="utf-8")
        candidate["version"] = "2611.35068v1"
        candidate["reads"] = [{"path": str(shared), "version": "2611.35068v1", "images": []}]
        candidate["deep_read"] = {
            "status": "completed",
            "run_id": self.state["run_id"],
            "version": "2611.35068v1",
            "body_path": str(shared),
            "sections": {field: f"Section {field}" for field, _ in DEEP_READ_SECTIONS},
        }
        item = {"candidate_id": key, "read_level": "key_body", "evidence": [{"path": str(shared)}], "explanation": "Good paper"}
        self.state["analysis"] = {"items": [item]}
        self.config["split_paper_reports"] = True
        receipt = {"id": "uuid-dr", "version": "2611.35068v1", "readable_path": str(shared)}
        self.runner.save_machine_assessment(item, receipt)
        deep_md = library / "deep-read.md"
        self.assertTrue(deep_md.is_file())
        self.assertEqual(receipt["deep_read_report_path"], str(deep_md.resolve()))
        self.assertIn("Section math", deep_md.read_text(encoding="utf-8"))
        self.assertIn("based_on_version: \"2611.35068v1\"", deep_md.read_text(encoding="utf-8"))
        self.assertEqual((library / "notes.md").read_text(encoding="utf-8"), "Manual notes")
        saved_json = digest.read_json(Path(receipt["assessment_path"]))
        self.assertEqual(saved_json["deep_read_report_path"], str(deep_md.resolve()))
        self.assertEqual(saved_json["deep_read"]["status"], "completed")


    def test_cited_images_from_another_read_follow_adopted_body_and_merge_provenance(self):
        key, candidate = self.candidate()
        reads = []
        sources = []
        images = []
        for number in (1, 2):
            folder = self.runner.evidence / ("read-web-" + str(number))
            folder.mkdir()
            body = folder / "source.md"
            image = folder / ("read-web-" + str(number) + "-image-1.png")
            body.write_text("Canonical body", encoding="utf-8")
            image.write_bytes(b"supplied image")
            source = {"url": "https://example.org/figure-" + str(number) + ".png", "path": str(image), "width": 10, "height": 10}
            reads.append({"path": str(body), "images": [str(image)], "image_urls": [source["url"]], "image_sources": [source]})
            sources.append(source)
            images.append(image)
        candidate["reads"] = reads
        library = self.library_record()
        item = {"candidate_id": key, "evidence": [{"path": reads[0]["path"]}, *[{"path": str(image)} for image in images]]}
        self.runner.handoff_source(item, {"readable_path": str(library / "paper.md")})
        provenance = library / "daily-research-digest" / self.state["run_id"]
        for entry in item["evidence"][1:]:
            self.assertTrue(Path(entry["path"]).is_relative_to(provenance))
            self.assertTrue(Path(entry["path"]).exists())
        self.assertTrue(all(not image.exists() for image in images))
        records = digest.read_json(provenance / "web-images.json")
        self.assertEqual({record["url"] for record in records}, {source["url"] for source in sources})
        self.assertEqual({record["path"] for record in records}, {entry["path"] for entry in item["evidence"][1:]})


    def test_image_handoff_interruption_reconciles_already_shared_file(self):
        key, candidate = self.candidate()
        folder = self.runner.evidence / "read-interrupted"
        folder.mkdir()
        body = folder / "source.md"
        image = folder / "read-interrupted-image-1.png"
        body.write_text("Canonical body", encoding="utf-8")
        image.write_bytes(b"supplied image")
        source = {"url": "https://example.org/pipeline.png", "path": str(image), "width": 10, "height": 10}
        candidate["reads"] = [{"path": str(body), "images": [str(image)], "image_urls": [source["url"]], "image_sources": [source]}]
        item = {"candidate_id": key, "evidence": [{"path": str(body)}, {"path": str(image)}]}
        prior_candidate = json.loads(json.dumps(candidate))
        prior_item = json.loads(json.dumps(item))
        library = self.library_record()
        receipt = {"readable_path": str(library / "paper.md")}
        original_save = self.runner.save
        with patch.object(self.runner, "save", side_effect=OSError("Interrupted before state persistence")):
            with self.assertRaises(OSError):
                self.runner.handoff_source(item, receipt)
        self.assertFalse(image.exists())
        self.state["candidates"][key] = prior_candidate
        self.runner.save = original_save
        self.runner.handoff_source(prior_item, receipt)
        adopted = Path(prior_item["evidence"][1]["path"])
        self.assertTrue(adopted.is_relative_to(library))
        self.assertTrue(adopted.exists())
        self.assertEqual(prior_candidate["reads"][0]["image_sources"][0]["path"], str(adopted))
        self.assertEqual((library / "notes.md").read_text(), "Manual notes")


    def alias_history_day(self, entries, day="2026-10-07"):
        prior = digest.initial_state(self.config, day)
        prior.update(report_status="written", report_path="/reports/" + day + ".md", analysis={"overview": "prior", "items": []})
        for key, candidate, assessment, reported, ingest in entries:
            candidate = json.loads(json.dumps(candidate))
            if assessment:
                candidate["assessment"] = {**assessment, "candidate_id": key}
                if reported:
                    prior["analysis"]["items"].append(candidate["assessment"])
            prior["candidates"][key] = candidate
            prior["ingest"][key] = ingest
        digest.write_json(digest.state_file(self.config, day), prior)

    def test_alias_history_reported_version_survives_unreported_alias(self):
        _, original = self.candidate()
        alias = {**original, "arxiv_id": original["version"], "url": "https://www.semanticscholar.org/paper/wrapper"}
        entries = [("original", original, {"read_level": "search_summary", "curated": False}, True, {}), ("alias", alias, None, False, {})]
        for rows in (entries, list(reversed(entries))):
            with self.subTest(order=[row[0] for row in rows]):
                self.alias_history_day(rows)
                runner = digest.Runner(self.config, self.state)
                current = dict(original)
                runner.apply_history(current)
                self.assertEqual(current["history_status"], "already_reported")

    def test_alias_history_read_requests_survive_blank_alias(self):
        _, original = self.candidate()
        first = {"candidate_id": "original", "url": original["url"], "pages": [2], "reason": "Necessary mechanism"}
        second = {**first, "pages": [4], "reason": "Necessary counterexample"}
        alias = {**original, "arxiv_id": original["version"], "url": "https://www.semanticscholar.org/paper/wrapper"}
        entries = [("original", {**original, "pending_reads": [first, second]}, None, False, {}), ("alias", alias, None, False, {})]
        for rows in (entries, list(reversed(entries)), entries[:1]):
            with self.subTest(order=[row[0] for row in rows]):
                self.alias_history_day(rows)
                self.state["candidates"] = {}
                runner = digest.Runner(self.config, self.state)
                runner.carry_pending()
                self.assertEqual(len(self.state["candidates"]), 1)
                carried = next(iter(self.state["candidates"].values()))
                self.assertEqual(carried["history_status"], "continuation")
                self.assertEqual({tuple(request["pages"]) for request in carried["pending_reads"]}, {(2,), (4,)})
                carried_key = next(iter(self.state["candidates"]))
                self.assertTrue(all(request["candidate_id"] == carried_key for request in carried["pending_reads"]))
                self.assertEqual(len(carried["pending_reads"]), 2)

    def test_alias_history_preserves_distinct_figure_and_ingest_assessments(self):
        _, original = self.candidate()
        alias = {**original, "arxiv_id": original["version"], "url": "https://www.semanticscholar.org/paper/wrapper"}
        blank = {**original, "arxiv_id": original["version"], "url": "https://example.org/another-wrapper"}
        figure = {"read_level": "key_body", "figures_required": True, "curated": False, "quality_reason": "Read mechanism figure"}
        curated = {"read_level": "key_body", "figures_required": False, "curated": True, "quality_reason": "Selected for shared library"}
        self.alias_history_day([("figures", original, figure, True, {}), ("ingest", alias, curated, True, {"status": "failed"}), ("blank", blank, None, False, {})])
        self.state["candidates"] = {}
        self.runner.carry_pending()
        carried = list(self.state["candidates"].values())
        self.assertEqual(len(carried), 2)
        self.assertTrue(all(candidate["history_status"] == "continuation" for candidate in carried))
        self.assertTrue(any(candidate["assessment"]["figures_required"] for candidate in carried))
        self.assertTrue(any(candidate.get("pending_ingest") and candidate["assessment"]["curated"] for candidate in carried))

    def test_alias_history_latest_day_clears_old_work_without_unreporting(self):
        _, original = self.candidate()
        request = {"candidate_id": "original", "url": original["url"], "pages": [2], "reason": "Yesterday needed figure"}
        self.alias_history_day([("original", {**original, "pending_reads": [request]}, {"read_level": "key_body", "curated": False}, True, {})], "2026-10-06")
        alias = {**original, "arxiv_id": original["version"], "url": "https://www.semanticscholar.org/paper/wrapper"}
        alias["history_status"] = "already_reported"
        self.alias_history_day([("alias", alias, {"read_level": "body_and_figures", "figures_required": False, "curated": False}, False, {})])
        current = dict(original)
        self.runner.apply_history(current)
        self.assertEqual(current["history_status"], "already_reported")
        self.assertEqual(current["previous_report"], "/reports/2026-10-06.md")
        self.state["candidates"] = {}
        self.runner.carry_pending()
        self.assertEqual(self.state["candidates"], {})


    def test_three_day_reported_version_survives_overlap_analysis_exclusion(self):
        _, original = self.candidate()
        self.alias_history_day([("original", original, {"read_level": "search_summary", "curated": False}, True, {})], "2026-10-06")
        d1_state = digest.initial_state(self.config, "2026-10-07")
        d1 = digest.Runner(self.config, d1_state)
        current = json.loads(json.dumps(original))
        d1.apply_history(current)
        self.assertEqual(current["history_status"], "already_reported")
        # D1 stores the repeated hit, but synthesis excludes that already-reported version.
        self.alias_history_day([("original", current, None, False, {})])
        d2 = digest.Runner(self.config, self.state)
        current = json.loads(json.dumps(original))
        d2.apply_history(current)
        self.assertEqual(current["history_status"], "already_reported")
        self.assertEqual(current["previous_report"], "/reports/2026-10-06.md")
        newer = {**original, "version": "2501.11561v3", "url": "https://arxiv.org/abs/2501.11561v3"}
        d2.apply_history(newer)
        self.assertEqual(newer["history_status"], "new_version")
        bare = {**original, "version": "2501.11561", "url": "https://arxiv.org/abs/2501.11561"}
        d2.apply_history(bare)
        self.assertEqual(bare["history_status"], "verify_latest_version")


    def test_history_same_key_source_change_preserves_current_reading(self):
        for source in ("https://arxiv.org/abs/2501.11561v1", "https://www.semanticscholar.org/paper/wrapper"):
            with self.subTest(historical_source=source):
                key, prior = self.candidate()
                prior = {**prior, "url": source, "arxiv_id": prior["version"]}
                old_body = self.runner.work / "historical-source.md"
                old_body.write_text("Earlier body")
                request = {"candidate_id": "historical", "url": source, "pages": [3], "reason": "Necessary missing figure"}
                prior["reads"] = [{"path": str(old_body), "images": []}]
                prior["pending_reads"] = [request]
                self.alias_history_day([("historical", prior, {"read_level": "key_body", "curated": False}, True, {})])
                key, current = self.candidate()
                current["url"] = "https://arxiv.org/pdf/2501.11561v1"
                new_body = self.runner.work / "current-source.md"
                new_body.write_text("Actual body read this attempt")
                assessment = {"candidate_id": key, "read_level": "key_body", "curated": False, "quality_reason": "Actual current reading"}
                current["reads"] = [{"path": str(new_body), "images": [], "assessment": assessment}]
                current["assessment"] = assessment
                runner = digest.Runner(self.config, self.state)
                runner.carry_pending()
                self.assertIs(self.state["candidates"][key], current)
                self.assertEqual(current["reads"][0]["path"], str(new_body))
                self.assertEqual(current["assessment"]["quality_reason"], "Actual current reading")
                self.assertEqual(current["pending_reads"][0]["pages"], [3])
                self.assertEqual(current["pending_reads"][0]["url"], source)
                self.assertEqual(current["pending_reads"][0]["candidate_id"], key)
                self.assertEqual(current["previous_body_path"], str(old_body))


    def test_report_pending_and_failed_native_receipts_keep_known_uuid(self):
        for expected in ("version_pending", "failed"):
            with self.subTest(status=expected):
                key, candidate = self.candidate("2501.11561v3" if expected == "version_pending" else "2501.11561v1")
                library = self.library_record()
                body = self.runner.work / "read-for-receipt.md"
                body.write_text("Actually read methods")
                candidate["reads"] = [{"path": str(body), "images": []}]
                if expected == "failed":
                    (library / "paper.md").write_text("")
                item = {"candidate_id": key, "doi": "", "focus": True, "curated": True, "topics": ["R1"], "authors": [], "published_at": "", "source_type": "paper", "read_level": "key_body", "explanation": "Methods", "relevance": "Research connection", "conditions": "Limited evidence", "quality_reason": "Actual body", "evidence": [{"path": str(body), "url": candidate["url"], "location": "Methods"}]}
                receipt = self.runner.ingest_one(item)
                self.assertEqual(receipt["status"], expected)
                self.state["ingest"][key] = receipt
                self.state["analysis"] = {"overview": "Actual pending receipt preview", "items": [item]}
                rendered = self.runner.render()
                self.assertIn("UUID：" + receipt["id"], rendered)
                if receipt.get("version"):
                    self.assertIn("适用版本：" + receipt["version"], rendered)
                self.assertIn(receipt["reason"], rendered)
                self.assertNotIn("收录：新增入库", rendered)
                self.assertNotIn("收录：已补充版本", rendered)


    def test_history_alias_success_receipt_resolves_same_version_ingest_only(self):
        _, original = self.candidate()
        alias = {**original, "arxiv_id": original["version"], "url": "https://www.semanticscholar.org/paper/wrapper"}
        curated = {"read_level": "key_body", "curated": True, "figures_required": False}
        success = {"status": "added", "id": "uuid-1", "version": original["version"], "readable_path": "/library/v1/paper.md"}
        entries = [("reported", original, curated, True, success), ("alias", alias, curated, False, {})]
        for rows in (entries, list(reversed(entries))):
            with self.subTest(order=[row[0] for row in rows]):
                self.alias_history_day(rows)
                runner = digest.Runner(self.config, self.state)
                current = dict(original)
                runner.apply_history(current)
                self.assertEqual(current["history_status"], "already_reported")
                self.state["candidates"] = {}
                runner.carry_pending()
                self.assertEqual(self.state["candidates"], {})
        newer = {**original, "version": "2501.11561v3", "url": "https://arxiv.org/pdf/2501.11561v3"}
        self.alias_history_day(entries + [("newer", newer, curated, True, {"status": "failed", "reason": "New version not ingested"})])
        self.state["candidates"] = {}
        runner = digest.Runner(self.config, self.state)
        runner.carry_pending()
        carried = list(self.state["candidates"].values())
        self.assertEqual(len(carried), 1)
        self.assertEqual(carried[0]["version"], newer["version"])
        self.assertTrue(carried[0]["pending_ingest"])



    def test_source_image_actual_webp_bytes_with_misleading_suffix(self):
        import io
        from PIL import Image
        class FormatError(Exception):
            pass  # MuPDF's FzErrorFormat is not a RuntimeError.
        encoded = io.BytesIO()
        Image.new("RGB", (8, 4), (15, 100, 200)).save(encoded, format="WEBP")
        for suffix in (".webp", ".png", ""):
            with self.subTest(url_suffix=suffix):
                url = "https://example.org/image/actual" + suffix
                body = self.runner.work / "webp-source.md"
                body.write_text(f"![Actual figure]({url})", encoding="utf-8")
                fake_fitz = Mock(Pixmap=Mock(side_effect=FormatError("unknown image file format")))
                with patch.dict("sys.modules", {"fitz": fake_fitz}), patch.object(digest, "urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(encoded.getvalue())):
                    records = self.runner.download_source_images([url], body, "https://example.org/", self.runner.work)
                self.assertEqual((records[0]["width"], records[0]["height"]), (8, 4))
                self.assertEqual(records[0]["url"], url)
                self.assertEqual(Path(records[0]["path"]).read_bytes(), encoded.getvalue())


    def test_bare_wrapper_reuses_verified_alias_assessment_with_all_supporting_reads(self):
        import io
        original_id, original = self.candidate()
        body = self.runner.work / "previous-body.md"
        body.write_text("arXiv:2501.11561v1 Actual methods")
        figure_body = self.runner.work / "previous-figure-body.md"
        figure_body.write_text(body.read_text())
        page_image = self.runner.work / "page-3.png"
        page_image.write_bytes(b"Actually supplied page")
        original["reads"] = [
            {"path": str(body), "url": "https://arxiv.org/pdf/2501.11561", "version": original["version"], "pages": [], "images": [], "assessment": {"candidate_id": original_id, "read_level": "key_body"}},
            {"path": str(figure_body), "url": "https://arxiv.org/pdf/2501.11561v1", "version": original["version"], "pages": [3], "images": [str(page_image)], "assessment": {"candidate_id": original_id, "curated": False, "read_level": "body_and_figures", "evidence": [{"path": str(body)}, {"path": str(page_image)}]}}
        ]
        for read in original["reads"]:
            self.state["actions"][digest.read_token(original_id, read["url"], read["pages"])] = {"status": "success"}
        alias_id = "url:https://wrapper.example/paper@"
        alias = {**original, "url": "https://wrapper.example/paper", "identity": "url:https://wrapper.example/paper", "version": "", "arxiv_id": "", "reads": []}
        self.state["candidates"][alias_id] = alias
        page = Mock(number=0)
        page.get_text.return_value = body.read_text()
        document = MagicMock()
        document.__enter__.return_value = document
        document.__iter__.side_effect = lambda: iter([page])
        self.runner.lookup = Mock(return_value=None)
        self.runner.model = Mock(side_effect=AssertionError("Completed actual-version assessment must be reused"))
        request = {"candidate_id": alias_id, "url": "https://arxiv.org/pdf/2501.11561", "pages": [], "reason": "Inspect alias body"}
        with patch.dict("sys.modules", {"fitz": Mock(open=Mock(return_value=document))}), patch.object(digest, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(b"PDF fixture")) as fetching:
            self.runner.read(request)
            self.assertEqual(fetching.call_count, 1)  # Bare URL must verify actual version first.
        self.runner.model.assert_not_called()
        token = digest.read_token(alias_id, request["url"], [])
        self.assertEqual(self.state["actions"][token]["status"], "success")
        self.assertIn("reused_from_action", self.state["actions"][token])
        self.assertEqual(alias["assessment"]["candidate_id"], alias_id)
        self.assertEqual(alias["assessment"]["read_level"], "body_and_figures")
        self.assertEqual({read["path"] for read in alias["reads"]}, {str(body), str(figure_body)})
        self.runner.validate_analysis({"items": [alias["assessment"]]})
        for read in alias["reads"]:
            self.assertEqual(read["assessment"]["candidate_id"], alias_id)
            self.assertEqual(read["reused_from_candidate"], original_id)
        self.assertFalse(self.runner.reuse_completed_read(alias_id, {**request, "pages": [4]}, "unread-new-page"))
        page_image.unlink()
        self.assertFalse(self.runner.reuse_completed_read(alias_id, {**request, "pages": [3]}, "missing-previous-page"))


    def test_reported_complete_alias_discharges_only_unselected_implicit_figure_gap(self):
        _, original = self.candidate()
        alias = {**original, "arxiv_id": original["version"], "url": "https://wrapper.example/paper"}
        complete = {"read_level": "body_and_figures", "curated": True, "figures_required": True}
        incomplete = {"read_level": "key_body", "curated": False, "figures_required": True}
        success = {"status": "added", "version": original["version"]}
        entries = [("original", original, complete, True, success), ("alias", alias, incomplete, False, {})]
        self.alias_history_day(entries)
        runner = digest.Runner(self.config, self.state)
        current = dict(original)
        runner.apply_history(current)
        self.assertEqual(current["history_status"], "already_reported")
        self.state["candidates"] = {}
        runner.carry_pending()
        self.assertEqual(self.state["candidates"], {})
        request = {"candidate_id": "alias", "url": original["url"], "pages": [4], "reason": "Different necessary counterexample"}
        self.alias_history_day([entries[0], ("alias", {**alias, "pending_reads": [request]}, incomplete, False, {})])
        runner = digest.Runner(self.config, self.state)
        runner.carry_pending()
        self.assertEqual(next(iter(self.state["candidates"].values()))["pending_reads"][0]["pages"], [4])
        self.state["candidates"] = {}
        self.alias_history_day([entries[0], ("alias", alias, incomplete, True, {})])
        runner = digest.Runner(self.config, self.state)
        runner.carry_pending()
        self.assertEqual(len(self.state["candidates"]), 1)  # Adopted incomplete judgement remains unfinished.


    def test_source_image_discovery_skips_invalid_markdown_label_url(self):
        body = 'OMMENTARYAbout the # AI policy middle ground: "Negotiating the burden" (of software contributions): https://…](https://pulseaugur.com/cluster/274515-ai-policy-debates-center-on-negotiating-the-burden-of-software-contributions)\n- [TOOL\\# Italy # politics # AI # sexism # lawsuits \'Matilde Siracusano said Monday that she inten'
        body += '\n![Actual diagram](figures/mechanism.webp)\n![Broken](https://[bad/image.png)'
        self.assertEqual(digest.source_image_urls(body, "https://pulseaugur.com/cluster/"),
                         ["https://pulseaugur.com/cluster/figures/mechanism.webp"])
        with self.assertRaises(ValueError):
            digest.http_url("https://[bad/image.png")  # Explicit requests remain invalid.

    def budget_assessment(self, version="2501.11561v1"):
        key, candidate = self.candidate(version)
        body = self.runner.work / (version + ".md")
        body.write_text("Verified methods and experiments", encoding="utf-8")
        item = {"candidate_id": key, "topics": ["R1"], "focus": True, "curated": True, "curation_criteria": {"specific_connection": True, "key_body_checked": True, "reusable_value": True, "verifiable_identity": True}, "read_level": "key_body", "figures_required": False, "authors": ["Author"], "published_at": "2026-10-01", "source_type": "paper", "doi": "", "explanation": "Controlled pairs reveal a perceptual failure.", "relevance": "Compare the quality representation under matched content.", "conditions": "Task-specific result; student transfer not verified.", "quality_reason": "Actual methods and controls", "evidence": [{"path": str(body), "url": candidate["url"], "location": "Methods and Table 1"}], "change_summary": ""}
        candidate.update(assessment=item, reads=[{"path": str(body), "url": candidate["url"], "images": [], "assessment": item}])
        return key, candidate

    def test_research_deadline_survives_restart_and_weekly_budget_is_total(self):
        self.config["research_budget_minutes"] = {"daily": 30, "weekly": 60}
        self.state["weekly"] = True
        self.runner.ensure_research_deadline()
        deadline = self.state["research_deadline"]
        self.assertEqual((digest.datetime.fromisoformat(deadline) - digest.datetime.fromisoformat(self.state["created_at"])).total_seconds(), 3600)
        resumed = digest.Runner(self.config, digest.read_json(self.runner.path))
        resumed.ensure_research_deadline()
        self.assertEqual(resumed.state["research_deadline"], deadline)
        self.state.pop("research_deadline")
        self.state["weekly"] = False
        self.runner.ensure_research_deadline()
        self.assertEqual((digest.datetime.fromisoformat(self.state["research_deadline"]) - digest.datetime.fromisoformat(self.state["created_at"])).total_seconds(), 1800)

    def test_expired_budget_uses_assessments_without_model_and_preserves_pending(self):
        key, candidate = self.budget_assessment()
        request = {"candidate_id": key, "url": candidate["url"], "pages": [3], "reason": "Check still-required figure"}
        candidate["pending_reads"] = [request]
        candidate["assessment"]["figures_required"] = True
        self.state["research_deadline"] = "2026-01-01T00:00:00+00:00"
        self.runner.model = Mock(side_effect=AssertionError("No model after deadline"))
        self.runner.context = Mock(side_effect=AssertionError("No new context lookup needed"))
        self.runner.research()
        self.assertEqual(self.state["research_status"], "partial")
        self.assertTrue(self.state["research_finalized"])
        self.assertFalse(self.state["analysis"]["items"][0]["curated"])
        self.assertEqual(candidate["pending_reads"], [request])
        self.runner.watermarks()
        self.assertEqual(digest.read_json(Path(self.config["report_dir"]) / ".watermarks.json"), {})

    def test_forced_finalization_deduplicates_aliases_and_publishes_without_research(self):
        key, candidate = self.budget_assessment()
        alias = json.loads(json.dumps(candidate))
        self.state["candidates"]["wrapper-alias"] = alias
        self.runner.research = Mock(side_effect=AssertionError("No research when finishing"))
        self.runner.model = Mock(side_effect=AssertionError("No final model"))
        self.runner.ingest = Mock()
        self.runner.notify = Mock()
        self.runner.execute(finish_research=True)
        self.assertEqual(len(self.state["analysis"]["items"]), 1)
        self.assertEqual(self.state["analysis"]["items"][0]["candidate_id"], key)
        self.runner.ingest.assert_called_once()
        self.assertTrue(Path(self.state["report_path"]).exists())
        self.runner.execute()
        self.runner.research.assert_not_called()
        self.runner.model.assert_not_called()

    def test_finalized_brief_updates_old_failure_once_with_substantive_content(self):
        key, candidate = self.budget_assessment()
        self.state.update(notification_status="sent", notification_kind="partial", message_id="om_old", notification_key="old-key", notification_text="Daily Research 部分完成", report_path="/reports/day.md")
        self.runner.finalize_research("Budget reached")
        self.runner.call = Mock(return_value=json.dumps({"ok": True, "data": {"message_id": "om_final", "chat_id": "oc_1"}}))
        self.runner.notify()
        self.runner.notify()
        self.runner.call.assert_called_once()
        argv = self.runner.call.call_args.args[0]
        text = argv[argv.index("--text") + 1]
        self.assertIn(candidate["assessment"]["explanation"], text)
        self.assertIn(candidate["assessment"]["conditions"], text)
        self.assertIn(candidate["url"], text)
        self.assertIn("/reports/day.md", text)
        self.assertIn("research-digest-2026-10-08-finalized", argv)
        self.assertEqual(self.state["notification_history"][0]["message_id"], "om_old")
        self.assertEqual(self.state["message_id"], "om_final")

    def test_budget_call_timeout_kills_owned_session_groups_not_other_session(self):
        import subprocess
        import sys
        import time
        other = subprocess.Popen(["/bin/sleep", "5"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        ready = Path(self.temp.name) / "child-ready"
        child = "import os,time,pathlib;os.setpgid(0,0);pathlib.Path(" + repr(str(ready)) + ").write_text(str(os.getpid()));print(os.getpid(),flush=True);time.sleep(30)"
        parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]);time.sleep(30)"
        native_popen = subprocess.Popen
        def spawn(*args, **kwargs):
            process = native_popen(*args, **kwargs)
            communicate = process.communicate
            def after_ready(stdin=None, timeout=None):
                if timeout is None:
                    return communicate(stdin)
                until = time.monotonic() + 15
                while not ready.exists() and time.monotonic() < until:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), "Child readiness handshake timed out")
                self.state["research_deadline"] = (datetime.now(UTC) + timedelta(seconds=0.3)).isoformat()
                return communicate(stdin, timeout=0.3)
            process.communicate = after_ready
            return process
        self.state["research_deadline"] = (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat()
        self.runner.research_active = True
        with patch.object(digest.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(digest.ResearchDeadline):
                self.runner.call([sys.executable, "-c", parent], "budget-process")
        self.runner.research_active = False
        child_pid = int(next(self.runner.logs.glob("*-budget-process.stdout")).read_text().strip())
        time.sleep(0.05)
        self.assertIsNone(digest.process_birth(child_pid))
        self.assertIsNone(other.poll())
        receipt = digest.read_json(next(self.runner.logs.glob("*-budget-process.receipt.json")))
        self.assertEqual(receipt["status"], "timeout")



    def test_brief_omits_internal_queue_and_reading_log_but_keeps_research_condition(self):
        for condition, expected in (("已读正文覆盖第1—8页。只在配对内容相同的对照成立，不能直接迁移学生。", "只在配对内容相同的对照成立，不能直接迁移学生。"), ("已读正文覆盖第1—8页。", "")):
            with self.subTest(condition=condition):
                self.state.update(notification_status="pending", research_finalized=True, research_status="partial", report_path="/reports/day.md")
                key, candidate = self.budget_assessment()
                candidate["url"] = "https://wrapper.example/paper"
                candidate["original_url"] = "https://arxiv.org/pdf/2501.11561v1"
                candidate["reads"][0]["url"] = candidate["url"]  # Original fetch has not completed.
                item = {**candidate["assessment"], "conditions": condition, "explanation": "此前pending_read续读不是新发现。配对对照结果显示表征仍失败。", "relevance": "基于history_status判定续作。当前对照需要检验表征的任务可用性。"}
                self.state["analysis"] = {"overview": "Verified results", "items": [item]}
                self.runner.call = Mock(return_value=json.dumps({"ok": True, "data": {"message_id": "om_brief", "chat_id": "oc_1"}}))
                self.runner.notify()
                text = self.state["notification_text"]
                self.assertNotIn("pending_read", text)
                self.assertNotIn("history_status", text)
                self.assertIn("当前对照需要检验表征的任务可用性。", text)
                self.assertNotIn("已读正文覆盖", text)
                self.assertIn("配对对照结果显示表征仍失败。", text)
                self.assertIn(candidate["url"], text)
                self.assertNotIn(candidate["original_url"], text)
                if expected:
                    self.assertIn("限定：" + expected, text)
                else:
                    self.assertNotIn("限定：", text)

    def article_actions(self, count):
        actions = []
        for number in range(count):
            key = "article-" + str(number)
            candidate = {"identity": "url:https://example.org/" + str(number), "url": "https://example.org/" + str(number), "version": "", "reads": [], "channels": ["web"]}
            self.state["candidates"][key] = candidate
            actions.append({"candidate_id": key, "url": candidate["url"], "pages": [], "reason": str(number)})
        return actions

    def test_article_concurrency_is_independent_of_app_agent_slots(self):
        actions = self.article_actions(1)
        self.config["article_workers"] = 0
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.runner.read_articles(actions)
        self.config["article_workers"] = 16
        def reading(worker, action):
            key = action["candidate_id"]
            worker.state["candidates"][key]["pending_reads"] = []
            worker.state["actions"][digest.read_token(key, action["url"], [], [])] = {"status": "success", "candidate_id": key}
        with patch.object(digest.Runner, "read", reading):
            self.runner.read_articles(actions)
        self.assertTrue(all(job["status"] == "merged" for job in self.state["article_jobs"].values()))
        self.assertEqual(self.state["candidates"]["article-0"]["pending_reads"], [])

    def test_article_processes_overlap_are_bounded_and_group_known_aliases(self):
        actions = self.article_actions(5)
        self.config["article_workers"] = 2
        alias = json.loads(json.dumps(self.state["candidates"]["article-0"]))
        alias.update(identity="url:https://wrapper.example/0", url="https://wrapper.example/0", original_url="https://example.org/0")
        self.state["candidates"]["alias"] = alias
        actions.insert(1, {"candidate_id": "alias", "url": alias["url"], "pages": [], "reason": "alias-after-body"})
        actions.insert(1, {**actions[0], "pages": [2], "reason": "figure-after-body"})
        actions.append(dict(actions[0]))  # An identical queue intent is not a second read.
        context = multiprocessing.get_context("fork")
        simultaneous = context.Value("i", 0)
        maximum = context.Value("i", 0)
        def reading(worker, action):
            with simultaneous.get_lock():
                simultaneous.value += 1
                maximum.value = max(maximum.value, simultaneous.value)
            time.sleep(0.08)
            key = action["candidate_id"]
            worker.state["candidates"][key].setdefault("done", []).append(action["reason"])
            worker.state["candidates"][key]["worker_path"] = str(worker.work)
            worker.state["candidates"][key]["pending_reads"] = []
            worker.state["calls"] += 1
            worker.state["actions"][digest.read_token(key, action["url"], action["pages"], [])] = {"status": "success", "candidate_id": key}
            with simultaneous.get_lock():
                simultaneous.value -= 1
        with patch.object(digest.Runner, "read", reading):
            self.runner.read_articles(actions)
        self.assertEqual(maximum.value, 2)
        self.assertEqual(self.state["calls"], 7)
        self.assertEqual(self.state["candidates"]["article-0"]["done"], ["0", "figure-after-body"])
        self.assertEqual(self.state["candidates"]["article-0"]["worker_path"], self.state["candidates"]["alias"]["worker_path"])
        self.assertEqual(len({self.state["candidates"]["article-" + str(n)]["worker_path"] for n in range(5)}), 5)
        self.assertTrue(all(job["status"] == "merged" for job in self.state["article_jobs"].values()))
        before = self.state["calls"]
        self.runner.recover_article_jobs()
        self.assertEqual(self.state["calls"], before)

    def test_article_deadline_reaps_owned_calls_preserves_completed_and_pending(self):
        actions = self.article_actions(3)
        self.config["article_workers"] = 2
        self.state["research_deadline"] = (datetime.now(UTC) + timedelta(seconds=20)).isoformat()
        pidfile = Path(self.temp.name) / "owned-pids.json"
        remaining = self.runner.remaining_research_seconds
        armed = False
        def after_startup():
            nonlocal armed
            if pidfile.exists() and not armed:
                armed = True
                self.state["research_deadline"] = (datetime.now(UTC) + timedelta(seconds=0.3)).isoformat()
            return remaining()
        self.runner.remaining_research_seconds = after_startup
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(unrelated.wait)
        self.addCleanup(unrelated.kill)
        def reading(worker, action):
            key = action["candidate_id"]
            if key == "article-0":
                worker.state["candidates"][key]["pending_reads"] = []
                worker.state["actions"][digest.read_token(key, action["url"], [], [])] = {"status": "success", "candidate_id": key}
                return
            script = "import os,subprocess,sys,time,json; child=subprocess.Popen([sys.executable,'-c','import os,time; os.setpgrp(); time.sleep(30)']); open(sys.argv[1],'w').write(json.dumps([os.getpid(),child.pid])); time.sleep(30)"
            worker.call([sys.executable, "-c", script, str(pidfile)], "owned-deadline")
        with patch.object(digest.Runner, "read", reading), self.assertRaises(digest.ResearchDeadline):
            self.runner.read_articles(actions)
        self.assertTrue(any(action["status"] == "success" for action in self.state["actions"].values()))
        self.assertEqual(self.state["candidates"]["article-0"]["pending_reads"], [])
        self.assertTrue(self.state["candidates"]["article-1"]["pending_reads"])
        self.assertTrue(self.state["candidates"]["article-2"]["pending_reads"])
        self.assertTrue(pidfile.exists())
        self.assertTrue(all(digest.process_birth(pid) is None for pid in json.loads(pidfile.read_text())))
        self.assertTrue(all(digest.process_birth(job["pid"]) is None for job in self.state["article_jobs"].values()))
        self.assertIsNone(unrelated.poll())
        self.assertNotIn("web", self.state["source_completion"])
        self.runner.model = Mock(side_effect=AssertionError("No model at finalization"))
        self.runner.finalize_research("Deadline")
        self.assertEqual(self.state["research_status"], "partial")

    def test_article_completed_disk_result_recovers_once_before_finalization(self):
        action = self.article_actions(1)[0]
        folder = self.runner.work / "articles/finished"
        candidate = {**self.state["candidates"]["article-0"], "pending_reads": [], "restored": True}
        digest.write_json(folder / "state.json", {"candidates": {"article-0": candidate}, "actions": {digest.read_token("article-0", action["url"], [], []): {"candidate_id": "article-0", "status": "success"}}, "calls": 3, "errors": []})
        self.state["article_jobs"] = {"finished": {"id": "finished", "candidate_ids": ["article-0"], "work": str(folder), "status": "running"}}
        recovered = digest.Runner(self.config, self.state)
        recovered.finalize_research("Publish saved evidence")
        recovered.recover_article_jobs()
        self.assertTrue(self.state["candidates"]["article-0"]["restored"])
        self.assertEqual(self.state["calls"], 3)
        self.assertEqual(self.state["article_jobs"]["finished"]["status"], "merged")

    def test_article_restart_stops_orphan_worker_before_merging(self):
        self.article_actions(1)
        folder = self.runner.work / "articles/orphan"
        folder.mkdir(parents=True)
        def orphan():
            os.setsid()
            digest.write_json(folder / "state.json", {"candidates": {"article-0": {**self.state["candidates"]["article-0"], "pending_reads": [{"reason": "unfinished figure"}]}}, "actions": {}, "calls": 1, "errors": []})
            time.sleep(30)
        process = multiprocessing.get_context("fork").Process(target=orphan)
        process.start()
        try:
            until = time.monotonic() + 2
            while not (folder / "state.json").exists() and time.monotonic() < until:
                time.sleep(0.01)
            self.state["article_jobs"] = {"orphan": {"id": "orphan", "candidate_ids": ["article-0"], "work": str(folder), "status": "running", "pid": process.pid, "process_birth": digest.process_birth(process.pid)}}
            digest.Runner(self.config, self.state).recover_article_jobs()
            process.join(2)
            self.assertFalse(process.is_alive())
            self.assertEqual(self.state["calls"], 1)
            self.assertEqual(self.state["candidates"]["article-0"]["pending_reads"], [{"reason": "unfinished figure"}])
        finally:
            if process.is_alive():
                process.kill()
            process.join()

    def test_article_model_and_coordinator_model_have_separate_efforts(self):
        self.config.update(codex="/fake/codex", model="gpt-5.4", model_call_timeout_seconds=2, article_model="gpt-5.4-mini", article_reasoning_effort="max")
        def transport(argv, stage, **kwargs):
            value = {"overview": "", "items": []} if stage == "analyze" else {"searches": [], "reads": [], "stop": True, "stop_reason": "No gap", "completed_sources": []}
            digest.write_json(Path(argv[argv.index("--output-last-message") + 1]), value)
            return '{"type":"turn.completed"}\n'
        self.runner.call = Mock(side_effect=transport)
        self.runner.model("plan", {})
        self.runner.model("analyze", {"mode": "individual_body_read"})
        self.runner.model("analyze", {"mode": "synthesis_of_verified_assessments"})
        planned, article, synthesis = [call.args[0] for call in self.runner.call.call_args_list]
        self.assertEqual(planned[planned.index("--model") + 1], "gpt-5.4")
        self.assertIn('model_reasoning_effort="high"', planned)
        self.assertEqual(article[article.index("--model") + 1], "gpt-5.4-mini")
        self.assertIn('model_reasoning_effort="max"', article)
        self.assertEqual(article[article.index("--sandbox") + 1], "read-only")
        self.assertIn("agents.enabled=false", article)
        self.assertEqual(synthesis[synthesis.index("--model") + 1], "gpt-5.4")
        self.assertIn('model_reasoning_effort="high"', synthesis)

    def test_recovered_failed_article_is_included_in_same_run_retry_filter(self):
        action = self.article_actions(1)[0]
        candidate = {**self.state["candidates"]["article-0"], "pending_reads": [action]}
        folder = self.runner.work / "articles/failed"
        token = digest.read_token("article-0", action["url"], [], [])
        failed = {"candidate_id": "article-0", "status": "failed", "request": action, "channels": ["web"], "error": "fetch failed"}
        digest.write_json(folder / "state.json", {"candidates": {"article-0": candidate}, "actions": {token: failed}, "calls": 2, "errors": ["fetch failed"]})
        self.state["article_jobs"] = {"failed": {"id": "failed", "candidate_ids": ["article-0"], "work": str(folder), "status": "running"}}
        def resumed():
            self.assertNotIn(token, self.state["actions"])
            self.assertNotIn("fetch failed", self.state["errors"])
            self.assertEqual(self.state["candidates"]["article-0"]["pending_reads"], [action])
            self.state.update(research_status="partial", analysis={"overview": "", "items": []})
        self.runner.research = Mock(side_effect=resumed)
        for stage in ("report", "ingest", "watermarks", "notify"):
            setattr(self.runner, stage, Mock())
        self.state["report_path"] = str(Path(self.temp.name) / "isolated-report.md")
        self.runner.execute()
        self.assertNotIn("execution_error", self.state)
        self.assertEqual(self.state["calls"], 2)
        self.assertEqual(self.state["previous_attempts"][0]["failed_actions"], {token: failed})

    def test_article_orphan_does_not_keep_the_dead_coordinator_flock(self):
        actions = self.article_actions(1)
        runtime_lock = Path(self.config["lock_dir"]) / "run.lock"
        def reading(worker, action):
            time.sleep(30)
        def coordinating():
            with digest.lock(runtime_lock):
                self.runner.read_articles(actions)
        with patch.object(digest.Runner, "read", reading):
            coordinator = multiprocessing.get_context("fork").Process(target=coordinating)
            coordinator.start()
            try:
                until = time.monotonic() + 2
                while time.monotonic() < until:
                    saved = digest.read_json(self.runner.path, {})
                    jobs = saved.get("article_jobs", {})
                    if jobs and all((Path(job["work"]) / "state.json").exists() for job in jobs.values()):
                        break
                    time.sleep(0.01)
                self.assertTrue(jobs)
                coordinator.kill()
                coordinator.join(2)
                with digest.lock(runtime_lock, blocking=False):
                    recovered = digest.Runner(self.config, saved)
                    recovered.recover_article_jobs()
                    self.assertTrue(all(digest.process_birth(job["pid"]) is None for job in jobs.values()))
                    self.assertTrue(recovered.state["candidates"]["article-0"]["pending_reads"])
            finally:
                if coordinator.is_alive():
                    coordinator.kill()
                coordinator.join()
                saved = digest.read_json(self.runner.path, {})
                if saved:
                    digest.Runner(self.config, saved).recover_article_jobs()

if __name__ == "__main__":
    unittest.main()
