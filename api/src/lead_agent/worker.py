"""Background worker: runs queued jobs (model call, routing, CRM writes) outside the web request.

A job is claimed with one UPDATE that also sets a lease. If the worker dies mid-job, the lease runs out and the
next worker takes the job over, so a stored message is never silently dropped. After MAX_ATTEMPTS take-overs the
job is given up: it becomes a dead letter with an alert, and a person decides (replay or dismiss).

Start it with the API (LEAD_AGENT_WORKER=background starts LEAD_AGENT_WORKER_THREADS threads), or alone:
    uv run --project api python -m lead_agent.worker
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from .b2b import escalate_slow_hot_leads
from .followup import build_mailer, load_plan, send_due
from .pipeline import RunResult, lease_until
from .runtime import Runtime, build_runtime
from .store import new_id, now_iso

MAX_ATTEMPTS = 3
ESCALATION_CHECK_S = 60
log = logging.getLogger("lead_agent.worker")


def claim(rt: Runtime) -> dict[str, Any] | None:
    """Take the oldest queued job, or a running one whose lease ran out (its worker died). Atomic: two workers
    never hold the same job at the same time. `attempts` after the claim is the holder's fencing token."""
    now = now_iso()
    with rt.store.tx() as c:
        row = c.execute(
            "UPDATE jobs SET status = 'running', attempts = attempts + 1, lease_until = ?, updated_at = ? "
            "WHERE id = (SELECT id FROM jobs WHERE status = 'queued' OR (status = 'running' AND lease_until < ?) "
            "ORDER BY created_at, rowid LIMIT 1) RETURNING id, message_id, crm_writes, attempts",
            (lease_until(), now, now)).fetchone()
        if row:
            c.execute("UPDATE messages SET status = 'processing' WHERE id = ? "
                      "AND NOT EXISTS (SELECT 1 FROM leads WHERE message_id = ?)",
                      (row["message_id"], row["message_id"]))
    return dict(row) if row else None


def give_up(rt: Runtime, job: dict[str, Any], reason: str, lead_exists: bool = False) -> None:
    """Close the job and open a dead letter in one transaction (a crash cannot leave one without the other)."""
    message_id, now = job["message_id"], now_iso()
    with rt.store.tx() as c:
        c.execute("UPDATE jobs SET status = 'failed', error = ?, lease_until = NULL, updated_at = ? WHERE id = ?",
                  (reason, now, job["id"]))
        if not lead_exists:  # a stored lead keeps its own status
            c.execute("UPDATE messages SET status = 'failed' WHERE id = ?", (message_id,))
        c.execute("INSERT INTO dead_letters (id, lead_id, message_id, target, error, attempts, payload, idem_key, "
                  "status, created_at, updated_at) VALUES (?, NULL, ?, 'pipeline', ?, ?, ?, ?, 'open', ?, ?)",
                  (new_id("dl"), message_id, reason, job["attempts"],
                   json.dumps({"message_id": message_id, "crm_writes": bool(job["crm_writes"])}),
                   f"job:{job['id']}:{job['attempts']}", now, now))
    rt.alerts.raise_alert("error", "job_given_up", f"job for message {message_id} given up: {reason}")


def run_job(rt: Runtime, job: dict[str, Any]) -> RunResult | None:
    message_id = job["message_id"]
    if rt.store.one("SELECT 1 FROM leads WHERE message_id = ?", (message_id,)):
        # an earlier worker died after the lead was stored: scoring is done; whether the CRM write happened is not
        # known, and replaying would only report a duplicate, so a person checks the CRM and dismisses the letter
        give_up(rt, job, "worker stopped after the lead was stored; check the lead reached the CRM, then dismiss",
                lead_exists=True)
        return None
    if job["attempts"] > MAX_ATTEMPTS:
        give_up(rt, job, f"processing was interrupted {MAX_ATTEMPTS} times")
        return None
    msg = rt.pipeline.stored_message(message_id)
    if msg is None:
        give_up(rt, job, "message is gone (purged) before it was processed")
        return None
    rt.pending[message_id] = msg  # the offline stand-in answers from the stored message, as for a new one
    try:
        result = rt.pipeline.process(message_id, msg, bool(job["crm_writes"]), message_id, token=job["attempts"])
    finally:
        rt.pending.pop(message_id, None)
    if result.status != "failed":  # a replay whose process died mid-run was finished here: close its dead letter
        with rt.store.tx() as c:
            c.execute("UPDATE dead_letters SET status = 'replayed', updated_at = ? WHERE message_id = ? "
                      "AND target = 'pipeline' AND status = 'replaying'", (now_iso(), message_id))
    if result.handoff_dead_letter_id:
        from .runtime import deliver_n8n_handoff

        deliver_n8n_handoff(rt, result.handoff_dead_letter_id, "worker")
    return result


def run_once(rt: Runtime) -> bool:
    """Run one job if there is one. Returns False when the queue is empty."""
    job = claim(rt)
    if job is None:
        return False
    run_job(rt, job)
    return True


class Worker:
    def __init__(self, rt: Runtime, threads: int = 1, idle_s: float = 0.5) -> None:
        self.rt = rt
        self.threads = threads
        self.idle_s = idle_s
        self._stop = threading.Event()
        # the approved reply and its follow-ups: mock outbox unless LEAD_AGENT_GMAIL_SEND=1
        self.mailer = build_mailer(rt.settings, load_plan(rt.settings.client_file()).sender)
        self._threads: list[threading.Thread] = []

    def _loop(self) -> None:
        next_check = 0.0
        while not self._stop.is_set():
            try:
                busy = run_once(self.rt)
                if time.monotonic() >= next_check:  # speed to lead: hot leads waiting too long for a reply
                    next_check = time.monotonic() + ESCALATION_CHECK_S
                    self._periodic()
            except Exception:  # never let one bad job stop the worker; the lease brings the job back
                log.exception("worker loop error")
                busy = False
            if not busy:
                self._stop.wait(self.idle_s)

    def _periodic(self) -> None:
        """Once a minute: speed-to-lead alerts, then due mails. Each runs on its own, so one failing never blocks
        the other."""
        for name, task in (("speed-to-lead check", lambda: escalate_slow_hot_leads(
                self.rt.store, self.rt.alerts, self.rt.pipeline.client.speed_to_lead_minutes)),
                           ("follow-up sending", lambda: send_due(self.rt.store, self.mailer, self.rt.alerts))):
            try:
                task()
            except Exception:
                log.exception("%s failed", name)

    def start(self) -> None:
        for i in range(self.threads):
            t = threading.Thread(target=self._loop, name=f"lead-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 10) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout)


def main() -> None:  # pragma: no cover - long-running process
    from .config import load_settings

    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    worker = Worker(build_runtime(settings), threads=settings.worker_threads)
    worker.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        worker.stop()


if __name__ == "__main__":  # pragma: no cover
    main()
