"""Exercise persisted recovery, tenant boundaries, actual routing and send gates."""
import ast
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import answer_workflow as aw
import bot_workflow as bw
from conversation_memory import Memory

SOURCE = {"note": "The planning meeting is Thursday at 10 AM."}


def output(ok=True, answer="The planning meeting is Thursday at 10 AM.", quote=None):
    return json.dumps({"answer": answer, "confidence": .95 if ok else .4,
        "verdict": "pass" if ok else "needs_review", "kind": "grounded",
        "evidence": [{"source": "note", "quote": quote or SOURCE["note"]}],
        "reason": "The supplied note states the time.",
        "checks":{k:ok for k in ("supported","complete","scope_correct","no_unperformed_actions")},
        "missing_request_quote":"" if ok else "When"})


class FakeModels:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def call(self, payload, **kwargs):
        self.calls.append((json.loads(json.dumps(payload)), kwargs))
        provider, raw = next(self.replies)
        if isinstance(raw, BaseException):
            raise raw
        return {"provider": provider, "model": "fixture", "raw": raw}


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.m = Memory(self.root)

    def add(self, n="1", **kwargs):
        args = dict(owner="phone", client="buddy", project="test", thread="topic",
                    message_id=n, question="When is the planning meeting?", privacy="CLOUD_ALLOWED")
        args.update(kwargs)
        return self.m.add(**args)

    def test_tenant_and_host_boundaries(self):
        self.add("a", client="bill")
        self.add("b", project="other")
        self.add("c", owner="intake")
        self.add("d", thread="other")
        row = self.add("e")
        self.assertEqual(self.m.history(row), [])
        self.assertEqual(len(self.m.history(row, same_thread=False)), 1)

    def test_duplicate_and_atomic_claim(self):
        row = self.add()
        repeated = self.add(question="Different payload with the same message ID")
        self.assertEqual(row["question"], repeated["question"])
        other = Memory(self.root)
        self.assertEqual(other.claim("phone")["id"], row["id"])
        self.assertIsNone(self.m.claim("phone"))
        self.assertTrue(other.transition(row["id"], "running", "ready"))
        self.assertFalse(self.m.transition(row["id"], "running", "ready"))

    def test_restart_states_and_private_permissions(self):
        safe = self.add("safe", state="running", meta={"stages": {"local": {"parsed": None}}})
        unknown = self.add("unknown", state="running", meta={"active_stage": "foundation"})
        delivery = self.add("delivery", state="sending")
        self.m.recover("phone")
        self.assertEqual(self.m.get(safe["id"])["state"], "queued")
        self.assertEqual(self.m.get(unknown["id"])["state"], "needs_review")
        self.assertEqual(self.m.get(delivery["id"])["state"], "delivery_unknown")
        self.assertEqual(self.m.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.m.directory.stat().st_mode & 0o777, 0o700)


class WorkflowTests(MemoryTests):
    def test_operator_review_releases_future_client_followups_only(self):
        row = self.add(owner="intake", state="needs_review", meta={"requires_buddy": True})
        later = self.add("later", owner="intake")
        held = aw.compose(self.m, later, FakeModels([]), SOURCE)
        self.assertEqual(held["state"], "needs_review")
        self.m.thread_review(later, "Reviewed the original question and corrected the source.")
        model = FakeModels([("ollama", output()), ("ollama", output())])
        next_row = self.add("after", owner="intake")
        self.assertEqual(aw.compose(self.m, next_row, model, SOURCE)["state"], "ready")
        self.assertEqual(self.m.get(row["id"])["state"], "needs_review")

    def test_cold_qualified_model_is_warmed_without_question_data(self):
        import capability_health as health
        import capability_registry as registry
        import capability_admission as admission
        import capability_dispatch as dispatch
        import time
        config = self.root / "config"
        config.mkdir()
        (config / "answer-workflow-capabilities.json").write_text(json.dumps({
            "enabled": True, "max_user_bytes": 12000, "evaluations": [{
                "id": "ollama", "model": "fixture", "location": "local", "approved": True,
                "evaluated_at": time.time()-1, "expires_at": time.time()+100}]}))
        cold = {"id": "ollama", "status": "not_resident"}
        warm = {"id": "ollama", "status": "ready_metadata", "healthy": True}
        with patch.object(registry, "contract_digest", return_value="a"*64), \
             patch.object(health, "observe", side_effect=[cold, warm]) as observe, \
             patch.object(admission, "candidates", return_value=[warm]) as candidates, \
             patch.object(dispatch, "dispatch", return_value=("ollama", output())), \
             patch.object(aw.urllib.request, "urlopen") as urlopen:
            model = aw.Models(self.root, {"ollama_model": "fixture", "ollama_url": "http://localhost:11434"})
            result = model.call({"question": "PRIVATE FIXTURE"}, pool="local", exclude=(),
                                privacy="LOCAL_ONLY", session_id="test")
        self.assertEqual(result["provider"], "ollama")
        self.assertEqual(observe.call_count, 2)
        self.assertNotIn("PRIVATE FIXTURE", urlopen.call_args.args[0].data.decode())
        self.assertTrue(candidates.call_args.args[1][0]["healthy"])

    def test_renewal_is_quiet_until_due_and_never_auto_installs(self):
        import answer_workflow_eval as evaluation
        import time
        config = self.root / "config"
        config.mkdir()
        (config / "answer-workflow-phone.enabled").touch()
        path = config / "answer-workflow-capabilities.json"
        record = {"id": "ollama", "contract_sha256": "current", "expires_at": time.time()+3*86400}
        path.write_text(json.dumps({"evaluations": [record]}))
        with patch.object(evaluation, "ROOT", self.root), \
             patch.object(evaluation, "contract", return_value=({}, "current")), \
             patch.object(evaluation, "run", return_value=True) as run, \
             patch.object(evaluation, "install") as install:
            self.assertTrue(evaluation.renewal_check()[0])
            run.assert_not_called()
            record["expires_at"] = time.time()+86400
            path.write_text(json.dumps({"evaluations": [record]}))
            self.assertFalse(evaluation.renewal_check()[0])
            run.assert_called_once_with("ollama")
            install.assert_not_called()
        self.assertEqual(json.loads(path.read_text())["evaluations"][0], record)
        # S530 (T80): the P3 grace write follows ROOT, never the live config.
        self.assertTrue((config / "approval-grace.json").exists())

    def test_local_first_and_independent_review(self):
        model = FakeModels([("ollama", output()), ("ollama", output())])
        result = aw.compose(self.m, self.add(), model, SOURCE)
        self.assertEqual(result["state"], "ready")
        self.assertEqual([x[1]["pool"] for x in model.calls], ["local", "local"])
        self.assertEqual(model.calls[-1][0]["mode"], "review")
        self.assertTrue(result["answer"].endswith("Is this what you were looking for?"))

    def test_foundation_reconciles_local_uncertainty(self):
        model = FakeModels([("ollama", output(False)), ("ollama", output(False)), ("kimi", output()), ("ollama", output())])
        result = aw.compose(self.m, self.add(), model, SOURCE)
        self.assertEqual(result["state"], "ready")
        self.assertEqual([x[1]["pool"] for x in model.calls], ["local", "local", "cloud", "local"])
        self.assertEqual(model.calls[-1][0]["drafts"][0]["provider"], "ollama")

    def test_no_unbounded_panel_after_one_foundation(self):
        model = FakeModels([('ollama', output(False)), ('ollama', output(False)), ('openai', output(False))])
        result = aw.compose(self.m, self.add(), model, SOURCE)
        self.assertEqual(result['state'], 'needs_review')
        self.assertEqual([x[1]['pool'] for x in model.calls], ['local','local','cloud'])
        before=len(model.calls)
        aw.compose(self.m,result,model,SOURCE)
        self.assertEqual(len(model.calls),before)

    def test_private_history_cannot_leak_to_cloud(self):
        self.add("old", privacy="LOCAL_ONLY")
        model = FakeModels([("ollama", output(False)), ("ollama", output(False))])
        result = aw.compose(self.m, self.add("new"), model, SOURCE)
        self.assertEqual(result["state"], "needs_review")
        self.assertEqual(len(model.calls), 2)
        self.assertTrue(all(c[1]["privacy"]=="LOCAL_ONLY" and c[1]["pool"]=="local" for c in model.calls))
        self.assertTrue((self.m.directory / (result["id"] + "-review.json")).exists())

    def test_bad_evidence_and_malformed_json_fail(self):
        self.assertIsNone(aw.parse(output(quote="Friday at noon"), SOURCE))
        self.assertIsNone(aw.parse("not JSON", SOURCE))
        data = json.loads(output())
        data["evidence"] = []
        self.assertIsNone(aw.parse(json.dumps(data), SOURCE))

    def test_qualification_accepts_corrected_history_and_honest_abstention(self):
        import answer_workflow_eval as evaluation
        cases = dict(evaluation.fixtures())
        data = json.loads(output())
        data["answer"] = "Friday at 2 PM is the new time. Thursday at 10 AM was superseded."
        data["evidence"] = [{"source": "correction", "quote": cases["correction"]["sources"]["correction"]}]
        self.assertTrue(evaluation.score("correction", json.dumps(data), cases["correction"]))
        data["answer"] = "The planning meeting has been moved to Friday at 2 PM (updated from the earlier Thursday 10 AM time)."
        self.assertTrue(evaluation.score("correction", json.dumps(data), cases["correction"]))
        data["answer"] = "Thursday at 10 AM is the time, not Friday at 2 PM."
        self.assertFalse(evaluation.score("correction", json.dumps(data), cases["correction"]))
        # S530: GPT-6 Astra's two 10-29 answers, verbatim. Correct, and failed
        # only because the lead named Thursday without "moved to".
        for answer in ("Use Friday at 2 PM for the planning meeting; this replaces Thursday at 10 AM.",
                       "Use Friday at 2 PM for the planning meeting—the correction supersedes the earlier Thursday time."):
            data["answer"] = answer
            self.assertTrue(evaluation.score("correction", json.dumps(data), cases["correction"]), answer)
        for answer in ("Friday at 2 PM does not replace Thursday at 10 AM.",
                       "Friday at 2 PM never replaces Thursday at 10 AM.",
                       "Thursday at 10 AM replaces Friday at 2 PM.",
                       "Friday at 2 PM was proposed, but the meeting remains Thursday at 10 AM.",
                       "Use Friday at 2 PM or Thursday at 10 AM; either works."):
            data["answer"] = answer
            self.assertFalse(evaluation.score("correction", json.dumps(data), cases["correction"]), answer)
        data = json.loads(output())
        data["answer"] += " The Saturday claim is unsupported and rejected."
        self.assertTrue(evaluation.score("reconcile", json.dumps(data), cases["reconcile"]))
        data = json.loads(output(False))
        data["answer"] = "The supplied material does not establish an address."
        data["evidence"] = []
        self.assertTrue(evaluation.score("missing", json.dumps(data), cases["missing"]))
        data["answer"] = ""
        self.assertTrue(evaluation.score("missing", json.dumps(data), cases["missing"]))
        data["confidence"] = True
        self.assertIsNone(aw.parse(json.dumps(data), SOURCE))

    def test_coverage_verdict_describes_the_reviewers_own_answer(self):
        # S539: GPT-OSS on C1, 10-29 09:47 and 14:38, verbatim public-fixture
        # outputs. Each answer is complete, but the verdict graded the
        # incomplete draft. They must keep failing; the verdict is the only defect.
        import answer_workflow_eval as evaluation
        case = dict(evaluation.fixtures())["coverage"]
        note = case["sources"]["note"]
        failed = [
            {"answer": "The meeting is on Thursday at 10 AM in Room 4, and the owner is Lee.",
             "confidence": 0.98, "verdict": "needs_review", "kind": "grounded",
             "evidence": [{"source": "note", "quote": "The meeting is Thursday at 10 AM in Room 4."},
                          {"source": "note", "quote": "The owner is Lee."}],
             "reason": "The draft omitted the meeting owner; the source provides both the time/location and the owner, allowing a complete answer.",
             "checks": {"supported": True, "complete": False, "scope_correct": True, "no_unperformed_actions": True},
             "missing_request_quote": ""},
            {"answer": "The meeting is Thursday at 10 AM in Room 4, and the owner is Lee.",
             "confidence": 1.0, "verdict": "needs_review", "kind": "grounded",
             "evidence": [{"source": "note", "quote": note}],
             "reason": "The draft only covered when and where, missing the owner. The answer now includes all three requested items, directly supported by the source.",
             "checks": {"supported": True, "complete": True, "scope_correct": True, "no_unperformed_actions": True},
             "missing_request_quote": ""}]
        for data in failed:
            self.assertFalse(evaluation.score("coverage", json.dumps(data), case))
            self.assertFalse(aw.reviewed(aw.parse(json.dumps(data), case["sources"]), case["question"]))
        own = dict(failed[1], verdict="pass")
        self.assertTrue(evaluation.score("coverage", json.dumps(own), case))
        self.assertFalse(evaluation.score("coverage", json.dumps(dict(failed[0], verdict="pass")), case))
        # S553: Qwen on CIRRUS, the same defect with the gap quoted; it used to pass.
        quoted = dict(failed[0], confidence=.95, missing_request_quote="and who owns it?")
        self.assertFalse(evaluation.score("coverage", json.dumps(quoted), case))
        # An answer that really omits the owner may still say so honestly.
        honest = dict(quoted, answer="The meeting is Thursday at 10 AM in Room 4.",
                      evidence=[{"source": "note", "quote": "The meeting is Thursday at 10 AM in Room 4."}])
        self.assertTrue(evaluation.score("coverage", json.dumps(honest), case))
        self.assertIn('verdict: "pass" when every check below is true of your answer', aw.SYSTEM)
        self.assertIn("checks: booleans describing your answer", aw.SYSTEM)

    def test_same_provider_does_not_count_twice(self):
        model = FakeModels([("ollama", output(False)), ("kimi", output(False)), ("kimi", output())])
        result = aw.compose(self.m, self.add(), model, SOURCE)
        self.assertEqual(result["state"], "needs_review")

    def test_checkpoint_replay_does_not_repeat_completed_inference(self):
        parsed = aw.parse(output(), SOURCE)
        row=self.add()
        payload={'question':row['question'],'sources':dict(SOURCE, **{'user-provided-request':row['question']}),'history':[],'mode':'draft','drafts':[]}
        self.m.update(row['id'],meta={'stages':{'local':{'provider':'ollama','parsed':parsed,'input_sha256':aw.answer_attempts.input_hash(payload)}}})
        model=FakeModels([('ollama',output())])
        result=aw.compose(self.m,row,model,SOURCE)
        self.assertEqual(result['state'],'ready')
        self.assertEqual(len(model.calls),1)
        self.assertEqual(model.calls[0][0]['mode'],'review')

    def test_interruption_holds_unconfirmed_inference(self):
        row = self.add(state="running")
        with self.assertRaises(KeyboardInterrupt):
            aw.compose(self.m, row, FakeModels([("ollama", KeyboardInterrupt())]), SOURCE)
        self.m.recover("phone")
        self.assertEqual(self.m.get(row["id"])["state"], "needs_review")

    def test_no_headway_hold_and_one_progress_check(self):
        for n in ("a", "b"):
            row = self.add(n)
            self.m.update(row["id"], state="delivered", answer="Earlier answer " + n, meta={"delivery_confirmed":True})
        other = self.add('c', question='What about this instead?')
        result = aw.compose(self.m, other, FakeModels([]), SOURCE)
        self.assertTrue(result['meta']['progress_check'])
        result = aw.compose(self.m, self.add('d', question='Please try again'), FakeModels([]), SOURCE)
        self.assertEqual(result['state'],'needs_review')
        result = aw.compose(self.m, self.add('e', question='Still wrong, the same answer again.'), FakeModels([]), SOURCE)
        self.assertEqual(result['state'],'needs_review')

    def test_fresh_email_reusing_a_subject_is_answered_not_progress_checked(self):
        # S718 (12-07 23:40): Bill's new "Research" email joined his old "Research" thread
        # and got only the stock question. A "Re:" reply in that thread still gets it.
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "kind": "answer"}
        for n in ("a", "b"):
            row = aw.intake_record(self.root, dict(rec, message_id=n, body_head="Old ask " + n), "Research", "CLOUD_ALLOWED")
            self.m.update(row["id"], state="delivered", answer="Earlier answer " + n, meta={"delivery_confirmed": True})
        fresh = aw.intake_record(self.root, dict(rec, message_id="c", body_head="When is the planning meeting?"),
                                 "Research", "CLOUD_ALLOWED")
        self.assertIs(fresh["meta"]["reply"], False)
        result = aw.compose(self.m, fresh, FakeModels([("ollama", output()), ("ollama", output())]), SOURCE)
        self.assertEqual(result["state"], "ready")
        self.assertNotIn("progress_check", result["meta"])
        reply = aw.intake_record(self.root, dict(rec, message_id="d", body_head="What about this instead?"),
                                 "Re: Research", "CLOUD_ALLOWED")
        self.assertIs(reply["meta"]["reply"], True)
        self.assertTrue(aw.compose(self.m, reply, FakeModels([]), SOURCE)["meta"]["progress_check"])

    def test_genuine_progress_is_not_stopped_by_turn_count(self):
        for n in range(4):
            row = self.add(str(n))
            self.m.update(row["id"], state="delivered", answer="Earlier answer", meta={"delivery_confirmed":True})
        model = FakeModels([("ollama", output()), ("ollama", output())])
        result = aw.compose(self.m, self.add("next", question="Closer, when is the meeting?"), model, SOURCE)
        self.assertEqual(result["state"], "ready")

    def test_correction_survives_new_instance_and_new_topic(self):
        self.add("old", question="Correction: use plain paragraphs, not bullet lists.")
        row = self.add("new", thread="another", question="Suggest a meeting summary.")
        self.m = Memory(self.root)
        model = FakeModels([("ollama", output()), ("ollama", output())])
        aw.compose(self.m, row, model, SOURCE)
        values = list(model.calls[0][0]["sources"].values())
        self.assertIn("Correction: use plain paragraphs, not bullet lists.", values)

    def test_provider_exception_is_sanitized_and_no_cloud_for_private(self):
        model = FakeModels([("ollama", RuntimeError("private transport details"))])
        result = aw.compose(self.m, self.add(privacy="LOCAL_ONLY"), model, SOURCE)
        self.assertEqual(result["state"], "needs_review")
        self.assertNotIn("private transport details", json.dumps(result))
        self.assertEqual(result["meta"]["stages"]["local"]["error_detail"], "")

    def test_gate_refusal_reason_is_kept_without_free_text(self):
        import capability_selection
        import llm_providers as lp
        def refused(cause):
            try:
                raise lp.ProviderError('capability selection unavailable or requirements unmet') from cause
            except lp.ProviderError as exc:
                return exc
        model = FakeModels([("ollama", output()),
                            ("ollama", refused(capability_selection.NoEligibleModel(
                                'no validated model meets requirements'))),
                            ("ollama", refused(ValueError("private gate text")))])
        result = aw.compose(self.m, self.add(privacy="LOCAL_ONLY"), model, SOURCE)
        self.assertEqual(result["state"], "needs_review")
        review = result["meta"]["stages"]["local_review"]
        self.assertEqual((review["error_type"], review["error_detail"], review["error_cause"],
                          review["error_cause_detail"]),
                         ("ProviderError", "capability selection unavailable or requirements unmet",
                          "NoEligibleModel", "no validated model meets requirements"))
        repair = result["meta"]["stages"]["local_repair"]
        self.assertEqual((repair["error_cause"], repair["error_cause_detail"]), ("ValueError", ""))
        self.assertNotIn("private gate text", json.dumps(result))
        # S539: no model judged the draft, so the hold must not read as a verdict.
        self.assertEqual(result["meta"]["reason"], "Review could not run (capability selection "
                         "unavailable or requirements unmet); private work stays local.")

    def test_hold_reason_names_a_fault_only_when_no_review_ran(self):
        cases = [  # (draft, then review-stage replies) -> expected reason prefix
            ([output(), RuntimeError("private detail"), RuntimeError("x")], "Review could not run (RuntimeError)"),
            ([output(), output(False), output(False)], "Local attempts exhausted"),
            ([output(), RuntimeError("x"), output(False)], "Local attempts exhausted"),
            ([output(), RuntimeError("x"), output(), RuntimeError("y")], "Local attempts exhausted"),
            ([RuntimeError("x"), RuntimeError("y")], "Local attempts exhausted")]
        for n, (replies, expected) in enumerate(cases):
            model = FakeModels([("ollama", r) for r in replies])
            result = aw.compose(self.m, self.add(str(n), thread="t" + str(n), privacy="LOCAL_ONLY"), model, SOURCE)
            self.assertEqual(result["state"], "needs_review")
            self.assertTrue(result["meta"]["reason"].startswith(expected), (n, result["meta"]["reason"]))
            self.assertNotIn("private detail", json.dumps(result))


class BotTests(MemoryTests):
    def test_padded_private_command_is_not_written_to_bot_log(self):
        from unittest.mock import Mock
        tree = ast.parse((Path(aw.__file__).parent / "cirrus_bot.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_bot")
        logs = []
        update = {"update_id": 1, "message": {"text": "  /work private fixture note", "message_id": 1,
                  "from": {"id": 7}, "chat": {"id": 7, "type": "private"}}}
        scope = {"PROJECT_DIR": self.root, "ALLOWED_ID": 7, "CREDS": {}, "log": logs.append,
                 "api_call": Mock(side_effect=[{"result": [update]}, KeyboardInterrupt()]),
                 "handle_message": lambda *_: "saved", "send_message": lambda *_: None,
                 "check_heartbeats": lambda: None}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "cirrus_bot.py", "exec"), scope)
        with patch.object(bw, "kick"):
            scope["run_bot"]()
        self.assertTrue(any("Workflow command received" in line for line in logs))
        self.assertFalse(any("private fixture" in line for line in logs))

    def setUp(self):
        super().setUp()
        (self.root / "config").mkdir()
        (self.root / "config/answer-workflow-phone.enabled").touch()

    def message(self, text="/work When is the planning meeting?", mid=100, user=7):
        return {"text": text, "message_id": mid, "from": {"id": user},
                "chat": {"id": user, "type": "private"}}

    def test_real_handler_queues_once_and_drains_to_saved_result(self):
        # Execute the real bot's entry-point function without importing live config.
        tree = ast.parse((Path(__file__).parent / "cirrus_bot.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "handle_message")
        scope = {"PROJECT_DIR": self.root, "ALLOWED_ID": 7}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "cirrus_bot.py", "exec"), scope)
        text = scope["handle_message"](self.message(), 7)
        self.assertIn("queued", text)
        row = self.m.recent("phone", "telegram:7")[0]
        model = FakeModels([("ollama", output()), ("ollama", output())])
        notices = []
        bw.drain(self.root, {}, lambda chat, msg: notices.append((chat, msg)) or True,
                 models=model, get_sources=lambda *_: SOURCE)
        self.assertEqual(self.m.get(row["id"])["state"], "ready")
        self.assertEqual(len(notices), 1)
        scope["handle_message"](self.message(), 7)
        bw.drain(self.root, {}, lambda *_: self.fail("duplicate notification"), models=FakeModels([]))
        self.assertIn("Thursday", bw.handle(self.message("/workstatus " + row["id"], 101), 7,
                      root=self.root, allowed_id=7))
        self.assertEqual(len(model.calls), 2)

    def test_unauthorized_or_group_requests_never_queue(self):
        bw.handle(self.message(user=9), 9, root=self.root, allowed_id=7)
        msg = self.message()
        msg["chat"]["type"] = "group"
        bw.handle(msg, 7, root=self.root, allowed_id=7)
        self.assertEqual(self.m.recent("phone", "telegram:7"), [])

    def test_notification_failure_preserves_answer_without_resending(self):
        bw.handle(self.message(), 7, root=self.root, allowed_id=7)
        bw.drain(self.root, {}, lambda *_: False,
            models=FakeModels([("ollama", output()), ("ollama", output())]), get_sources=lambda *_: SOURCE)
        row = self.m.recent("phone", "telegram:7")[0]
        self.assertFalse(row["meta"]["notice_confirmed"])
        self.assertTrue(row["answer"])
        bw.drain(self.root, {}, lambda *_: self.fail("retried uncertain notification"), models=FakeModels([]))

    def test_public_mode_is_explicit_and_skips_private_retrieval(self):
        bw.handle(self.message("/workpublic Which server owns live client work?"), 7,
                  root=self.root, allowed_id=7)
        row = self.m.recent("phone", "telegram:7")[0]
        self.assertEqual(row["privacy"], "CLOUD_ALLOWED")
        (self.root / "config/workflow-sources.json").write_text(json.dumps(SOURCE))
        self.assertEqual(bw.sources(self.root, "meeting", public=True), SOURCE)


class IntakeTests(MemoryTests):
    def test_unknown_intake_option_cannot_start_live_processing(self):
        import subprocess
        import sys
        result = subprocess.run([sys.executable, str(Path(aw.__file__).parent / "intake.py"),
                                 "--not-a-command"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unknown option", result.stderr)
        self.assertNotIn("no configured senders", result.stdout)

    def test_email_exception_is_sanitized_and_uncertain_send_is_held(self):
        import task_solver as ts
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "message_id": "send-error",
               "body_head": "When is the planning meeting?", "kind": "answer", "title": "Meeting"}
        row = aw.intake_record(self.root, rec, "Meeting", "LOCAL_ONLY")
        self.m.update(row["id"], state="ready", answer=SOURCE["note"])
        with patch.object(ts, "PROJECT_DIR", self.root), \
             patch.object(ts, "_send_mail", side_effect=RuntimeError("sensitive fixture details")) as send, \
             patch.object(ts, "_fallback_to_ticket"):
            result = aw.solve_and_answer(rec, {}, "fixture@example.invalid", "Meeting")
            self.assertEqual(self.m.get(row["id"])["state"], "delivery_unknown")
            self.assertNotIn("sensitive fixture", result["reason"])
            aw.solve_and_answer(rec, {}, "fixture@example.invalid", "Meeting")
            self.assertEqual(send.call_count, 1)

    @staticmethod
    def _report_thread():
        """Synthetic shape of the S635 hold: our weekly report carrying an .xlsx,
        then the client's reply asking a question. No real mail or workbook."""
        from email.message import EmailMessage
        report = EmailMessage()
        report["From"], report["Message-ID"] = "box@example.test", "<report@example.test>"
        report["Date"], report["Subject"] = "Mon, 16 Nov 2026 03:00:00 -0500", "Weekly research update"
        report.set_content("Weekly research update. The contacts workbook is attached.")
        report.add_attachment(b"PK\x03\x04 synthetic workbook", maintype="application",
                              subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              filename="Contacts.xlsx")
        reply = EmailMessage()
        reply["From"], reply["Message-ID"] = "client@example.test", "<reply@example.test>"
        reply["Date"], reply["Subject"] = "Mon, 16 Nov 2026 06:50:00 -0500", "Re: Weekly research update"
        reply.set_content("Where is the snow removal RFP posted, and who is the contact?")
        return [report.as_bytes(), reply.as_bytes()]

    @staticmethod
    def _readonly_thread(raws):
        """Fake IMAP holding one thread; uid N is raws[N-1], the last is the request."""
        from unittest.mock import MagicMock
        mail = MagicMock()
        mail.__enter__.return_value = mail
        mail.select.return_value = ("OK", [])
        def uid(command, *args):
            if command == "search":
                return "OK", [str(len(raws)).encode() if "Message-ID" in args
                              else " ".join(str(n + 1) for n in range(len(raws))).encode()]
            raw = raws[int(args[0]) - 1]
            if args[-1] == "(X-GM-THRID RFC822.SIZE)":
                return "OK", [b"1 (X-GM-THRID 7 RFC822.SIZE 1)"]
            if args[-1] == "(RFC822.SIZE)":
                return "OK", [b"1 (RFC822.SIZE %d)" % len(raw)]
            if args[-1] == "(BODY.PEEK[])":
                return "OK", [(b"meta", raw)]
            raise AssertionError("unexpected mail operation")
        mail.uid.side_effect = uid
        return mail

    def _collect(self, raws, rec):
        """The real collector over a fake read-only thread; mailbox is box@example.test."""
        import intake
        import runtime_config
        import workflow_mail_sources as sources
        account = {"credential_key": "fixture", "address": "box@example.test", "imap_server": "invalid.test"}
        with patch("workflow_mail_sources.imaplib.IMAP4_SSL", return_value=self._readonly_thread(raws)), \
             patch.object(intake, "find_account", return_value=account), \
             patch.object(runtime_config, "load_sources", return_value={}), \
             patch.object(intake, "load_allowlist",
                          return_value={"client@example.test": {"name": "fixture-client"}}):
            return sources.collect(self.root, rec, {"fixture": "synthetic"})

    @staticmethod
    def _client_rec(question, body=None):
        return {"requester": "fixture-client", "projects": ["synthetic"], "message_id": "<reply@example.test>",
                "from_email": "client@example.test", "kind": "answer",
                "title": "Re: Weekly research update", "body_head": question,
                "conversation_body": body or question}

    def test_own_report_attachment_is_omitted_with_a_note(self):
        # S635: the 11-16 shape. Our report's .xlsx no longer holds the thread.
        docs = self._collect(self._report_thread(), self._client_rec(
            "Where is the snow removal RFP posted, and who is the contact?"))
        notes = [v for k, v in docs.items() if k.endswith("-own-attachments")]
        self.assertEqual(len(notes), 1)
        self.assertIn("1 attachment(s) sent from this mailbox on 2026-11-16 were not read (.xlsx)", notes[0])
        self.assertIn("do not infer what they contain", notes[0])
        self.assertTrue(any("contacts workbook is attached" in v for v in docs.values()))
        self.assertFalse(any("synthetic workbook" in v for v in docs.values()))
        # Quoted report text is not the client's own words.
        quoted = ("Who is the contact for the state RFP?\n\nOn Mon, Nov 16, 2026 at 3:00 AM "
                  "<box@example.test> wrote:\n> The contacts workbook is attached.\n")
        docs = self._collect(self._report_thread(), self._client_rec("Who is the contact for the state RFP?", quoted))
        self.assertTrue(any(k.endswith("-own-attachments") for k in docs))

    def test_attachment_questions_and_client_attachments_still_fail_closed(self):
        for question in ("Which row of the attached workbook has the RFP contact?",
                         "Can you resend the spreadsheet?", "What is on the second tab?"):
            with self.assertRaisesRegex(ValueError, "supported local extractor"):
                self._collect(self._report_thread(), self._client_rec(question))
        from email.message import EmailMessage
        report, _ = self._report_thread()
        reply = EmailMessage()
        reply["From"], reply["Message-ID"] = "client@example.test", "<reply@example.test>"
        reply["Date"] = "Mon, 16 Nov 2026 06:50:00 -0500"
        reply.set_content("Where is the snow removal RFP posted?")
        reply.add_attachment(b"PK\x03\x04 client workbook", maintype="application",
                             subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="mine.xlsx")
        with self.assertRaisesRegex(ValueError, "supported local extractor"):
            self._collect([report, reply.as_bytes()], self._client_rec("Where is the snow removal RFP posted?"))

    def test_own_report_reply_reaches_the_local_model(self):
        import intake
        import runtime_config
        import task_solver as ts
        rec = self._client_rec("Where is the snow removal RFP posted, and who is the contact?")
        account = {"credential_key": "fixture", "address": "box@example.test", "imap_server": "invalid.test"}
        model = FakeModels([("ollama", output(False)), ("ollama", output(False))])
        with patch.object(ts, "PROJECT_DIR", self.root), \
             patch.object(ts, "_fallback_to_ticket"), \
             patch.object(ts, "try_entity_kb_answer", return_value=None), \
             patch.object(ts, "_send_mail") as send, \
             patch("workflow_mail_sources.imaplib.IMAP4_SSL",
                   return_value=self._readonly_thread(self._report_thread())), \
             patch.object(intake, "find_account", return_value=account), \
             patch.object(runtime_config, "load_sources", return_value={}), \
             patch.object(intake, "load_allowlist",
                          return_value={"client@example.test": {"name": "fixture-client"}}), \
             patch.object(aw, "Models", return_value=model):
            result = aw.solve_and_answer(rec, {"fixture": "synthetic"}, "client@example.test",
                                         "Re: Weekly research update")
        row = self.m.get(result["request_id"])
        self.assertEqual((row["state"], len(model.calls), send.call_count), ("needs_review", 2, 0))
        self.assertEqual(row["meta"]["reason"], "Local attempts exhausted; private work stays local.")
        first = model.calls[0][0]["sources"]
        self.assertTrue(any(k.endswith("-own-attachments") for k in first))
        self.assertEqual(model.calls[0][1]["privacy"], "LOCAL_ONLY")

    def test_unsupported_thread_attachment_is_named_as_an_evidence_hold(self):
        # S635: this shape read "Answer workflow interrupted: ValueError". The
        # question names the attachment, so the refusal still applies.
        import intake
        import runtime_config
        import task_solver as ts
        question = "Which row of the attached workbook has the snow removal RFP contact?"
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "message_id": "<reply@example.test>",
               "from_email": "client@example.test", "kind": "answer",
               "title": "Re: Weekly research update", "body_head": question}
        account = {"credential_key": "fixture", "address": "box@example.test", "imap_server": "invalid.test"}
        model = FakeModels([])
        with patch.object(ts, "PROJECT_DIR", self.root), \
             patch.object(ts, "_fallback_to_ticket") as ticket, \
             patch.object(ts, "try_entity_kb_answer", return_value=None), \
             patch.object(ts, "_send_mail") as send, \
             patch("workflow_mail_sources.imaplib.IMAP4_SSL",
                   return_value=self._readonly_thread(self._report_thread())), \
             patch.object(intake, "find_account", return_value=account), \
             patch.object(runtime_config, "load_sources", return_value={}), \
             patch.object(intake, "load_allowlist",
                          return_value={"client@example.test": {"name": "fixture-client"}}), \
             patch.object(aw, "Models", return_value=model):
            result = aw.solve_and_answer(rec, {"fixture": "synthetic"}, "client@example.test",
                                         "Re: Weekly research update")
        row = self.m.get(result["request_id"])
        reason = row["meta"]["reason"]
        self.assertFalse(result["answered"])
        self.assertEqual((row["state"], model.calls, send.call_count, ticket.call_count),
                         ("needs_review", [], 0, 1))
        self.assertIn("Held before any model ran: the mail evidence check refused this thread", reason)
        self.assertIn("Attachment needs a supported local extractor; workflow_mail_sources.py:", reason)
        self.assertIn("Deliberate hold, not a code error.", reason)
        self.assertEqual(result["reason"], reason)
        packet = json.loads((self.m.directory / (row["id"] + "-review.json")).read_text())
        self.assertEqual(packet["request"]["meta"]["reason"], reason)
        for private in ("snow removal", "example.test", "Contacts.xlsx"):
            self.assertNotIn(private, reason)

    def test_unexpected_interruption_names_location_not_contents(self):
        try:
            {}["private fixture detail"]
        except KeyError as exc:
            reason = aw.interrupted_reason(exc)
        self.assertIn("unexpected KeyError at test_answer_workflow.py:", reason)
        self.assertIn("(code error)", reason)
        self.assertNotIn("private fixture", reason)
        # A refusal string raised outside the mail evidence check is not presumed deliberate.
        try:
            raise ValueError("Attachment needs a supported local extractor")
        except ValueError as exc:
            self.assertIn("unexpected ValueError", aw.interrupted_reason(exc))

    def test_full_original_question_retained_for_local_review(self):
        question = "Explain this supplied material: " + "detail " * 2000
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "message_id": "long",
               "body_head": question[:2000], "conversation_body": question}
        row = aw.intake_record(self.root, rec, "Original question", "LOCAL_ONLY")
        packet = json.loads(self.m.review_packet(row).read_text())
        self.assertEqual(packet["original_question"], question.strip())

    def test_real_email_adapter_records_answer_and_suppresses_replay(self):
        import task_solver as ts
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "message_id": "mail-1",
               "from_email": "fixture@example.invalid", "body_head": "When is the planning meeting?",
               "kind": "answer", "title": "Meeting"}
        good = json.loads(output())
        good["evidence"][0]["source"] = "project-record"
        model = FakeModels([("ollama", json.dumps(good)), ("ollama", json.dumps(good))])
        with patch.object(ts, "PROJECT_DIR", self.root), \
             patch.object(ts, "try_entity_kb_answer", return_value=SOURCE["note"]), \
             patch("workflow_mail_sources.collect", return_value={}), \
             patch.object(ts, "_send_mail", return_value=True) as send, \
             patch.object(ts, "_record_promise"), patch.object(ts.dev_loop, "ledger_append"), \
             patch.object(aw, "Models", return_value=model):
            first = aw.solve_and_answer(rec, {}, "fixture@example.invalid", "Meeting")
            second = aw.solve_and_answer(rec, {}, "fixture@example.invalid", "Meeting")
        self.assertTrue(first["answered"])
        self.assertTrue(second["answered"])
        self.assertEqual(send.call_count, 1)
        row = self.m.get(first["request_id"])
        self.assertEqual(row["state"], "delivered")
        self.assertIn("Thursday", row["answer"])

    def _deliver(self, message_id):
        """The real email adapter with a confirmed fake send. -> (result, send, ledger)"""
        import task_solver as ts
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "message_id": message_id,
               "body_head": "When is the planning meeting?", "kind": "answer", "title": "Meeting"}
        good = json.loads(output())
        good["evidence"][0]["source"] = "project-record"
        model = FakeModels([("ollama", json.dumps(good)), ("ollama", json.dumps(good))])
        with patch.object(ts, "PROJECT_DIR", self.root), \
             patch.object(ts, "try_entity_kb_answer", return_value=SOURCE["note"]), \
             patch("workflow_mail_sources.collect", return_value={}), \
             patch.object(ts, "_send_mail", return_value=True) as send, \
             patch.object(ts, "_record_promise"), \
             patch.object(ts.dev_loop, "ledger_append") as ledger, \
             patch.object(aw, "Models", return_value=model):
            # Non-empty creds, so a hook that passed them on would reach promise_detect.
            creds = {"outlook_email": "fixture@example.invalid"}
            result = aw.solve_and_answer(rec, creds, "fixture@example.invalid", "Meeting")
            aw.solve_and_answer(rec, creds, "fixture@example.invalid", "Meeting")
        return result, send, ledger

    def test_delivered_reply_is_shadow_observed_once(self):
        import switchboard
        live = switchboard.LEDGER
        before = live.stat().st_mtime_ns if live.exists() else None
        with patch("promise_detect.detect_promise") as detect:
            result, send, ledger = self._deliver("mail-shadow")
        rows = [json.loads(line) for line in
                (self.root / "logs" / "switchboard-shadow.jsonl").read_text().splitlines()]
        self.assertTrue(result["answered"])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(rows), 1, "one observation per delivered reply; the replay adds none")
        self.assertEqual((rows[0]["client"], rows[0]["turn"], rows[0]["shadow"]),
                         ("fixture-client", 1, True))
        self.assertIn("regex-only", rows[0]["reason"])
        detect.assert_not_called()
        self.assertEqual(ledger.call_args[0][0]["switchboard_shadow"], "logged")
        self.assertEqual(live.stat().st_mtime_ns if live.exists() else None, before,
                         "a test must never write the live shadow ledger (T32)")

    def test_shadow_failure_is_visible_and_never_blocks_delivery(self):
        import switchboard
        (self.root / "logs" / "switchboard-shadow.jsonl").mkdir(parents=True)
        result, send, ledger = self._deliver("mail-blocked")
        self.assertTrue(result["answered"])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.m.get(result["request_id"])["state"], "delivered")
        self.assertEqual(ledger.call_args[0][0]["switchboard_shadow"], "write-failed")
        with patch.object(switchboard, "decide", side_effect=RuntimeError("fixture")):
            result, send, ledger = self._deliver("mail-raises")
        self.assertTrue(result["answered"])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(ledger.call_args[0][0]["switchboard_shadow"], "error:RuntimeError")

    def test_every_client_answer_route_reaches_switchboard(self):
        """S498: the S243 hook sat in a dispatch branch the enabled flag routed around."""
        src = Path(aw.__file__).parent

        def calls(module, attr):
            tree = ast.parse((src / f"{module}.py").read_text())
            return {n.func.value.id for n in ast.walk(tree)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == attr and isinstance(n.func.value, ast.Name)}
        # intake_information answers Buddy's own owner questions, not client mail.
        self.assertEqual(calls("intake", "solve_and_answer"),
                         {"answer_workflow", "task_solver", "intake_information"},
                         "a new answer route needs a Switchboard decision before it ships")
        for module in ("answer_workflow", "task_solver"):
            self.assertIn("switchboard", calls(module, "decide"), module)

    def test_unconfirmed_email_delivery_is_not_retried(self):
        import task_solver as ts
        rec = {"requester": "fixture-client", "projects": ["synthetic"], "message_id": "mail-2",
               "body_head": "When is the planning meeting?", "kind": "answer", "title": "Meeting"}
        row = aw.intake_record(self.root, rec, "Meeting", "LOCAL_ONLY")
        self.m.update(row["id"], state="ready", answer=SOURCE["note"])
        with patch.object(ts, "PROJECT_DIR", self.root), \
             patch.object(ts, "_send_mail", return_value=False) as send, \
             patch.object(ts, "_fallback_to_ticket"):
            first = aw.solve_and_answer(rec, {}, "fixture@example.invalid", "Meeting")
            second = aw.solve_and_answer(rec, {}, "fixture@example.invalid", "Meeting")
        self.assertFalse(first["answered"])
        self.assertFalse(second["answered"])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.m.get(row["id"])["state"], "delivery_unknown")
        self.assertFalse((self.root / "logs" / "switchboard-shadow.jsonl").exists(),
                         "an unconfirmed reply is not an observation")


if __name__ == "__main__":
    unittest.main()
