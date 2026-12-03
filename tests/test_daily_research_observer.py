"""Run-local steering lifecycle and truthful read-only observation tests."""
import concurrent.futures
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from devtools import daily_research_digest as digest
from devtools import daily_research_observer as observer


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = {"report_dir": str(root / "reports"), "evidence_dir": str(root / "evidence"), "log_dir": str(root / "logs"), "lock_dir": str(root / "locks"), "scholaraio_config": str(root / "library/config.yaml"), "scholaraio_source": str(root / "source"), "sources": ["papers", "web"], "observation_minutes": {"daily": 30, "weekly": 60}, "context_files": [], "config_path": str(root / "config.json")}
        self.state = digest.initial_state(self.config, "2026-10-09")
        self.state["status"] = "running"
        self.runner = digest.Runner(self.config, self.state)
        self.key = "arxiv:2601.12345@2601.12345v1"
        self.state["candidates"][self.key] = {"identity": "arxiv:2601.12345", "version": "2601.12345v1", "url": "https://arxiv.org/abs/2601.12345v1", "title": "Candidate", "topics": ["R1"], "channels": ["papers"], "sources": [], "reads": []}
        self.runner.save()

    def submit(self, request_id="req", **values):
        return observer.submit(self.config, self.state["date"], self.state["run_id"], {"request_id": request_id, "instruction": "检查适用条件", **values})

    def test_submit_is_separate_idempotent_conflicts_rejected(self):
        before = self.runner.path.read_bytes()
        first = self.submit(candidate_ids=[self.key])
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(self.runner.path.read_bytes(), before)
        self.assertTrue(self.submit(candidate_ids=[self.key])["idempotent"])
        with self.assertRaisesRegex(ValueError, "different content"):
            self.submit(instruction="不同问题", candidate_ids=[self.key])

    def test_invalid_input_wrong_run_and_not_started(self):
        for payload in ({}, {"request_id": "../bad", "instruction": "x"}, {"request_id": "r", "instruction": " "}, {"request_id": "r", "instruction": "x", "candidate_ids": ["missing"]}, {"request_id": "r", "instruction": "x", "candidate_ids": "not-list"}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                observer.submit(self.config, self.state["date"], self.state["run_id"], payload)
        for get in (observer.monitor, digest.public_status):
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                get(self.config, self.state["date"], "2026-10-09-wrong")
            with self.assertRaisesRegex(ValueError, "not started"):
                get(self.config, "2026-10-10", "2026-10-10-missing")

    def test_terminal_request_boundary_and_idempotent_old_receipt(self):
        self.submit()
        self.assertFalse(observer.close(self.runner, "converged", unless_pending=True))
        observer.consume(self.runner)
        self.assertTrue(observer.close(self.runner, "converged", unless_pending=True))
        with self.assertRaisesRegex(ValueError, "completed or finalized"):
            self.submit("new")
        self.assertEqual(self.submit()["status"], "applied")
        self.assertEqual(self.submit()["result_status"], "not_asserted")

    def test_completed_and_finalized_legacy_runs_rejected(self):
        for fields in ({"status": "completed"}, {"research_finalized": True}, {"research_status": "completed"}):
            state = {**self.state, **fields}
            digest.write_json(self.runner.path, state)
            with self.assertRaisesRegex(ValueError, "completed or finalized"):
                self.submit()

    def test_concurrent_requests_survive_coordinator_saves(self):
        def submit(index):
            return self.submit("request-" + str(index))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            pending = [pool.submit(submit, index) for index in range(16)]
            for index in range(20):
                self.state["calls"] = index
                self.runner.save()
            receipts = [future.result() for future in pending]
        self.assertEqual(len(receipts), 16)
        self.assertNotIn("steering", digest.read_json(self.runner.path))
        self.assertEqual(len(observer.consume(self.runner)), 16)
        self.assertEqual(digest.read_json(self.runner.path)["calls"], 19)

    def test_interrupted_resume_consumes_once_and_retains_selected_intent(self):
        self.submit(candidate_ids=[self.key])
        resumed = digest.Runner(self.config, digest.read_json(self.runner.path))
        first = observer.consume(resumed)
        state = digest.read_json(self.runner.path)
        resumed = digest.Runner(self.config, state)
        second = observer.consume(resumed)
        self.assertEqual(first, second)
        queue = state["candidates"][self.key]["pending_reads"]
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["url"], self.state["candidates"][self.key]["url"])
        self.assertEqual(queue[0]["pages"], [])
        self.assertEqual(queue[0]["image_urls"], [])
        self.assertEqual(digest.read_json(resumed.work / "research-context.json")["user_adjustments"], first)

    def test_expired_pending_request_is_deferred_without_planner_calls(self):
        self.submit(candidate_ids=[self.key])
        self.state["research_deadline"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.runner.model = Mock(side_effect=AssertionError("No model at deadline"))
        self.runner.research()
        receipt = self.state["steering"]["req"]
        self.assertEqual(receipt["status"], "deferred")
        self.assertEqual(receipt["result_status"], "deferred")
        self.assertTrue(self.state["research_finalized"])

    def test_planner_boundary_and_body_scope_preserve_instruction(self):
        self.submit(candidate_ids=[self.key])
        plans = []
        batches = []
        def model(stage, payload):
            if stage == "analyze":
                return {"overview": "", "items": []}
            plans.append(payload)
            return {"searches": [], "reads": [], "stop": True, "completed_sources": [], "stop_reason": "done"}
        def read_articles(actions):
            batches.append(actions)
            for action in actions:
                self.state["actions"][digest.read_token(self.key, action["url"], action["pages"], action.get("image_urls"))] = {"candidate_id": self.key, "status": "success"}
            self.state["candidates"][self.key]["pending_reads"] = []
        self.runner.model = model
        self.runner.read_articles = read_articles
        self.runner.research_until_converged()
        self.assertEqual(plans[0]["user_adjustments"][0]["instruction"], "检查适用条件")
        self.assertIn("检查适用条件", batches[0][0]["reason"])
        self.assertEqual(self.state["steering"]["req"]["candidate_results"][self.key]["status"], "complete")
        self.assertEqual(self.state["steering"]["req"]["instruction_fulfillment"], "not_asserted")

    def test_request_during_final_plan_gets_another_boundary(self):
        plans = []
        def model(stage, payload):
            if stage == "analyze":
                return {"overview": "", "items": []}
            plans.append(payload)
            if len(plans) == 1:
                self.submit()
            return {"searches": [], "reads": [], "stop": True, "completed_sources": [], "stop_reason": "done"}
        self.runner.model = model
        self.runner.research_until_converged()
        self.assertEqual(len(plans), 2)
        self.assertEqual(plans[1]["user_adjustments"][0]["request_id"], "req")
        self.assertEqual(self.state["steering"]["req"]["status"], "applied")

    def test_existing_evidence_reused_does_not_assert_new_question_answered(self):
        candidate = self.state["candidates"][self.key]
        body = self.runner.work / "body.md"
        body.write_text("Saved source")
        assessment = {"read_level": "key_body", "explanation": "Old judgment"}
        candidate.update(assessment=assessment, reads=[{"path": str(body), "assessment": assessment}])
        self.state["actions"]["read:saved"] = {"candidate_id": self.key, "status": "success"}
        self.runner.save()
        self.submit(candidate_ids=[self.key])
        observer.consume(self.runner)
        observer.update_results(self.runner)
        self.assertEqual(candidate.get("pending_reads", []), [])
        self.assertEqual(self.state["steering"]["req"]["candidate_results"][self.key]["status"], "reused")
        self.assertEqual(self.state["steering"]["req"]["instruction_fulfillment"], "not_asserted")

    def test_monitor_no_writes_no_calls_process_identity_and_legacy_phase(self):
        self.state.update(pid=99999999, process_birth="old-birth")
        self.state["article_jobs"] = {"old": {"id": "old", "status": "running", "pid": os.getpid(), "process_birth": "wrong-birth", "work": str(self.runner.work), "candidate_ids": [self.key]}}
        self.runner.save()
        before = {str(path): path.stat().st_mtime_ns for path in self.runner.work.rglob("*")}
        with patch.object(digest.Runner, "call", side_effect=AssertionError("monitor call")), patch.object(digest, "write_json", side_effect=AssertionError("monitor write")):
            result = observer.monitor(self.config, self.state["date"], self.state["run_id"])
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["counts"]["article_jobs_unmerged"], 1)
        self.assertEqual(result["counts"]["article_processes_active"], 0)
        self.assertEqual(result["selected_active"], [])
        self.assertEqual(result["phase"]["name"], "available_saved_state")
        self.assertEqual({str(path): path.stat().st_mtime_ns for path in self.runner.work.rglob("*")}, before)

    def test_legacy_finalized_research_does_not_claim_publishing_finished(self):
        self.state.update(research_finalized=True, pid=os.getpid(), process_birth=digest.process_birth(os.getpid()))
        self.runner.save()
        result = observer.monitor(self.config, self.state["date"], self.state["run_id"])
        self.assertTrue(result["active"])
        self.assertEqual(result["phase"]["name"], "research_finalized")
        self.assertIn("历史发布阶段未记录", observer.markdown(result))

    def test_live_worker_and_bounded_display_retain_counts(self):
        candidate = self.state["candidates"][self.key]
        candidate["pending_reads"] = [{"reason": "Selected because of evidence"}]
        self.state["article_jobs"] = {"live": {"id": "live", "status": "running", "pid": os.getpid(), "process_birth": digest.process_birth(os.getpid()), "work": str(self.runner.work), "candidate_ids": [self.key]}}
        for index in range(9):
            self.state["candidates"]["alias-" + str(index)] = {**candidate, "assessment": {"read_level": "key_body", "explanation": "saved", "evidence": []}}
        self.runner.save()
        result = observer.monitor(self.config, self.state["date"], self.state["run_id"])
        self.assertEqual(result["counts"]["article_processes_active"], 1)
        self.assertEqual(result["counts"]["candidate_records"], 10)
        self.assertEqual(result["counts"]["unique_identities"], 1)
        self.assertEqual(result["counts"]["saved_body_assessments"], 9)
        self.assertEqual(len(result["findings"]), 5)
        self.assertEqual(result["selected_active"][0]["reason"], "Selected because of evidence")
        self.assertEqual(len(observer.monitor(self.config, self.state["date"], self.state["run_id"], details=True)["findings"]), 9)

    def test_attempt_snapshot_freezes_context_prompts_config_resume_deadline(self):
        root = self.runner.work / "project"
        prompts = root / "configs/prompts/daily_research_digest"
        prompts.mkdir(parents=True)
        (prompts / "plan.md").write_text("Initial prompt")
        (root / "context.md").write_text("Initial context")
        self.config.update(context_files=["context.md"], research_guidance="Daily preference")
        self.runner.ensure_research_deadline()
        deadline = self.state["research_deadline"]
        with patch.object(digest, "ROOT", root):
            self.runner.snapshot_attempt()
            first = self.state["execution_attempts"][-1]
            code = Path(first["code_path"])
            self.assertEqual((code / "daily_research_digest.py").read_text(), Path(digest.__file__).read_text())
            self.assertEqual((code / "daily_research_observer.py").read_text(), Path(observer.__file__).read_text())
            self.assertIn("dependencies are not frozen", first["code_basis"])
            (prompts / "plan.md").write_text("Changed prompt")
            (root / "context.md").write_text("Changed context")
            self.assertEqual(self.runner.context()["context.md"], "Initial context")
            self.assertEqual(self.runner.context()["research_guidance"], "Daily preference")
            self.assertEqual((self.runner.prompt_directory / "plan.md").read_text(), "Initial prompt")
            resumed = digest.Runner({**self.config, "research_guidance": "Next preference"}, digest.read_json(self.runner.path))
            resumed.snapshot_attempt()
        self.assertEqual(resumed.context()["context.md"], "Changed context")
        self.assertEqual(resumed.context()["research_guidance"], "Next preference")
        self.assertEqual(resumed.state["research_deadline"], deadline)
        self.assertEqual(digest.read_json(Path(first["config_path"]))["research_guidance"], "Daily preference")
        self.assertEqual(len(resumed.state["execution_attempts"]), 2)

    def test_default_text_is_excerpted_and_new_request_not_hidden(self):
        long_text = "条件" * 1000
        candidate = self.state["candidates"][self.key]
        candidate["assessment"] = {"read_level": "key_body", "explanation": long_text, "relevance": long_text, "conditions": long_text, "evidence": [{"location": long_text}], "focus": True}
        self.runner.save()
        for index in range(7):
            self.submit("old-" + str(index))
        observer.consume(self.runner)
        self.submit("latest", instruction=long_text)
        value = observer.monitor(self.config, self.state["date"], self.state["run_id"])
        self.assertEqual(value["requests"][0]["request_id"], "latest")
        self.assertTrue(value["findings"][0]["explanation"].endswith("…"))
        self.assertLessEqual(len(value["findings"][0]["explanation"]), 161)
        self.assertLessEqual(len(value["findings"][0]["relevance"]), 101)
        self.assertLessEqual(len(value["findings"][0]["evidence"][0]["location"]), 161)
        details = observer.monitor(self.config, self.state["date"], self.state["run_id"], details=True)
        self.assertEqual(details["findings"][0]["explanation"], long_text)
        self.assertEqual(len(details["requests"]), 8)

    def mock_publishing(self):
        self.state["report_path"] = str(self.runner.work / "report.md")
        self.runner.report = Mock()
        self.runner.ingest = Mock()
        self.runner.watermarks = Mock()
        self.runner.notify = Mock()

    def test_finalize_publishing_uses_saved_context_when_current_file_missing(self):
        self.mock_publishing()
        self.config["context_files"] = ["missing-context.md"]
        digest.write_json(self.runner.work / "research-context.json", {"saved": "actual prior input"})
        self.runner.context = Mock(side_effect=AssertionError("Publishing must not read new research context"))
        self.runner.execute(finish_research=True)
        self.runner.context.assert_not_called()
        self.assertTrue(self.state["research_finalized"])
        attempt = self.state["execution_attempts"][-1]
        self.assertEqual(digest.read_json(Path(attempt["context_path"]))["saved"], "actual prior input")
        self.assertEqual(self.state["phase"]["name"], "finished")

    def test_snapshot_failure_reaches_execution_error_handling(self):
        self.mock_publishing()
        self.runner.snapshot_attempt = Mock(side_effect=OSError("Unreadable research context"))
        self.runner.research = Mock()
        self.runner.execute()
        self.runner.research.assert_not_called()
        self.runner.notify.assert_called_once()
        self.assertIn("Unreadable research context", self.state["execution_error"])
        self.assertEqual(self.state["research_status"], "failed")

    def test_explicit_partial_research_resume_reopens_new_requests_only(self):
        self.mock_publishing()
        self.submit()
        observer.close(self.runner, "Previous boundary")
        self.state.update(status="partial", research_status="partial")
        self.runner.save()
        def research():
            receipt = self.submit("new-after-resume")
            self.assertEqual(receipt["status"], "accepted")
            applied = observer.consume(self.runner)
            self.assertEqual([request["request_id"] for request in applied], ["new-after-resume"])
            observer.close(self.runner, "New boundary")
        self.runner.research = research
        self.runner.execute()
        self.assertEqual(self.state["steering"]["req"]["status"], "deferred")
        self.assertEqual(self.state["steering"]["new-after-resume"]["status"], "applied")

    def test_cli_monitor_and_stdin_steer(self):
        import io
        import sys
        with patch.object(digest, "load_config", return_value=self.config), patch.object(sys, "argv", ["digest", "steer", "--run-id", self.state["run_id"], "--input", "-"]), patch.object(sys, "stdin", io.StringIO(json.dumps({"request_id": "cli", "instruction": "Read conditions"}))), patch.object(sys, "stdout", io.StringIO()) as output:
            digest.main()
        self.assertEqual(json.loads(output.getvalue())["status"], "accepted")
        with patch.object(digest, "load_config", return_value=self.config), patch.object(sys, "argv", ["digest", "monitor", "--run-id", self.state["run_id"], "--format", "markdown"]), patch.object(sys, "stdout", io.StringIO()) as output:
            digest.main()
        self.assertIn("cli：accepted", output.getvalue())


if __name__ == "__main__":
    unittest.main()
