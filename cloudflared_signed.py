"""Cirrus only. Test the verified Mac release alongside the serving tunnel."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tarfile
import tempfile
import time

ROOT = Path.home() / ".local/share/cowork-cloudflared"
LIVE = ROOT / "cloudflared"
PORT = 20367
REQUIREMENT = ('identifier "cloudflared" and anchor apple generic and '
               'certificate leaf[subject.OU] = "68WVV388M8" and '
               'certificate leaf[field.1.2.840.113635.100.6.1.13] exists')


def release(fetch, releases):
    data = json.loads(fetch(releases + "/latest"))
    version = data["tag_name"]
    if not re.fullmatch(r"20\d\d\.\d{1,2}\.\d{1,4}", version) or data.get("prerelease") or data.get("draft"):
        raise ValueError("not a stable release")
    name = "cloudflared-darwin-arm64.tgz"
    asset, = [a for a in data["assets"] if a["name"] == name]
    url = "https://github.com/cloudflare/cloudflared/releases/download/" + version + "/" + name
    if asset["browser_download_url"] != url or not re.fullmatch("sha256:[0-9a-f]{64}", asset.get("digest") or ""):
        raise ValueError("unverified Mac release")
    return version, url, asset["digest"]


def stage(fetch, target, dest):
    version, url, digest = target
    raw = fetch(url, 90)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Mac package digest mismatch")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        member, = [m for m in archive if m.isfile() and Path(m.name).name == "cloudflared"]
        if not 0 < member.size < 160000000:
            raise ValueError("unexpected executable size")
        dest.write_bytes(archive.extractfile(member).read())
    dest.chmod(0o500)
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--check-notarization",
                    "-R=" + REQUIREMENT, str(dest)], capture_output=True, timeout=90, check=True)
    out = subprocess.run([str(dest), "--version"], capture_output=True, text=True, timeout=15, check=True)
    if not (out.stdout + out.stderr).startswith("cloudflared version " + version + " "):
        raise ValueError("Mac executable version mismatch")


def probe(binary, fetch, wait):
    # No tunnel secrets on argv or disk. Use the daemon's existing RAM-backed file.
    token = (Path(__file__).resolve().parent / "config/credentials.json").resolve().parent / ".tunnel-token"
    if not token.is_file() or token.stat().st_mode & 0o077:
        raise ValueError("tunnel credential unavailable")
    addr = "127.0.0.1:%d" % PORT
    with socket.socket() as s:
        s.bind(("127.0.0.1", PORT))
    cmd = [str(binary), "--config", str(Path.home() / ".cloudflared/config.yml"),
           "tunnel", "--no-autoupdate", "--metrics", addr, "run", "--token-file", str(token)]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + wait
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                data = json.loads(fetch("http://" + addr + "/ready", 2))
                if data.get("connectorId") and data.get("readyConnections", 0) >= 2 and proc.poll() is None:
                    return True
            except (OSError, ValueError):
                pass
            time.sleep(2)
        return False
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=35)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def update(ops, state, fetch, releases, verify, vt, check=False, force=False, wait=90):
    version, ready, old_id = ops.connector()
    result = {"box": "cirrus", "running": version, "binary": ops.binary_version(),
              "failed_version": state.get("failed_version", ""), "channel": "signed"}
    def finish(status, ok=False):
        return int(not ok), dict(result, result=status)
    if not version or not ready or not old_id or version != result["binary"]:
        return finish("unreadable")
    target = release(fetch, releases)
    new = result["target"] = target[0]
    if vt(new) < vt(version):
        return finish("refused-downgrade")
    if LIVE.exists() and new == version and not force:
        result["failed_version"] = ""
        return finish("current", True)
    if new == result["failed_version"] and not force:
        return finish("skipped")
    if not ops.answers(ops.box["peer"]) or not ops.answers(ops.box["self"]):
        return finish("deferred")
    if check:
        return finish("would-upgrade", True)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        candidate = Path(tmp) / "cloudflared"
        stage(fetch, target, candidate)
        result["failed_version"] = new
        if not probe(candidate, fetch, 180 if force else 60):
            return finish("probe-failed")
        if ops.connector()[2] != old_id or not ops.answers(ops.box["self"]) or not ops.answers(ops.box["peer"]):
            return finish("deferred")
        previous = ROOT / "previous"
        had_live = LIVE.exists()
        if had_live:
            backup = Path(tmp) / "previous"
            os.link(LIVE, backup)
            os.replace(backup, previous)
        os.replace(candidate, LIVE)
        try:
            ops.restart()
            if verify(ops, new, old_id, wait)[0]:
                result.update(failed_version="", running=new, binary=new)
                return finish("upgraded", True)
        except Exception:
            pass
        if had_live:
            os.replace(previous, LIVE)
        else:
            LIVE.unlink()  # launcher falls back to the untouched Homebrew installation
        try:
            current = ops.connector()[2]
            ops.restart()
            if verify(ops, version, current, wait)[0]:
                return finish("rolled-back")
        except Exception:
            pass
        return finish("ROLLBACK-FAILED")


def selftest():
    """Run the existing suites through the builder's supported gate. Fakes only: no network, no service."""
    import unittest
    suite = unittest.defaultTestLoader.loadTestsFromNames(["test_cloudflared_signed", "test_cloudflared_update_monitor"])
    if not suite.countTestCases():
        return 1
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["--selftest"]:
        sys.exit("usage: cloudflared_signed.py --selftest")
    sys.exit(selftest())
