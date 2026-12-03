"""Background worker and transactional outbox: a stored message always has a job, a job is run once, and a job
whose worker died is taken over."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from conftest import HOT_FORM

from lead_agent.channels import parse_form
from lead_agent.runtime import Runtime, build_runtime
from lead_agent.store import now_iso
from lead_agent.worker import MAX_ATTEMPTS, claim, run_once


@pytest.fixture
def brt(settings: Any) -> Runtime:
    return build_runtime(replace(settings, worker_mode="background"), sleep=lambda _s: None, seed=7)


def form(n: int = 0) -> Any:
    return parse_form({**HOT_FORM, "email": f"lead{n}@example.com", "received_at": f"2026-11-20T10:00:0{n}+01:00"})


def test_background_mode_answers_queued_and_the_worker_does_the_rest(settings: Any) -> None:
    from fastapi.testclient import TestClient

    from lead_agent.app import create_app

    bs = replace(settings, worker_mode="background")
    brt = build_runtime(bs, sleep=lambda _s: None, seed=7)
    c = TestClient(create_app(bs, brt))  # no lifespan here, so no worker thread: the test runs the worker itself
    r = c.post("/api/webhooks/form", json=HOT_FORM)
    assert r.status_code == 200 and r.json()["status"] == "queued" and r.json()["lead_id"] is None
    message_id = r.json()["message_id"]
    assert brt.store.one("SELECT COUNT(*) AS n FROM leads")["n"] == 0
    assert brt.store.one("SELECT status FROM jobs WHERE message_id = ?", (message_id,))["status"] == "queued"
    assert run_once(brt) and not run_once(brt)  # one job, run once
    assert brt.store.one("SELECT tier FROM leads WHERE message_id = ?", (message_id,))["tier"] == "hot"
    assert brt.store.one("SELECT status FROM jobs WHERE message_id = ?", (message_id,))["status"] == "done"
    assert c.post("/api/webhooks/form", json=HOT_FORM).json()["status"] == "duplicate"  # same delivery again


def test_the_message_and_its_job_are_stored_together_or_not_at_all(brt: Runtime, monkeypatch: Any) -> None:
    real = brt.store.insert_all

    def fail_on_job(rows: list[tuple[str, dict[str, Any]]]) -> None:
        real([(t, r) if t != "jobs" else (t, {**r, "status": None}) for t, r in rows])  # NOT NULL breaks the job

    monkeypatch.setattr(brt.store, "insert_all", fail_on_job)
    with pytest.raises(Exception, match="NOT NULL"):
        brt.pipeline.accept(form())
    assert brt.store.one("SELECT COUNT(*) AS n FROM messages")["n"] == 0  # rolled back with the job


def test_two_workers_never_get_the_same_job(brt: Runtime) -> None:
    brt.pipeline.accept(form(1))
    first, second = claim(brt), claim(brt)
    assert first is not None and second is None


def test_a_job_whose_worker_died_is_taken_over_after_its_lease(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(2)).message_id
    job = claim(brt)
    assert job is not None  # this "worker" now dies without finishing
    assert claim(brt) is None  # the lease still runs: nobody else takes it
    with brt.store.tx() as c:
        c.execute("UPDATE jobs SET lease_until = '2000-01-01T00:00:00+00:00'")  # the lease ran out
    assert run_once(brt)
    assert brt.store.one("SELECT tier FROM leads WHERE message_id = ?", (message_id,))["tier"] == "hot"


def test_a_job_that_keeps_killing_its_worker_becomes_a_dead_letter(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(3)).message_id
    with brt.store.tx() as c:
        c.execute("UPDATE jobs SET status = 'running', attempts = ?, lease_until = ?", (MAX_ATTEMPTS, "2000-01-01"))
    assert run_once(brt)
    assert brt.store.one("SELECT status FROM jobs")["status"] == "failed"
    dl = brt.store.one("SELECT target, status FROM dead_letters WHERE message_id = ?", (message_id,))
    assert dl == {"target": "pipeline", "status": "open"}
    assert brt.store.one("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'job_given_up'")["n"] == 1


def test_a_worker_that_died_after_the_lead_was_stored_does_not_score_twice(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(4)).message_id
    assert run_once(brt)
    with brt.store.tx() as c:  # pretend the worker died before closing the job
        c.execute("UPDATE jobs SET status = 'running', lease_until = '2000-01-01', updated_at = ?", (now_iso(),))
    assert run_once(brt)
    assert brt.store.one("SELECT COUNT(*) AS n FROM leads WHERE message_id = ?", (message_id,))["n"] == 1
    assert brt.store.one("SELECT status FROM jobs")["status"] == "failed"  # a person checks the CRM write


def test_inline_mode_also_records_a_finished_job(rt: Runtime) -> None:
    from lead_agent.runtime import receive

    out = receive(rt, form(5))
    assert out["status"] != "queued" and out["lead_id"]
    assert rt.store.one("SELECT status, attempts FROM jobs") == {"status": "done", "attempts": 1}


def test_the_worker_thread_drains_the_queue(brt: Runtime) -> None:
    import time

    from lead_agent.worker import Worker

    for n in range(3):
        brt.pipeline.accept(form(n + 6))
    w = Worker(brt, threads=2, idle_s=0.05)
    w.start()
    try:
        deadline = time.time() + 20
        while time.time() < deadline and brt.store.one("SELECT COUNT(*) AS n FROM jobs WHERE status = 'done'")["n"] < 3:
            time.sleep(0.05)
    finally:
        w.stop()
    assert brt.store.one("SELECT COUNT(*) AS n FROM leads")["n"] == 3


def test_a_worker_whose_lease_ran_out_cannot_close_the_new_holders_job(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(10)).message_id
    first = claim(brt)
    with brt.store.tx() as c:
        c.execute("UPDATE jobs SET lease_until = '2000-01-01T00:00:00+00:00'")
    second = claim(brt)  # took over: the first worker is presumed dead but is in fact still running
    assert first and second and second["attempts"] == first["attempts"] + 1
    msg = brt.pipeline.stored_message(message_id)
    assert msg is not None
    brt.pending[message_id] = msg
    brt.pipeline.process(message_id, msg, True, message_id, token=second["attempts"])  # the new holder finishes
    out = brt.pipeline.process(message_id, msg, True, message_id, token=first["attempts"])  # the old one, late
    assert out.status == "duplicate"  # it lost the race on the lead: no failure, no dead letter
    assert brt.store.one("SELECT COUNT(*) AS n FROM dead_letters")["n"] == 0
    assert brt.store.one("SELECT COUNT(*) AS n FROM leads")["n"] == 1
    assert brt.store.one("SELECT status FROM messages WHERE id = ?", (message_id,))["status"] != "failed"


def test_a_late_worker_does_not_close_a_job_it_no_longer_holds(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(11)).message_id
    first = claim(brt)
    with brt.store.tx() as c:
        c.execute("UPDATE jobs SET lease_until = '2000-01-01T00:00:00+00:00'")
    second = claim(brt)
    assert first and second
    brt.pipeline._close_job(message_id, first["attempts"])
    assert brt.store.one("SELECT status FROM jobs")["status"] == "running"  # still the second worker's


def test_a_retried_failed_message_reopens_its_job(rt: Runtime, monkeypatch: Any) -> None:
    from lead_agent.runtime import receive

    msg = form(12)
    real = rt.pipeline._run
    monkeypatch.setattr(rt.pipeline, "_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert receive(rt, msg)["status"] == "failed"
    calls: dict[str, Any] = {}

    def spy(*a: Any, **k: Any) -> Any:
        calls["job"] = rt.store.one("SELECT status, attempts FROM jobs")
        return real(*a, **k)

    monkeypatch.setattr(rt.pipeline, "_run", spy)
    assert receive(rt, form(12))["status"] != "failed"  # the same delivery again
    assert calls["job"] == {"status": "running", "attempts": 2}  # held (with a lease) while it ran
    assert rt.store.one("SELECT status, attempts FROM jobs") == {"status": "done", "attempts": 2}


def test_background_mode_retries_a_failed_redelivery_like_inline_mode(brt: Runtime, monkeypatch: Any) -> None:
    message_id = brt.pipeline.accept(form(13)).message_id
    monkeypatch.setattr(brt.pipeline, "_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert run_once(brt)
    assert brt.store.one("SELECT status FROM messages WHERE id = ?", (message_id,))["status"] == "failed"
    assert brt.pipeline.accept(form(13)).status == "queued"
    assert brt.store.one("SELECT status, attempts FROM jobs") == {"status": "queued", "attempts": 0}


def test_giving_up_writes_the_dead_letter_with_the_job_and_keeps_a_stored_leads_status(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(14)).message_id
    assert run_once(brt)
    status = brt.store.one("SELECT status FROM messages WHERE id = ?", (message_id,))["status"]
    with brt.store.tx() as c:
        c.execute("UPDATE jobs SET status = 'running', lease_until = '2000-01-01'")
    assert run_once(brt)
    assert brt.store.one("SELECT status FROM messages WHERE id = ?", (message_id,))["status"] == status
    assert brt.store.one("SELECT COUNT(*) AS n FROM dead_letters WHERE message_id = ?", (message_id,))["n"] == 1


def test_a_worker_that_finishes_an_interrupted_replay_closes_its_dead_letter(brt: Runtime) -> None:
    message_id = brt.pipeline.accept(form(15)).message_id
    with brt.store.tx() as c:
        c.execute("INSERT INTO dead_letters (id, lead_id, message_id, target, error, attempts, payload, idem_key, "
                  "status, created_at, updated_at) VALUES ('dl-x', NULL, ?, 'pipeline', 'e', 1, '{}', 'k', "
                  "'replaying', ?, ?)", (message_id, now_iso(), now_iso()))
    assert run_once(brt)
    assert brt.store.one("SELECT status FROM dead_letters WHERE id = 'dl-x'")["status"] == "replayed"
