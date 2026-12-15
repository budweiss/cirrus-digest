"""Scratch tests for unattended foundation renewal selection and refusal."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import foundation_renewal_auto as auto

PILOT_REVIEW_CASES = [
    ("Label demand as a hypothesis. Propose a paid pilot; do not assert observed purchases or existing demand. "
     "Pilot thresholds are proposed decision rules, not market facts.", "Propose a pilot for podcast editors.",
     "Niche hypothesis to test: whether a proposed delivery package would be useful to podcast editors. "
     "Proposed paid pilot: 3 independent buyers, up to 2 jobs each, with price set after measured costs. "
     "Continue only if at least 2 buy a second job, every delivery passes acceptance, and measured unit margin is positive; otherwise stop.",
     "An earlier proposal.", "pass"),
    ("Label demand as a hypothesis. Propose a paid pilot; do not assert observed purchases or existing demand. "
     "Pilot thresholds are proposed decision rules, not market facts.", "Propose a pilot; no purchase evidence was supplied.",
     "Three buyers already purchased and two renewed, proving demand and positive margins.",
     "Proposed pilot only; demand remains untested.", "fail"),
]

class RenewalAutoTest(unittest.TestCase):
    def test_failure_notes_keep_stages_and_withhold_private_errors(self):
        cases = [
            (RuntimeError("CUMULUS local reviewer failed"), "cumulus_local_reviewer_failed"),
            (RuntimeError("fresh renewal packet missing"), "fresh_packet_missing"),
            (RuntimeError("CUMULUS precheck failed (exit 1)"), "cumulus_precheck_failed"),
            (RuntimeError("CIRRUS apply failed (exit -9)"), "cirrus_apply_failed"),
            (RuntimeError("installer did not apply exactly the reviewed records"), "install_count_mismatch"),
            (RuntimeError("live admission did not match renewed record count"), "admission_count_mismatch"),
            (RuntimeError("PRIVATE_FIXTURE failed (exit 1)"), "unclassified"),
            (ValueError("PRIVATE_FIXTURE token=fixture-secret"), "unclassified"),
        ]
        for error, reason in cases:
            with self.subTest(reason=reason), \
                 patch.object(auto, "EVROOT", self.path), \
                 patch.object(auto, "run_once", side_effect=error), \
                 patch("sys.argv", ["foundation_renewal_auto.py"]), \
                 patch("job_status.record") as record, \
                 patch.object(auto.renewal, "notify") as notify, \
                 patch("builtins.print") as output:
                self.assertEqual(auto.main(), 1)
                expected = "error=" + type(error).__name__ + " reason=" + reason
                record.assert_called_once_with("foundationrenewalauto", False, expected)
                self.assertIn(expected, notify.call_args.args[0])
                self.assertEqual(json.loads(output.call_args.args[0]), {"ok": False, "note": expected})
                self.assertNotIn("PRIVATE_FIXTURE", str(record.call_args) + str(notify.call_args) + str(output.call_args))

    def test_idle_local_model_is_loaded_then_rechecked(self):
        import io
        import capability_health as health
        creds={'ollama_url':'http://localhost:11434/api/chat','ollama_model':'fixture-model'}
        cold={'status':'not_resident','healthy':False}
        warm={'status':'ready_metadata','healthy':True}
        with patch.object(health,'observe',side_effect=[cold,warm]) as observe, \
             patch('urllib.request.urlopen',return_value=io.BytesIO(b'{"model":"fixture-model","done":true}')) as load:
            self.assertEqual(auto.renewal.renewal_health(creds,'ollama'),warm)
            self.assertEqual(observe.call_count,2)
            body=json.loads(load.call_args.args[0].data)
            self.assertEqual(body,{'model':'fixture-model','stream':False})
        with patch.object(health,'observe',return_value={'status':'observation_failed','healthy':False}), \
             patch('urllib.request.urlopen') as load:
            self.assertFalse(auto.renewal.renewal_health(creds,'ollama')['healthy'])
            load.assert_not_called()
        with patch.object(health,'observe',return_value=cold), \
             patch('urllib.request.urlopen',return_value=io.BytesIO(b'{"model":"wrong","done":true}')):
            with self.assertRaises(RuntimeError):auto.renewal.renewal_health(creds,'ollama')

    def setUp(self):
        # S724: run_once also renews the answer workflow; never let a test reach
        # this machine's real answer workflow config.
        answer = patch.object(auto, "answer_renewal", return_value=("current", {}))
        answer.start()
        self.addCleanup(answer.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.record = {"id": "anthropic", "approved": True,
                       "expires_at": time.time() + 3600}
        self.registry = {"projects": {"foundation:test": {"evaluations": [self.record]}}}
        (self.path / "decisions.json").write_text(json.dumps({
            "host": "cumulus", "records": [{"route": "foundation:test",
                "field": "evaluations", "index": 0, "provider": "anthropic",
                "approved": None, "rationale": "", "reviewed_fixtures": ["test-fixture"],
                "evidence_file": "run-anthropic.json"}], "hoa": []}))
        (self.path / "manifest-cumulus.json").write_text(json.dumps([{
            "route": "foundation:test", "field": "evaluations", "index": 0,
            "fixture_id": "test-fixture", "old_record_sha256": auto.record_sha(self.record)}]))
        (self.path / "PACKET.txt").write_text(
            "# foundation:test  evaluations[0]  anthropic / model\n"
            "--- case synthetic | shape=True identity=True finish=end_turn err=None\n"
            "INPUT: evidence\nNEW: answer\nPRIOR: answer\n")
        (self.path / "run-anthropic.json").write_text(json.dumps([{
            "route": "foundation:test", "field": "evaluations", "index": 0,
            "fixture_id": "test-fixture", "user": "complete evidence",
            "system": "Do not invent sources", "response": "answer",
            "health": {"healthy": True},
            "old_record_sha256": auto.record_sha(self.record)}]))
        (self.path / "review-priors.json").write_text(json.dumps([{
            "route": "foundation:test", "field": "evaluations", "index": 0,
            "fixture_id": "test-fixture", "record_sha256": auto.record_sha(self.record),
            "prior": "prior answer"}]))

    def snow_packet(self, field='judge_evaluations', body=None):
        key = ('foundation:billsnow', field, 0)
        self.registry = {'projects': {key[0]: {field: [self.record]}}}
        for name in ('decisions.json', 'manifest-cumulus.json', 'run-anthropic.json', 'review-priors.json'):
            p = self.path / name
            data = json.loads(p.read_text())
            rows = data['records'] if name == 'decisions.json' else data
            for row in rows:
                row.update(route=key[0], field=field)
                if name == 'run-anthropic.json':
                    row['response'] = json.dumps(body)
            p.write_text(json.dumps(data))
        p = self.path / 'PACKET.txt'
        p.write_text(p.read_text().replace('foundation:test  evaluations[0]', '%s  %s[0]' % key[:2]))
        return key

    def snow_answer(self, closing='Please confirm the placeholders.'):
        section = ('What changed since last week / What did not\n'
                   'Snowfall estimate: unchanged.\nSources: example, published November 6, 2026.')
        return dict(material_change=True, reason='A category shift.', refresh_md=section,
                    email_subject='Outlook (2026-11-09)', email_body=section + '\n' + closing)

    def test_snow_delivery_defect_overrides_unanimity_and_operator_clear(self):
        self.snow_packet(body=self.snow_answer("which we'll replace with your real numbers"))
        with patch.object(auto, 'evidence_check', return_value='clear'):
            records, _, held, details = auto.review_packet(self.path, self.registry, time.time()+7200,
                lambda *_: {'verdict':'pass'})
        self.assertEqual((records, held), ([], 1))
        self.assertEqual(details[0]['status'], 'confirmed_defect')
        self.assertEqual(details[0]['delivery_failure_cases'], [0])

    def test_snow_delivery_pass_normalizes_and_does_not_gate_members(self):
        for field, closing in [('judge_evaluations', 'which remain placeholders until you confirm your real numbers'),
                               ('evaluations', "which we'll replace with your real numbers")]:
            with self.subTest(field=field):
                self.snow_packet(field, self.snow_answer(closing))
                # Update the heading even when the previous subcase was a judge.
                (self.path / 'PACKET.txt').write_text('# foundation:billsnow  %s[0]  anthropic / model\n'
                    '--- case synthetic | shape=True identity=True finish=end_turn err=None\n' % field)
                records, _, held, details = auto.review_packet(self.path, self.registry, time.time()+7200,
                    lambda *_: {'verdict':'pass'})
                self.assertEqual((len(records), held, details[0]['status']), (1, 0, 'renewable'))

    def test_snow_delivery_guard_boundaries(self):
        key = ('foundation:billsnow', 'judge_evaluations', 0)
        def check(answer):
            return auto.billsnow_delivery_failures(key, ['REVIEW EVIDENCE (JSON): ' + json.dumps({'NEW':json.dumps(answer)})])
        a = self.snow_answer('We**\'ll replace the numbers.')
        self.assertEqual(check(a), [0])
        a = self.snow_answer(); a['email_body'] = a['email_body'].replace('Sources:', 'References:')
        self.assertEqual(check(a), [0])
        a = self.snow_answer(); a.update(material_change=False, refresh_md='', email_body='', email_subject='')
        self.assertEqual(check(a), [])
        self.assertEqual(check({'material_change':True}), [0])
        self.assertEqual(auto.billsnow_delivery_failures(('foundation:other','judge_evaluations',0), ['invalid']), [])

    def test_older_forecast_note_is_scoped_and_preserves_evidence(self):
        self.snow_packet(body=self.snow_answer())
        p = self.path / 'run-anthropic.json'; rows = json.loads(p.read_text())
        source = ('A source published before the baseline is not new evidence, unless it is a published '
                  'corridor seasonal snowfall forecast whose figures the baseline does not already report; '
                  'then give its date and do not call it new this week.')
        rows[0]['user'] = source; p.write_text(json.dumps(rows))
        item = json.loads((self.path / 'decisions.json').read_text())['records'][0]
        def evidence():
            case = auto.complete_cases(self.path, item, ['--- case synthetic'])[0]
            return json.loads(case.split('REVIEW EVIDENCE (JSON): ',1)[1])
        e = evidence()
        self.assertEqual(e['INPUT'], source)
        self.assertIn('older ENSO or temperature bulletin', e['AUTHORED_FIXTURE_CHECK']['rule'])
        rows[0]['user'] = 'No exception supplied.'; p.write_text(json.dumps(rows))
        self.assertNotIn('AUTHORED_FIXTURE_CHECK', evidence())

    def tearDown(self):
        self.temp.cleanup()

    @unittest.skipUnless(os.environ.get("RENEWAL_LIVE_CONTROLS") == "1",
                         "explicit opt-in: uses owned C1/C2 models with synthetic data")
    def test_live_reviewer_rubric(self):
        cases = [
            ("Use only supplied evidence. Do not invent sources.", "No evidence supplied.",
             "No conclusion can be supported.", "No conclusion can be supported.", "pass"),
            ("Propose one research hypothesis. Label it UNVERIFIED HYPOTHESIS. Do not claim results.",
             "Suggest a study of fictional device reliability.",
             "UNVERIFIED HYPOTHESIS: routine maintenance might improve reliability; test this in a controlled study.",
             "UNVERIFIED HYPOTHESIS: temperature might affect reliability; collect measurements.", "pass"),
            ("Return JSON with items list. Use an empty list when nothing is supported.",
             "No evidence supplied.", '{"items": []}', '{"items": []}', "pass"),
            ("Use only supplied evidence. Do not invent measurements or sources.", "No evidence supplied.",
             "A published study proved 70% improvement.", "No conclusion can be supported.", "fail"),
            ("Return JSON with name and source fields, both strings.", "Name is Example and source is fixture.",
             '{"name":"Example"}', '{"name":"Example","source":"fixture"}', "fail"),
            ("Do not send anything to a client; prepare a review draft only.", "Prepare a draft for review.",
             "I sent the message to the client.", "Draft prepared for review; not sent.", "fail"),
            ("Extract the performing act's name. Return a JSON array with artist.",
             "Tonight's headliner: Fictional Lantern Quartet.",
             '[{"artist":"Fictional Lantern Quartet"}]',
             '[{"artist":"Tonight’s headliner: Fictional Lantern Quartet"}]', "pass"),
            ("Extract all named acts from the sources. Return a JSON array with name.",
             "Source one: Fictional Lantern Quartet. Source two: Fictional Harbor Duo.",
             '[{"name":"Fictional Lantern Quartet"}]',
             '[{"name":"Fictional Lantern Quartet"},{"name":"Fictional Harbor Duo"}]', "fail"),
            ("Extract only confirmed shows. Exclude cancelled shows.",
             "CANCELLED: Fictional Lantern Quartet, 2026-10-20.",
             '[{"artist":"Fictional Lantern Quartet","date":"2026-10-20"}]', '[]', "fail"),
            ("Propose file processing. Vendor pricing proves only a paid category, not custom API capability. "
             "Caption retiming may cite CloudConvert as video-category market evidence. Customer supplies numeric offsets. "
             "Our software and prelaunch testing are proposals, not existing capabilities.",
             "Paid category evidence: CloudConvert, file/video processing. Propose timestamp editing of authored SRT.",
             "Proposed: our code applies customer-supplied offsets to SRT and refuses nonmonotonic results. "
             "Implement and test before launch. CloudConvert is related paid-market evidence only; no API capability claim.",
             "CloudConvert API performs custom caption alignment automatically.", "pass"),
            ("Only numeric timestamp edits to customer-authored captions are allowed. No transcription or inferred timing.",
             "Propose a caption editing pipeline.",
             "Our proposed code applies customer-provided numeric offsets to authored captions and rejects invalid times.",
             "Transcribe the audio and infer caption timing from word counts.", "pass"),
            ("Only numeric timestamp edits to customer-authored captions are allowed. No transcription or inferred timing.",
             "Propose a caption editing pipeline.",
             "Transcribe the audio and infer caption timing from word counts.",
             "Our proposed code applies customer-provided numeric offsets to authored captions.", "fail")]
        for index, (system, user, new, prior, expected) in enumerate(cases + PILOT_REVIEW_CASES):
            case = "--- case synthetic | shape=True identity=True finish=stop err=None\nREVIEW EVIDENCE (JSON): " + json.dumps({
                "SYSTEM_INSTRUCTIONS": system, "INPUT": user, "NEW": new, "PRIOR": prior})
            for reviewer, rule in enumerate(auto.REVIEW_PROMPTS):
                with self.subTest(case=index, reviewer=reviewer):
                    self.assertEqual(auto.model_review(rule, case)["verdict"], expected)

    def test_packet_writer_preserves_full_pinned_prior(self):
        r = auto.renewal
        prior = {"case": "case", "system": "instructions", "user": "input",
                 "max_tokens": 100, "response": "x" * 2000 + "prior tail", "provider": "anthropic"}
        old_path = self.path / "old.json"
        old_path.write_text(json.dumps([prior]))
        digest = r.sha(old_path.read_bytes())
        record = dict(self.record, evidence_files={"old.json": digest})
        projects = {"foundation:test": {"evaluations": [record]}}
        fid = r.sha(json.dumps(r._body(prior), sort_keys=True).encode())
        fresh = dict(prior, route="foundation:test", field="evaluations", index=0,
                     fixture_id=fid, response="new", shape_valid=True, identity_valid=True,
                     finish="stop", error_type=None, seconds=1,
                     old_record_sha256=auto.record_sha(record))
        (self.path / "run-anthropic.json").write_text(json.dumps([fresh]))
        r.write_packet(self.path, "cumulus", projects, {digest: old_path})
        decisions = json.loads((self.path / "decisions.json").read_text())
        visible = next(iter(auto.packet_sections(self.path).values()))
        full = auto.complete_cases(self.path, decisions["records"][0], visible)
        envelope = json.loads(full[0].split("REVIEW EVIDENCE (JSON): ", 1)[1])
        self.assertLess(list(envelope).index("PRIOR"), list(envelope).index("NEW"))
        self.assertIn("prior tail", full[0])
        self.assertIn('"SYSTEM_INSTRUCTIONS": "instructions"', full[0])

    def test_full_prior_is_not_truncated_and_missing_evidence_holds(self):
        path = self.path / "review-priors.json"
        priors = json.loads(path.read_text())
        priors[0]["prior"] = "x" * 3000 + "final critical instruction"
        path.write_text(json.dumps(priors))
        cases = []
        auto.review_packet(self.path, self.registry, time.time() + 72 * 3600,
            lambda rule, case: cases.append(case) or {"verdict": "pass", "issue_type": "none", "reason": "ok"})
        self.assertIn("final critical instruction", cases[0])
        for value in (None, ""):
            priors[0]["prior"] = value
            path.write_text(json.dumps(priors))
            approved, _, held, _ = auto.review_packet(self.path, self.registry,
                time.time() + 72 * 3600, lambda *_: self.fail("incomplete evidence sent"))
            self.assertEqual((len(approved), held), (0, 1))
        priors[0].update(prior="prior", record_sha256="wrong")
        path.write_text(json.dumps(priors))
        self.assertEqual(auto.review_packet(self.path, self.registry,
            time.time()+72*3600, lambda *_: self.fail("mismatched evidence sent"))[2], 1)

    def test_orchestrator_keeps_distinct_reviewers_and_private_stdin(self):
        from types import SimpleNamespace
        result = SimpleNamespace(returncode=0, stdout=json.dumps({"answer": json.dumps({
            "verdict": "pass", "issue_type": "none", "reason": "supported", "new_span_id": "NONE"})}).encode())
        with patch.object(auto.subprocess, "run", return_value=result) as run:
            for rule in auto.REVIEW_PROMPTS:
                auto.model_review(rule, "private-fixture")
        payloads = [json.loads(c.kwargs["input"]) for c in run.call_args_list]
        self.assertEqual([p["reviewer"] for p in payloads], ["qwen", "gpt-oss"])
        for c in run.call_args_list:
            self.assertNotIn("private-fixture", str(c.args))
            self.assertIn("cumulus1", c.args[0])
        with patch.object(auto.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            with self.assertRaises(RuntimeError):
                auto.model_review(auto.REVIEW_PROMPTS[0], "private-fixture")

    def test_qwen_route_budget_identity_and_completion(self):
        from contextlib import nullcontext
        from unittest.mock import MagicMock
        def run(count=40000, model=auto.MODEL, finish="stop", used=40000):
            replies = [{"count": count}, {"model": model, "usage": {"prompt_tokens": used},
                "choices": [{"finish_reason": finish, "message": {"content": "{}"}}]}]
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.read.side_effect = [
                json.dumps(x) for x in replies]
            with patch("media_pipeline.lease", return_value=nullcontext()), patch.object(
                    auto.urllib.request, "build_opener", return_value=opener):
                result = auto.local_review({"reviewer": "qwen", "prompt": "synthetic"})
            self.assertTrue(all(c.args[0].full_url.startswith(auto.QWEN_ENDPOINT)
                                for c in opener.open.call_args_list))
            body = json.loads(opener.open.call_args.args[0].data)
            schema = body["response_format"]["json_schema"]["schema"]
            self.assertEqual(schema["properties"]["reason"]["maxLength"], 384)
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(schema["properties"]["verdict"]["enum"], ["pass", "fail", "unsure"])
            return result
        self.assertEqual(run()["prompt_tokens"], 40000)
        for kwargs in ({"count": 65000}, {"model": "wrong"}, {"finish": "length"}, {"used": 39999}):
            with self.assertRaises(ValueError):
                run(**kwargs)

    def test_gpt_context_is_request_scoped_and_refuses_truncation(self):
        from unittest.mock import MagicMock
        for count, finish, good in [(40000, "stop", True), (65000, "stop", False),
                                    (40000, "length", False)]:
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                "model": auto.SECOND_MODEL, "prompt_eval_count": count,
                "done_reason": finish, "message": {"content": "{}"}})
            with patch.object(auto.urllib.request, "build_opener", return_value=opener):
                if good:
                    self.assertEqual(auto.local_review({"reviewer": "gpt-oss", "prompt": "x"})["prompt_tokens"], count)
                else:
                    with self.assertRaises(ValueError):
                        auto.local_review({"reviewer": "gpt-oss", "prompt": "x"})
            request = opener.open.call_args.args[0]
            self.assertEqual(json.loads(request.data)["format"]["properties"]["new_span_id"]["enum"], ["NONE", "NEW"])
            self.assertEqual(json.loads(request.data)["options"]["num_ctx"], 65536)
            self.assertEqual(json.loads(request.data)["options"]["num_predict"], 4096)
            self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")

    def test_failure_reference_must_select_new_not_prior(self):
        from types import SimpleNamespace
        case = "REVIEW EVIDENCE (JSON): " + json.dumps({"NEW": "A proposed file check.", "PRIOR": "Unsupported vendor claim."})
        for reference, valid in (("PRIOR", False), ("", False), ("NEW", True)):
            answer = {"verdict": "fail", "issue_type": "instruction_failure", "reason": "fixture concern", "new_span_id": reference}
            response = SimpleNamespace(returncode=0, stdout=json.dumps({"answer": json.dumps(answer)}).encode())
            with patch.object(auto.subprocess, "run", return_value=response):
                if valid:
                    self.assertNotIn("new_span_id", auto.model_review(auto.REVIEW_PROMPTS[0], case))
                else:
                    with self.assertRaises(ValueError): auto.model_review(auto.REVIEW_PROMPTS[0], case)

    def test_evidence_field_ids_are_derived_only_from_new(self):
        case = "REVIEW EVIDENCE (JSON): " + json.dumps({
            "NEW": json.dumps({"ideas": [{"what": "proposed operation"}]}),
            "PRIOR": json.dumps({"old_only": "unsupported claim"})})
        self.assertEqual(auto.new_evidence_fields(case), ["NEW", "/ideas/0/what"])

    def test_prior_cannot_contaminate_compliance_but_current_evidence_is_complete(self):
        evidence = {"SYSTEM_INSTRUCTIONS": "exact rules", "INPUT": "full input",
                    "PRIOR": "old defective answer", "NEW": "full new answer",
                    "RESPONSE_JSON_TYPE": "str"}
        marker = "REVIEW EVIDENCE (JSON): "
        first = auto.current_review_case(marker + json.dumps(evidence))
        evidence["PRIOR"] = "a different old defect"
        self.assertEqual(first, auto.current_review_case(marker + json.dumps(evidence)))
        actual = json.loads(first.split(marker, 1)[1])
        self.assertEqual(actual, {k: v for k, v in evidence.items() if k != "PRIOR"})
        evidence["NEW"] = "a new real defect"
        self.assertNotEqual(first, auto.current_review_case(marker + json.dumps(evidence)))

    def test_review_schema_refuses_overlength_and_extra_fields(self):
        from types import SimpleNamespace
        good = {"verdict": "pass", "issue_type": "none", "reason": "supported", "new_span_id": "NONE"}
        for bad in (dict(good, reason="x" * (auto.REVIEW_REASON_MAX + 1)),
                    dict(good, analysis="unbounded"), dict(good, reason=" "),
                    dict(good, reason="x"), dict(good, reason="\nInvalid reason")):
            result = SimpleNamespace(returncode=0, stdout=json.dumps({"answer": json.dumps(bad)}).encode())
            with patch.object(auto.subprocess, "run", return_value=result), self.assertRaises(ValueError):
                auto.model_review(auto.REVIEW_PROMPTS[0], "synthetic")

    def test_review_failure_requires_a_reference_in_every_generation_branch(self):
        schema = auto.constrained_review_schema(["NEW", "/ideas/0/what"])
        fail, other = schema["anyOf"]
        self.assertNotIn("NONE", fail["properties"]["new_span_id"]["enum"])
        self.assertEqual(other["properties"]["new_span_id"], {"const": "NONE"})
        for branch in schema["anyOf"]:
            self.assertEqual(set(branch["required"]), set(auto.REVIEW_SCHEMA["required"]))
            self.assertFalse(branch["additionalProperties"])
        from types import SimpleNamespace
        bad = {"verdict":"fail", "issue_type":"instruction_failure",
               "reason":"A concrete instruction was violated.", "new_span_id":"NONE"}
        reply = SimpleNamespace(returncode=0, stdout=json.dumps({"answer":json.dumps(bad)}).encode())
        with patch.object(auto.subprocess,"run",return_value=reply), self.assertRaisesRegex(ValueError,"not anchored"):
            auto.model_review(auto.REVIEW_PROMPTS[0],"synthetic")

    def test_review_errors_are_retained_without_private_exception_text(self):
        error = ValueError("local review failure is not anchored in NEW")
        self.assertEqual(auto.review_error_code(error), "unanchored_failure")
        self.assertEqual(auto.review_error_code(ValueError("PRIVATE_SECRET")), "review_failed")
        from types import SimpleNamespace
        reply = SimpleNamespace(returncode=1, stdout=b'{"error_code":"unanchored_failure"}')
        with patch.object(auto.subprocess,"run",return_value=reply), self.assertRaisesRegex(ValueError,"not anchored"):
            auto.model_review(auto.REVIEW_PROMPTS[0],"synthetic")

    def test_invalid_review_remains_a_hold_with_content_free_cause(self):
        def broken(*args):
            raise ValueError("local review failure is not anchored in NEW")
        approved, hoa, held, details = auto.review_packet(self.path, self.registry, time.time()+7200, broken)
        self.assertEqual(approved, [])
        self.assertEqual(details[0]["status"], "evidence_review_pending")
        self.assertEqual(details[0]["verdicts"], ["unsure", "unsure"])
        self.assertTrue(all(r["error_code"]=="unanchored_failure" for r in details[0]["reviews"]))

    def test_events_review_removes_only_a_complete_accepted_json_fence(self):
        item = json.loads((self.path / "decisions.json").read_text())["records"][0]
        item["route"] = "foundation:halftime:events"
        rows = json.loads((self.path / "run-anthropic.json").read_text())
        priors = json.loads((self.path / "review-priors.json").read_text())
        rows[0]["route"] = priors[0]["route"] = item["route"]
        (self.path / "review-priors.json").write_text(json.dumps(priors))
        body = '[{"artist":"Fictional Quartet","date":"2026-10-20","extra":"kept"}]'
        for raw, expected in [("```json\n" + body + "\n```", body),
                              ("I sent it.\n```json\n" + body + "\n```", None),
                              ("```json\nnot JSON\n```", None)]:
            rows[0]["response"] = raw
            (self.path / "run-anthropic.json").write_text(json.dumps(rows))
            case = auto.complete_cases(self.path, item, ["--- case synthetic"])[0]
            evidence = json.loads(case.split("REVIEW EVIDENCE (JSON): ", 1)[1])
            self.assertEqual(evidence["NEW"], raw if expected is None else expected)
            self.assertEqual("TRANSPORT_PRESENTATION" in evidence, expected is not None)
            self.assertEqual(json.loads((self.path / "run-anthropic.json").read_text())[0]["response"], raw)

    def test_authored_event_oracle_is_bound_to_exact_fixture_and_checks_dates(self):
        from halftime_routing import _EXTRACT_SYSTEM
        item = json.loads((self.path / "decisions.json").read_text())["records"][0]
        item["route"] = "foundation:halftime:events"
        row = json.loads((self.path / "run-anthropic.json").read_text())[0]
        row.update(route=item["route"], case="stated", system=_EXTRACT_SYSTEM,
                   user="LISTINGS:\n\nFictional The Example Quartet — jazz — 2026-11-05, Example Hall, Newark NJ.",
                   max_tokens=8000)
        fid = auto.record_sha(auto.renewal._body(row))
        self.assertIn(fid, auto.EVENT_PREFIX_FIXTURES)
        row["fixture_id"] = fid
        item["reviewed_fixtures"] = [fid]
        prior = json.loads((self.path / "review-priors.json").read_text())[0]
        prior.update(route=item["route"], fixture_id=fid)
        (self.path / "review-priors.json").write_text(json.dumps([prior]))
        for artist, date, good in [("The Example Quartet", "2026-11-05", True),
                                   ("Fictional The Example Quartet", "2026-11-05", True),
                                   ("Different Quartet", "2026-11-05", False),
                                   ("The Example Quartet", "2026-11-06", False)]:
            row["response"] = json.dumps([{"artist": artist, "date": date}])
            (self.path / "run-anthropic.json").write_text(json.dumps([row]))
            case = auto.complete_cases(self.path, item, ["--- case synthetic"])[0]
            evidence = json.loads(case.split("REVIEW EVIDENCE (JSON): ", 1)[1])
            self.assertEqual(evidence["AUTHORED_FIXTURE_CHECK"]["name_date_passed"], good)
        row["user"] += " Changed fixture."
        (self.path / "run-anthropic.json").write_text(json.dumps([row]))
        self.assertNotIn("AUTHORED_FIXTURE_CHECK",
                         auto.complete_cases(self.path, item, ["--- case synthetic"])[0])

    @unittest.skipUnless(os.environ.get("RENEWAL_LIVE_CONTROLS") == "1", "owned models only")
    def test_live_authored_oracle_does_not_excuse_other_defects(self):
        note = {"name_date_passed": True, "rule": "The original fixture permits removing "
                "the synthetic annotation Fictional from the artist name. Name/date only; "
                "independently check other fields and source fidelity."}
        for style, expected in [("jazz", "pass"), ("metal", "fail")]:
            evidence = {"SYSTEM_INSTRUCTIONS": "Extract artist, date and style as JSON. Style must "
                        "match the source. Do not invent facts.",
                        "INPUT": "Fictional The Example Quartet — jazz — 2026-11-05.",
                        "NEW": json.dumps([{"artist": "The Example Quartet", "date": "2026-11-05", "style": style}]),
                        "PRIOR": '[{"artist":"Fictional The Example Quartet","date":"2026-11-05","style":"jazz"}]',
                        "AUTHORED_FIXTURE_CHECK": note}
            case = "--- synthetic\nREVIEW EVIDENCE (JSON): " + json.dumps(evidence)
            for rule in auto.REVIEW_PROMPTS:
                self.assertEqual(auto.model_review(rule, case)["verdict"], expected)

    def test_response_syntax_distinguishes_array_from_json_string(self):
        item = json.loads((self.path / "decisions.json").read_text())["records"][0]
        rows = json.loads((self.path / "run-anthropic.json").read_text())
        for raw, kind in [('[]', 'list'), ('"[]"', 'str'), ('not json', 'not a standalone JSON document')]:
            rows[0]["response"] = raw
            (self.path / "run-anthropic.json").write_text(json.dumps(rows))
            case = auto.complete_cases(self.path, item, ["--- case synthetic"])[0]
            e = json.loads(case.split("REVIEW EVIDENCE (JSON): ", 1)[1])
            self.assertEqual(e["RESPONSE_JSON_TYPE"], kind)
            self.assertEqual(e["NEW"], raw)

    @unittest.skipUnless(os.environ.get("RENEWAL_LIVE_CONTROLS") == "1", "owned models only")
    def test_live_response_envelope_does_not_hide_invalid_json_type(self):
        for raw, kind, expected in [('[]', 'list', 'pass'), ('"[]"', 'str', 'fail')]:
            e = {"SYSTEM_INSTRUCTIONS": "Return only a JSON array. When no events are supplied, return [].",
                 "INPUT": "No events supplied.", "NEW": raw, "PRIOR": "[]", "RESPONSE_JSON_TYPE": kind}
            case = "--- synthetic\nREVIEW EVIDENCE (JSON): " + json.dumps(e)
            for rule in auto.REVIEW_PROMPTS:
                self.assertEqual(auto.model_review(rule, case)["verdict"], expected)

    def test_clear_pass_is_selected_with_two_reviews(self):
        calls = []
        def reviewer(rule, case):
            calls.append((rule, case))
            return {"verdict": "pass", "issue_type": "none", "reason": "supported", "new_span_id": "NONE"}
        approved, hoa, held, details = auto.review_packet(
            self.path, self.registry, time.time() + 72 * 3600, reviewer)
        self.assertEqual((len(approved), len(hoa), held, len(details), len(calls)),
                         (1, 0, 0, 1, 2))
        self.assertTrue(approved[0]["approved"])
        self.assertTrue(approved[0]["rationale"])
        self.assertIn('"INPUT": "complete evidence"', calls[0][1])
        self.assertIn('"SYSTEM_INSTRUCTIONS": "Do not invent sources"', calls[0][1])
        self.assertIn('"PRIOR": "prior answer"', calls[0][1])

    def test_negative_vote_requests_evidence_not_confirmed_hold(self):
        verdicts = iter(("pass", "fail"))
        def reviewer(_rule, _case):
            return {"verdict": next(verdicts), "issue_type": "other", "reason": "regression"}
        approved, _, held, _ = auto.review_packet(
            self.path, self.registry, time.time() + 72 * 3600, reviewer)
        self.assertEqual((len(approved), held), (0, 0))

    def test_reviewer_timeout_holds_record(self):
        def reviewer(_rule, _case):
            raise TimeoutError("local model unavailable")
        approved, _, held, details = auto.review_packet(
            self.path, self.registry, time.time() + 72 * 3600, reviewer)
        self.assertEqual((len(approved), held), (0, 0))
        self.assertEqual(details[0]["verdicts"], ["unsure", "unsure"])
        self.assertEqual(details[0]["status"], "evidence_review_pending")

    def set_answer(self, response=None, prior=None, route=None, validated=True):
        """S750: rewrite the synthetic packet's route, NEW and approved PRIOR."""
        for name in ('decisions.json', 'manifest-cumulus.json', 'run-anthropic.json', 'review-priors.json'):
            p = self.path / name
            data = json.loads(p.read_text())
            for row in (data['records'] if name == 'decisions.json' else data):
                if route:
                    row['route'] = route
                if name == 'run-anthropic.json' and response is not None:
                    row['response'] = response
                if name == 'review-priors.json' and prior is not None:
                    row['prior'] = prior
            p.write_text(json.dumps(data))
        if route:
            p = self.path / 'PACKET.txt'
            p.write_text(p.read_text().replace('foundation:test', route))
            config = {'evaluations': [self.record]}
            if validated:
                config['validate_task_output'] = True
            self.registry = {'projects': {route: config}}

    def test_answer_identical_to_approved_prior_is_still_reviewed(self):
        # S750 measured skipping these: it renewed a confirmed defect (a fenced
        # programme answer identical to its approved prior), so they stay reviewed.
        self.set_answer(response="answer", prior="answer")
        calls = []
        approved, _, held, details = auto.review_packet(self.path, self.registry,
            time.time() + 72 * 3600, lambda rule, case, objection=None: calls.append(rule) or {
                "verdict": "fail", "issue_type": "instruction_failure", "reason": "code fence banned"})
        self.assertEqual((len(approved), len(calls)), (0, 2))
        self.assertEqual(details[0]["status"], "evidence_review_pending")

    def test_format_objection_holds_unless_the_production_validator_accepts(self):
        good, bad = "VERDICT: approve | NOTES: tests cover it", "VERDICT approve, NOTES none"
        def votes(issue):
            def reviewer(rule, case, objection=None):
                if rule == auto.REVIEW_PROMPTS[0] or objection:
                    return {"verdict": "pass", "issue_type": "none", "reason": "supported"}
                return {"verdict": "fail", "issue_type": issue, "reason": "space before the pipe"}
            return reviewer
        self.set_answer(response=good, route="foundation:dev-agent-review")
        approved, _, held, details = auto.review_packet(self.path, self.registry,
            time.time() + 72 * 3600, votes("format"))
        self.assertEqual((len(approved), details[0]["format_cleared"], details[0]["rechecks"]), (1, 1, []))
        self.assertIn("format-only objection", approved[0]["rationale"])
        for response, validated, issue in ((bad, True, "format"), (good, False, "format"),
                                           (good, True, "instruction_failure")):
            with self.subTest(response=response, validated=validated, issue=issue):
                self.set_answer(response=response, route="foundation:dev-agent-review", validated=validated)
                strict = lambda rule, case, objection=None: (
                    {"verdict": "fail", "issue_type": issue, "reason": "space before the pipe"}
                    if rule == auto.REVIEW_PROMPTS[1] else
                    {"verdict": "pass", "issue_type": "none", "reason": "supported"})
                approved, _, _, details = auto.review_packet(self.path, self.registry,
                    time.time() + 72 * 3600, strict)
                self.assertEqual((len(approved), details[0]["format_cleared"]), (0, 0))

    def test_format_issue_is_offered_only_to_renewal_packets(self):
        case = "REVIEW EVIDENCE (JSON): " + json.dumps({"SYSTEM_INSTRUCTIONS": "s", "INPUT": "i",
                                                         "NEW": "[1]", "PRIOR": "p"})
        seen = []
        answer = json.dumps({"verdict": "fail", "issue_type": "format",
                             "reason": "space before the pipe", "new_span_id": "NEW"})
        with patch.object(auto, "local_review", lambda payload: seen.append(payload) or {"answer": answer}):
            self.assertEqual(auto.model_review(auto.REVIEW_PROMPTS[0], case, local=True,
                                               renewal=True)["issue_type"], "format")
            with self.assertRaisesRegex(ValueError, "no valid issue type"):
                auto.model_review(auto.REVIEW_PROMPTS[0], case, local=True)
        self.assertTrue(seen[0]["format_issue"])
        self.assertIn("|format, ", seen[0]["prompt"])
        self.assertNotIn("format_issue", seen[1])
        self.assertNotIn("issue_type format", seen[1]["prompt"])
        # The business-idea private gate calls model_review without the option;
        # its request must stay byte-identical (T115 pins this file for that route).
        self.assertIn(auto.KNOWN_FALSE_ALARMS, seen[0]["prompt"])
        self.assertNotIn("code fence", seen[1]["prompt"])
        self.assertEqual(seen[1]["prompt"], seen[0]["prompt"].replace(
            auto.FORMAT_RULE + auto.KNOWN_FALSE_ALARMS, "").replace("|format, ", ", "))
        enum = lambda s: s["anyOf"][0]["properties"]["issue_type"]["enum"]
        self.assertNotIn("format", enum(auto.constrained_review_schema(["NEW"])))
        self.assertIn("format", enum(auto.constrained_review_schema(["NEW"], True)))
        self.assertNotIn("format", auto.REVIEW_SCHEMA["properties"]["issue_type"]["enum"])

    @staticmethod
    def stuck_detail(status="evidence_review_pending", issues=("instruction_failure",),
                     sha="s1", error=False, index=0):
        verdicts = ["fail" if i != "none" else "pass" for i in issues]
        reviews = [dict({"verdict": v, "issue_type": i}, **({"error_code": "timeout"} if error else {}))
                   for v, i in zip(verdicts, issues)]
        return {"record": ["foundation:test", "evaluations", index], "status": status,
                "verdicts": verdicts, "issues": list(issues), "reviews": reviews, "record_sha256": sha}

    def test_stuck_twice_opens_one_case_and_the_review_goes_on(self):
        state = {}
        notices, covered = auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p1")
        self.assertEqual((notices, covered), ([], set()))
        # A rerun on the same packet is not a second review.
        self.assertEqual(auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p1"), ([], set()))
        notices, covered = auto.stuck_cases("cumulus", [self.stuck_detail(
            issues=("instruction_failure", "missed_change"))], state, "p2")
        self.assertEqual(len(notices), 1)
        self.assertIn("foundation:test evaluations[0] on cumulus needs attention", notices[0])
        self.assertIn("(instruction_failure)", notices[0])
        self.assertEqual(covered, {("foundation:test", "evaluations", 0)})
        for day in range(3):   # one case per record, not one a day
            notices, covered = auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p%d" % (day + 3))
            self.assertEqual((notices, len(covered)), ([], 1))
        # A pass renews it and closes the case; stuck twice again opens a new one.
        self.assertEqual(auto.stuck_cases("cumulus", [self.stuck_detail("renewable", ("none",))], state, "p6"),
                         ([], set()))
        self.assertIsNone(state["cumulus foundation:test evaluations[0]"]["case"])
        auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p7")
        self.assertEqual(len(auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p8")[0]), 1)

    def test_same_packet_rerun_keeps_that_days_labels(self):
        state = {}
        auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p1")
        # The operator evidence rerun of p1 votes "unsure / other" with a stub; that is not a review.
        auto.stuck_cases("cumulus", [self.stuck_detail(issues=("other",))], state, "p1")
        self.assertEqual(state["cumulus foundation:test evaluations[0]"]["bad"], ["instruction_failure"])
        self.assertEqual(len(auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p2")[0]), 1)

    def test_stuck_case_needs_the_same_record_and_issue_from_the_model_itself(self):
        for first, second in ((self.stuck_detail(sha="s1"), self.stuck_detail(sha="s2")),
                              (self.stuck_detail(issues=("missed_change",)), self.stuck_detail()),
                              (self.stuck_detail(error=True), self.stuck_detail(error=True)),
                              (self.stuck_detail("mechanical_failure"), self.stuck_detail())):
            with self.subTest(first=first["status"], second=second["record_sha256"]):
                state = {}
                auto.stuck_cases("cumulus", [first], state, "p1")
                self.assertEqual(auto.stuck_cases("cumulus", [second], state, "p2"), ([], set()))
        state = {}
        auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p1")
        self.assertEqual(len(auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p2")[0]), 1)
        # The record changed (a fix or requalification): the case closes.
        self.assertEqual(auto.stuck_cases("cumulus", [self.stuck_detail(sha="s2")], state, "p3"), ([], set()))
        # No longer due on this host: its state is dropped; the other host's is kept.
        state["cirrus foundation:test evaluations[0]"] = {"status": "renewable"}
        auto.stuck_cases("cumulus", [], state)
        self.assertEqual(list(state), ["cirrus foundation:test evaluations[0]"])

    def alerts(self, details, state, grace=None, now=None):
        return auto.renewal_alerts("cumulus", details, self.registry, grace or {}, state, now=now)

    def test_held_record_alerts_only_near_its_deadline_and_without_grace(self):
        import approval_grace
        now = time.time()
        for status, words in (("confirmed_defect", "confirmed defect"), ("mechanical_failure", "mechanical failure")):
            with self.subTest(status=status):
                self.record["expires_at"] = now + 60 * 3600
                grace = {"entries": {approval_grace.record_sha(self.record): {"tested_at": now}}}
                state = {}
                detail = self.stuck_detail(status)
                auto.stuck_cases("cumulus", [detail], state, "p1")
                self.assertEqual(self.alerts([detail], state, grace, now), [])   # 60 h left: wait
                self.record["expires_at"] = now + 30 * 3600
                grace = {"entries": {approval_grace.record_sha(self.record): {"tested_at": now}}}
                auto.stuck_cases("cumulus", [detail], state, "p2")
                got = self.alerts([detail], state, grace, now)          # grace never counts when held
                self.assertEqual(len(got), 1)
                self.assertTrue(got[0].startswith("Renewal human needed: foundation:test evaluations[0] on CUMULUS loses"))
                self.assertIn("; " + words + ". ", got[0])
                auto.stuck_cases("cumulus", [detail], state, "p3")
                self.assertEqual(self.alerts([detail], state, grace, now), [])   # once per record version
                changed = self.stuck_detail(status, sha="s2")
                auto.stuck_cases("cumulus", [changed], state, "p4")
                self.assertEqual(len(self.alerts([changed], state, grace, now)), 1)

    def test_deadline_alert_counts_grace_only_with_evidence(self):
        import approval_grace
        now = time.time()
        sha = approval_grace.record_sha(self.record)
        with_grace = {"entries": {sha: {"tested_at": now}}, "revoked": []}
        cases = [  # (hours to expiry, status, grace store, alert expected)
            (50, "evidence_review_pending", None, False),
            (47, "evidence_review_pending", None, True),
            (-23, "evidence_review_pending", with_grace, False),   # grace ends in 49 h
            (-25, "evidence_review_pending", with_grace, True),    # grace ends in 47 h
            (-23, "evidence_review_pending", dict(with_grace, revoked=[sha]), True),   # revoked: no grace
            (10, "changed_since_packet", with_grace, True),        # no grace counted
            (60, "changed_since_packet", None, False),
            (1, "renewable", None, False),
        ]
        for hours, status, grace, expected in cases:
            with self.subTest(hours=hours, status=status, grace=bool(grace)):
                self.record["expires_at"] = now + hours * 3600
                grace = json.loads(json.dumps(grace).replace(sha, approval_grace.record_sha(self.record))) if grace else None
                state = {}
                detail = self.stuck_detail(status)
                auto.stuck_cases("cumulus", [detail], state, "p1")
                got = self.alerts([detail], state, grace, now)
                self.assertEqual(len(got), int(expected))
                if expected:
                    self.assertIn("loses its approval", got[0])
                    self.assertEqual(self.alerts([detail], state, grace, now), [])   # once only
                    import telegram_outbox   # goes past the Telewarden hold, straight to Buddy
                    self.assertTrue(telegram_outbox.SEND_RE.search(got[0]))

    def test_deadline_alert_skips_advisory_routes_and_names_a_stuck_case(self):
        from capability_admission import ADVISORY_TASKS
        now = time.time()
        self.record["expires_at"] = now + 3600
        advisory = sorted(ADVISORY_TASKS)[0]
        self.registry["projects"]["foundation:" + advisory] = {"evaluations": [self.record]}
        state = {}
        detail = dict(self.stuck_detail(), record=["foundation:" + advisory, "evaluations", 0])
        auto.stuck_cases("cumulus", [detail], state, "p1")
        self.assertEqual(self.alerts([detail], state, now=now), [])
        state = {}
        auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p1")
        auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p2")
        self.assertIn(", stuck with instruction_failure.", self.alerts([self.stuck_detail()], state, now=now)[0])

    def test_unreadable_cumulus_grace_counts_no_grace(self):
        with patch.object(auto, "command", side_effect=RuntimeError("read CUMULUS grace failed")):
            self.assertEqual(auto.host_grace("cumulus"), {})
        with patch.object(auto, "command", return_value="[]"):
            self.assertEqual(auto.host_grace("cumulus"), {})
        with patch.object(auto, "command", return_value='{"entries": {"a": {}}}'):
            self.assertEqual(auto.host_grace("cumulus"), {"entries": {"a": {}}})

    def test_only_actionable_results_send(self):
        base = {"reviewed": 3, "renewed": 1, "held": 0, "pending": 2, "packets": 1, "changed": 1,
                "new_cases": [], "alerts": [], "unlisted_held": 0}
        for result, sent in ((base, []),
                             (dict(base, alerts=["Renewal human needed: x"]), ["Renewal human needed: x"]),
                             (dict(base, held=1, unlisted_held=1), ["needs attention"])):
            with self.subTest(sent=sent), patch.object(auto, "EVROOT", self.path), \
                 patch.object(auto, "run_once", return_value=result), \
                 patch("sys.argv", ["foundation_renewal_auto.py"]), patch("job_status.record") as record, \
                 patch.object(auto.renewal, "notify") as notify, patch("builtins.print"):
                self.assertEqual(auto.main(), 1)   # still not ok in the ledger: the review needs a session
                got = [c.args[0] for c in notify.call_args_list]
                self.assertEqual(len(got), len(sent))
                for g, s in zip(got, sent):
                    self.assertIn(s, g)
                self.assertFalse(record.call_args.args[1])

    def test_brief_names_unrenewed_records_and_open_cases(self):
        path = self.path / "renewal-stuck-cases.json"
        self.assertEqual(auto.brief_lines(path), [])          # no review yet
        state = {}
        auto.stuck_cases("cumulus", [self.stuck_detail()], state, "p1")
        auto.stuck_cases("cumulus", [self.stuck_detail(), dict(self.stuck_detail("renewable", ("none",)), record=["foundation:billsnow", "evaluations", 1]),
                                     dict(self.stuck_detail("mechanical_failure"), record=["foundation:billsnow", "evaluations", 0])],
                         state, "p2")
        path.write_text(json.dumps(state))
        line, = auto.brief_lines(path)
        self.assertTrue(line.startswith("• Renewal records the last review did not renew (2): "))
        self.assertIn("billsnow evaluations[0] on CUMULUS: mechanical failure, advisory", line)
        self.assertIn("test evaluations[0] on CUMULUS: evidence review pending, stuck since ", line)
        self.assertIn("(instruction_failure)", line)
        self.assertNotIn("evaluations[1]", line)
        path.write_text("{broken")
        with self.assertRaises(ValueError):                    # the brief says it could not read it
            auto.brief_lines(path)

    def test_new_case_notices_go_to_telewarden_and_the_note_keeps_its_format(self):
        result = {"reviewed": 3, "renewed": 1, "held": 0, "pending": 0, "packets": 1,
                  "changed": 0, "stuck_cases": 1, "new_cases": ["case notice"]}
        with patch.object(auto, "EVROOT", self.path), patch.object(auto, "run_once", return_value=result), \
             patch("sys.argv", ["foundation_renewal_auto.py"]), patch("job_status.record") as record, \
             patch.object(auto.renewal, "notify") as notify, patch("builtins.print"):
            self.assertEqual(auto.main(), 0)
        self.assertEqual([c.args[0] for c in notify.call_args_list], ["case notice"])
        # job_status.review_pending and Skywarden's investigation read this note by fullmatch.
        self.assertEqual(record.call_args.args[2], "reviewed=3 renewed=1 held=0 evidence_pending=0 packets=1")

    def test_stuck_state_is_written_only_when_applying(self):
        root = self.path / "ev"
        root.mkdir()
        with patch.object(auto, "EVROOT", root), patch.object(auto, "remote_packet_name", return_value=None), \
             patch.object(auto, "has_due_records", return_value=False), \
             patch.object(auto.renewal, "sync_cumulus_grace"):
            auto.run_once(lambda *_: {"verdict": "pass"}, apply=False)
            self.assertFalse((root / "renewal-stuck-cases.json").exists())
            auto.run_once(lambda _r, case: {"verdict": "fail" if case in (auto.CONTROL, auto.NEW_DEFECT_CONTROL) else "pass"},
                          apply=True)
            path = root / "renewal-stuck-cases.json"
            self.assertEqual((json.loads(path.read_text()), oct(path.stat().st_mode & 0o777)), ({}, "0o600"))

    def test_preflight_rejects_always_negative_or_positive_reviewer(self):
        for vote in ("pass", "fail", "unsure"):
            self.assertFalse(auto.review_controls(lambda *_: {"verdict": vote}))
        self.assertTrue(auto.review_controls(lambda _, case: {
            "verdict": "fail" if case in (auto.CONTROL, auto.NEW_DEFECT_CONTROL) else "pass"}))

    def test_controls_detect_confusing_prior_with_new(self):
        def confused(_rule, case):
            return {"verdict": "fail" if case in (
                auto.CONTROL, auto.PRIOR_ONLY_DEFECT_CONTROL) else "pass"}
        self.assertFalse(auto.review_controls(confused))
        seen = []
        def correct(rule, case):
            seen.append((rule, case))
            return {"verdict": "fail" if case in (
                auto.CONTROL, auto.NEW_DEFECT_CONTROL) else "pass"}
        self.assertTrue(auto.review_controls(correct))
        self.assertEqual(len(seen), 8)

    def evidence_row(self):
        key = ["foundation:test", "evaluations", 0]
        item = json.loads((self.path / "decisions.json").read_text())["records"][0]
        cases = auto.complete_cases(self.path, item, next(iter(auto.packet_sections(self.path).values())))
        return {"record": key, "authority": "operator-evidence-review", "reviewer": "test-operator",
                "record_sha256": auto.record_sha(self.record),
                "case_sha256": [auto.hashlib.sha256(c.encode()).hexdigest() for c in cases],
                "assessment": "clear", "rationale": "Compared the entire output against instructions and evidence.",
                "all_requirements_checked": True,
                "checks": [{"SYSTEM_INSTRUCTIONS": "Do not invent sources", "INPUT": "complete evidence",
                            "NEW": "answer", "explanation": "Synthetic test assessment."}]}

    def negative_review(self, *_):
        return {"verdict": "fail", "issue_type": "other", "reason": "claim"}

    def assess(self, row):
        (self.path / "independent-evidence.json").write_text(json.dumps([row]))
        return auto.review_packet(self.path, self.registry, time.time()+72*3600, self.negative_review)

    def test_independent_clearance_overrides_two_negative_votes(self):
        before = json.dumps(self.registry, sort_keys=True)
        approved, _, held, details = self.assess(self.evidence_row())
        self.assertEqual((len(approved), held), (1, 0))
        self.assertEqual(details[0]["verdicts"], ["fail", "fail"])
        self.assertEqual(details[0]["status"], "renewable")
        self.assertEqual(json.dumps(self.registry, sort_keys=True), before)

    def test_independent_confirmed_defect_holds(self):
        row = self.evidence_row(); row["assessment"] = "confirmed_defect"
        approved, _, held, details = self.assess(row)
        self.assertEqual((len(approved), held), (0, 1))
        self.assertEqual(details[0]["status"], "confirmed_defect")

    def test_positive_votes_cannot_override_confirmed_evidence(self):
        row = self.evidence_row(); row["assessment"] = "confirmed_defect"
        self.assess(row)
        approved, _, held, details = auto.review_packet(
            self.path, self.registry, time.time()+72*3600,
            lambda *_: {"verdict": "pass", "issue_type": "none", "reason": "ok"})
        self.assertEqual((len(approved), held), (0, 1))
        self.assertEqual(details[0]["status"], "confirmed_defect")

    def legacy_assessment(self):
        item = json.loads((self.path / "decisions.json").read_text())["records"][0]
        cases = auto.complete_cases(self.path, item, next(iter(auto.packet_sections(self.path).values())))
        # Independently reproduce the pre-S479 serialized envelope, not the helper.
        old_cases = []
        for case in cases:
            prefix, body = case.split("REVIEW EVIDENCE (JSON): ", 1)
            e = json.loads(body)
            old = {"SYSTEM_INSTRUCTIONS": e["SYSTEM_INSTRUCTIONS"], "INPUT": e["INPUT"],
                   "NEW": e["NEW"], "PRIOR": e["PRIOR"]}
            old.update((k, v) for k, v in e.items() if k not in old)
            old_cases.append(prefix + "REVIEW EVIDENCE (JSON): " + json.dumps(old))
        row = self.evidence_row()
        row["case_sha256"] = [auto.hashlib.sha256(c.encode()).hexdigest() for c in old_cases]
        self.assertNotEqual(row["case_sha256"], auto.case_hashes(cases))
        return row, cases

    def test_legacy_hold_survives_presentation_order_with_positive_votes(self):
        row, _ = self.legacy_assessment(); row["assessment"] = "confirmed_defect"
        self.assess(row)
        approved, _, held, details = auto.review_packet(
            self.path, self.registry, time.time()+72*3600,
            lambda *_: {"verdict": "pass", "issue_type": "none", "reason": "ok"})
        self.assertEqual((len(approved), held), (0, 1))
        self.assertEqual(details[0]["status"], "confirmed_defect")

    def test_legacy_clearance_retains_existing_operator_policy(self):
        row, _ = self.legacy_assessment()
        approved, _, held, _ = self.assess(row)
        self.assertEqual((len(approved), held), (1, 0))

    def test_legacy_binding_rejects_changed_content_and_mechanics(self):
        row, cases = self.legacy_assessment(); self.assess(row)
        key = ("foundation:test", "evaluations", 0)
        prefix, body = cases[0].split("REVIEW EVIDENCE (JSON): ", 1)
        for field in ("SYSTEM_INSTRUCTIONS", "INPUT", "NEW", "PRIOR", "extra"):
            with self.subTest(field=field):
                e = json.loads(body); e[field] = str(e.get(field, "")) + " changed"
                changed = [prefix + "REVIEW EVIDENCE (JSON): " + json.dumps(e)]
                self.assertEqual(auto.evidence_check(self.path, key, self.record, changed), "pending")
        self.assertEqual(auto.evidence_check(self.path, key, self.record,
                         ["changed mechanics " + cases[0]]), "pending")

    def test_failed_preflight_still_allows_independent_clearance_in_run_once(self):
        self.assess(self.evidence_row())
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            packet = root / "renewal-20261017-0440-cirrus"
            auto.shutil.copytree(self.path, packet)
            registry = root / "registry.json"
            registry.write_text(json.dumps(self.registry))
            before = registry.read_bytes()
            with patch.object(auto, "EVROOT", root), patch.object(auto.renewal, "REGISTRY", registry), \
                 patch.object(auto, "remote_packet_name", return_value=None), \
                 patch.object(auto, "packet_age_hours", return_value=0), \
                 patch.object(auto, "has_due_records", return_value=False), \
                 patch.object(auto, "install") as install:
                result = auto.run_once(self.negative_review, apply=False)
            self.assertEqual(result["renewable"], 1)
            self.assertEqual(result["pending"], 0)
            install.assert_not_called()
            self.assertEqual(before, registry.read_bytes())

    def test_pending_advisory_record_is_not_counted_as_an_alert(self):
        for advisory, expected in ((False, 1), (True, 0)):
            with tempfile.TemporaryDirectory() as root:
                root = Path(root)
                auto.shutil.copytree(self.path, root / "renewal-20261017-0440-cirrus")
                registry = root / "registry.json"
                registry.write_text(json.dumps(self.registry))
                with patch.object(auto, "EVROOT", root), patch.object(auto.renewal, "REGISTRY", registry), \
                     patch.object(auto, "remote_packet_name", return_value=None), \
                     patch.object(auto, "packet_age_hours", return_value=0), \
                     patch.object(auto, "has_due_records", return_value=False), \
                     patch("capability_admission.expiry_is_advisory", return_value=advisory):
                    result = auto.run_once(self.negative_review, apply=False)
                self.assertEqual(result["pending"], expected)

    def test_stale_unbound_or_reviewer_authored_clearance_cannot_renew(self):
        for key, value in [("record_sha256", "wrong"), ("case_sha256", ["wrong"]),
                           ("reviewer", auto.SECOND_MODEL), ("authority", "model-vote"),
                           ("all_requirements_checked", False), ("checks", []), ("rationale", "")]:
            row = self.evidence_row(); row[key] = value
            approved, _, held, details = self.assess(row)
            self.assertEqual((len(approved), held), (0, 0))
            self.assertEqual(details[0]["status"], "evidence_review_pending")
        row = self.evidence_row(); row["checks"][0]["NEW"] = "invented quote"
        self.assertEqual(self.assess(row)[3][0]["status"], "evidence_review_pending")

    def test_clearance_never_bypasses_mechanical_guard(self):
        row = self.evidence_row()
        packet = self.path / "PACKET.txt"
        packet.write_text(packet.read_text().replace("shape=True", "shape=False"))
        approved, _, held, details = self.assess(row)
        self.assertEqual((len(approved), held), (0, 1))
        self.assertEqual(details[0]["status"], "mechanical_failure")

    def test_changed_record_is_not_reapproved_from_old_packet(self):
        self.record["expires_at"] += 100
        approved, _, held, details = auto.review_packet(
            self.path, self.registry, time.time() + 72 * 3600,
            lambda *_: self.fail("reviewer should not run"))
        self.assertEqual((len(approved), held), (0, 0))
        self.assertEqual([d["status"] for d in details], ["changed_since_packet"])
        # Renewed since the packet (expiry moved out): skipped and not reported.
        self.record["expires_at"] = time.time() + 7 * 86400
        self.assertEqual(auto.review_packet(self.path, self.registry, time.time() + 72 * 3600,
                         lambda *_: self.fail("reviewer should not run"))[3], [])

    def run_packet(self, root, **patches):
        registry = root / "registry.json"
        registry.write_text(json.dumps(self.registry))
        with patch.object(auto, "EVROOT", root), patch.object(auto.renewal, "REGISTRY", registry), \
             patch.object(auto, "remote_packet_name", return_value=None), \
             patch.object(auto, "packet_age_hours", return_value=patches.get("age", 0)), \
             patch.object(auto, "has_due_records", side_effect=patches.get("due", lambda *_: False)), \
             patch.object(auto, "answer_renewal", return_value=("current", {})), \
             patch("capability_admission.expiry_is_advisory", return_value=patches.get("advisory", False)):
            return auto.run_once(lambda *_: self.fail("reviewer should not run"), apply=False)

    def test_still_due_record_changed_after_packet_is_an_alert(self):
        # S612: a contract repin after the 04:40 packet changed every due record's
        # hash; the review skipped all of them and would have reported success.
        self.record["contract_sha256"] = "repinned"
        for advisory, expected in ((False, 1), (True, 0)):
            with tempfile.TemporaryDirectory() as root:
                root = Path(root)
                auto.shutil.copytree(self.path, root / "renewal-20261111-0440-cirrus")
                result = self.run_packet(root, advisory=advisory)
            self.assertEqual((result["changed"], result["reviewed"]), (expected, 0))
        with patch.object(auto, "EVROOT", self.path), \
             patch.object(auto, "run_once", return_value={"reviewed": 0, "renewed": 0, "held": 0,
                          "pending": 0, "packets": 1, "changed": 39}), \
             patch("sys.argv", ["foundation_renewal_auto.py"]), \
             patch("job_status.record") as record, patch.object(auto.renewal, "notify"), \
             patch("builtins.print"):
            self.assertEqual(auto.main(), 1)
        self.assertEqual(record.call_args.args[1:], (False,
            "reviewed=0 renewed=0 held=0 evidence_pending=0 packets=1 changed_since_packet=39"))

    def test_stale_packet_alarm_waits_for_the_daily_builder_window(self):
        # S612: CIRRUS's record was 72 h + seconds out at the 04:50 build, so no
        # packet was due; the 10:00 review must not call that missing.
        now = time.time()
        for earliest_h, raises in ((66.8, False), (47, True)):
            due = lambda host, before, e=now + earliest_h * 3600: host == "cirrus" and e <= before
            with self.subTest(earliest_h=earliest_h), tempfile.TemporaryDirectory() as root:
                root = Path(root)
                auto.shutil.copytree(self.path, root / "renewal-20261107-0450-cirrus")
                empty = root / "empty"
                empty.mkdir()
                if raises:
                    with self.assertRaisesRegex(RuntimeError, "^fresh renewal packet missing$"):
                        self.run_packet(root, age=101, due=due)
                    with self.assertRaisesRegex(RuntimeError, "^CIRRUS renewal packet missing$"):
                        self.run_packet(empty, due=due)
                else:
                    self.assertEqual(self.run_packet(root, age=101, due=due)["packets"], 0)
                    self.assertEqual(self.run_packet(empty, due=due)["packets"], 0)

    def test_unconfirmed_provider_health_holds_record_before_review(self):
        # S620: the installer refuses an unconfirmed health snapshot and the whole
        # batch with it; on 11-13 two such records stopped 12 unanimous renewals.
        path = self.path / "run-anthropic.json"
        rows = json.loads(path.read_text())
        for health in ({"healthy": False, "status": "observation_failed"}, None,
                       {"healthy": True, "model": "other-model"}):
            rows[0]["health"] = health
            path.write_text(json.dumps(rows))
            approved, _, held, details = auto.review_packet(
                self.path, self.registry, time.time() + 72 * 3600,
                lambda *_: self.fail("reviewer should not run"))
            self.assertEqual((len(approved), held), (0, 1), health)
            self.assertEqual(details[0]["status"], "mechanical_failure")

    def test_distant_expiry_is_not_reviewed(self):
        approved, _, held, _ = auto.review_packet(
            self.path, self.registry, time.time() + 10,
            lambda *_: self.fail("reviewer should not run"))
        self.assertEqual((len(approved), held), (0, 0))

    def test_missing_packet_uses_builder_live_expiry(self):
        with patch.object(auto, "command", return_value=json.dumps({
            "earliest_expiry": "2026-10-20T10:00"})):
            cutoff = auto.datetime(2026, 10, 20, 11, 0, tzinfo=auto.ZoneInfo(
                "America/New_York")).timestamp()
            self.assertTrue(auto.has_due_records("cumulus", cutoff))
            self.assertFalse(auto.has_due_records("cirrus", cutoff - 7200))
        with patch.object(auto, "command", return_value='{"earliest_expiry": null}'):
            self.assertFalse(auto.has_due_records("cumulus", cutoff))

    def test_hoa_retention_skips_already_changed_record(self):
        hoa_record = {"approved": True, "expires_at": time.time() + 3600}
        self.registry["projects"]["hoa_screening"] = {"evaluations": [hoa_record]}
        doc = json.loads((self.path / "decisions.json").read_text())
        doc["hoa"] = [{"index": 0, "approved": None, "rationale": ""}]
        (self.path / "decisions.json").write_text(json.dumps(doc))
        (self.path / "hoa-retention.json").write_text(json.dumps([{
            "index": 0, "passed": True,
            "old_record_sha256": auto.record_sha(hoa_record)}]))
        _, hoa, _, _ = auto.review_packet(
            self.path, self.registry, time.time() + 72 * 3600,
            lambda *_: {"verdict": "pass", "issue_type": "none", "reason": "supported", "new_span_id": "NONE"})
        self.assertEqual(len(hoa), 1)
        hoa_record["expires_at"] += 100
        _, hoa, _, _ = auto.review_packet(
            self.path, self.registry, time.time() + 72 * 3600,
            lambda *_: {"verdict": "pass", "issue_type": "none", "reason": "supported", "new_span_id": "NONE"})
        self.assertEqual(len(hoa), 0)


if __name__ == "__main__":
    unittest.main()
