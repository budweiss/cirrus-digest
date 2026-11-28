import tempfile
from pathlib import Path
from unittest.mock import patch
import foundation_renewal as f

def test_answer_workflow_review_does_not_fail_hard_when_gates_pass():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        c = root / 'creds'; c.write_text('{}')
        r = root / 'registry'; r.write_text('{"projects": {}}')
        with patch.object(f, 'CREDS', c), patch.object(f, 'REGISTRY', r), \
             patch.object(f, 'STATE', root / 'state'), \
             patch.object(f, 'providers_here', return_value=[]), \
             patch.object(f, 'served_models', return_value={}), \
             patch.object(f, 'log'), \
             patch.object(f.time, 'time', return_value=100), \
             patch.object(f, 'decide', return_value='run'), \
             patch.object(f, 'earliest_expiry', return_value=200), \
             patch.object(f, 'notify', return_value='sent'), \
             patch.object(f, 'run_all', return_value=(root, 150, 0, [], 41)), \
             patch('answer_workflow_eval.renewal_check', return_value=(False, 'answer workflow renewal needs review')):
            ok, note = f.main()
            assert ok is False, "overall ok should reflect answer workflow failure"
            assert note.startswith('completed_review; '), (
                "a fully passing renewal run (0 gate failures) must not be reported "
                "as a hard failure just because the unrelated answer-workflow pilot needs review: " + note
            )
            assert f.process_exit(ok, note) == 0, "this is a review-needed state, not a crash"

if __name__ == '__main__':
    test_answer_workflow_review_does_not_fail_hard_when_gates_pass()
    print('OK')
