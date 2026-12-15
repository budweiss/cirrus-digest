"""Exercise the real graceful-stop script with fake OS commands, never services."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class GracefulLoggingTests(unittest.TestCase):
    def run_script(self, platform, dry=False):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); commands=root/'commands'
            stubs={
                'uname': 'echo '+platform,
                'sudo': '''printf '%s\\n' "$*" >> "$COMMANDS"
case "$*" in
  *cowork-change*) exit 0;;
  *"launchctl print"*) exit 1;;
  *) exit 95;;
esac''',
                'systemctl': 'exit 1', 'pgrep':'exit 1',
                'ollama': 'exit 0', 'sleep':'exit 0', 'stat':'echo 501',
            }
            for name, body in stubs.items():
                p=root/name;p.write_text('#!/bin/bash\n'+body+'\n');p.chmod(0o755)
            script=Path(__file__).with_name('graceful_stop.sh').read_text()
            # Keep the fixture binaries ahead of the Darwin production PATH additions.
            script=script.replace('export PATH=/opt/homebrew/bin:/usr/local/bin:$PATH',':')
            args=['bash','-c',script,'fixture']+(['--dry-run'] if dry else [])
            r=subprocess.run(args,env=dict(os.environ,PATH=str(root)+':/usr/bin:/bin',
                COMMANDS=str(commands),GRACEFUL_STOP_LOG=str(root/'log')),capture_output=True,text=True)
            calls=commands.read_text().splitlines() if commands.exists() else []
            return r,calls

    def test_linux_and_mac_stops_are_logged(self):
        for platform,count in [('Linux',5),('Darwin',5)]:
            with self.subTest(platform=platform):
                result,calls=self.run_script(platform)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                changes=[x for x in calls if 'bootout' in x or 'systemctl stop' in x]
                self.assertEqual(len(changes),count)
                for command in changes:
                    self.assertTrue(command.startswith('/usr/local/bin/cowork-change --by graceful-stop --why '),command)
                    self.assertIn('before a planned reboot',command)

    def test_cirrus_reboot_dispatch_uses_the_logger(self):
        import shlex
        source=Path(__file__).with_name('scheduled_reboot_once.sh').read_text()
        calls=[shlex.split(line) for line in source.splitlines()
               if line.strip().startswith(('/sbin/shutdown', '/usr/local/bin/cowork-change'))]
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][0],'/usr/local/bin/cowork-change')
        self.assertEqual(calls[0][calls[0].index('--')+1:],['/sbin/shutdown','-r','now'])

    def test_dry_run_changes_nothing(self):
        for platform in ('Linux','Darwin'):
            result,calls=self.run_script(platform,True)
            self.assertEqual(result.returncode,0)
            self.assertEqual(calls,[])

if __name__=='__main__': unittest.main()
