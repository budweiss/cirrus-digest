"""Synthetic checks for the server research agent: temp roots only, no network or mail."""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import client_research_agent as A
import intake_lifecycle
from conversation_memory import Memory

QUESTION = ('Research this topic and give me a list of topics with the science behind each story.\n\n'
            'William Example\nPresident\nExample Property Services\n555-123-4567')
CFG = {'mode': 'live', 'signoff': 'CUMULUS', 'web_providers': [], 'clients': {'bill': {'greeting': 'Bill', 'basis': 'synthetic test'}},
       'model': 'claude-sonnet-5-5', 'agent_budget_usd': 1.25, 'check_budget_usd': 0.4, 'daily_requests': 5,
       'agent_timeout': 900, 'check_timeout': 360, 'alert_clients': ['bill', 'alyssa']}
GOOD = {'status': 'answered', 'reply': 'Here is the list you asked for. ' * 5,
        'sources': [{'title': 'Bibliography', 'url': 'https://example.org/books'}], 'stuck_reason': ''}


def fake_run(agent_results, checks, verifies=None):
    calls = []

    def run(prompt, system, tools, budget, timeout, model, key, max_turns=40):
        calls.append({'tools': tools, 'prompt': prompt, 'budget': budget, 'system': system})
        queue = checks if tools == ['WebFetch'] else agent_results
        if system == A.VERIFY_RULES:
            queue = verifies if verifies is not None else checks
        models = {'claude-sonnet-5-5': 0.08, 'claude-haiku-4-5': 0.02} if tools != ['WebFetch'] else {'claude-sonnet-5-5': 0.1}
        item = queue.pop(0)            # a str is raw model text (S679: a plain-text reply, not JSON)
        return {'text': item if isinstance(item, str) else json.dumps(item), 'cost': 0.1, 'turns': 3,
                'error': False, 'subtype': 'success', 'models': models}
    run.calls = calls
    return run


class Agent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'config').mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def held(self, client='bill', label='needs web research; no job started, so it waits for you', age=600, mid='<m1>',
             question=QUESTION):
        turn = Memory(self.root).add(owner='cumulus1', client=client, project='general', thread='research',
                                     message_id=mid, question=question, state='needs_review',
                                     meta={'requires_buddy': True})
        row = [1, 'client@example.test', 'Research', QUESTION, mid]
        from email.message import EmailMessage
        msg = EmailMessage()
        msg['Message-ID'] = mid
        msg.set_content(question)
        intake_lifecycle.capture(self.root, row, msg.as_bytes())
        intake_lifecycle.update(self.root, row, 'blocked_on_evidence', 'cowork',
                                label + '; review saved attempt; preserve budget and send uncertainty',
                                {'client': client, 'answer_request_id': turn['id']})
        with intake_lifecycle.connect(self.root) as db:
            db.execute('UPDATE requests SET created=?', (time.time() - age,))
        return turn['id'], row

    def state(self):
        with intake_lifecycle.connect(self.root) as db:
            r = db.execute('SELECT state,owner,next_action,evidence FROM requests').fetchone()
        return r['state'], r['owner'], r['next_action'], json.loads(r['evidence'])

    def test_own_words_drop_signature_and_contact_lines(self):
        text = A.own_words(QUESTION + '\nwrite to me at someone@example.test')
        self.assertTrue(text.startswith('Research this topic'))
        for gone in ('William', 'President', '555-123-4567', 'someone@example.test'):
            self.assertNotIn(gone, text)

    def test_one_line_email_keeps_the_question_and_loses_the_signature(self):
        one = ('I want new story ideas in his style. Provide a brief synopsis. William Example President '
               'Example Property Services 555-123-4567')
        self.assertEqual(A.own_words(one, 'William Example'), 'I want new story ideas in his style. Provide a brief synopsis.')
        self.assertEqual(A.own_words('Call 555-123-4567 about the plow schedule, please.'),
                         'Call  about the plow schedule, please.')

    def test_name_inside_the_request_is_not_the_signature(self):
        text = ('Format the book and create the cover. List the author as William Example. Send me the '
                'artwork.\r\n\r\nWilliam Example\r\nPresident\r\nExample Property Services\r\n555-123-4567')
        self.assertEqual(A.own_words(text, 'William Example'),
                         'Format the book and create the cover. List the author as William Example. Send me the artwork.')

    def test_short_unpunctuated_request_survives_signature_cleanup(self):
        text = 'Hi Bill\nPlease send the snow list\nThanks\nWilliam Example\n555-123-4567'
        self.assertEqual(A.own_words(text, 'William Example'),
                         'Hi Bill\nPlease send the snow list\nThanks')
        self.assertEqual(A.own_words('555-123-4567\nWilliam Example', 'William Example'), '')

    def test_unreadable_question_is_stuck_not_sent(self):
        aid, _ = self.held()
        Memory(self.root).update(aid, answer='')
        with sqlite3.connect(self.root / 'data/conversations/memory.sqlite3') as db:
            db.execute("UPDATE turns SET question='William Example' WHERE id=?", (aid,))
        run, notes = fake_run([], []), []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        cfg = {**CFG, 'clients': {'bill': dict(CFG['clients']['bill'], signature='William Example')}}
        self.assertEqual(A.process(self.root, cfg, row, 'k', {}, run=run, notify=notes.append), 'stuck')
        self.assertEqual(run.calls, [])
        self.assertIn('could not be read', notes[0])

    def test_candidates_take_only_research_or_review_holds_for_opted_in_clients(self):
        ledger = A.Ledger(self.root)
        self.held()
        self.assertEqual(len(A.candidates(self.root, CFG, ledger)), 1)
        self.tearDown(); self.setUp(); self.held(label='asks for a new report or file; your decision')
        self.assertEqual(len(A.candidates(self.root, CFG, A.Ledger(self.root))), 1)
        for kwargs in ({'label': 'interrupted handler: reconcile effects before retry'}, {'client': 'alyssa'},
                       {'age': 4 * 86400}):
            with self.subTest(**kwargs):
                self.tearDown(); self.setUp(); self.held(**kwargs)
                self.assertEqual(A.candidates(self.root, CFG, A.Ledger(self.root)), [])
        self.tearDown(); self.setUp()
        _, row = self.held()
        intake_lifecycle.update(self.root, row, 'blocked_on_evidence', 'cowork', 'review request safety hold locally')
        self.assertEqual(A.candidates(self.root, CFG, A.Ledger(self.root)), [])

    def test_attached_word_routes_to_file_work_without_model_or_send(self):
        from email.message import EmailMessage
        from mail_attachment_handoff import inventory, route_document_work
        import io, zipfile
        question = 'Format this in Microsoft Word for 5.5x8.5 and send me the formatted document in Word.'
        aid, payload = self.held(question=question)
        rid = intake_lifecycle.identity(payload[1], payload[4])
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as z:
            z.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Synthetic manuscript only.</w:t></w:r></w:p></w:body></w:document>')
        msg = EmailMessage(); msg['Message-ID'] = payload[4]; msg.set_content(question)
        msg.add_attachment(buffer.getvalue(), maintype='application',
                           subtype='vnd.openxmlformats-officedocument.wordprocessingml.document',
                           filename='synthetic-manuscript.docx')
        (self.root / 'data/intake-lifecycle' / (rid + '.eml')).write_bytes(msg.as_bytes())
        files = inventory(self.root, rid)
        self.assertEqual(files['state'], 'checked')
        rec = {'kind': 'answer', 'status': 'accepted', 'requester': 'bill'}
        self.assertTrue(route_document_work(rec, question, files['attachments']))
        self.assertEqual(rec['kind'], 'deliverable')
        # Legacy already-held requests must be protected independently of intake.
        ledger = A.Ledger(self.root); row = A.candidates(self.root, CFG, ledger)[0]
        before = Memory(self.root).get(aid)
        from unittest.mock import Mock
        run = Mock(side_effect=AssertionError('model must not run'))
        send = Mock(side_effect=AssertionError('mail must not send'))
        self.assertEqual(A.process(self.root, dict(CFG, fallback=False), row, 'synthetic', {}, run=run, send=send, notify=lambda text: None),
                         'attachment_handoff')
        run.assert_not_called(); send.assert_not_called()
        self.assertFalse(ledger.attempted(rid))
        self.assertEqual(Memory(self.root).get(aid), before)
        self.assertEqual(self.state()[0], 'blocked_no_worker')
        self.assertEqual(self.state()[3]['attachment_handoff']['attachment_count'], 1)
        import cowork_callback
        self.assertEqual(cowork_callback.eligible(self.root)[0]['id'], rid)
        self.assertEqual(A.candidates(self.root, CFG, ledger), [])
        # Fresh intake ends in the same visible file-worker handoff.
        intake_lifecycle.finish(self.root, payload, rec)
        self.assertEqual(self.state()[0], 'blocked_no_worker')

    def test_video_or_audio_request_goes_to_a_person_not_a_written_script(self):
        # S718: Bill asked for a remade trailer, then one with sound and narration (12-07),
        # and got a written script both times, each marked done.
        for ask in ('Remake the 15 second trailer and make the presentation more dramatic highlighting the threat.',
                    'Create the video trailer with sound and narration.'):
            with self.subTest(ask=ask):
                self.tearDown(); self.setUp()
                aid, payload = self.held(question=ask)
                ledger = A.Ledger(self.root); row = A.candidates(self.root, CFG, ledger)[0]
                run = fake_run([], [])
                self.assertEqual(A.process(self.root, CFG, row, 'synthetic', {}, run=run), 'media_handoff')
                self.assertEqual(run.calls, [])
                self.assertFalse(ledger.attempted(row['id']))
                state, owner, action, evidence = self.state()
                self.assertEqual((state, owner, action), ('blocked_no_worker', 'cowork', A.BRIDGE_ACTION))
                self.assertFalse(evidence['media_handoff']['model_attempt_started'])
        for ask in ('Make a list of video surveillance vendors in Maryland.',
                    'Research the best video doorbells for rental units.',
                    'Write a 15 second trailer script for the book.',
                    'Create a report on audio equipment prices.'):
            self.assertIsNone(A.MEDIA_RX.search(ask), ask)

    def test_missing_original_is_not_treated_as_no_attachment(self):
        aid, payload = self.held()
        rid = intake_lifecycle.identity(payload[1], payload[4])
        (self.root / 'data/intake-lifecycle' / (rid + '.eml')).unlink()
        ledger = A.Ledger(self.root); row = A.candidates(self.root, CFG, ledger)[0]
        run = fake_run([], [])
        self.assertEqual(A.process(self.root, CFG, row, 'synthetic', {}, run=run), 'attachment_handoff')
        self.assertEqual(run.calls, [])
        self.assertFalse(ledger.attempted(rid))
        self.assertEqual(self.state()[3]['attachment_handoff']['reason'], 'mime_unavailable')

    def test_document_routing_preserves_safety_and_non_file_questions(self):
        from mail_attachment_handoff import route_document_work
        doc = [{'name': 'test.docx', 'type': 'application/octet-stream'}]
        for kind in ('answer', 'feedback', 'build', 'research'):
            rec = {'kind': kind, 'status': 'accepted'}
            self.assertTrue(route_document_work(rec, 'Please format this.', doc))
        for kind, status, question in (
                ('resend', 'accepted', 'Format this in Word'),
                ('confirmation', 'accepted', 'Format this in Word'),
                ('answer', 'refused', 'Format this in Word'),
                ('answer', 'accepted', 'How do I format a Word document?'),
                ('answer', 'accepted', 'What does this word mean?'),
                ('answer', 'accepted', 'Research the history of paper.')):
            rec = {'kind': kind, 'status': status}
            self.assertFalse(route_document_work(rec, question, doc))
            self.assertEqual(rec['kind'], kind)

    def test_parse_json_and_gate(self):
        self.assertEqual(A.parse_json('Done.\n```json\n{"status":"stuck"}\n```')['status'], 'stuck')
        with self.assertRaises(ValueError):
            A.parse_json('no json here')
        self.assertEqual(A.gate(GOOD), [])
        self.assertIn('sources', A.gate(dict(GOOD, sources=[])))
        # S679 rehearsal: a complete list cited 16+ pages; that is not a defect.
        self.assertEqual(A.gate(dict(GOOD, sources=[{'url': 'https://example.org/%d' % i} for i in range(30)])), [])
        self.assertIn('sources', A.gate(dict(GOOD, sources=[{'url': 'https://example.org/%d' % i} for i in range(41)])))
        self.assertIn('commitment', A.gate(dict(GOOD, reply=GOOD['reply'] + ' We will submit a bid for you.')))
        self.assertEqual(A.gate({'status': 'stuck'}), ['not_answered'])
        # Bill's 11-23 replies said these; none is true of CUMULUS.
        for said in ("This channel only takes a plain-text email body, so we can't attach a file.",
                     'We can’t send the novel as a series of emails.',
                     'We send one reply per question, so this email is the only one.',
                     'and we cannot send it as a file or as one email per chapter.'):
            self.assertIn('delivery_claim', A.gate(dict(GOOD, reply=GOOD['reply'] + ' ' + said)), said)
        self.assertIn('voice', A.gate(dict(GOOD, reply=GOOD['reply'] + ' The client asked for one email per scene.')))
        self.assertNotIn('voice', A.gate(GOOD))
        for fine in ('We cannot confirm the file number on the county page.',
                     'We could not find a public file for that permit.', 'The file is attached.'):
            self.assertNotIn('delivery_claim', A.gate(dict(GOOD, reply=GOOD['reply'] + ' ' + fine)), fine)

    def test_answered_request_is_sent_once_and_proven(self):
        aid, _ = self.held()
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        sent, notes = [], []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'synthetic-key', {}, run=run,
                            send=lambda *a: sent.append(a) or True, verify=lambda *a: {'uid': '7'},
                            notify=notes.append)
        self.assertEqual(out, 'sent_verified')
        self.assertEqual(len(sent), 1)
        frm, pw, to, cc, subject, body = sent[0]
        self.assertEqual((to, subject), ('client@example.test', 'Re: Research'))
        self.assertTrue(body.startswith('Hi Bill,') and body.rstrip().endswith('-- CUMULUS'))
        self.assertIn('https://example.org/books', body)
        self.assertNotIn('555-123-4567', run.calls[0]['prompt'])
        self.assertNotIn('William', run.calls[0]['prompt'])
        turn = Memory(self.root).get(aid)
        self.assertEqual((turn['state'], turn['answer'], turn['meta']['requires_buddy']), ('delivered', body, False))
        self.assertEqual(self.state()[:2], ('sent_verified', 'delivery-review'))
        self.assertEqual(notes, [])
        self.assertEqual(A.candidates(self.root, CFG, A.Ledger(self.root)), [])

    def test_reply_is_signed_by_the_box_the_client_wrote_to(self):
        # S679: compose() hard-coded "-- CUMULUS"; CIRRUS covers Bill too since 11-24
        self.held()
        cfg = dict(CFG, signoff='CIRRUS')
        sent = []
        row = A.candidates(self.root, cfg, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            A.process(self.root, cfg, row, 'synthetic-key', {}, run=fake_run([GOOD], [{'passed': True, 'issues': []}]),
                      send=lambda *a: sent.append(a) or True, verify=lambda *a: {'uid': '8'}, notify=lambda m: None)
        self.assertTrue(sent[0][5].rstrip().endswith('-- CIRRUS'))
        self.assertNotIn('CUMULUS', sent[0][5])
        path = self.root / A.CONFIG
        path.write_text(json.dumps({k: v for k, v in CFG.items() if k != 'signoff'}))
        with self.assertRaises(ValueError):                         # no sign-off, no sends
            A.load_config(self.root)
        self.assertFalse(A.takes(self.root, 'bill'))               # and intake says it waits

    def test_a_follow_up_sees_our_earlier_reply_in_the_same_thread(self):
        memory = Memory(self.root)
        first = memory.add(owner='cumulus1', client='bill', project='general', thread='research', message_id='<m0>',
                           question='Give me story ideas.\n\nWilliam Example\n555-123-4567', state='delivered')
        memory.update(first['id'], answer='Hi Bill, IDEA 1: MIRROR, about mirror-image bacteria.')
        with sqlite3.connect(self.root / 'data/conversations/memory.sqlite3') as db:
            db.execute('UPDATE turns SET created=created-100 WHERE id=?', (first['id'],))
        self.held()
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True, verify=lambda *a: {'uid': '1'},
                      notify=lambda t: None)
        for call in run.calls:
            self.assertIn('IDEA 1: MIRROR', call['prompt'])
            self.assertNotIn('555-123-4567', call['prompt'])
        self.assertLess(run.calls[0]['prompt'].index('IDEA 1'), run.calls[0]['prompt'].index("Client's question"))

    def test_each_run_records_the_models_it_used_and_their_cost(self):
        self.held()
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'), patch('llm_budget.record_sdk_cost') as cost:
            A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True, verify=lambda *a: {'uid': '1'},
                      notify=lambda t: None)
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual(detail['models'], {'claude-sonnet-5-5': 0.18, 'claude-haiku-4-5': 0.02})
        self.assertEqual([e['models'] for e in detail['log'] if e.get('stage') in ('research', 'source-check')],
                         [['claude-haiku-4-5', 'claude-sonnet-5-5'], ['claude-sonnet-5-5']])
        self.assertTrue(detail['hold_label'].startswith('needs web research'))
        self.assertEqual(sorted(c.kwargs['model'] for c in cost.call_args_list), ['claude-haiku-4-5', 'claude-sonnet-5-5'])

    def test_other_foundation_models_try_before_anyone_is_told(self):
        self.held()
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], [],
                       verifies=[{'passed': True, 'issues': [], 'sources': [{'title': 'Checked', 'url': 'https://example.org/ok'}]}])
        drafts = {'gemini': {'status': 'stuck'}, 'openai': dict(GOOD, sources=[])}
        calls, sent, notes = [], [], []
        def call(provider, system, user, creds, **kw):
            calls.append((provider, kw.get('task'), system == A.FALLBACK_RULES))
            self.assertEqual(creds['kimi_timeout'], 300)     # the ladder's own longer Kimi limit
            self.assertEqual(creds['openai_model'], 'gpt-6-astra')   # same model on both boxes
            return json.dumps(drafts[provider])
        creds = {'gemini_api_key': 'x', 'openai_api_key': 'y', 'openai_model': 'gpt-4o-mini'}
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', creds, run=run, call=call, send=lambda *a: sent.append(a) or True,
                            verify=lambda *a: {'uid': '1'}, notify=notes.append)
        self.assertEqual(out, 'sent_verified')
        self.assertEqual([c[0] for c in calls], ['gemini', 'openai'])
        self.assertTrue(all(c[1] == 'client-research-fallback:bill' and c[2] for c in calls))
        self.assertIn('https://example.org/ok', sent[0][5])
        self.assertEqual(notes, [])
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual(detail['answered_by_fallback'], 'openai')
        self.assertEqual([t['outcome'] for t in detail['fallback']], ['stuck', 'verified'])
        self.assertEqual(detail['fallback'][1]['model'], 'gpt-6-astra')
        self.assertEqual([e.get('stuck_reason') for e in detail['log'] if e.get('stage') == 'agent'], ['no source'])
        self.assertEqual(creds['openai_model'], 'gpt-4o-mini')      # the shared setting is untouched

    def test_fix_links_uses_only_pages_the_check_opened(self):
        dead, good = 'https://sba.gov/old-vetcert', 'https://www.sba.gov/vetcert'
        reply = 'Apply at %s today. More at %s/faq and https://elsewhere.test/x.' % (dead, dead)
        opened = [{'title': 'VetCert', 'url': good}]
        out, n = A.fix_links(reply, [{'old': dead, 'new': good}], opened)
        self.assertEqual(n, 1)
        self.assertIn('Apply at %s today.' % good, out)
        self.assertIn('%s/faq' % dead, out)                      # a longer link is never cut into
        for fixes in ([{'old': dead, 'new': 'https://not-opened.test'}],      # not a page it opened
                      [{'old': 'https://not-in-reply.test', 'new': good}],     # nothing to replace
                      [{'old': dead, 'new': 'javascript:alert(1)'}],           # not a web link
                      'not a list', [None, 'x']):
            with self.subTest(fixes=fixes):
                self.assertEqual(A.fix_links(reply, fixes, opened + [{'url': 'javascript:alert(1)'}]), (reply, 0))

    def test_ladder_draft_with_a_dead_link_is_fixed_not_failed(self):
        # S679: the check failed whole drafts over a 404 it had already found the right page for
        self.held()
        dead, good = 'https://sba.gov/old-vetcert', 'https://www.sba.gov/vetcert'
        draft = dict(GOOD, reply='The program is VetCert. Apply at %s with your DD-214 and SAM.gov record.' % dead, sources=[])
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], [],
                       verifies=[{'passed': True, 'issues': [], 'sources': [{'title': 'VetCert', 'url': good}],
                                  'link_fixes': [{'old': dead, 'new': good}]}])
        sent = []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', {'openai_api_key': 'y'}, run=run,
                            call=lambda *a, **k: json.dumps(draft), send=lambda *a: sent.append(a) or True,
                            verify=lambda *a: {'uid': '1'}, notify=lambda m: None)
        self.assertEqual(out, 'sent_verified')
        self.assertIn('Apply at %s with' % good, sent[0][5])
        self.assertNotIn(dead, sent[0][5])
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual(detail['fallback'][0]['link_fixes'], 1)

    def test_ladder_rules_name_the_box_and_say_whether_it_can_search(self):
        web, memory = A.ladder_rules('CIRRUS', True), A.ladder_rules('CIRRUS', False)
        self.assertIn(A.WEB, web)
        self.assertNotIn(A.NO_WEB, web)
        self.assertIn(A.NO_WEB, memory)
        for rules in (web, memory):
            self.assertIn('CIRRUS', rules)
            self.assertNotIn('CUMULUS', rules)

    def test_web_search_models_draft_with_search_and_others_from_memory(self):
        # S679, Buddy 11-24: "give the backup models web search now"
        self.held()
        cfg = dict(CFG, web_providers=['openai'], signoff='CIRRUS')
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], [],
                       verifies=[{'passed': False, 'issues': ['wrong'], 'sources': []},
                                 {'passed': True, 'issues': [], 'sources': [{'title': 'SBA', 'url': 'https://www.sba.gov/vetcert'}]}])
        memory_calls, web_calls, sent, notes = [], [], [], []
        def call(provider, system, user, creds, **kw):
            memory_calls.append((provider, A.NO_WEB in system))
            return json.dumps(dict(GOOD, sources=[]))
        def web(provider, system, user, creds, client):
            web_calls.append((provider, A.WEB in system, 'CIRRUS' in system and 'CUMULUS' not in system))
            return json.dumps(dict(GOOD, sources=[])), 2
        row = A.candidates(self.root, cfg, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, cfg, row, 'k', {'gemini_api_key': 'x', 'openai_api_key': 'y'}, run=run,
                            call=call, web=web, send=lambda *a: sent.append(a) or True,
                            verify=lambda *a: {'uid': '1'}, notify=notes.append)
        self.assertEqual(out, 'sent_verified')
        self.assertEqual(memory_calls, [('gemini', True)])           # not on the web list: drafts from memory
        self.assertEqual(web_calls, [('openai', True, True)])        # searches, and writes as CIRRUS
        self.assertIn('CIRRUS', run.calls[0]['system'])                # the main writer is told its box too
        self.assertNotIn('CUMULUS', run.calls[0]['system'])
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual(detail['fallback'][1]['searches'], 2)

    def test_stuck_telegram_names_the_box(self):
        self.held()
        cfg = dict(CFG, signoff='CIRRUS', fallback=False)
        notes = []
        row = A.candidates(self.root, cfg, A.Ledger(self.root))[0]
        A.process(self.root, cfg, row, 'k', {}, run=fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], []),
                  send=lambda *a: True, verify=lambda *a: None, notify=notes.append)
        self.assertTrue(notes[0].startswith('CIRRUS research agent'))

    def test_two_stuck_requests_with_one_subject_get_two_telewarden_cases(self):
        # S699: case tw-87a890cd3e merged Bill's 07:23 and 10:10 "Re: Research" requests.
        import telewarden as tw
        import telegram_outbox
        self.held(mid='<m1>'); self.held(mid='<m2>')
        notes = []
        rows = A.candidates(self.root, CFG, A.Ledger(self.root))
        self.assertEqual(len(rows), 2)
        for row in rows:
            A.process(self.root, CFG, row, 'k', {}, run=fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], []),
                      send=lambda *a: True, verify=lambda *a: None, notify=notes.append)
            self.assertIn('[request %s]' % row['id'][:12], notes[-1])
        self.assertEqual(len(notes), 2)
        for note in notes:
            self.assertTrue(telegram_outbox.SEND_RE.search(note))   # still held for Telewarden first
        case = lambda note: tw.classify({'job': 'client_research_agent', 'text': note, 'source': 'cumulus1'})
        ids = [case(note)[1][0][0] for note in notes]
        self.assertEqual([case(note)[0] for note in notes], ['warning', 'warning'])
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(case(notes[0])[1][0][0], ids[0])   # the same request again stays one case

    def responses(self, provider, replies, creds):
        bodies = []
        class Reply:
            def __init__(self, data): self.data = data
            def raise_for_status(self): pass
            def json(self): return self.data
        def post(url, json=None, timeout=None, headers=None):
            bodies.append((url, json, headers))
            return Reply(replies[len(bodies) - 1])
        import sys, types        # the MacBook has no requests; both boxes do
        fakes = {'requests': types.SimpleNamespace(post=post),
                 'llm_budget': types.SimpleNamespace(record_call=lambda *a, **k: None)}
        with patch.dict(sys.modules, fakes):
            out = A.web_draft(provider, 'rules', 'question', creds, 'bill')
        return out, bodies

    def test_kimi_extra_tool_calls_are_answered_and_the_exchange_resent(self):
        # S679, 11-24: Kimi K3 asked for web_fetch it was not given and stopped; Moonshot keeps no state
        final = {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(GOOD)}]}],
                 'usage': {'input_tokens': 20, 'output_tokens': 5}}
        first = {'output': [{'type': 'web_search_call'}, {'type': 'function_call', 'call_id': 'c1', 'name': 'web_fetch'}],
                 'usage': {'input_tokens': 10, 'output_tokens': 2}}
        (text, searches), bodies = self.responses('kimi', [first, final], {'kimi_api_key': 'SECRET-KEY', 'kimi_model': 'kimi-k3'})
        self.assertEqual(A.parse_json(text)['status'], 'answered')
        self.assertEqual(searches, 1)
        self.assertEqual([b[0] for b in bodies], ['https://api.moonshot.ai/v1/responses'] * 2)
        self.assertEqual(bodies[0][1]['input'], 'question')
        resent = bodies[1][1]['input']
        self.assertEqual(resent[0], {'role': 'user', 'content': 'question'})
        self.assertEqual(resent[-1], {'type': 'function_call_output', 'call_id': 'c1', 'output': A.NOT_AVAILABLE})
        for url, body, headers in bodies:
            self.assertNotIn('SECRET-KEY', url)                   # keys go in the header only
            self.assertEqual(headers['Authorization'], 'Bearer SECRET-KEY')

    def test_grok_asks_for_json_and_stops_after_three_rounds(self):
        loop = {'output': [{'type': 'function_call', 'call_id': 'c', 'name': 'web_search'}], 'usage': {}}
        (text, searches), bodies = self.responses('grok', [loop, loop, loop], {'grok_api_key': 'g', 'grok_model': 'grok-x'})
        self.assertEqual(len(bodies), 3)                            # never an endless tool loop
        self.assertEqual(text, '')                                  # unreadable, so the ladder's retry or next model
        self.assertEqual(bodies[0][1]['text'], {'format': {'type': 'json_object'}})
        self.assertTrue(bodies[0][0].startswith('https://api.x.ai/'))

    def test_unreadable_draft_gets_one_more_try(self):
        # S679: gpt-6-astra wrote plain text instead of the JSON in 6 of 24 real calls
        self.held()
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], [],
                       verifies=[{'passed': True, 'issues': [], 'sources': [{'title': 'Checked', 'url': 'https://example.org/ok'}]}])
        prose = 'The program is VetCert. Apply on the SBA site.'          # no JSON at all
        replies = {'gemini': [prose, prose], 'openai': [prose, json.dumps(dict(GOOD, sources=[]))]}
        calls, sent = [], []
        def call(provider, system, user, creds, **kw):
            calls.append(provider)
            self.assertTrue(user.endswith(A.JSON_REMINDER))
            return replies[provider].pop(0)
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', {'gemini_api_key': 'x', 'openai_api_key': 'y'}, run=run, call=call,
                            send=lambda *a: sent.append(a) or True, verify=lambda *a: {'uid': '1'}, notify=lambda m: None)
        self.assertEqual(out, 'sent_verified')
        self.assertEqual(calls, ['gemini', 'gemini', 'openai', 'openai'])   # two tries each, never a third
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual([(t['outcome'], t.get('retried')) for t in detail['fallback']],
                         [('error:ValueError', 'unreadable_json'), ('verified', 'unreadable_json')])

    def test_a_promise_of_later_work_is_turned_back(self):
        # S689: Bill's 11-27 reply from the Kimi fallback, verified and sent. Nothing could keep it.
        kimi = ('The print-ready PDF we produced cannot be reflowed and retitled accurately. Send us the Word '
                'version and we will return the consolidated book with new descriptive chapter titles.')
        for said in (kimi, "Once we have it, we'll send you the revised file.", 'We will then prepare the list.',
                     'We’ll have the chapters done by Friday.'):
            self.assertIn('future_work', A.gate(dict(GOOD, reply=GOOD['reply'] + ' ' + said)), said)
        story = dict(GOOD, reply='"We\'ll send a crew at dawn," Pruitt said. ' * 4, sources=[], invented_only=True)
        for fine in ('"Longer than your software has been running. I\'ll send you a photo," Ortiz said.',
                     'We sent the list on Tuesday.', 'We will need the parcel number to look further.'):
            self.assertNotIn('future_work', A.gate(dict(GOOD, reply=GOOD['reply'] + ' ' + fine)), fine)
        self.assertEqual(A.gate(story), [])                      # invented writing: characters may promise
        # The ladder turns it back before paying for a verifier run, and the next model gets the question.
        self.held()
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'the manuscript is not available'}], [],
                       verifies=[{'passed': True, 'issues': [], 'sources': GOOD['sources']}])
        def call(provider, system, user, creds, **kw):
            return json.dumps(dict(GOOD, reply=GOOD['reply'] + (' ' + kimi if provider == 'kimi' else '')))
        sent = []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, dict(CFG, fallback_providers=['kimi', 'deepseek']), row, 'k',
                            {'kimi_api_key': 'x', 'deepseek_api_key': 'y'}, run=run, call=call,
                            send=lambda *a: sent.append(a) or True, verify=lambda *a: {'uid': '1'}, notify=lambda m: None)
        self.assertEqual(out, 'sent_verified')
        self.assertNotIn('we will return', sent[0][5])
        self.assertEqual(len([c for c in run.calls if c['system'] == A.VERIFY_RULES]), 1)
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual([t['outcome'] for t in detail['fallback']], ['gate:future_work', 'verified'])

    def test_telegram_only_after_every_model_fails(self):
        self.held()
        bad = {'passed': False, 'issues': ['contact name not found on any page'], 'sources': []}
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], [], verifies=[bad, bad])
        calls, notes = [], []
        def call(provider, system, user, creds, **kw):
            calls.append(provider)
            return json.dumps(dict(GOOD, reply=GOOD['reply'] + (' We will submit a bid.' if provider == 'grok' else '')))
        creds = {k: 'x' for k in ('gemini_api_key', 'openai_api_key', 'grok_api_key')}
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        out = A.process(self.root, CFG, row, 'k', creds, run=run, call=call, send=lambda *a: self.fail('sent'),
                        notify=notes.append)
        self.assertEqual(out, 'stuck')
        self.assertEqual(calls, ['gemini', 'openai', 'grok'])
        self.assertEqual(len(notes), 1)
        self.assertIn('3 other foundation models (gemini, openai, grok)', notes[0])
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual([t['outcome'] for t in detail['fallback']], ['check_failed', 'check_failed', 'gate:commitment'])
        # Claude's own reason survives the "all models failed" summary (11-24 09:44: it did not)
        self.assertEqual([e.get('stuck_reason') for e in detail['log'] if e.get('stage') == 'agent'], ['no source'])

    def test_stuck_goes_to_the_help_queue_with_one_message_and_no_send(self):
        self.held()
        run = fake_run([{'status': 'stuck', 'stuck_reason': 'no public source names a contact'}], [])
        sent, notes = [], []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        out = A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: sent.append(a), notify=notes.append)
        self.assertEqual(out, 'stuck')
        self.assertEqual(sent, [])
        state, owner, action, evidence = self.state()
        self.assertEqual((state, owner, action), ('blocked_no_worker', 'cowork', A.BRIDGE_ACTION))
        self.assertEqual(evidence['research_agent']['outcome'], 'stuck')
        self.assertEqual(len(notes), 1)
        self.assertIn('no public source names a contact', notes[0])

    def test_stuck_message_says_why_in_plain_words(self):
        self.held()
        run = fake_run([dict(GOOD, sources=[]), dict(GOOD, sources=[])], [])
        notes = []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        self.assertEqual(A.process(self.root, CFG, row, 'k', {}, run=run, notify=notes.append), 'stuck')
        self.assertIn('the draft had no usable source list', notes[0])

    def test_failed_check_gets_one_revision_then_is_stuck(self):
        self.held()
        bad = {'passed': False, 'issues': ['phone number not on the cited page', 'wrong year', 'dead link']}
        run = fake_run([GOOD, GOOD], [bad, bad])
        notes = []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        self.assertEqual(A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True,
                                   notify=notes.append), 'stuck')
        agent_calls = [c for c in run.calls if c['tools'] != ['WebFetch']]
        self.assertEqual(len(agent_calls), 2)
        self.assertIn('phone number not on the cited page', agent_calls[1]['prompt'])

    def test_nearly_right_draft_is_corrected_in_place_and_sent(self):
        # S825: Bill's 12-23 school-bus answer failed twice, the second time over one word.
        self.held()
        three = {'passed': False, 'issues': ['a', 'b', 'c']}
        one = {'passed': False, 'issues': ['"first-ever" is not on the cited page']}
        second = dict(GOOD, reply='The first-ever case opened in January. ' * 5)
        fixed = dict(GOOD, reply='The case opened in January, says the agency. ' * 5)
        run, sent = fake_run([GOOD, second, fixed], [three, one, {'passed': True, 'issues': []}]), []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: sent.append(a) or True,
                            verify=lambda *a: {'uid': '1'}, notify=lambda t: None)
        self.assertEqual(out, 'sent_verified')
        repair = [c for c in run.calls if c['tools'] != ['WebFetch']][2]
        self.assertIn('first-ever case opened', repair['prompt'])       # it gets its own draft back
        self.assertIn('is not on the cited page', repair['prompt'])
        self.assertEqual(repair['budget'], CFG['check_budget_usd'])
        self.assertIn('says the agency', str(sent))
        self.assertNotIn('first-ever', str(sent))

    def test_correction_is_checked_again_and_a_rejected_draft_is_kept(self):
        self.held()
        bad = {'passed': False, 'issues': ['unsupported date']}
        run = fake_run([GOOD, GOOD, GOOD], [bad, bad, bad])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        cfg = dict(CFG, fallback=False)
        self.assertEqual(A.process(self.root, cfg, row, 'k', {}, run=run, send=lambda *a: self.fail('sent'),
                                   notify=lambda t: None), 'stuck')
        kept = list((self.root / A.STATE / 'rejected').glob('*.json'))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(kept[0].read_text())['draft']['reply'], GOOD['reply'])

    def test_plain_text_research_reply_gets_one_more_try_and_is_sent(self):
        # S679: Bill's 11-24 word-count question went stuck when Claude wrote the email as plain text.
        self.held()
        plain = 'A typical Michael Crichton novel runs about 100,000 words. ' * 3
        run = fake_run([plain, GOOD], [{'passed': True, 'issues': []}])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True,
                            verify=lambda *a: {'uid': '1'}, notify=lambda t: None)
        self.assertEqual(out, 'sent_verified')
        agent_calls = [c for c in run.calls if c['tools'] != ['WebFetch']]
        self.assertEqual(len(agent_calls), 2)
        self.assertIn('not the JSON object', agent_calls[1]['prompt'])
        self.assertTrue(all(c['prompt'].endswith(A.JSON_REMINDER) for c in agent_calls))

    def test_two_unreadable_research_replies_are_stuck_after_two_tries(self):
        self.held()
        run, notes = fake_run(['no json here, just prose ' * 5, 'still prose ' * 5], []), []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        cfg = dict(CFG, fallback=False)
        self.assertEqual(A.process(self.root, cfg, row, 'k', {}, run=run, send=lambda *a: True,
                                   notify=notes.append), 'stuck')
        self.assertEqual(len(run.calls), 2)
        self.assertIn('could not be read', notes[0])

    def test_revision_that_passes_is_sent(self):
        self.held()
        run = fake_run([GOOD, GOOD], [{'passed': False, 'issues': ['unsupported date']}, {'passed': True, 'issues': []}])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True,
                            verify=lambda *a: {'uid': '1'}, notify=lambda t: None)
        self.assertEqual(out, 'sent_verified')

    def test_uncertain_send_is_held_and_never_retried(self):
        aid, _ = self.held()
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        notes, sent = [], []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        out = A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: sent.append(a) or False,
                        notify=notes.append)
        self.assertEqual(out, 'delivery_unknown')
        self.assertEqual(Memory(self.root).get(aid)['state'], 'delivery_unknown')
        self.assertIn('never resend', self.state()[2])
        self.assertEqual(A.candidates(self.root, CFG, A.Ledger(self.root)), [])
        self.assertEqual((len(sent), len(notes)), (1, 1))

    def test_a_claimed_request_is_not_processed_twice(self):
        self.held()
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        self.assertTrue(A.claim(self.root, row['id']))
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        self.assertEqual(A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True), 'skipped_claimed')
        self.assertEqual(run.calls, [])

    def test_dry_run_writes_the_draft_and_leaves_the_request_held(self):
        aid, _ = self.held()
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        out = A.process(self.root, dict(CFG, mode='dry-run'), row, 'k', {}, run=run,
                        send=lambda *a: self.fail('dry run sent mail'))
        self.assertEqual(out, 'dry_run_ready')
        self.assertEqual(self.state()[:2], ('blocked_on_evidence', 'cowork'))
        self.assertEqual(Memory(self.root).get(aid)['state'], 'needs_review')
        drafts = list((self.root / A.STATE / 'dry-run').glob('*.txt'))
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].stat().st_mode & 0o777, 0o600)
        # Still held for a person, but never picked up again automatically.
        self.assertEqual(A.candidates(self.root, CFG, A.Ledger(self.root)), [])

    def test_unanswered_alert_fires_once_after_two_hours(self):
        self.held(age=3 * 3600)
        ledger, notes = A.Ledger(self.root), []
        self.assertEqual(A.alerts(self.root, CFG, ledger, notify=notes.append), 1)
        self.assertEqual(A.alerts(self.root, CFG, ledger, notify=notes.append), 0)
        self.assertIn('bill', notes[0])
        self.assertIn('"Research"', notes[0])
        self.assertIn('after 2 hours', notes[0])

    def test_a_stuck_notice_is_the_one_alert_for_its_request(self):
        # S701: Bill's 11-28 10:10 email got the stuck notice at 10:21 and the two-hour
        # alert at 12:12. The stuck notice now counts as that request's alert.
        self.held(age=600)
        notes = []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        A.process(self.root, CFG, row, 'k', {}, run=fake_run([{'status': 'stuck', 'stuck_reason': 'no source'}], []),
                  send=lambda *a: True, verify=lambda *a: None, notify=notes.append)
        self.assertEqual(len(notes), 1)
        with intake_lifecycle.connect(self.root) as db:
            db.execute('UPDATE requests SET created=?', (time.time() - 3 * 3600,))
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 0)
        self.assertEqual(len(notes), 1)

    def test_a_worker_owned_request_alerts_after_a_day_not_two_hours(self):
        _, row = self.held(age=3 * 3600)
        intake_lifecycle.update(self.root, row, 'working', 'lesson_build', 'lesson job builds, checks and sends each arc')
        notes = []
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 0)
        with intake_lifecycle.connect(self.root) as db:
            db.execute('UPDATE requests SET created=?', (time.time() - 25 * 3600,))
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 1)
        self.assertIn('after 24 hours', notes[0])

    def test_no_alert_for_young_finished_or_unwatched_requests(self):
        ledger, notes = A.Ledger(self.root), []
        self.held(age=600)
        self.assertEqual(A.alerts(self.root, CFG, ledger, notify=notes.append), 0)
        self.tearDown(); self.setUp()
        _, row = self.held(age=3 * 3600)
        intake_lifecycle.update(self.root, row, 'sent_verified', 'delivery-review', 'done', {'sent_receipt': {'uid': '1'}})
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 0)
        self.tearDown(); self.setUp()
        self.held(client='aggie', age=3 * 3600)
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 0)
        self.assertEqual(notes, [])

    def _question_only(self, age):
        aid, row = self.held(age=age)
        Memory(self.root).update(aid, state='delivered', meta={'progress_check': True})
        intake_lifecycle.update(self.root, row, 'sent_verified', 'delivery-review', 'done',
                                {'client': 'bill', 'answer_request_id': aid, 'sent_receipt': {'uid': '1'}})
        return aid

    def test_a_progress_check_question_alone_alerts_until_the_client_writes_again(self):
        self._question_only(age=3 * 3600)
        notes = []
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 1)
        self.assertIn('progress-check question', notes[0])
        # The client wrote again: the newer request is the one to answer, so no alert here.
        self.tearDown(); self.setUp()
        self._question_only(age=3 * 3600)
        later = [1, 'client@example.test', 'Re: Research', QUESTION, '<m2>']
        intake_lifecycle.capture(self.root, later)
        intake_lifecycle.update(self.root, later, 'working', 'answer', 'answering', {'client': 'bill'})
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 0)
        # A session answered it by hand: no alert.
        self.tearDown(); self.setUp()
        aid = self._question_only(age=3 * 3600)
        Memory(self.root).update(aid, meta={'manual_answer': 'session send, verified'})
        self.assertEqual(A.alerts(self.root, CFG, A.Ledger(self.root), notify=notes.append), 0)
        self.assertEqual(len(notes), 1)

    def test_manual_answer_clears_only_that_turns_hold(self):
        memory = Memory(self.root)
        older = memory.add(owner='cumulus1', client='bill', project='general', thread='research',
                           message_id='<o>', question=QUESTION, state='needs_review', meta={'requires_buddy': True})
        aid, _ = self.held()
        out = A.manual_answer(self.root, aid[:12], 'S679 session send, verified in Sent Mail')
        turn = memory.get(aid)
        self.assertEqual(turn['meta']['manual_answer'], 'S679 session send, verified in Sent Mail')
        self.assertFalse(turn['meta']['requires_buddy'])
        self.assertTrue(memory.get(older['id'])['meta']['requires_buddy'])   # the other hold stays
        self.assertTrue(out['thread_held'])
        for bad in (('zz', 'note'), (aid[:12], ' '), ('', 'note')):
            with self.assertRaises(ValueError):
                A.manual_answer(self.root, *bad)

    def test_invented_story_needs_no_sources_but_anything_else_does(self):
        story = dict(GOOD, sources=[], invented_only=True)
        self.assertEqual(A.gate(story), [])
        self.assertIn('sources', A.gate(dict(GOOD, sources=[])))                      # no flag
        self.assertIn('sources', A.gate(dict(GOOD, sources=[], invented_only='yes')))  # not a real true
        body = A.compose('Bill', story['reply'], [], 'CUMULUS')
        self.assertNotIn('Sources:', body)
        self.assertTrue(body.rstrip().endswith('-- CUMULUS'))

    def test_a_file_request_gets_a_word_copy_attached(self):
        import zipfile
        self.held(question='Write a short story about a lighthouse and send it to me as an attachment.')
        story = dict(GOOD, reply='Chapter 1. The Light\n\nTomas kept the light & the log. ' + 'The sea was calm. ' * 6,
                     sources=[], invented_only=True)
        run = fake_run([story], [{'passed': True, 'issues': []}])
        sent = []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            out = A.process(self.root, CFG, row, 'k', {}, run=run, verify=lambda *a: {'uid': '1'},
                            send=lambda *a, **k: sent.append((a, k)) or True, notify=lambda t: None)
        self.assertEqual(out, 'sent_verified')
        args, kw = sent[0]
        path = Path(kw['attachments'][0])
        self.assertTrue(path.exists() and path.suffix == '.docx')
        with zipfile.ZipFile(path) as z:
            xml = z.read('word/document.xml').decode()
        self.assertIn('Tomas kept the light &amp; the log.', xml)
        self.assertIn('attached as a Word file, %s' % path.name, args[5])
        # A plain question still goes out the old way, with no attachment.
        self.tearDown(); self.setUp()
        self.held()
        run, sent = fake_run([GOOD], [{'passed': True, 'issues': []}]), []
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        with patch('task_solver.dev_loop.ledger_append'):
            A.process(self.root, CFG, row, 'k', {}, run=run, verify=lambda *a: {'uid': '1'},
                      send=lambda *a, **k: sent.append((a, k)) or True, notify=lambda t: None)
        self.assertEqual(sent[0][1], {})
        self.assertNotIn('Word file', sent[0][0][5])

    def test_takes_only_live_configured_clients(self):
        # intake's held notice relies on this to say the agent is on it (S679)
        path = self.root / A.CONFIG
        self.assertFalse(A.takes(self.root, 'bill'))                       # no config on this box
        path.write_text(json.dumps(CFG))
        self.assertTrue(A.takes(self.root, 'bill'))
        self.assertFalse(A.takes(self.root, 'aggie'))                      # not this box's client
        path.write_text(json.dumps(dict(CFG, mode='dry-run')))
        self.assertFalse(A.takes(self.root, 'bill'))                       # dry run never sends
        path.write_text(json.dumps({'mode': 'off'}))
        self.assertFalse(A.takes(self.root, 'bill'))                       # invalid config

    def test_daily_limits_count_and_dollars(self):
        cfg = dict(CFG, daily_requests=15, daily_budget_usd=10.0)
        ledger = A.Ledger(self.root)
        for i in range(14):
            ledger.start('r%d' % i); ledger.finish('r%d' % i, 'sent_verified', 0.3, {})
        self.assertFalse(A.over_limits(ledger, cfg))
        ledger.start('r14')
        self.assertTrue(A.over_limits(ledger, cfg))                       # 15 requests
        self.tearDown(); self.setUp()
        ledger = A.Ledger(self.root)
        ledger.start('big'); ledger.finish('big', 'stuck', 10.0, {})
        self.assertTrue(A.over_limits(ledger, cfg))                       # $10 reached
        self.assertFalse(A.over_limits(ledger, cfg, now=time.time() + 86401))   # rolling 24 hours

    def test_reply_never_carries_a_second_greeting(self):
        body = A.compose('Bill', 'Hi Bill,\n\nWe wrote Chapters 9 to 13.', [{'title': 't', 'url': 'https://x.test'}], 'CUMULUS')
        self.assertEqual(body.count('Hi Bill'), 1)
        self.assertIn('We wrote Chapters 9 to 13.', body)
        self.assertIn('Hi there is', A.compose('Bill', 'Hi there is a catch.', [], 'CUMULUS'))   # not a greeting line

    def test_thread_context_keeps_the_end_of_a_long_earlier_reply(self):
        memory = Memory(self.root)
        first = memory.add(owner='cumulus1', client='bill', project='general', thread='research',
                           message_id='<a>', question='Continue the story.', state='delivered', meta={})
        story = 'Chapter 6. Start.\n' + 'word ' * 1800 + '\nLAST LINE OF CHAPTER 11.'
        memory.update(first['id'], answer=story)
        turn = memory.add(owner='cumulus1', client='bill', project='general', thread='research',
                          message_id='<b>', question='Continue again.', state='needs_review', meta={})
        text = A.thread_context(memory, memory.get(turn['id']))
        self.assertIn('Chapter 6. Start.', text)
        self.assertIn('LAST LINE OF CHAPTER 11.', text)
        self.assertIn('client received all of it', text)

    def test_live_run_refuses_when_the_proof_mailbox_is_not_this_box(self):
        (self.root / A.CONFIG).write_text(json.dumps(CFG))
        (self.root / 'config/credentials.json').write_text('{}')
        with patch.object(A, 'ROOT', self.root), patch.object(A, 'proof_account_ready', return_value=False), \
             patch('sys.argv', ['client_research_agent.py', 'run']), patch('job_status.record') as record, \
             patch('builtins.print'):
            self.assertEqual(A.main(), 2)
        self.assertIn('T214', record.call_args[0][2])

    def test_a_stuck_request_is_not_a_failed_run_but_an_unproven_send_is(self):
        # S701: Skywarden read a stuck request as failed_runs:clientresearch (11-25).
        (self.root / A.CONFIG).write_text(json.dumps(CFG))
        (self.root / 'config/credentials.json').write_text('{"anthropic_api_key": "k"}')
        for outcome, ok in (('stuck', True), ('delivery_unknown', False)):
            with patch.object(A, 'ROOT', self.root), patch.object(A, 'proof_account_ready', return_value=True), \
                 patch.object(A, 'candidates', return_value=[{'id': 'r1'}]), \
                 patch.object(A, 'process', return_value=outcome), patch.object(A, 'alerts', return_value=0), \
                 patch('sys.argv', ['client_research_agent.py', 'run']), patch('job_status.record') as record, \
                 patch('builtins.print'):
                self.assertEqual(A.main(), 0)
            self.assertEqual(record.call_args[0][:2], ('clientresearch', ok), outcome)

    def test_proof_account_check_needs_the_password_and_the_sending_address(self):
        account = {'label': 'x', 'address': 'Box@Example.test', 'credential_key': 'box_password'}
        with patch('intake.find_account', return_value=account), patch('runtime_config.load_sources', return_value={}):
            self.assertTrue(A.proof_account_ready({'box_password': 'p', 'outlook_email': 'box@example.test'}))
            self.assertFalse(A.proof_account_ready({'outlook_email': 'box@example.test'}))
            self.assertFalse(A.proof_account_ready({'box_password': 'p', 'outlook_email': 'other@example.test'}))
        with patch('intake.find_account', return_value=None), patch('runtime_config.load_sources', return_value={}):
            self.assertFalse(A.proof_account_ready({'box_password': 'p'}))

    def test_a_proof_error_is_recorded_not_swallowed(self):
        self.held()
        run = fake_run([GOOD], [{'passed': True, 'issues': []}])
        row = A.candidates(self.root, CFG, A.Ledger(self.root))[0]
        def broken(*a):
            raise KeyError('mailbox password')
        with patch('task_solver.dev_loop.ledger_append'), patch.object(A.time, 'sleep'):
            out = A.process(self.root, CFG, row, 'k', {}, run=run, send=lambda *a: True, verify=broken,
                            notify=lambda t: None)
        self.assertEqual(out, 'sent_unverified')
        with sqlite3.connect(self.root / A.STATE / 'ledger.sqlite3') as db:
            detail = json.loads(db.execute('SELECT detail FROM attempts').fetchone()[0])
        self.assertEqual(detail['verify_errors'], ['KeyError'])

    def test_missing_config_means_off(self):
        self.assertIsNone(A.load_config(self.root))
        (self.root / A.CONFIG).write_text(json.dumps({'mode': 'sometimes', 'clients': {}}))
        with self.assertRaises(ValueError):
            A.load_config(self.root)

    def attached(self, question):
        import io, zipfile
        from email.message import EmailMessage
        aid, payload = self.held(question=question)
        rid = intake_lifecycle.identity(payload[1], payload[4])
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as z:
            z.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
                       '2006/main"><w:body><w:p><w:r><w:t>Synthetic bid due date: January 9.</w:t></w:r></w:p>'
                       '</w:body></w:document>')
        msg = EmailMessage(); msg['Message-ID'] = payload[4]; msg.set_content(question)
        msg.add_attachment(buffer.getvalue(), maintype='application',
                           subtype='vnd.openxmlformats-officedocument.wordprocessingml.document', filename='bid.docx')
        (self.root / 'data/intake-lifecycle' / (rid + '.eml')).write_bytes(msg.as_bytes())
        return aid, rid

    def test_attachment_shadow_drafts_locally_and_leaves_the_handoff_alone(self):
        # S722 (Buddy 12-08, "Yes, local only"): read the file on this host, keep the draft here.
        aid, rid = self.attached('When is the bid in the attached file due?\n\nWilliam Example\n555-123-4567')
        ledger = A.Ledger(self.root); row = A.candidates(self.root, CFG, ledger)[0]
        self.assertEqual(A.process(self.root, CFG, row, 'synthetic', {}, run=fake_run([], [])), 'attachment_handoff')
        before = self.state()
        seen = []

        def local(system, user, creds, **kwargs):
            seen.append(dict(kwargs, user=user))
            return json.dumps({'status': 'answered', 'reply': 'It is due January 9.', 'stuck_reason': ''}), 'vllm'
        cfg = dict(CFG, attachment_shadow={'provider': 'vllm'},
                   clients={'bill': dict(CFG['clients']['bill'], signature='William Example')})
        out = A.shadow_handoffs(self.root, cfg, [row], {'vllm_model': 'gpt-oss:120b'}, call=local)
        self.assertEqual((out[0]['status'], out[0]['read']), ('drafted', 1))
        self.assertEqual((seen[0]['privacy'], seen[0]['local_provider']), ('LOCAL_ONLY', 'vllm'))
        self.assertIn('Synthetic bid due date: January 9.', seen[0]['user'])
        self.assertIn('When is the bid in the attached file due?', seen[0]['user'])
        self.assertNotIn('555-123-4567', seen[0]['user'])
        self.assertEqual(self.state(), before)          # same hand-off, owner, action and evidence
        import cowork_callback
        self.assertEqual(cowork_callback.eligible(self.root)[0]['id'], rid)
        self.assertFalse(ledger.attempted(rid))

    def test_main_reads_files_only_when_configured_and_after_releasing_the_lock(self):
        import contextlib, fcntl, io, sys
        from unittest.mock import Mock
        self.held()
        (self.root / 'config/credentials.json').write_text(json.dumps({'anthropic_api_key': 'synthetic'}))
        seen = []

        def shadow(root, cfg, rows, creds, call=None):
            with open(self.root / A.STATE / 'run.lock', 'a') as lock:   # root is self.root here
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)     # raises if the run still holds it
            seen.append(len(rows))
            return [{'status': 'drafted'}]
        for setting, calls in ((None, []), ({'provider': 'vllm'}, [1])):
            seen.clear()
            cfg = dict(CFG, **({'attachment_shadow': setting} if setting else {}))
            (self.root / A.CONFIG).write_text(json.dumps(cfg))
            printed = io.StringIO()
            with patch.object(A, 'ROOT', self.root), patch.object(A, 'process', lambda *a, **k: 'attachment_handoff'), \
                    patch.object(A, 'proof_account_ready', lambda creds: True), \
                    patch.object(A, 'alerts', lambda *a, **k: 0), patch.object(A, 'shadow_handoffs', shadow), \
                    patch.dict(sys.modules, {'job_status': Mock(), 'client_request_trace': Mock()}), \
                    patch.object(sys, 'argv', ['client_research_agent.py', 'run']), \
                    contextlib.redirect_stdout(printed):
                self.assertEqual(A.main(), 0)
            self.assertEqual(seen, calls)
            self.assertEqual('attachment_shadow' in json.loads(printed.getvalue()), bool(setting))


if __name__ == '__main__':
    unittest.main()
