import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from desktop_helper_guard import APP, LABELS, guard


class Fake:
    def __init__(self, drift=False, healthy=True):
        self.off = set() if drift else set(LABELS)
        self.loaded = set(LABELS) if drift else set()
        self.pid = 77 if drift else None
        self.healthy = healthy
        self.changes = []
        self.server_pid = 42

    def __call__(self, args):
        rc, out = 0, ""
        if args[0] == "sudo":
            cmd = args[args.index("--") + 1:]
            self.changes.append(cmd)
            if cmd[0] == "/bin/kill":
                self.pid = None
            elif cmd[1] == "disable":
                self.off.add(cmd[-1].split("/", 2)[-1])
            elif cmd[1] == "bootout":
                self.loaded.discard(cmd[-1].split("/", 2)[-1])
            else:
                raise AssertionError(cmd)
        elif args[:2] == ["launchctl", "print-disabled"]:
            out = "\n".join('"%s" => disabled' % x for x in self.off)
        elif args[:2] == ["launchctl", "print"]:
            if args[-1].startswith("system/"):
                out = " state = running\n pid = %s\n" % self.server_pid if self.healthy else "state = waiting"
            else:
                rc = 0 if args[-1].split("/", 2)[-1] in self.loaded else 113
        elif args[0] == "ps":
            out = (APP + "\n" if "-p" in args else "%s %s\n" % (self.pid, APP)) if self.pid else ""
        else:
            raise AssertionError(args)
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")


class Tests(unittest.TestCase):
    def run_guard(self, fake, path, **kwargs):
        return guard(path, run=fake, now=100000, darwin=True, uid=501,
                     exists=kwargs.pop("exists", lambda _: False), **kwargs)

    def test_healthy_has_no_mutations(self):
        with tempfile.TemporaryDirectory() as d:
            f = Fake();r = self.run_guard(f, d, repair=True)
            self.assertEqual(r['status'], 'ok');self.assertEqual(f.changes, [])

    def test_repairs_only_allowlisted_gui_and_rechecks(self):
        with tempfile.TemporaryDirectory() as d:
            f = Fake(True);r = self.run_guard(f, d, repair=True)
            self.assertEqual(r['status'], 'repaired')
            self.assertEqual(len(f.changes), 5)
            self.assertFalse(any('system/' in ' '.join(c) for c in f.changes))
            self.assertEqual(self.run_guard(f, d, repair=True)['status'], 'ok')
            self.assertEqual(len(f.changes), 5)

    def test_hold_shadow_and_unhealthy_do_not_mutate(self):
        with tempfile.TemporaryDirectory() as d:
            for repair, healthy, hold in [(False, True, False), (True, False, False), (True, True, True)]:
                f = Fake(True, healthy)
                self.run_guard(f, d, repair=repair, exists=lambda p: hold and str(p).endswith('.hold'))
                self.assertEqual(f.changes, [])

    def test_repair_budget_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/'desktop-helper-guard.json'
            p.write_text(json.dumps({'attempts': {x: [99900,99910,99920] for x in LABELS}}))
            f = Fake(True);r = self.run_guard(f, d, repair=True)
            self.assertEqual(f.changes, [])
            self.assertTrue(all(x['status']=='repair_limit_no_repair' for x in r['helpers'].values()))

    def test_bad_state_not_reset(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'desktop-helper-guard.json';p.write_text('broken')
            f=Fake(True);r=self.run_guard(f,d,repair=True)
            self.assertEqual(r['status'],'invalid_state_no_repair');self.assertEqual(p.read_text(),'broken')
            self.assertEqual(f.changes,[])

    def test_never_kills_server_or_new_tailscale_install(self):
        with tempfile.TemporaryDirectory() as d:
            f=Fake(True);f.server_pid=77
            r=self.run_guard(f,d,repair=True,exists=lambda p: str(p)=='/Applications/Tailscale.app')
            self.assertEqual(f.changes,[])
            self.assertEqual(r['helpers']['com.ollama.ollama']['status'],'server_identity_conflict_no_repair')

    def test_wrong_machine_no_commands(self):
        with tempfile.TemporaryDirectory() as d:
            def fail(args):raise AssertionError(args)
            self.assertEqual(guard(d,run=fail,darwin=False,uid=501)['status'],'not_applicable')


if __name__ == '__main__':unittest.main()
