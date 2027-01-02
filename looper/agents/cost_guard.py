"""Run admission accounting: spend refusals precede usage-window holds."""
from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from datetime import datetime, timedelta, timezone
from enum import Enum
from itertools import islice
from typing import Callable

import asyncpg

from ..db import cost_guard as store
from ..db.connection import PoolFencedError, PoolNotInitializedError
from . import cost_guard_settings as settings, cost_alerts
from .run_usage import CostStatus, Usage, cost_status, worst_cost_status
from .runtimes import AuthKind
from .runtimes.pricing import BUILTIN_PRICES, CLAUDE_CODE_ALIASES, ModelPrice, PriceSnapshot

logger = logging.getLogger(__name__)

_FINISH_RETRY_QUEUE_LIMIT = 128
_FINISH_RETRY_BATCH = 8
_FINISH_RETRY_DELAY = 3.0
_FINISH_RETRY_OUTAGES = (
    PoolFencedError, PoolNotInitializedError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError,
    asyncpg.ReadOnlySQLTransactionError, asyncpg.CannotConnectNowError, asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError, asyncpg.TooManyConnectionsError, OSError,
)
_FINISH_RETRY_INVALID = (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError)

_TOKEN_COLUMNS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


@dataclass
class RecordCoverage:
    """How one finished record without a reported cost is covered."""

    status: CostStatus
    estimated_usd: float = 0.
    costless: bool = False


@dataclass
class ScopeCoverage:
    """The typed cost coverage of one scope, summed from its finished records."""

    status: CostStatus = CostStatus.KNOWN
    estimated_runs: int = 0
    subscription_unpriced_runs: int = 0
    costless_runs: int = 0
    # Genuine price gaps on priced accounts only: model -> runs. Never subscription or estimated records.
    unpriced_models: dict = field(default_factory=dict)

    def add(self, coverage: RecordCoverage, *, gap_models: tuple[str, ...] = ()) -> None:
        self.status = worst_cost_status(self.status, coverage.status)
        if coverage.status is CostStatus.ESTIMATED:
            self.estimated_runs += 1
        elif coverage.status is CostStatus.SUBSCRIPTION_UNPRICED:
            self.subscription_unpriced_runs += 1
        elif coverage.costless:
            self.costless_runs += 1
        for model in gap_models:
            self.unpriced_models[model] = self.unpriced_models.get(model, 0) + 1


def _row_usage(row: dict) -> Usage:
    return Usage(**{name: row.get(name) if isinstance(row.get(name), int) else None for name in _TOKEN_COLUMNS})


def _row_model(row: dict):
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    return row.get("model") or metadata.get("model_reported")


def _no_recorded_spend(usage: Usage) -> bool:
    """True when no token kind records a positive count (unreported or zero)."""
    return all(getattr(usage, name) is None or getattr(usage, name) == 0 for name in _TOKEN_COLUMNS)


def _verified_costless(model, usage: Usage, explicit_gaps: tuple) -> bool:
    """The only $0 verdict: a run that never called a model (no model name and no recorded spend) and no record
    of an explicit price gap. A run with a model but unrecorded tokens is not costless — unknown dollars are
    never a free run."""
    return not explicit_gaps and not model and _no_recorded_spend(usage)


def _frozen_pricer(metadata: dict):
    """The price snapshot the run froze in ``metadata.pricing``; None when it has none (a runtime bill or an old row)."""
    pricing = metadata.get("pricing")
    if not isinstance(pricing, dict) or not isinstance(pricing.get("exact"), dict):
        return None
    def models(view):
        return {name: ModelPrice(**values) for name, values in view.items() if isinstance(values, dict)}
    return PriceSnapshot(
        MappingProxyType(models(pricing.get("exact", {}))),
        MappingProxyType(models(pricing.get("normalized", {}))),
        MappingProxyType(models(pricing.get("builtin", {}))),
        MappingProxyType(pricing.get("aliases") if isinstance(pricing.get("aliases"), dict) else {}),
    )


def _fallback_pricer(metadata: dict) -> PriceSnapshot:
    """Pricing for a row without a frozen snapshot, mirroring ``runtimes.pricing.pricer`` for an account with no
    catalog: the built-in table is skipped for OAuth coco/acp logins, and Claude Code aliases apply only to its
    own login."""
    profile = metadata.get("profile") if isinstance(metadata.get("profile"), dict) else {}
    provider = profile.get("provider") if isinstance(profile.get("provider"), dict) else {}
    runtime = profile.get("runtime") if isinstance(profile.get("runtime"), dict) else {}
    auth, runtime_type = provider.get("auth"), runtime.get("type")
    builtin = {} if auth == AuthKind.OAUTH.value and runtime_type in {"coco", "acp"} else dict(BUILTIN_PRICES)
    aliases = dict(CLAUDE_CODE_ALIASES) if auth == AuthKind.OAUTH.value and runtime_type == "claude-code" else {}
    empty = MappingProxyType({})
    return PriceSnapshot(empty, empty, MappingProxyType(builtin), MappingProxyType(aliases))


def classify_unpriced_row(row: dict, *, subscription: bool, price_override=None) -> tuple[RecordCoverage, tuple[str, ...]]:
    """Classify a finished record whose runtime never reported a cost. Read-side only: nothing is written back.

    ``price_override`` supplies the live launch's pricer on the settlement path; otherwise the row's frozen
    snapshot, then the built-in table, prices the tokens. Returns the coverage and, for a genuine price gap,
    the models missing a price.
    """
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    explicit_gaps = tuple(metadata.get("unknown_price_models") or ())
    usage = _row_usage(row)
    model = _row_model(row)
    # A run that ended before any model call spent nothing and leaves the scope's status untouched; an explicit
    # gap flag still wins, since the record itself says the cap cannot be verified. A run that has a model but
    # no recorded tokens is not costless: its dollars are unknown, never a verified $0.
    if _verified_costless(model, usage, explicit_gaps):
        return RecordCoverage(CostStatus.KNOWN, costless=True), ()
    price = price_override or _frozen_pricer(metadata) or _fallback_pricer(metadata)
    estimated = price(model, usage) if model else None
    if estimated is not None and not explicit_gaps:
        return RecordCoverage(CostStatus.ESTIMATED, estimated_usd=estimated), ()
    if subscription:
        # A subscription run without a per-token price is governed by usage windows, never dollar caps.
        return RecordCoverage(CostStatus.SUBSCRIPTION_UNPRICED), ()
    gap_models = explicit_gaps or (model or "<unreported>",)
    # An interrupted or failed run with neither a cost nor any recorded tokens still joins the no-cost count,
    # while its status stays unknown until a price gap or a later rebuild resolves it.
    costless = not explicit_gaps and _no_recorded_spend(usage)
    return RecordCoverage(CostStatus.UNKNOWN, costless=costless), gap_models


class Currency(str, Enum):
    PROVIDER = 'provider_priced_usd'
    EQUIVALENT = 'equivalent_usd'


class RunKind(str, Enum):
    MANAGER = 'manager'
    PLANNER = 'planner'
    WORKER = 'worker'
    EXPLORER = 'explorer'
    REVIEWER = 'reviewer'
    PROCESSOR = 'processor'
    LEADS_CHECK = 'leads_check'
    ADVICE_CHECK = 'advice_check'
    OUTBOUND_CHECK = 'outbound_check'
    ADVISOR = 'advisor'
    CONSULT = 'consult'
    SCHEDULE = 'schedule'


class BudgetScope(str, Enum):
    TASK = 'task'
    SCHEDULE_DAY = 'schedule_day'
    ROLE_DAY = 'role_day'
    GLOBAL_DAY = 'global_day'


class ScheduleCapMode(str, Enum):
    MIXED = 'mixed'
    SPLIT = 'split'


class LimitAction(str, Enum):
    ASK = 'ask'
    STOP_ROLE = 'stop_role'
    SKIP = 'skip'


class Decision(str, Enum):
    ADMIT = 'admit'
    DENY = 'deny'
    ASK = 'ask'
    HOLD = 'hold'


class DenialReason(str, Enum):
    GUARD_ERROR = 'guard_error'


class Held(Exception):
    """A run waits for a usage window; this is control state, not a runtime failure."""

    def __init__(self, until: datetime, reason: str):
        self.until = until
        self.reason = reason
        super().__init__(f"usage window on hold until {until.astimezone().strftime('%H:%M')}")


class EstimateSource(str, Enum):
    RUN_CAP = 'run_cap'
    P95 = 'p95'
    FLOOR = 'floor'
    FLOOR_NO_SAMPLES = 'floor_no_samples'


BACKGROUND = frozenset((RunKind.PROCESSOR, RunKind.LEADS_CHECK, RunKind.ADVICE_CHECK,
                        RunKind.OUTBOUND_CHECK, RunKind.ADVISOR))
INTERACTIVE = frozenset((RunKind.WORKER, RunKind.REVIEWER, RunKind.PLANNER, RunKind.EXPLORER,
                         RunKind.CONSULT, RunKind.MANAGER))
SMALL = frozenset((RunKind.PROCESSOR, RunKind.LEADS_CHECK, RunKind.ADVICE_CHECK, RunKind.OUTBOUND_CHECK))


@dataclass(frozen=True)
class Scope:
    scope: BudgetScope
    scope_ref: str
    limit_usd: float | None = None

    @property
    def key(self):
        return self.scope, self.scope_ref

    def view(self):
        return {'scope': self.scope.value, 'scope_ref': self.scope_ref, 'limit_usd': self.limit_usd}


@dataclass
class Reservation:
    usd: float
    currency: Currency
    scopes: tuple[Scope, ...]
    observation: dict
    created_at: datetime
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    record_id: int | None = None
    schedule_id: str | None = None
    dispatch_task_id: str | None = None
    dispatch_step_id: str | None = None
    profile_id: str | None = None
    model: str | None = None

    def metadata(self):
        return {'reservation': {'usd': self.usd, 'currency': self.currency.value,
                                'scopes': [scope.view() for scope in self.scopes], 'token': self.token},
                'cost_guard': self.observation,
                **({'cost_guard_schedule_id': self.schedule_id} if self.schedule_id else {})}


@dataclass(frozen=True)
class Admission:
    decision: Decision = Decision.ADMIT
    would: Decision = Decision.ADMIT
    reservation: Reservation | None = None
    scope: Scope | None = None
    currency: Currency | None = None
    spent_usd: float = 0.
    estimate_usd: float = 0.
    problem: str | None = None
    until: datetime | None = None
    reason: DenialReason | str | None = None
    provider_id: str | None = None
    reset_known: bool = True
    window: str | None = None
    action: LimitAction | None = None
    alerts: tuple[cost_alerts.Alert, ...] = ()


class Denied(Exception):
    """A code admission refusal; never a model-generated reply."""

    def __init__(self, reply, *, admission=None):
        super().__init__(reply)
        self.reply = reply
        self.error = reply
        self.admission = admission


def currency_of(launch) -> Currency:
    # Same authentication evidence as llm_records.EQUIVALENT; runtime pricing alone does not imply real spend.
    return Currency.EQUIVALENT if launch.profile.provider.auth == 'oauth' else Currency.PROVIDER


def percentile(values: list[float], q=.95) -> float:
    values = sorted(values)
    index = (len(values) - 1) * q
    low = math.floor(index)
    return values[low] + (values[math.ceil(index)] - values[low]) * (index - low)


def _local_day(now: datetime) -> datetime:
    local = now.astimezone()
    return datetime.combine(local.date(), datetime.min.time(), tzinfo=local.tzinfo)


class Guard:
    def __init__(self, config=None, *, day_start: Callable = _local_day,
                 clock: Callable = lambda: datetime.now(timezone.utc), pool=None):
        self.config = config or settings.Config()
        self.day_start, self.clock, self.pool = day_start, clock, pool
        self.day = None
        self._lock = asyncio.Lock()
        self._spent = defaultdict(float)
        self._reserved = defaultdict(float)
        self._coverage: dict[tuple, ScopeCoverage] = {}
        self._unknown_warned: dict[tuple, tuple] = {}
        self._scopes: dict[tuple, Scope] = {}
        self._pending: dict[str, Reservation] = {}
        self._records: dict[int, Reservation] = {}
        self._unfinished_writes: dict[int, dict] = {}
        self._finish_retry_after = float('-inf')
        self._finish_retry_logged_at = float('-inf')
        self._finish_rebuild_pending = False
        self._queued: dict[tuple, deque] = defaultdict(deque)
        self._samples = defaultdict(list)
        self._limits: dict = {}
        self._recent = deque(maxlen=20)
        self._recommendations = dict.fromkeys(Currency)
        self.problem: str | None = None
        self.holds_need_recovery = False

    async def rebuild(self):
        if self.config.mode is settings.Mode.OFF:
            return
        async with self._lock:
            await self._rebuild()

    async def _rebuild(self, *, only_if_needed=False):
        await self._retry_finishes()
        now = self.clock()
        day = self.day_start(now)
        if only_if_needed and self.day == day and not self._finish_rebuild_pending:
            return
        rows = await store.history(now, pool=self.pool)
        limits = await store.limits(now=now, pool=self.pool)
        spent, reserved, samples = defaultdict(float), defaultdict(float), defaultdict(list)
        records, scopes, recent, daily = {}, {}, deque(maxlen=20), defaultdict(lambda: defaultdict(float))
        persisted_tokens = set()
        coverage: dict[tuple, ScopeCoverage] = {}
        for row in rows:
            metadata = row['metadata']
            # /new and /profile are code receipts, not model runs or estimate samples.
            if 'session_reset' in metadata or 'session_profile' in metadata:
                continue
            kind = row.get('run_kind')
            if kind not in RunKind._value2member_map_:
                continue
            kind, currency = RunKind(kind), Currency(row['currency'])
            chain = self.scopes(kind, row.get('task_id'), row.get('schedule_id'), currency, limits=limits)
            cost = float(row['cost_usd']) if row.get('cost_usd') is not None else 0.
            if row['status'] != 'running' and cost > 0 and row['created_at'] >= now-timedelta(days=30):
                samples[kind, currency].append(cost)
            if row['created_at'] >= now-timedelta(days=30):
                daily[currency][self.day_start(row['created_at'])] += cost
            if observation := metadata.get('cost_guard'):
                recent.append(observation)
            raw = metadata.get('reservation') if row['status'] == 'running' else None
            if row['status'] != 'running':
                persisted_token = metadata.get('reservation_token')
                if not persisted_token and isinstance(metadata.get('reservation'), dict):
                    persisted_token = metadata['reservation'].get('token')
                if persisted_token:
                    persisted_tokens.add(persisted_token)
            reservation = None
            if raw:
                schedule_scope = next((s for s in chain if s.scope is BudgetScope.SCHEDULE_DAY), None)
                # Keep admitted scopes and refresh their limits from today's settings, never from the old cap
                # stored alongside the reservation.
                chain = tuple(Scope(BudgetScope(s['scope']), s['scope_ref'], self._limit(
                    BudgetScope(s['scope']), s['scope_ref'], Currency(raw['currency']), limits)) for s in raw['scopes'])
                # Older interactive dispatches reserved only task/global; recover their schedule accounting too.
                if schedule_scope is not None and not any(s.key == schedule_scope.key for s in chain):
                    chain = (*chain, Scope(schedule_scope.scope, schedule_scope.scope_ref,
                        self._limit(schedule_scope.scope, schedule_scope.scope_ref, Currency(raw['currency']), limits)))
                reservation = Reservation(float(raw['usd']), Currency(raw['currency']), chain,
                                          metadata.get('cost_guard', {}), row['created_at'], record_id=row['id'],
                                          schedule_id=row.get('schedule_id'))
                records[row['id']] = reservation
                if raw.get('token'):
                    persisted_tokens.add(raw.get('token'))
            for scope in chain:
                key = (*scope.key, currency)
                scopes[key] = scope
                if reservation:
                    reserved[key] += reservation.usd
                elif scope.scope is BudgetScope.TASK or row['created_at'] >= day:
                    if row['status'] != 'running' and row.get('cost_usd') is None:
                        record_coverage, gap_models = classify_unpriced_row(
                            row, subscription=currency is Currency.EQUIVALENT)
                        scope_coverage = coverage.setdefault(key, ScopeCoverage())
                        scope_coverage.add(record_coverage, gap_models=gap_models)
                        # Estimated dollars are the best read-side bill and count toward the scope's cap.
                        if record_coverage.status is CostStatus.ESTIMATED:
                            spent[key] += record_coverage.estimated_usd
                    else:
                        spent[key] += cost
        # Admissions whose record already persisted transfer ownership to the database row.
        for token in persisted_tokens:
            self._pending.pop(token, None)
        # Admissions that have not finished opening their record are absent from the snapshot query.
        for reservation in self._pending.values():
            for scope in reservation.scopes:
                key = (*scope.key, reservation.currency)
                scopes[key] = scope
                reserved[key] += reservation.usd
        # Same-day accounting reads retain observations with no model record, including holds and denials.
        if self.day != day:
            self._recent = recent
        self.day, self._limits = day, limits
        self._spent, self._reserved, self._samples = spent, reserved, samples
        self._scopes, self._records = scopes, records
        self._coverage = coverage
        for key, scope in scopes.items():
            self._warn_unknown((scope,), key[2])
        # A week of observations precedes advice; recommendations are never applied as configuration.
        observed = [row['created_at'] for row in rows if row['metadata'].get('cost_guard')]
        if observed and min(observed) <= now-timedelta(days=7):
            days = [day-timedelta(days=i) for i in range(1, 31)]
            self._recommendations = {c: percentile([daily[c].get(d, 0.) for d in days])*1.5 for c in Currency}
        self.problem = None
        self._finish_rebuild_pending = False

    async def _retry_finishes(self):
        from ..db import llm_records

        loop = asyncio.get_running_loop()
        if loop.time() < self._finish_retry_after:
            return
        # Use the same fenced pool and running-only update as the original close.
        for record_id in tuple(islice(self._unfinished_writes, _FINISH_RETRY_BATCH)):
            fields = self._unfinished_writes.get(record_id)
            if fields is None:  # The bounded queue can evict a write while another is in flight.
                continue
            try:
                await llm_records.finish_record(record_id, **fields)
            except _FINISH_RETRY_INVALID:
                self._unfinished_writes.pop(record_id, None)
                logger.warning('dropping invalid terminal write for record %s', record_id, exc_info=True)
            except Exception as exc:
                now = loop.time()
                if now - self._finish_retry_logged_at >= _UNRESOLVED_LOG_SECONDS:
                    self._finish_retry_logged_at = now
                    logger.warning('could not reconcile terminal record %s (%d queued)',
                                   record_id, len(self._unfinished_writes), exc_info=True)
                else:
                    logger.debug('could not reconcile terminal record %s (%d queued)',
                                 record_id, len(self._unfinished_writes), exc_info=True)
                if isinstance(exc, _FINISH_RETRY_OUTAGES):
                    self._finish_retry_after = now + _FINISH_RETRY_DELAY
                    break
                # A record-specific failure is not an outage. Leave it queued, behind writes that were
                # already waiting, and do not touch it again on the next admission until the outage delay.
                # Otherwise one stuck head is retried forever and the healthy writes behind it never run.
                waiting = self._unfinished_writes.pop(record_id, None)
                if waiting is not None:
                    self._unfinished_writes[record_id] = waiting
                self._finish_retry_after = now + _FINISH_RETRY_DELAY
            else:
                self._unfinished_writes.pop(record_id, None)
                self._finish_rebuild_pending = True
                logger.info('reconciled terminal record %s', record_id)
                self._finish_retry_logged_at = float('-inf')
        if not self._unfinished_writes:
            self._finish_retry_logged_at = float('-inf')

    def _warn_unknown(self, scopes, currency):
        for scope in scopes:
            currencies = Currency if scope.scope is BudgetScope.SCHEDULE_DAY else (currency,)
            # The warning names genuine price gaps only; estimated and subscription runs do not block a cap.
            models = sorted({model for c in currencies
                             for model in self._coverage.get((*scope.key, c), ScopeCoverage()).unpriced_models})
            warning_key = (*scope.key, tuple(currencies))
            warning_state = (self.day, tuple(models))
            if (models and scope.limit_usd is not None
                    and self._unknown_warned.get(warning_key) != warning_state):
                self._unknown_warned[warning_key] = warning_state
                logger.warning('cost guard cannot verify %s %s spend cap: no price for model(s) %s',
                               scope.scope.value, scope.scope_ref, ', '.join(models))

    def _limit(self, scope, ref, currency, limits=None):
        limits = self._limits if limits is None else limits
        if scope is BudgetScope.TASK:
            return limits.get('tasks', {}).get(ref, {}).get('cap')
        if scope is BudgetScope.SCHEDULE_DAY:
            cap = limits.get('schedules', {}).get(ref, {})
            split = self.config.mode is settings.Mode.ENFORCE and self.schedule_cap_mode(ref, limits) is ScheduleCapMode.SPLIT
            return cap.get('equivalent_usd' if split and currency is Currency.EQUIVALENT else 'usd')
        if scope is BudgetScope.ROLE_DAY:
            role = self.config.roles.get(ref)
            return getattr(role, 'daily_usd' if currency is Currency.PROVIDER else 'daily_equivalent_usd', None)
        return self.config.daily_usd if currency is Currency.PROVIDER else self.config.daily_equivalent_usd

    def schedule_cap_mode(self, ref, limits=None):
        limits = self._limits if limits is None else limits
        cap = limits.get('schedules', {}).get(ref, {})
        return ScheduleCapMode.SPLIT if cap.get('equivalent_usd') is not None else ScheduleCapMode.MIXED

    def scopes(self, kind, task_id, schedule_id, currency, *, limits=None, role: RunKind | None = None):
        limits = self._limits if limits is None else limits
        chain = []
        if task_id and kind is not RunKind.MANAGER:
            # Background calls inherit a task's schedule, not its interactive task cap (RFC §6.1).
            if kind not in BACKGROUND:
                chain.append((BudgetScope.TASK, task_id))
            schedule_id = schedule_id or limits.get('tasks', {}).get(task_id, {}).get('schedule_id')
        if schedule_id:
            chain.append((BudgetScope.SCHEDULE_DAY, schedule_id))
        if kind in BACKGROUND or role in BACKGROUND:
            chain.append((BudgetScope.ROLE_DAY, (role or kind).value))
        chain.append((BudgetScope.GLOBAL_DAY, 'global'))
        return tuple(Scope(scope, ref, self._limit(scope, ref, currency, limits)) for scope, ref in chain)

    def estimate(self, kind, currency, cap):
        if cap is not None:
            return float(cap), EstimateSource.RUN_CAP
        floor = .05 if kind in SMALL else .5
        samples = self._samples[kind, currency]
        if not samples:
            return floor, EstimateSource.FLOOR_NO_SAMPLES
        p95 = percentile(samples)
        return (p95, EstimateSource.P95) if p95 >= floor else (floor, EstimateSource.FLOOR)

    async def admit(self, run_kind, scopes, currency, estimate, *, estimate_source=EstimateSource.RUN_CAP,
                    reserve=True, schedule_id=None):
        if self.config.mode is settings.Mode.OFF:
            return Admission()
        async with self._lock:
            # Enforce reads persisted spend/reservations from other servers before deciding.
            if self.config.mode is settings.Mode.ENFORCE or self.day != self.day_start(self.clock()):
                await self._rebuild()
            return self._admit(run_kind, scopes, currency, estimate, estimate_source, reserve, schedule_id)

    def _admit(self, kind, scopes, currency, estimate, source, reserve, schedule_id, *, record=True, accounting_scopes=None):
        if not math.isfinite(estimate) or estimate < 0:
            raise ValueError('reservation estimate must be finite and nonnegative')
        action, hit = None, None
        self._warn_unknown(scopes, currency)
        alerts = []
        hit_used = 0.
        accounting_scopes = scopes if accounting_scopes is None else accounting_scopes
        for scope in accounting_scopes:
            self._scopes[*scope.key, currency] = scope
        for scope in scopes:
            key = (*scope.key, currency)
            used = self._spent[key]+self._reserved[key]
            if (scope.scope is BudgetScope.SCHEDULE_DAY
                    and (self.config.mode is not settings.Mode.ENFORCE
                         or self.schedule_cap_mode(scope.scope_ref) is ScheduleCapMode.MIXED)):
                used = sum(self._spent[*scope.key, c]+self._reserved[*scope.key, c] for c in Currency)
            if (self.config.mode is settings.Mode.ENFORCE and scope.limit_usd is not None
                    and (used+estimate >= .8*scope.limit_usd
                         or math.isclose(used+estimate, .8*scope.limit_usd, rel_tol=1e-12, abs_tol=1e-12))):
                alerts.append(cost_alerts.Alert(cost_alerts.AlertKind.NEAR_LIMIT, scope, currency, self.day,
                                               used+estimate, kind, schedule_id))
            if hit is None and scope.limit_usd is not None and used+estimate > scope.limit_usd:
                hit, hit_used = scope, used
                action = (LimitAction.SKIP if kind is RunKind.SCHEDULE else
                          LimitAction.STOP_ROLE if kind in BACKGROUND else LimitAction.ASK)
        would = Decision.ADMIT if hit is None else Decision.ASK if action is LimitAction.ASK else Decision.DENY
        observation = {'at': self.clock().isoformat(), 'run_kind': kind.value, 'currency': currency.value,
                       'estimate_usd': estimate, 'estimate_source': source.value, 'decision': would.value,
                       'scope': hit.scope.value if hit else None, 'scope_ref': hit.scope_ref if hit else None,
                       'action': action.value if action else None}
        if record:
            self._recent.append(observation)
            logger.info('cost_guard.observe %s', observation)
        reservation = None
        enforcing = (self.config.mode is settings.Mode.ENFORCE and hit is not None and (
            (kind in INTERACTIVE and hit.scope in (BudgetScope.TASK, BudgetScope.GLOBAL_DAY))
            or (kind in BACKGROUND and hit.scope in (BudgetScope.SCHEDULE_DAY, BudgetScope.ROLE_DAY, BudgetScope.GLOBAL_DAY))
            or (kind is RunKind.SCHEDULE and hit.scope in (BudgetScope.SCHEDULE_DAY, BudgetScope.ROLE_DAY, BudgetScope.GLOBAL_DAY))))
        if enforcing:
            alerts.append(cost_alerts.Alert(cost_alerts.AlertKind.LIMIT, hit, currency, self.day,
                                           hit_used, kind, schedule_id))
        if reserve and not enforcing:
            reservation = Reservation(estimate, currency, tuple(accounting_scopes), observation, self.clock(), schedule_id=schedule_id)
            self._pending[reservation.token] = reservation
            for scope in accounting_scopes:
                self._reserved[*scope.key, currency] += estimate
        return Admission(would if enforcing else Decision.ADMIT, would, reservation, hit, currency,
                         hit_used, estimate, action=action, alerts=tuple(alerts))

    def _apply_hold(self, kind, admission, hold, provider_id, *, operator=False, record=True):
        """Spend refusals win; rejected/quota windows hold all runs, high utilization only background work."""
        if hold is None:
            return admission
        observation = (admission.reservation.observation if admission.reservation is not None else
                       self._recent[-1] if record else {})
        from .usage_windows import HoldReason

        enforced = (self.config.mode is settings.Mode.ENFORCE and admission.decision is Decision.ADMIT
                    and (hold.reason is not HoldReason.HIGH_UTILIZATION
                         or (not operator and (kind in BACKGROUND or kind is RunKind.SCHEDULE))))
        observation['would_hold_until'] = hold.until.isoformat()
        observation['would_hold_reason'] = hold.reason.value
        observation['note'] = ('hold until ' if enforced else 'would hold until ') + hold.until.isoformat()
        if not enforced:
            return replace(admission, until=hold.until, reason=hold.reason.value, provider_id=provider_id,
                           reset_known=hold.reset_known, window=hold.window)
        observation['decision'] = Decision.HOLD.value
        if admission.reservation is not None:
            self.abandon(admission.reservation)
        return replace(admission, decision=Decision.HOLD, reservation=None, until=hold.until,
                       reason=hold.reason.value, provider_id=provider_id, reset_known=hold.reset_known,
                       window=hold.window)

    async def _usage_hold(self, launch, now, *, background=True):
        provider = getattr(getattr(launch, 'profile', None), 'provider', None)
        provider_id = getattr(provider, 'id', None)
        if not isinstance(provider_id, str) or not provider_id:
            return None, None
        from . import usage_windows

        try:
            hold = await usage_windows.hold_for(provider_id, background=background, now=now, pool=self.pool)
        except Exception:
            logger.exception('usage window lookup failed')
            return None, provider_id
        return hold, provider_id

    def bind(self, reservation, record_id):
        self._pending.pop(reservation.token, None)
        reservation.record_id = record_id
        self._records[record_id] = reservation

    def abandon(self, reservation):
        if self._pending.pop(reservation.token, None) is not None:
            self._release(reservation)

    def _release(self, reservation):
        for scope in reservation.scopes:
            key = (*scope.key, reservation.currency)
            self._reserved[key] = max(0., self._reserved[key]-reservation.usd)

    def finish(self, record_id, cost_usd, *, model=None, unknown_models=(), usage=None, price=None,
               subscription=False):
        reservation = self._records.pop(record_id, None)
        if reservation is None:
            return
        self._release(reservation)
        for scope in reservation.scopes:
            if scope.scope is BudgetScope.TASK or reservation.created_at >= self.day:
                key = (*scope.key, reservation.currency)
                if cost_status(cost_usd) is CostStatus.KNOWN:
                    self._spent[key] += float(cost_usd)
                    continue
                coverage = self._coverage.setdefault(key, ScopeCoverage())
                record_coverage, gap_models = self._classify_settlement(
                    usage, price, model, unknown_models, reservation, subscription)
                coverage.add(record_coverage, gap_models=gap_models)
                if record_coverage.status is CostStatus.ESTIMATED:
                    self._spent[key] += record_coverage.estimated_usd
        self._warn_unknown(reservation.scopes, reservation.currency)

    def _classify_settlement(self, usage, price, model, unknown_models, reservation, subscription):
        """Typing for a run that settles without a cost. Both paths classify through ``classify_unpriced_row``
        on the same rule: a settlement without token evidence settles as all-None token counts."""
        named_model = model or reservation.model
        row = {"model": named_model,
               **{name: (None if usage is None else getattr(usage, name)) for name in _TOKEN_COLUMNS},
               "metadata": {"unknown_price_models": tuple(unknown_models)}}
        return classify_unpriced_row(row, subscription=subscription, price_override=price)

    def _typed_problem_parts(self):
        gap_models = defaultdict(int)
        estimated_runs = costless_runs = subscription_runs = 0
        for coverage in self._coverage.values():
            for model, runs in coverage.unpriced_models.items():
                gap_models[model] += runs
            estimated_runs += coverage.estimated_runs
            costless_runs += coverage.costless_runs
            subscription_runs += coverage.subscription_unpriced_runs
        parts = []
        if gap_models:
            detail = '、'.join(f'{model}（{runs} 次）' for model, runs in sorted(gap_models.items()))
            parts.append(f'缺少价格：{detail}：请在该供应商的模型目录中设置价格')
        no_cost_runs = estimated_runs + costless_runs
        if no_cost_runs:
            parts.append(f'{no_cost_runs} 次中断或失败的运行未上报费用；其中 {estimated_runs} 次已按 token 估算')
        if subscription_runs:
            parts.append(f'{subscription_runs} 次订阅运行不计入美元金额')
        return parts

    def snapshot(self):
        price_problem = '；'.join(self._typed_problem_parts()) or None
        return {'counters': [{**scope.view(), 'currency': currency.value,
                               'spent_usd': self._spent[key], 'reserved_usd': self._reserved[key],
                               'cost_status': coverage.status.value,
                               'unknown_models': sorted(coverage.unpriced_models),
                               'unpriced_models': dict(sorted(coverage.unpriced_models.items())),
                               'estimated_runs': coverage.estimated_runs,
                               'subscription_unpriced_runs': coverage.subscription_unpriced_runs,
                               'costless_runs': coverage.costless_runs}
                              for key, scope in self._scopes.items() for currency in [key[2]]
                              for coverage in [self._coverage.get(key, ScopeCoverage())]],
                'recent': list(reversed(self._recent)),
                'pending_terminal_writes': len(self._unfinished_writes),
                'recommended_daily_usd': self._recommendations[Currency.PROVIDER],
                'recommended_daily_equivalent_usd': self._recommendations[Currency.EQUIVALENT],
                'problem': '; '.join(p for p in (self.problem, price_problem) if p) or None}


_guard: Guard | None = None


def current() -> Guard:
    global _guard
    if _guard is None:
        _guard = Guard(settings.cached())
    return _guard


async def initialize(*, day_start, pool=None):
    global _guard
    from . import cost_holds

    await settings.load(pool=pool)
    _guard = Guard(settings.cached(), day_start=day_start, pool=pool)
    await cost_holds.initialize(pool=pool)
    await _refresh_loaded(_guard)


async def refresh():
    guard = current()
    await settings.load(pool=guard.pool)
    await _refresh_loaded(guard)


async def _refresh_loaded(guard: Guard):
    guard.config = settings.cached()
    if guard.config.mode is settings.Mode.OFF:
        # Disabling clears guard state, never any stored record.
        replacement = Guard(guard.config, day_start=guard.day_start, clock=guard.clock, pool=guard.pool)
        replacement.holds_need_recovery = guard.holds_need_recovery
        global _guard
        _guard = replacement
        return
    try:
        await guard.rebuild()
    except Exception:
        guard.problem = 'Cost accounting could not be refreshed; existing execution and review boundaries remain active.'
        logger.exception('cost guard accounting refresh failed')
        await _flush_problem(guard)


async def admit(run_kind: RunKind, scopes: tuple[Scope, ...], currency: Currency, estimate: float) -> Admission:
    """The common admission policy; off uses only cached configuration and performs no I/O."""
    return await current().admit(run_kind, scopes, currency, estimate)


def _problem_alerts(guard, alerts=()):
    if guard.config.mode is settings.Mode.ENFORCE and guard.problem:
        return (*alerts, cost_alerts.Alert(cost_alerts.AlertKind.GUARD_ERROR,
                Scope(BudgetScope.GLOBAL_DAY, 'global'), None, guard.day_start(guard.clock())))
    return alerts


async def _flush_problem(guard, alerts=()):
    if guard.config.mode is settings.Mode.ENFORCE:
        await cost_alerts.flush(_problem_alerts(guard, alerts))


def _rollback_queued(guard: Guard, reservation: Reservation | None, queued_key: tuple | None = None) -> None:
    if reservation is None:
        return
    guard.abandon(reservation)
    if queued_key is not None:
        queue = guard._queued.get(queued_key)
        if queue is not None:
            try:
                queue.remove(reservation)
            except ValueError:
                pass
            if not queue:
                guard._queued.pop(queued_key, None)


async def before_run(*, launch, run_kind, task_id=None, schedule_id=None, step_id=None):
    guard = current()
    if guard.config.mode is settings.Mode.OFF:
        return None
    kind = RunKind(run_kind) if run_kind in RunKind._value2member_map_ else None
    if kind is None or launch is None:
        return None
    reserved: Reservation | None = None
    try:
        # Window and failure reads stay outside the admission lock.
        hold, provider_id = await guard._usage_hold(launch, guard.clock(), background=kind in BACKGROUND)
        async with guard._lock:
            if guard.config.mode is settings.Mode.ENFORCE or guard.day != guard.day_start(guard.clock()):
                await guard._rebuild()
            if task_id or schedule_id:
                context = await store.context(task_id, schedule_id, pool=guard.pool)
                for group in ('tasks', 'schedules'):
                    guard._limits.setdefault(group, {}).update(context[group])
            currency = currency_of(launch)
            # Queued dispatches already reserved before the bus can start their runtime.
            queue = guard._queued.get((task_id, kind, step_id))
            queued = None
            while queue:
                reservation = queue.popleft()
                if reservation.token in guard._pending:
                    estimate, _ = guard.estimate(kind, currency, launch.max_budget_usd)
                    if (reservation.currency is currency and reservation.usd == estimate
                            and reservation.profile_id == getattr(launch.profile, 'id', None)):
                        queued = reservation
                        reserved = queued
                        break
                    guard.abandon(reservation)
            operator_override = False
            if kind is RunKind.MANAGER and guard.config.mode is settings.Mode.ENFORCE:
                from . import cost_manager

                operator_override = await cost_manager.admit(guard, launch)
            cap = launch.max_budget_usd
            if kind is RunKind.MANAGER:
                from .session_budget import turn_budget_usd

                turn_cap = await turn_budget_usd(pool=guard.pool)
                cap = min(cap, turn_cap) if cap is not None and turn_cap is not None else turn_cap or cap
            estimate, source = guard.estimate(kind, currency, cap)
            scopes = guard.scopes(kind, task_id, schedule_id, currency)
            accounting_scopes = scopes
            if guard.config.mode is settings.Mode.ENFORCE and kind in INTERACTIVE:
                scopes = tuple(s for s in scopes if s.scope in (BudgetScope.TASK, BudgetScope.GLOBAL_DAY))
            result = (Admission(reservation=queued) if queued is not None else
                      guard._admit(kind, scopes, currency, estimate, source, True, schedule_id,
                                   accounting_scopes=accounting_scopes))
            reserved = result.reservation
            if result.decision is not Decision.ADMIT and operator_override:
                # An operator's own conversation remains available, with its real reservation.
                reservation = Reservation(estimate, currency, scopes, guard._recent[-1], guard.clock())
                guard._pending[reservation.token] = reservation
                for scope in scopes:
                    guard._reserved[*scope.key, currency] += estimate
                reserved = reservation
                result = replace(result, decision=Decision.ADMIT, reservation=reservation,
                                 alerts=tuple(a for a in result.alerts if a.kind is not cost_alerts.AlertKind.LIMIT))
            if result.reservation is not None:
                result.reservation.model = getattr(launch, 'model', None)
            admission = guard._apply_hold(kind, result, hold, provider_id)
            reserved = admission.reservation
    except (Denied, Held):
        _rollback_queued(guard, reserved)
        raise
    except Exception:
        _rollback_queued(guard, reserved)
        guard.problem = 'Run accounting failed; inspect the server log.'
        logger.exception('cost guard admission failed for %s', kind.value)
        # Accounting errors leave classification active; only its verdict and persisted audit can allow a send.
        await _flush_problem(guard)
        return None
    except BaseException:
        _rollback_queued(guard, reserved)
        raise
    try:
        await _flush_problem(guard, admission.alerts)
        if admission.decision in (Decision.DENY, Decision.ASK):
            reply = None if kind in BACKGROUND else '今天的花费已到上限，后台任务已暂停。请由操作者提高上限后继续。'
            raise Denied(reply, admission=admission)
        if admission.decision is Decision.HOLD:
            from . import usage_windows

            await usage_windows.notify_hold(admission.provider_id, hold)
            raise Held(admission.until, admission.reason or '')
    except BaseException:
        _rollback_queued(guard, reserved)
        raise
    return admission.reservation


async def bind(reservation, record_id):
    if reservation is not None:
        guard = current()
        if guard.config.mode is settings.Mode.OFF:
            return
        async with guard._lock:
            guard.bind(reservation, record_id)


async def abandon(reservation):
    if reservation is not None:
        guard = current()
        if guard.config.mode is settings.Mode.OFF:
            return
        async with guard._lock:
            guard.abandon(reservation)


def defer_finish(record_id, fields):
    guard = current()
    if guard.config.mode is settings.Mode.ENFORCE:
        queue = guard._unfinished_writes
        if record_id not in queue and len(queue) >= _FINISH_RETRY_QUEUE_LIMIT:
            oldest = next(iter(queue))
            del queue[oldest]
            logger.warning('terminal write queue full; dropping record %s', oldest)
        # These are exactly the original finish_record keyword arguments.
        queue[record_id] = fields.copy()


async def finish(record_id, *, cost_usd=None, cost_source=None, model=None, unknown_models=(),
                 usage=None, price=None, subscription=False):
    guard = current()
    if guard.config.mode is settings.Mode.OFF:
        return
    async with guard._lock:
        guard.finish(record_id, cost_usd, model=model, unknown_models=unknown_models,
                     usage=usage, price=price, subscription=subscription)


async def _schedule_launch(schedule):
    from . import subscriptions
    from .agent_settings import AgentType, load_agent_settings, Launch

    role = AgentType.PROCESSOR if schedule['kind'] == 'subscription' else AgentType.PLANNER
    use_id = (subscriptions.subscription_use_id(schedule.get('subscription'))
              if role is AgentType.PROCESSOR else 'planner')
    settings = await load_agent_settings(role, schedule.get('project_id'), schedule_id=schedule['id'],
                                         use_id=use_id, wait=False)
    return Launch(settings, role=role, use_id=use_id), role


# Schedules whose account could not be resolved, and when that was last logged with its traceback.
_UNRESOLVED_LOG_SECONDS = 3600.0
_unresolved_logged: dict[str, float] = {}


async def schedule_provider(schedule):
    """The account a schedule firing's first turn (its Planner, or a subscription's processor) runs on, or None.
    Every scheduler pass asks; a schedule that cannot be resolved is logged with its traceback once an hour."""
    try:
        launch, _role = await _schedule_launch(schedule)
        provider_id = launch.profile.provider.id
    except Exception:
        schedule_id, now = schedule.get('id'), asyncio.get_running_loop().time()
        if now - _unresolved_logged.get(schedule_id, -_UNRESOLVED_LOG_SECONDS) >= _UNRESOLVED_LOG_SECONDS:
            _unresolved_logged[schedule_id] = now
            logger.exception('could not resolve the account of schedule %s (logged once an hour)', schedule_id)
        else:
            logger.debug('could not resolve the account of schedule %s', schedule_id, exc_info=True)
        return None
    _unresolved_logged.pop(schedule.get('id'), None)
    return provider_id if isinstance(provider_id, str) and provider_id else None


async def schedule_enforced_hold(schedule):
    """The enforced hold for a schedule firing, without recording an observation.

    ``None`` when the guard is not enforcing or the lookup failed. ``(None, provider)`` when nothing holds.
    Window and failure reads stay outside the admission lock.
    """
    guard = current()
    if guard.config.mode is not settings.Mode.ENFORCE:
        return None
    try:
        launch, _role = await _schedule_launch(schedule)
        return await guard._usage_hold(launch, guard.clock())
    except Exception:
        logger.exception('cost guard schedule hold lookup failed')
        return None


async def observe_schedule(schedule, *, operator=False, defer_alerts=False, record=True):
    guard = current()
    if guard.config.mode is settings.Mode.OFF:
        return
    try:
        launch, role = await _schedule_launch(schedule)
        # Window and failure reads stay outside the admission lock.
        hold, provider_id = await guard._usage_hold(launch, guard.clock())
        async with guard._lock:
            if guard.config.mode is settings.Mode.ENFORCE or guard.day != guard.day_start(guard.clock()):
                await guard._rebuild()
            # This is a trigger observation, not another reservation: the actual model turn reserves once.
            currency = currency_of(launch)
            estimate, source = guard.estimate(RunKind(role.value), currency, schedule.get('run_budget_usd'))
            guard._limits.setdefault('schedules', {})[schedule['id']] = {
                'usd': schedule.get('daily_budget_usd'),
                'equivalent_usd': schedule.get('daily_budget_equivalent_usd')}
            scopes = guard.scopes(RunKind.SCHEDULE, None, schedule['id'], currency,
                                  role=RunKind.PROCESSOR if schedule['kind'] == 'subscription' else None)
            admission = guard._admit(RunKind.SCHEDULE, scopes, currency, estimate, source, False, schedule['id'],
                                     record=record)
            admission = guard._apply_hold(RunKind.SCHEDULE, admission, hold, provider_id, operator=operator, record=record)
        if defer_alerts:
            return replace(admission, alerts=_problem_alerts(guard, admission.alerts))
        await _flush_problem(guard, admission.alerts)
        return admission
    except Exception:
        guard.problem = 'Schedule accounting failed; inspect the server log.'
        logger.exception('cost guard schedule observation failed')
        enforcing = guard.config.mode is settings.Mode.ENFORCE
        failure = (Admission(decision=Decision.DENY, would=Decision.DENY, problem=guard.problem,
                             reason=DenialReason.GUARD_ERROR, action=LimitAction.SKIP,
                             alerts=_problem_alerts(guard)) if enforcing else
                   Admission(problem=guard.problem, alerts=_problem_alerts(guard)))
        if not defer_alerts:
            await _flush_problem(guard)
        return failure if enforcing or defer_alerts else None


async def refresh_day():
    """Use the scheduler's existing tick for the daily sample/counter rebuild, even on an idle day."""
    guard = current()
    try:
        from . import cost_holds

        if guard.config.mode is settings.Mode.ENFORCE or cost_holds.needs_service():
            await cost_holds.expire(pool=guard.pool)
        if guard.config.mode is settings.Mode.OFF:
            return
        async with guard._lock:
            await guard._rebuild(only_if_needed=True)
        if guard.config.mode is settings.Mode.ENFORCE:
            await cost_alerts.rollover(guard.day)
        await _flush_problem(guard)
    except Exception:
        guard.problem = 'Daily accounting refresh failed; inspect the server log.'
        logger.exception('cost guard daily refresh failed')
        await _flush_problem(guard)


async def task_gate(task_id, run_kind, launch_estimate, *, reserve=False, step_id=None) -> Admission:
    """Check a task dispatch; only enforce performs I/O, and queued launches reserve atomically."""
    guard = current()
    if guard.config.mode is not settings.Mode.ENFORCE:
        return Admission()
    queued_reservation: Reservation | None = None
    queued_key: tuple | None = None
    try:
        kind = RunKind(run_kind)
        hold, provider_id = await guard._usage_hold(launch_estimate, guard.clock(), background=kind in BACKGROUND)
        async with guard._lock:
            if guard.config.mode is settings.Mode.ENFORCE or guard.day != guard.day_start(guard.clock()):
                await guard._rebuild()
            context = await store.context(task_id, None, pool=guard.pool)
            for group in ('tasks', 'schedules'):
                guard._limits.setdefault(group, {}).update(context[group])
            currency = currency_of(launch_estimate)
            kind = RunKind(run_kind)
            estimate, source = guard.estimate(kind, currency, launch_estimate.max_budget_usd)
            accounting_scopes = guard.scopes(kind, task_id, None, currency)
            scopes = tuple(s for s in accounting_scopes if s.scope in (BudgetScope.TASK, BudgetScope.GLOBAL_DAY))
            result = guard._admit(kind, scopes, currency, estimate, source, reserve, None,
                                  accounting_scopes=accounting_scopes)
            result = guard._apply_hold(kind, result, hold, provider_id)
            if result.reservation is not None:
                result.reservation.profile_id = getattr(launch_estimate.profile, 'id', None)
                result.reservation.dispatch_task_id = task_id
                result.reservation.dispatch_step_id = step_id
                queued_key = (task_id, kind, step_id)
                guard._queued[queued_key].append(result.reservation)
                queued_reservation = result.reservation
        try:
            await _flush_problem(guard, result.alerts)
        except BaseException:
            _rollback_queued(guard, queued_reservation, queued_key)
            queued_reservation = None
            raise
        return result
    except Exception:
        _rollback_queued(guard, queued_reservation, queued_key)
        guard.problem = 'Task admission failed; existing task limits remain active.'
        logger.exception('cost guard task admission failed for %s', task_id)
        await _flush_problem(guard)
        return Admission(problem=guard.problem)
    except BaseException:
        _rollback_queued(guard, queued_reservation, queued_key)
        raise


async def release_queued(task_id):
    guard = current()
    async with guard._lock:
        for reservation in list(guard._pending.values()):
            if reservation.dispatch_task_id == task_id:
                guard.abandon(reservation)
        for key in [k for k in guard._queued if k[0] == task_id]:
            guard._queued.pop(key, None)
