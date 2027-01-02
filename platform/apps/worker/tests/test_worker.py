import json
import logging
import signal
import threading

import zm_worker.__main__ as worker_main
from zm_worker import logs
from zm_worker.__main__ import run


def test_json_formatter_tags_client_and_request_id() -> None:
    record = logging.LogRecord("zm_worker", logging.INFO, __file__, 1, "hello", None, None)
    record.client = "pilot-local"
    line = json.loads(logs.JsonFormatter().format(record))
    assert line["msg"] == "hello"
    assert line["level"] == "info"
    assert line["client"] == "pilot-local"
    assert line["request_id"] is None


def test_tick_logs(caplog, monkeypatch) -> None:
    monkeypatch.delenv("PLATFORM_DATABASE_URL", raising=False)
    with caplog.at_level(logging.INFO, logger="zm_worker"):
        worker_main.tick()
    # the once-per-process "reconciler off" warning may follow it, on a fresh (xdist) worker
    assert "tick" in [r.getMessage() for r in caplog.records]


def test_main_reads_env_and_stops_on_signal(monkeypatch) -> None:
    calls: dict[str, object] = {}

    def fake_run(stop: threading.Event, interval: float) -> None:
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        calls["stopped"] = stop.is_set()
        calls["interval"] = interval

    monkeypatch.setenv("WORKER_TICK_SECONDS", "5")
    monkeypatch.setattr(worker_main, "run", fake_run)
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        worker_main.main([])
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    assert calls == {"stopped": True, "interval": 5.0}


def test_run_ticks_until_stopped(monkeypatch) -> None:
    stop = threading.Event()
    ticks: list[int] = []

    def fake_tick() -> None:
        ticks.append(1)
        if len(ticks) == 2:
            stop.set()

    monkeypatch.setattr(worker_main, "tick", fake_tick)
    run(stop, interval=0)
    assert len(ticks) == 2


class Stop:
    """A stop event that ends a loop after `passes` waits, without waiting."""

    def __init__(self, passes: int) -> None:
        self.left = passes

    def is_set(self) -> bool:
        return self.left <= 0

    def wait(self, _seconds: float) -> None:
        self.left -= 1


def test_the_external_pass_runs_once_and_a_failure_is_logged(monkeypatch, caplog) -> None:
    from zm_worker import external_tasks

    runs: list[int] = []
    monkeypatch.setattr(external_tasks, "run_once", lambda: runs.append(1) or {})
    worker_main.external_pass()
    assert runs == [1]

    def boom() -> dict:
        raise RuntimeError("registry down")

    monkeypatch.setattr(external_tasks, "run_once", boom)
    with caplog.at_level(logging.ERROR, logger="zm_worker"):
        worker_main.external_pass()
    assert caplog.records[-1].getMessage() == "external tasks pass failed"


def test_the_external_loop_passes_until_stopped(monkeypatch) -> None:
    passes: list[int] = []
    monkeypatch.setattr(worker_main, "external_pass", lambda: passes.append(1))
    worker_main.external_loop(Stop(3), every=0)  # type: ignore[arg-type]
    assert len(passes) == 3


def test_the_external_thread_waits_until_configured(monkeypatch) -> None:
    for var in worker_main.RECONCILE_ENV:
        monkeypatch.setenv(var, "x")
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY")
    assert worker_main.start_external(threading.Event()) is None
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "x")
    monkeypatch.setattr(worker_main, "external_pass", lambda: None)
    stop = threading.Event()
    stop.set()  # the loop ends at once
    thread = worker_main.start_external(stop)
    assert thread is not None and thread.name == "external"
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_run_starts_the_threads_and_joins_them_when_stopped(monkeypatch) -> None:
    joined: list[str] = []

    class Thread:
        def __init__(self, name: str) -> None:
            self.name = name

        def join(self, timeout: float) -> None:
            joined.append(self.name)

    stop = threading.Event()
    monkeypatch.setattr(worker_main, "start_provisioner", lambda s, i: Thread("provisioner"))
    monkeypatch.setattr(worker_main, "start_relay", lambda s: None)
    monkeypatch.setattr(worker_main, "start_external", lambda s: Thread("external"))
    monkeypatch.setattr(worker_main, "start_history", lambda s: Thread("history"))
    monkeypatch.setattr(worker_main, "start_pauses", lambda s: Thread("pauses"))
    monkeypatch.setattr(worker_main, "tick", stop.set)
    run(stop, interval=0)
    # a thread never started is skipped
    assert joined == ["provisioner", "external", "history", "pauses"]
