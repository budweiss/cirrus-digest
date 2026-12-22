import sys, types

def test_provider_exception_does_not_abort_health_run():
    # Works on its own copy of model_health and puts every module back: the stubs
    # below used to stay in sys.modules for later tests in the same run (S809;
    # the same leak as S699).
    names = ("model_health", "knowledge_freshness", "job_status")
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        _run_with_stubs()
    finally:
        for n in names:
            sys.modules.pop(n, None)
            if saved[n] is not None:
                sys.modules[n] = saved[n]


def _run_with_stubs():
    import model_health

    # ---- stub every external dependency main() touches, synthetically ----
    model_health.load = lambda: {"claude_model": "configured-model"}
    model_health.DRY = True

    class FakeL:
        @staticmethod
        def available(creds):
            return ["anthropic"]
    model_health.L = FakeL

    def boom(p, creds, model):
        raise RuntimeError("ProviderError: simulated transport failure")
    model_health.test_model = boom

    kf = types.ModuleType("knowledge_freshness")
    kf.audit = lambda: {}
    sys.modules["knowledge_freshness"] = kf

    for name in ("check_local_runtime", "check_serving_link", "check_model_drift",
                 "check_cloud_model_releases", "check_configured_model_delisted",
                 "check_local_model_loads", "check_local_fallback_rate",
                 "check_local_truncation", "check_paid_empty", "check_endpoint_config",
                 "check_detached_jobs", "check_tailnet", "check_cloudflared",
                 "check_package_backlog", "check_mail_auth"):
        setattr(model_health, name, lambda *a, **k: ("", False))

    model_health.tg = lambda msg: None
    model_health.node_name = lambda: "testnode"

    recorded = {}
    job_status = types.ModuleType("job_status")
    def record(name, ok, note):
        recorded["called"] = True
    job_status.record = record
    sys.modules["job_status"] = job_status

    try:
        model_health.main()
    except SystemExit:
        pass
    except Exception:
        # Old (unpatched) code: test_model's exception propagates straight out
        # of main(), so the ledger write at the bottom never happens -- the
        # exact shape that leaves a job reading OVERDUE.
        assert False, ("main() crashed on a single provider's exception; "
                        "job_status.record() was never reached")

    assert recorded.get("called"), (
        "job_status.record was never called -- the run's ledger entry was "
        "skipped, which is why the job shows as OVERDUE even though it ran")

test_provider_exception_does_not_abort_health_run()
print("ok")
