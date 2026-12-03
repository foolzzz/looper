"""One failure period of one schedule alert is one episode.

The episode opens and closes where the alert's switch flips, wherever its notices go. A recovery is
not sent while that episode's alert is unsettled, an alert is not sent after its recovery, and a
later episode supersedes whatever of the earlier one no send had claimed. An uncertain send is not
repeated. The scheduler tick does not wait for a send. Deleting the schedule does not raise.
Completion notices are not rows of this table: a failed one is sent again the next time that run
ends, whether the channel refused it or the call raised.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import random
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from looper.agents import schedule_notify, schedules
from looper.agents.channels.base import NotifyAnswer, PostOutcome
from looper.agents.schedule_notify import Kind, _summary_line
from looper.db import schedule_notice_retries as db_notice, schedules as db_schedules
from tests.db_support import DSN
from tests.schedule_support import ScheduleEnv, run_scheduled
from tests.test_schedule_notice_retry_db import Channel, _fire, _pass, _retries, _setup

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

SEED = 20261128
SEQUENCES = 600
_EP = re.compile(r"ep(\d+)")

def test_a_notice_still_sending_is_described_as_maybe_not_delivered() -> None:
    moment = datetime(2026, 1, 15, 20, 4, tzinfo=timezone.utc)
    sending = _summary_line(
        {"state": "sending", "created_at": moment, "kind": "failures", "failures": 2}, "America/Los_Angeles")
    assert "可能没有送达" in sending and "涉及连续 2 次运行" in sending
    for state in ("gave_up", "superseded"):
        line = _summary_line(
            {"state": state, "created_at": moment, "kind": "failures", "failures": 2}, "America/Los_Angeles")
        assert "没有送达" in line and "可能没有送达" not in line


def test_a_dashboard_alert_is_not_named_by_its_recovery() -> None:
    assert _summary_line({"state": "dashboard"}, "America/Los_Angeles") == ""


class _Ledger:
    def __init__(self) -> None:
        self.seq = 0

    def next(self) -> int:
        self.seq += 1
        return self.seq


class _Flight:
    """One send: it starts when the sender is called and ends when the generator answers it, as two events."""

    def __init__(self, text: str, start: int, owner: "_Pass") -> None:
        self.text = text
        self.role = "alert" if text.startswith("告警") else "recovery"
        self.episode = int(_EP.search(text.splitlines()[0]).group(1))
        self.start = start
        self.end = 0
        self.outcome = ""
        self.owner = owner
        self.answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()


class _Pass:
    def __init__(self) -> None:
        self.moved = asyncio.Event()  # it called the sender, or it ended
        self.task: asyncio.Task[Any]


_CURRENT: contextvars.ContextVar[_Pass] = contextvars.ContextVar("notice_pass")


class _Held:
    """A channel whose sends stay in flight until answered."""

    def __init__(self, ledger: _Ledger) -> None:
        self.ledger = ledger
        self.flights: list[_Flight] = []

    async def __call__(self, channel: str, chat: str, text: str, *, proactive: Any = None,
                       group: bool = False, idempotency_key: str | None = None) -> NotifyAnswer:
        owner = _CURRENT.get()
        flight = _Flight(text, self.ledger.next(), owner)
        self.flights.append(flight)
        owner.moved.set()
        try:
            answer = await flight.answer
        except asyncio.CancelledError:
            flight.end, flight.outcome = self.ledger.next(), "cancelled"
            raise
        flight.end = self.ledger.next()
        flight.outcome = "unknown" if answer == "raise" else answer
        if answer == "raise":
            raise TimeoutError("the answer was lost")
        return NotifyAnswer(PostOutcome(answer), None if answer == "sent" else "the channel did not accept it")

    def open(self) -> list[_Flight]:
        return [flight for flight in self.flights if not flight.end]


class _Errors(logging.Handler):
    """The retry pass logs what raises in it and goes on: the test collects those and asserts there are none."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(f"{record.getMessage()} {record.exc_info[1] if record.exc_info else ''}")


_FAMILIES = ("failures", "stale", "deadline", "overlap")
_WEIGHTS = {"T": 6, "REC": 6, "DELIVER": 12, "START": 9, "DUE": 4, "OK": 4, "REJ": 4, "UNK": 2, "RST": 1,
            "BLK": 1, "UNB": 2, "DEL": 0.3}


class _World:
    """The events of one sequence, in any order: the switch flips (``T``, ``REC``), a flipped notice is handed to
    delivery (``DELIVER``), a retry pass starts (``START``, or ``DUE`` after time passes), a send in flight ends
    (``OK``, ``REJ``, ``UNK``), the chat leaves and rejoins the allowlist (``BLK``, ``UNB``), the process restarts
    (``RST``: queued notices and passes are lost) and the schedule is deleted (``DEL``)."""

    def __init__(self, env: ScheduleEnv, sid: str, family: str, rng: random.Random, blocked: list[bool],
                 covered: Counter[str]) -> None:
        self.env, self.sid, self.family, self.rng, self.blocked, self.covered = env, sid, family, rng, blocked, covered
        self.ledger = _Ledger()
        self.channel = _Held(self.ledger)
        self.passes: list[_Pass] = []
        self.queue: list[tuple[str, int]] = []
        self.opened: dict[int, int] = {}
        self.closed: dict[int, int] = {}
        self.counts: dict[int, int] = {}
        self.delivered: dict[tuple[str, int], tuple[int, bool]] = {}
        self.blocks: list[int] = []
        self.episode = 0
        self.deleted_at = 0
        self.schedule: Any = None

    @property
    def notifier(self) -> Any:
        return self.env.scheduler._notifier

    async def apply(self, event: str) -> None:
        sending = {flight.role for flight in self.channel.open()}
        for role in sending:
            self.covered[f"{event} while {role} sending"] += 1
        if event == "T":
            await self._flip(True)
        elif event == "REC":
            await self._flip(False)
        elif event == "DELIVER" and self.queue:
            await self._deliver(*self.queue.pop(self.rng.randrange(len(self.queue))))
        elif event in ("START", "DUE"):
            if event == "DUE":
                self.env.clock.now += timedelta(minutes=20)
            if len(self.passes) < 3:
                await self._start()
        elif event in ("OK", "REJ", "UNK") and self.channel.open():
            flight = self.rng.choice(self.channel.open())
            answer = {"OK": "sent", "REJ": "rejected", "UNK": self.rng.choice(["unknown", "raise"])}[event]
            await self._end(flight, answer)
        elif event == "RST":
            await self._stop()
            self.queue.clear()
            await self.notifier.settle_stopped()
        elif event == "BLK":
            self.blocked[0] = True
            self.blocks.append(self.ledger.next())
        elif event == "UNB":
            self.blocked[0] = False
        elif event == "DEL" and not self.deleted_at:
            await self.env.pool.execute("DELETE FROM schedules WHERE id = $1", self.sid)
            self.deleted_at = self.ledger.next()

    async def _flip(self, opening: bool) -> None:
        column = f"{self.family}_alert_at"
        count = self.rng.randint(1, 6)
        if opening and not self.deleted_at:
            await self.env.pool.execute("UPDATE schedules SET consecutive_failures = $2 WHERE id = $1", self.sid, count)
        if not opening and self.family == "overlap":
            episode = await db_schedules.reset_overlaps(self.env.pool, self.sid)
        else:
            episode = await db_schedules.set_alert(self.env.pool, self.sid, column,
                                                   self.env.clock.now if opening else None)
        if not episode:
            if opening and self.family == "failures" and not self.deleted_at:
                await db_notice.note_failure_count(self.env.pool, self.sid, count)
                self.counts[self.episode] = max(self.counts[self.episode], count)
            return
        if opening:
            assert episode not in self.opened, ("an episode number was reused", episode)
            self.episode = episode
            self.opened[episode] = self.ledger.next()
            self.counts[episode] = count
        else:
            assert episode == self.episode and episode not in self.closed, ("closed another episode", episode)
            self.closed[episode] = self.ledger.next()
        self.schedule = self.schedule if self.deleted_at else await db_schedules.get_schedule(self.sid)
        self.queue.append(("alert" if opening else "recovery", episode))

    async def _deliver(self, role: str, episode: int) -> None:
        kind = Kind(f"{self.family}_{'alert' if role == 'alert' else 'recovered'}")
        word = "告警" if role == "alert" else "恢复"
        if role == "alert":
            # Send ordering, not the 24-hour chat limit: each alert episode of a sequence is its own send.
            await self.env.pool.execute(
                "DELETE FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = $2",
                self.sid, self.family)
        before = len(self.channel.flights)
        await self.notifier._deliver(self.schedule, kind, f"{word}：ep{episode}", episode=episode)
        assert len(self.channel.flights) == before, "delivery itself sent"
        self.delivered[role, episode] = (self.ledger.next(), self.blocked[0])

    async def _start(self) -> None:
        current = _Pass()
        now = self.env.clock.now

        async def run() -> None:
            _CURRENT.set(current)
            try:
                await self.notifier.retry_due(now)
            finally:
                current.moved.set()

        current.task = asyncio.create_task(run())
        self.passes.append(current)
        await self._follow(current)

    async def _follow(self, current: _Pass) -> None:
        """Until the pass is inside a send, or over."""
        await asyncio.wait_for(current.moved.wait(), 10)
        current.moved.clear()
        if not any(flight.owner is current for flight in self.channel.open()):
            await current.task
            self.passes.remove(current)

    async def _end(self, flight: _Flight, answer: str) -> None:
        flight.owner.moved.clear()
        flight.answer.set_result(answer)
        await self._follow(flight.owner)

    async def _stop(self) -> None:
        tasks = [current.task for current in self.passes]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.passes.clear()

    async def finish(self) -> None:
        """The chat is allowed again, every notice is delivered, and every send from here is accepted."""
        self.blocked[0] = False
        while self.queue:
            await self._deliver(*self.queue.pop(self.rng.randrange(len(self.queue))))
        for _round in range(4):
            while self.channel.open():
                await self._end(self.channel.open()[0], "sent")
            self.env.clock.now += timedelta(minutes=20)
            await self._start()
        while self.channel.open():
            await self._end(self.channel.open()[0], "sent")
        assert not self.passes

    async def check_outbox(self) -> None:
        """Every notice that was written ends with exactly one outbox row per finished send, or, when it was never
        sent, exactly one row saying why. A retry stopped by the allowlist adds the one row of that stop."""
        if self.deleted_at:
            return  # the outbox goes with the schedule
        written = await self.env.pool.fetch(
            "SELECT * FROM schedule_notice_retries WHERE schedule_id = $1 AND text <> '' ORDER BY id", self.sid)
        outbox = await self.env.pool.fetch(
            "SELECT * FROM schedule_notifications WHERE schedule_id = $1 ORDER BY created_at, id", self.sid)
        matched = 0
        for row in written:
            episode, role = row["episode"], row["role"]
            kind = f"{self.family}_{'alert' if role == 'alert' else 'recovered'}"
            assert row["state"] not in ("pending", "sending"), ("a written notice never settled", dict(row))
            records = [r for r in outbox
                       if r["kind"] == kind and int(_EP.search(r["text"].splitlines()[0]).group(1)) == episode]
            matched += len(records)
            seen = [(r["status"], r["error"]) for r in records]
            flights = [f for f in self.channel.flights if (f.episode, f.role) == (episode, role)]
            if not flights:
                assert len(records) == 1 and records[0]["status"] != "sent", (
                    "O1 a notice never sent has not exactly one record", role, episode, row["state"], seen)
                self.covered[f"recorded unsent {row['state']}"] += 1
                continue
            stops = [r for r in records if (r["error"] or "").startswith("the notification target is unavailable")]
            attempts = [r for r in records if r not in stops]
            assert len(stops) <= (row["state"] == "gave_up") and sorted(r["status"] for r in attempts) == sorted(
                "sent" if f.outcome == "sent" else "failed" for f in flights), (
                "O2 the records are not one per send", role, episode, row["state"], [f.outcome for f in flights], seen)
        assert matched == len(outbox), ("O3 a record of a notice nothing wrote", [dict(r) for r in outbox])

    async def check(self) -> None:
        for episode in range(1, self.episode + 1):
            flights = {role: [f for f in self.channel.flights if (f.episode, f.role) == (episode, role)]
                       for role in ("alert", "recovery")}
            alerts, recoveries = flights["alert"], flights["recovery"]
            closed, replaced = self.closed.get(episode), self.opened.get(episode + 1)
            if closed:
                assert all(a.start < closed for a in alerts), ("I1 alert claimed after the recovery", episode)
            for recovery in recoveries:
                assert all(a.end and a.end < recovery.start for a in alerts), (
                    "I1 recovery claimed while the alert was unsettled", episode)
            for number, role in (("I2", "alert"), ("I3", "recovery")):
                ordered = flights[role]
                for first, later in zip(ordered, ordered[1:]):
                    assert first.end and first.end < later.start, (number, "two sends at once", role, episode)
                    assert first.outcome == "rejected", (number, "sent again after", first.outcome, role, episode)
                assert len(ordered) <= 4, (number, "too many tries", role, episode)
            if replaced:
                assert all(a.start < replaced for a in alerts), ("I4 old alert after a new period", episode)
                assert all(r.start < replaced for r in recoveries), ("I6 old recovery after a new period", episode)
            for recovery in recoveries:
                outcomes = {a.outcome for a in alerts}
                handed = self.delivered.get(("alert", episode))
                text = recovery.text
                if "sent" in outcomes or (not alerts and handed and handed[1] and handed[0] < recovery.start):
                    assert "补充" not in text, ("I5", episode, text)
                    continue
                assert text.count("补充") == 1, ("I5", episode, outcomes, text)
                if outcomes & {"unknown", "cancelled"}:
                    assert "可能没有送达" in text, ("I5", episode, outcomes, text)
                else:
                    assert "没有送达" in text and "可能没有送达" not in text, ("I5", episode, outcomes, text)
                if self.family == "failures":
                    assert f"涉及连续 {self.counts[episode]} 次运行" in text, ("I5 count", episode, text)
            for role in ("alert", "recovery"):
                handed = self.delivered.get((role, episode))
                overtaken = replaced or (role == "alert" and closed)
                if (handed and not handed[1] and not overtaken and not self.deleted_at
                        and not any(at > handed[0] for at in self.blocks)):
                    assert flights[role], ("a notice for the chat was never sent", role, episode)
        if self.deleted_at:
            assert all(f.start < self.deleted_at for f in self.channel.flights), "I8 sent after the delete"
            return
        for row in await self.env.pool.fetch(
                "SELECT episode, text FROM schedule_notice_retries WHERE schedule_id = $1 AND text <> ''", self.sid):
            assert f"ep{row['episode']}" in row["text"], ("I4 a row holds another episode's text", dict(row))


_FIXED = [
    # the recovery is claimed only after the alert in flight has ended
    ("failures", ["T", "DELIVER", "START", "REC", "DELIVER", "START", "REJ", "START"]),
    # a new period overtakes a recovery and an alert nothing had claimed
    ("stale", ["T", "DELIVER", "REC", "DELIVER", "T", "DELIVER", "START"]),
    # the recovery is delivered before its own alert
    ("overlap", ["T", "REC", "DELIVER", "START", "DELIVER", "START"]),
    # a refusal that arrives after the recovery
    ("deadline", ["T", "DELIVER", "START", "REC", "REJ", "DELIVER", "START"]),
    ("failures", ["T", "DELIVER", "START", "RST", "REC", "DELIVER", "START"]),
    ("failures", ["BLK", "T", "DELIVER", "UNB", "REC", "DELIVER", "START"]),
    ("stale", ["T", "DELIVER", "START", "DEL", "REJ", "REC", "DELIVER", "DUE"]),
    # deleted while a recovery is in flight
    ("failures", ["T", "DELIVER", "REC", "DELIVER", "START", "DEL", "REJ", "DUE"]),
]


async def _ticks_while_a_send_hangs(env: ScheduleEnv, sid: str, channel: Channel,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    channel.script = ["rejected"]
    schedule = await db_schedules.get_schedule(sid)
    episode = await db_schedules.set_alert(env.pool, sid, "stale_alert_at", env.clock.now)
    await env.scheduler._notifier._deliver(schedule, Kind.STALE_ALERT, "告警：hang", episode=episode)
    await env.scheduler._notifier.retry_due(env.clock.now)
    env.clock.now += timedelta(minutes=2)
    started, release = asyncio.Event(), asyncio.Event()

    async def hang(*_args: Any, **_kwargs: Any) -> tuple[bool, None]:
        started.set()
        await release.wait()
        return True, None

    ticks: list[int] = []

    async def tick() -> None:
        ticks.append(1)
        await asyncio.sleep(0)

    env.scheduler._notifier._sender = hang
    env.scheduler._tick_seconds = 0.01
    real_tick = env.scheduler.tick
    monkeypatch.setattr(env.scheduler, "tick", tick)
    loop = asyncio.create_task(env.scheduler._loop())
    try:
        await asyncio.wait_for(started.wait(), 2)

        async def enough() -> None:
            while len(ticks) < 2:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(enough(), 2)
    finally:
        loop.cancel()
        release.set()
        await asyncio.gather(loop, return_exceptions=True)
        pending = env.scheduler._notice_retries
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        env.scheduler.tick = real_tick
        env.scheduler._notifier._sender = channel
        channel.script.clear()
    assert len(ticks) > 1, "I7"


def test_episode_sequences_keep_alert_and_recovery_sends_apart(monkeypatch: pytest.MonkeyPatch,
                                                              tmp_path: Path) -> None:
    """Seeded sequences in which a send's start and end are separate events. The seed is fixed."""

    async def test(env: ScheduleEnv) -> None:
        print(f"schedule notice episode seed {SEED}", flush=True)
        rng = random.Random(SEED)
        sid, channel = await _setup(env)
        await _ticks_while_a_send_hangs(env, sid, channel, monkeypatch)
        blocked = [False]
        targets = schedules.notify_targets

        async def allowed() -> Any:
            return [] if blocked[0] else await targets()

        monkeypatch.setattr(schedules, "notify_targets", allowed)
        errors, covered = _Errors(), Counter()
        logger = logging.getLogger("looper.agents.schedule_notify")
        logger.addHandler(errors)
        level = logger.level
        logger.setLevel(logging.ERROR)  # the thousands of expected refusals are not what a failure needs
        random_ones = [
            (rng.choice(_FAMILIES), rng.choices(list(_WEIGHTS), list(_WEIGHTS.values()), k=rng.randint(1, 30)))
            for _ in range(SEQUENCES)
        ]
        sends = 0
        try:
            for number, (family, events) in enumerate([*_FIXED, *random_ones]):
                if await db_schedules.get_schedule(sid) is None:
                    sid, _channel = await _setup(env)
                await env.pool.execute("DELETE FROM schedule_notice_retries WHERE schedule_id = $1", sid)
                await env.pool.execute("DELETE FROM schedule_notice_episodes WHERE schedule_id = $1", sid)
                await env.pool.execute("DELETE FROM schedule_notifications WHERE schedule_id = $1", sid)
                # Each sequence is its own scenario. The 24-hour chat window is per schedule, so it must not
                # carry from the previous sequence into this one.
                await env.pool.execute("DELETE FROM schedule_notice_pacing WHERE schedule_id = $1", sid)
                await env.pool.execute(
                    "UPDATE schedules SET failures_alert_at = NULL, stale_alert_at = NULL, deadline_alert_at = NULL, "
                    "overlap_alert_at = NULL, consecutive_failures = 0 WHERE id = $1", sid)
                blocked[0] = False
                world = _World(env, sid, family, rng, blocked, covered)
                world.schedule = await db_schedules.get_schedule(sid)
                env.scheduler._notifier._sender = world.channel
                try:
                    for event in events:
                        await world.apply(event)
                    await world.finish()
                    await world.check()
                    await world.check_outbox()
                    assert not errors.messages, ("I8 raised", errors.messages)
                except Exception as exc:
                    raise AssertionError(
                        f"seed {SEED} sequence {number} family {family} events {events}: {exc!r}") from exc
                finally:
                    await world._stop()
                sends += len(world.channel.flights)
        finally:
            logger.removeHandler(errors)
            logger.setLevel(level)
        total = len(_FIXED) + len(random_ones)
        print(f"schedule notice episode seed {SEED} sequences {total} sends {sends} covered {dict(covered)}",
              flush=True)
        for event in ("T", "REC", "DUE", "START", "RST", "DEL", "DELIVER"):
            assert covered[f"{event} while alert sending"], (event, covered)
        for event in ("T", "REC", "DUE", "RST", "DEL"):
            assert covered[f"{event} while recovery sending"], (event, covered)
        for state in ("superseded", "dashboard"):
            assert covered[f"recorded unsent {state}"], (state, covered)

    run_scheduled(test, monkeypatch, tmp_path)


# --- Reviewed orderings, each fixed ---


async def _rows(env: ScheduleEnv, kind: str = "failures") -> list[tuple[int, str, str]]:
    return [(row["episode"], row["role"], row["state"]) for row in await env.pool.fetch(
        "SELECT * FROM schedule_notice_retries WHERE kind = $1 ORDER BY episode, role", kind)]


async def _gate(env: ScheduleEnv, sid: str, command: str) -> None:
    await env.ok("POST", "/api/v1/schedule_admin/update", {"schedule_id": sid, "fields": {"gate_command": command}})


def _blocking(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Set the first element to take the chat off the allowlist."""
    blocked = [False]
    real = schedules.notify_targets

    async def targets() -> Any:
        return [] if blocked[0] else await real()

    monkeypatch.setattr(schedules, "notify_targets", targets)
    return blocked


def test_a_recovery_is_sent_after_a_period_whose_alert_stayed_on_the_dashboard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        blocked = _blocking(monkeypatch)
        sid, channel = await _setup(env)
        await _fire(env, sid)  # period 1: alert sent
        await _gate(env, sid, "true")
        await _fire(env, sid)
        await _pass(env, sid, 1)  # recovery 1 sent
        blocked[0] = True
        await _gate(env, sid, "exit 3")
        await _fire(env, sid)  # period 2: the alert stays on the dashboard
        blocked[0] = False
        sent = len(channel.got)
        await _gate(env, sid, "true")
        await _fire(env, sid)
        await _pass(env, sid, 1)
        assert [text[:2] for text in channel.got[sent:]] == ["恢复"], await _rows(env)
        assert "补充" not in channel.got[-1]
        assert await _rows(env) == [(1, "alert", "sent"), (1, "recovery", "sent"),
                                    (2, "alert", "dashboard"), (2, "recovery", "sent")]

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_pending_alert_is_not_sent_after_a_dashboard_recovery(monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        blocked = _blocking(monkeypatch)
        sid, channel = await _setup(env)
        channel.script = ["rejected"]
        await _fire(env, sid)  # alert refused: pending
        blocked[0] = True
        await _gate(env, sid, "true")
        await env.due(sid)
        await env.scheduler.tick()
        while env.scheduler._background:
            await asyncio.gather(*list(env.scheduler._background))
        blocked[0] = False  # the recovery stayed on the dashboard; the target is back
        await _pass(env, sid, 2)
        assert await env.pool.fetchval("SELECT failures_alert_at FROM schedules WHERE id = $1", sid) is None
        assert not [text for text in channel.got if text.startswith("告警")], channel.got
        assert await _rows(env) == [(1, "alert", "superseded"), (1, "recovery", "dashboard")]

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_pending_recovery_is_not_sent_after_a_new_dashboard_failure(monkeypatch: pytest.MonkeyPatch,
                                                                      tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        blocked = _blocking(monkeypatch)
        sid, channel = await _setup(env)
        await _fire(env, sid)  # alert sent
        channel.script = ["rejected"]
        await _gate(env, sid, "true")
        await _fire(env, sid)  # recovery refused: pending
        blocked[0] = True
        await _gate(env, sid, "exit 3")
        await env.due(sid)
        await env.scheduler.tick()
        while env.scheduler._background:
            await asyncio.gather(*list(env.scheduler._background))
        blocked[0] = False
        await _pass(env, sid, 2)
        assert await env.pool.fetchval("SELECT failures_alert_at FROM schedules WHERE id = $1", sid) is not None
        assert not [text for text in channel.got if text.startswith("恢复")], channel.got

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_recovery_does_not_name_the_previous_periods_alert(monkeypatch: pytest.MonkeyPatch,
                                                             tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        blocked = _blocking(monkeypatch)
        sid, channel = await _setup(env)
        channel.script = ["rejected"] * 4
        await _fire(env, sid)
        for minutes in (1, 5, 15):
            await _pass(env, sid, minutes)  # period 1's alert gave up
        blocked[0] = True
        await _gate(env, sid, "true")
        await _fire(env, sid)  # recovery 1: dashboard
        await _gate(env, sid, "exit 3")
        await _fire(env, sid)  # period 2's alert: dashboard
        blocked[0] = False
        await _gate(env, sid, "true")
        await _fire(env, sid)
        await _pass(env, sid, 1)
        assert [text[:2] for text in channel.got] == ["恢复"] and "补充" not in channel.got[0], channel.got

    run_scheduled(test, monkeypatch, tmp_path)


async def _switched(env: ScheduleEnv, sid: str, family: str, opening: bool) -> int:
    return await db_schedules.set_alert(env.pool, sid, f"{family}_alert_at", env.clock.now if opening else None)


async def _handed(env: ScheduleEnv, sid: str, kind: Kind, text: str, episode: int) -> None:
    schedule = await db_schedules.get_schedule(sid)
    await env.scheduler._notifier._deliver(schedule, kind, text, episode=episode)


def test_an_alert_handed_over_after_the_due_rows_were_read_is_not_sent_after_its_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        opened = await _switched(env, sid, "overlap", True)
        closed = await _switched(env, sid, "overlap", False)
        await _handed(env, sid, Kind.OVERLAP_RECOVERED, "恢复：overlap", closed)
        real = db_notice.due

        async def due_then_alert(conn: Any, now: datetime) -> Any:
            rows = await real(conn, now)
            monkeypatch.setattr(db_notice, "due", real)
            await _handed(env, sid, Kind.OVERLAP_ALERT, "告警：overlap", opened)
            return rows

        monkeypatch.setattr(db_notice, "due", due_then_alert)
        await env.scheduler._notifier.retry_due(env.clock.now)
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert [text[:2] for text in channel.got] == ["恢复"], await _rows(env, "overlap")
        [record] = await env.pool.fetch(
            "SELECT status, text FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'overlap_alert'", sid)
        assert (record["status"], record["text"]) == ("dashboard", "告警：overlap")

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_new_failure_supersedes_an_unclaimed_recovery_whose_alert_was_never_handed_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        await _switched(env, sid, "stale", True)
        closed = await _switched(env, sid, "stale", False)
        await _handed(env, sid, Kind.STALE_RECOVERED, "恢复：period-1", closed)
        again = await _switched(env, sid, "stale", True)
        await _handed(env, sid, Kind.STALE_ALERT, "告警：period-2", again)
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert channel.got == ["告警：period-2"], await _rows(env, "stale")

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_recovery_handed_over_before_its_periods_alert_is_sent(monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        for opening, kind, text in ((True, Kind.OVERLAP_ALERT, "告警：1"), (False, Kind.OVERLAP_RECOVERED, "恢复：1")):
            await _handed(env, sid, kind, text, await _switched(env, sid, "overlap", opening))
            await env.scheduler._notifier.retry_due(env.clock.now)
        opened = await _switched(env, sid, "overlap", True)
        closed = await _switched(env, sid, "overlap", False)
        # the two tasks of period 2 are handed over in the other order
        await _handed(env, sid, Kind.OVERLAP_RECOVERED, "恢复：2", closed)
        await _handed(env, sid, Kind.OVERLAP_ALERT, "告警：2", opened)
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert [text.splitlines()[0] for text in channel.got] == ["告警：1", "恢复：1", "恢复：2"], channel.got

    run_scheduled(test, monkeypatch, tmp_path)


async def _records(env: ScheduleEnv, sid: str) -> list[tuple[str, str, str]]:
    return [(row["kind"], row["status"], row["text"]) for row in await env.pool.fetch(
        "SELECT kind, status, text FROM schedule_notifications WHERE schedule_id = $1 ORDER BY created_at, id", sid)]


def test_a_written_alert_overtaken_by_its_recovery_is_recorded_on_the_dashboard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        await _handed(env, sid, Kind.STALE_ALERT, "告警：1", await _switched(env, sid, "stale", True))
        closed = await _switched(env, sid, "stale", False)
        # the record is written by the switch itself, before any delivery or retry pass
        assert await _records(env, sid) == [("stale_alert", "dashboard", "告警：1")]
        await _handed(env, sid, Kind.STALE_RECOVERED, "恢复：1", closed)
        await env.scheduler._notifier.retry_due(env.clock.now)
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert [text.splitlines()[0] for text in channel.got] == ["恢复：1"]
        assert [(kind, status) for kind, status, _ in await _records(env, sid)] == [
            ("stale_alert", "dashboard"), ("stale_recovered", "sent")]
        record = await env.pool.fetchrow("SELECT * FROM schedule_notifications WHERE kind = 'stale_alert'")
        assert (record["channel"], record["chat"]) != (None, None) and record["error"] == (
            "the schedule recovered before this alert was sent")

    run_scheduled(test, monkeypatch, tmp_path)


def test_written_notices_overtaken_by_a_new_failure_period_are_recorded_on_the_dashboard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        await _handed(env, sid, Kind.STALE_ALERT, "告警：1", await _switched(env, sid, "stale", True))
        await _handed(env, sid, Kind.STALE_RECOVERED, "恢复：1", await _switched(env, sid, "stale", False))
        await _handed(env, sid, Kind.STALE_ALERT, "告警：2", await _switched(env, sid, "stale", True))
        await env.scheduler._notifier.retry_due(env.clock.now)
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert channel.got == ["告警：2"]
        assert await _records(env, sid) == [("stale_alert", "dashboard", "告警：1"),
                                            ("stale_recovered", "dashboard", "恢复：1"),
                                            ("stale_alert", "sent", "告警：2")]

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_refused_notice_overtaken_by_a_switch_keeps_only_its_failed_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        channel.script = ["rejected", "rejected"]
        await _handed(env, sid, Kind.STALE_ALERT, "告警：1", await _switched(env, sid, "stale", True))
        await env.scheduler._notifier.retry_due(env.clock.now)
        await _handed(env, sid, Kind.STALE_RECOVERED, "恢复：1", await _switched(env, sid, "stale", False))
        await env.scheduler._notifier.retry_due(env.clock.now)  # the recovery is refused
        await _switched(env, sid, "stale", True)
        assert [(kind, status) for kind, status, _ in await _records(env, sid)] == [
            ("stale_alert", "failed"), ("stale_recovered", "failed")]
        assert await _rows(env, "stale") == [(1, "alert", "superseded"), (1, "recovery", "superseded"),
                                             (2, "alert", "pending")]

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_send_that_times_out_is_recorded_as_failed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        await _handed(env, sid, Kind.STALE_ALERT, "告警：slow", await _switched(env, sid, "stale", True))

        async def hang(*_args: Any, **_kwargs: Any) -> tuple[bool, None]:
            await asyncio.Event().wait()
            return True, None

        env.scheduler._notifier._sender = hang
        monkeypatch.setattr(schedule_notify, "SEND_TIMEOUT_SECONDS", 1)
        await env.scheduler._notifier.retry_due(env.clock.now)
        env.scheduler._notifier._sender = channel
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert await _rows(env, "stale") == [(1, "alert", "uncertain")] and not channel.got
        assert await _records(env, sid) == [("stale_alert", "failed", "告警：slow")]
        assert await env.pool.fetchval("SELECT error FROM schedule_notifications") == schedule_notify.SEND_TIMEOUT_ERROR

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("how", ["timeout", "stop"])
def test_an_unfinished_send_is_recorded_under_the_target_it_was_sent_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str,
) -> None:
    """The target changes after the notice is written: the send that gives no result goes to the new one."""
    new_chat = "10000019"

    async def test(env: ScheduleEnv) -> None:
        sid, _channel = await _setup(env)
        await _handed(env, sid, Kind.STALE_ALERT, "告警：moved", await _switched(env, sid, "stale", True))
        await env.pool.execute(
            "UPDATE schedules SET notify_channel = 'lark', notify_chat = $2 WHERE id = $1", sid, new_chat)

        async def targets() -> list[dict[str, str]]:
            return [{"channel": "lark", "chat": new_chat}]

        monkeypatch.setattr(schedules, "notify_targets", targets)
        tried: list[str] = []
        started = asyncio.Event()

        async def hang(_channel: str, chat: str, _text: str, **_kwargs: Any) -> tuple[bool, None]:
            tried.append(chat)
            started.set()
            await asyncio.Event().wait()
            return True, None

        notifier = env.scheduler._notifier
        notifier._sender = hang
        if how == "timeout":
            monkeypatch.setattr(schedule_notify, "SEND_TIMEOUT_SECONDS", 1)
            await notifier.retry_due(env.clock.now)
            error = schedule_notify.SEND_TIMEOUT_ERROR
        else:
            task = asyncio.create_task(notifier.retry_due(env.clock.now))
            await asyncio.wait_for(started.wait(), 10)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await notifier.settle_stopped()
            error = schedule_notify.STOPPED_ERROR
        assert tried == [new_chat]
        records = await env.pool.fetch("SELECT channel, chat, status, error FROM schedule_notifications")
        assert [tuple(row) for row in records] == [("lark", new_chat, "failed", error)]

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_recovery_of_an_alert_started_before_the_episodes_were_recorded_is_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        await env.pool.execute("UPDATE schedules SET failures_alert_at = $2 WHERE id = $1", sid, env.clock.now)
        await _recover_by_gate(env, sid)
        assert [text[:2] for text in channel.got] == ["恢复"] and "补充" not in channel.got[0], channel.got

    run_scheduled(test, monkeypatch, tmp_path)


async def _recover_by_gate(env: ScheduleEnv, sid: str) -> None:
    await _gate(env, sid, "true")
    await _fire(env, sid)
    await _pass(env, sid, 1)


def test_refused_stale_alert_is_not_sent_after_its_recovery(monkeypatch: pytest.MonkeyPatch,
                                                           tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env, gate_command="true", alert_stale_after_seconds=300)
        await _fire(env, sid)
        channel.script = ["rejected", "rejected", "rejected"]
        await _pass(env, sid, 60)
        await _pass(env, sid, 1)
        await _pass(env, sid, 5)
        [row] = await _retries(env, "stale_alert")
        assert (row["state"], row["retries"], channel.got[1:]) == ("pending", 2, [])
        original = next(text for text in channel.attempts if text.startswith("告警"))
        await env.due(sid)
        await env.scheduler.tick()
        await env.scheduler.idle()
        [row] = await _retries(env, "stale_alert")
        assert row["state"] == "superseded" and row["episode"] == 1
        assert [text for text in channel.got if text.startswith("恢复")], channel.got
        for minutes in (15, 30):
            await _pass(env, sid, minutes)
        recovered_at = next(index for index, text in enumerate(channel.attempts) if text.startswith("恢复"))
        # A later stale period may alert again. It must not send this episode's text.
        assert all(text != original for text in channel.attempts[recovered_at + 1:])

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_second_stale_alert_is_not_swallowed_by_the_old_pending_one(monkeypatch: pytest.MonkeyPatch,
                                                                      tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env, gate_command="true", alert_stale_after_seconds=300)
        await _fire(env, sid)
        channel.script = ["rejected", "rejected", "rejected"]
        for minutes in (60, 1, 5):
            await _pass(env, sid, minutes)
        await env.due(sid)
        await env.scheduler.tick()
        await env.scheduler.idle()
        before = [text for text in channel.attempts if text.startswith("告警")]
        await _pass(env, sid, 60)
        new = [text for text in channel.attempts if text.startswith("告警")][len(before):]
        opened = await env.pool.fetchval("SELECT stale_alert_at FROM schedules WHERE id = $1", sid)
        assert opened is not None and any(text != before[0] for text in new)

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("how", ["raise", "refused"])
def test_a_failed_completion_notice_is_replayed_when_the_run_ends_again(
    how: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A completion notice is not a retry row. A refused send and a raised send are both sent again later."""

    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env, "raise" if how == "raise" else "rejected", notify="failures",
                                    alert_failures_after=10)
        run = await _fire(env, sid)
        assert await env.pool.fetchval(
            "SELECT count(*) FROM schedule_notice_retries WHERE kind = 'run'") == 0
        before = len(channel.attempts)
        await env.scheduler._notifier.run_ended(run["run_id"])
        assert len(channel.attempts) == before + 1
        for minutes in (1, 5, 15, 30):
            await _pass(env, sid, minutes)
        assert len(channel.attempts) == before + 1
        await env.scheduler._notifier.run_ended(run["run_id"])
        assert len(channel.attempts) == before + 2
        assert await env.pool.fetchval("SELECT id FROM schedules WHERE id = $1", sid) == sid

    run_scheduled(test, monkeypatch, tmp_path)
