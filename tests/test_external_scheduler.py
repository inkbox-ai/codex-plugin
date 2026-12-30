"""External timing preserves native execution and saved recurrence decisions."""
from datetime import UTC, datetime

import pytest

from inkbox_codex.schedules import ScheduleStore


@pytest.fixture
def store(tmp_path):
    with ScheduleStore(tmp_path / 'schedules.sqlite3') as value:
        value.use_external_timer()
        yield value


def job(store, **changes):
    return store.create('Example', 'Check status', {'kind': 'interval', 'seconds': 60}, now=1000, **changes)


def acknowledge(store):
    registration, = store.registrations()
    store.acknowledge_registration(registration['job_id'], registration['revision'])
    return registration


def test_external_edit_is_atomic_and_replay_does_not_reset_due_time(store):
    saved = job(store)
    schedule = {'kind': 'interval', 'seconds': 120}
    receipt = store.update_external(saved['id'], saved['registration_revision'], 'edit-1', schedule, True, now=1020)
    assert store.get(saved['id'])['next_run'] == 1140
    with ScheduleStore(store.path) as restarted:
        assert restarted.update_external(saved['id'], saved['registration_revision'], 'edit-1', schedule, True, now=1030) == receipt
        assert restarted.get(saved['id'])['next_run'] == 1140
        with pytest.raises(ValueError, match='already used'):
            restarted.update_external(saved['id'], saved['registration_revision'], 'edit-1', schedule, False)
        with pytest.raises(ValueError, match='changed'):
            restarted.update_external(saved['id'], saved['registration_revision'], 'edit-2', schedule, False)


def test_external_edit_receipt_failure_rolls_back_job(store):
    saved = job(store)
    store.db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON external_updates BEGIN SELECT RAISE(ABORT, 'receipt failed'); END")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match='receipt failed'):
        store.update_external(saved['id'], saved['registration_revision'], 'edit-1', saved['schedule'], False, now=1020)
    assert store.get(saved['id']) == saved
    assert not store.db.in_transaction


def test_concurrent_external_edits_allow_only_one_revision(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    saved = job(store)
    gate = Barrier(2)
    def edit(command):
        with ScheduleStore(store.path) as writer:
            gate.wait(timeout=5)
            try:
                return writer.update_external(saved['id'], saved['registration_revision'], command, saved['schedule'], False, now=1020)
            except ValueError:
                return None
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(edit, ('edit-1', 'edit-2')))
    assert sum(value is not None for value in results) == 1
    assert not store.get(saved['id'])['enabled']


def test_local_ticks_never_execute_externally_owned_jobs(store):
    saved = job(store)
    assert store.claim(now=1060) is None
    assert store.runs(saved['id']) == []
    assert not store.registrations()[0]['registered']
    registration = acknowledge(store)
    receipt = store.accept_occurrence(saved['id'], registration['revision'], 'occurrence-1', 1060, now=1060)
    assert receipt['status'] == 'pending'
    assert store.accept_occurrence(saved['id'], registration['revision'], 'occurrence-1', 1060, now=1061)['id'] == receipt['id']
    assert store.accept_occurrence(saved['id'], registration['revision'], 'different-delivery-id', 1060, now=1061)['id'] == receipt['id']
    assert store.claim(now=1061)['id'] == receipt['id']
    assert store.claim(now=1062) is None


@pytest.mark.parametrize('delay', [600, 2400, 86400])
@pytest.mark.parametrize('catch_up', [False, True])
def test_external_backlog_advances_in_one_dispatch(store, delay, catch_up):
    saved = job(store, catch_up=catch_up)
    registration = acknowledge(store)
    now = 1060 + delay
    receipt = store.accept_occurrence(saved['id'], registration['revision'], 'backlog', 1060, now=now)
    assert store.get(saved['id'])['next_run'] > now
    claimed = store.claim(now=now)
    assert bool(claimed) == (catch_up or delay <= 900)
    if claimed:
        assert claimed['id'] == receipt['id']
        store.finish(claimed['id'], 'succeeded', now=now)
    assert store.claim(now=now) is None
    assert store.accept_occurrence(saved['id'], registration['revision'], 'backlog', 1060, now=now)['status'] in {'succeeded', 'missed'}


@pytest.mark.parametrize('schedule', [
    {'kind': 'interval', 'seconds': 600},
    {'kind': 'cron', 'expression': '*/10 * * * *', 'timezone': 'UTC'},
])
@pytest.mark.parametrize('catch_up', [False, True])
def test_delayed_refusal_skips_only_its_slot(store, monkeypatch, schedule, catch_up):
    monkeypatch.setenv('COMPUTERS_MODEL_ROUTES', '{}')
    store.use_external_timer()
    saved = store.create('Example', 'Check status', schedule, now=1200, catch_up=catch_up)
    revision = acknowledge(store)['revision']
    for now in (2405, 2406):
        assert store.accept_occurrence(saved['id'], revision, 'denied', 1800, now=now, skip=True) == {'status': 'missed'}
        assert store.get(saved['id'])['next_run'] == 2400
        assert store.claim(now=now) is None
    missed, = store.db.execute('SELECT status,source,first_due,last_due,count FROM runs')
    assert tuple(missed) == ('missed', 'paused', 1800, 1800, 1)
    advanced = acknowledge(store)
    receipt = store.accept_occurrence(saved['id'], advanced['revision'], 'allowed', 2400, now=2407)
    claimed = store.claim(now=2407, admitted={receipt['id']})
    assert claimed['id'] == receipt['id']
    assert claimed['first_due'] == claimed['last_due'] == 2400
    assert store.get(saved['id'])['next_run'] == 3000


def test_edit_pause_and_delete_invalidate_registration(store):
    saved = job(store)
    first = acknowledge(store)
    store.update(saved['id'], prompt='New instructions', now=1020)
    with pytest.raises(ValueError, match='changed'):
        store.acknowledge_registration(saved['id'], first['revision'])
    with pytest.raises(ValueError, match='changed'):
        store.accept_occurrence(saved['id'], first['revision'], 'old', 1060, now=1060)
    second = acknowledge(store)
    store.update(saved['id'], enabled=False, now=1030)
    assert not store.registrations()[0]['enabled']
    with pytest.raises(ValueError):
        store.accept_occurrence(saved['id'], second['revision'], 'paused', 1060, now=1060)
    store.delete(saved['id'])
    registration = acknowledge(store)
    assert registration['deleted'] and not registration['enabled']
    assert store.registrations()[0]['registered']


def test_restart_retains_external_ownership_and_pending_sync(store):
    saved = job(store)
    other = ScheduleStore(store.path)
    try:
        assert other.external_timer()
        assert other.registrations()[0]['job_id'] == saved['id']
        assert not other.registrations()[0]['registered']
        assert other.claim(now=1060) is None
    finally:
        other.close()


@pytest.mark.parametrize('catch_up,expected', [(False, 'missed'), (True, 'pending')])
def test_delayed_dispatch_uses_native_catchup_policy(store, catch_up, expected):
    saved = job(store, catch_up=catch_up)
    registration = acknowledge(store)
    receipt = store.accept_occurrence(saved['id'], registration['revision'], 'delayed', 1060, now=1961)
    assert receipt['status'] == expected
    assert store.accept_occurrence(saved['id'], registration['revision'], 'delayed', 1060, now=1962)['status'] == expected
    if catch_up:
        assert store.claim(now=1962)['id'] == receipt['id']
        assert store.claim(now=1963) is None


def test_future_or_unacknowledged_occurrence_never_executes(store):
    saved = job(store)
    with pytest.raises(ValueError):
        store.accept_occurrence(saved['id'], saved['registration_revision'], 'unregistered', 1060, now=1060)
    registration = acknowledge(store)
    with pytest.raises(ValueError):
        store.accept_occurrence(saved['id'], registration['revision'], 'early', 1060, now=1059)
    assert store.runs(saved['id']) == []


def test_global_pause_retires_acknowledged_schedule(store):
    saved = job(store)
    registration = acknowledge(store)
    store.set_enabled(False)
    assert not store.registrations()[0]['enabled']
    with pytest.raises(ValueError):
        store.accept_occurrence(saved['id'], registration['revision'], 'paused', 1060, now=1060)
    store.set_enabled(True)
    assert not store.registrations()[0]['registered']


def test_timezone_defaults_only_on_creation(store, monkeypatch):
    monkeypatch.setenv('TZ', 'America/New_York')
    now = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    saved = store.create('Morning', 'Check', {'kind': 'cron', 'expression': '0 9 * * *'}, now=now)
    assert saved['schedule']['timezone'] == 'America/New_York'
    monkeypatch.setenv('TZ', 'Asia/Tokyo')
    assert store.get(saved['id'])['schedule']['timezone'] == 'America/New_York'
    other = store.create('Morning 2', 'Check', {'kind': 'cron', 'expression': '0 9 * * *', 'timezone': 'UTC'}, now=now)
    assert other['schedule']['timezone'] == 'UTC'


def test_cancellation_before_delivery_survives_restart(store):
    saved = job(store)
    registration = acknowledge(store)
    receipt = store.cancel_occurrence(saved['id'], registration['revision'], 'cancel-before', 1060)
    assert receipt['status'] == 'cancelled'
    with ScheduleStore(store.path) as restarted:
        assert restarted.accept_occurrence(saved['id'], registration['revision'], 'cancel-before', 1060, now=1060)['status'] == 'cancelled'
        assert restarted.claim(now=1060) is None
        with pytest.raises(ValueError):
            restarted.accept_occurrence(saved['id'], registration['revision'], 'cancel-before', 1120, now=1120)


@pytest.mark.parametrize('scoped', [False, True])
def test_cancel_before_delivery_advances_only_the_matching_slot(store, monkeypatch, scoped):
    if scoped:
        monkeypatch.setenv('COMPUTERS_MODEL_ROUTES', '{}')
        store.use_external_timer()
    saved = job(store, catch_up=True)
    revision = acknowledge(store)['revision']
    for rev, due in [(revision + 1, 1060), (revision, 1120)]:
        store.cancel_occurrence(saved['id'], rev, f'stale-{due}', due)
        assert store.get(saved['id'])['next_run'] == 1060
    command = (saved['id'], revision, 'cancelled', 1060)
    store.cancel_occurrence(*command)
    store.cancel_occurrence(*command)
    assert store.accept_occurrence(*command, now=1120)['status'] == 'cancelled'
    assert store.get(saved['id'])['next_run'] == 1120
    assert [r['status'] for r in store.runs()] == ['missed']
    next_revision = acknowledge(store)['revision']
    result = store.accept_occurrence(saved['id'], next_revision, 'next', 1120, now=1120)
    assert result['status'] == 'pending'
    assert result['count'] == 1


def test_cancellation_of_accepted_pending_occurrence_prevents_execution(store):
    saved = job(store)
    registration = acknowledge(store)
    run = store.accept_occurrence(saved['id'], registration['revision'], 'cancel-pending', 1060, now=1060)
    assert store.cancel_occurrence(saved['id'], registration['revision'], 'cancel-pending', 1060)['status'] == 'cancelled'
    assert store.cancellation_requested(run['id'])
    assert store.claim(now=1061) is None
    assert store.accept_occurrence(saved['id'], registration['revision'], 'cancel-pending', 1060, now=1062)['status'] == 'cancelled'


def test_cancellation_keeps_started_execution_ambiguous_until_owner_stops_it(store):
    saved = job(store)
    registration = acknowledge(store)
    run = store.accept_occurrence(saved['id'], registration['revision'], 'cancel-started', 1060, now=1060)
    assert store.claim(now=1060)['id'] == run['id']
    assert store.cancel_occurrence(saved['id'], registration['revision'], 'cancel-started', 1060)['status'] == 'starting'
    assert store.cancellation_requested(run['id'])
    store.mark_running(run['id'], 'native-thread')
    store.finish(run['id'], 'uncertain', now=1061)
    assert store.cancel_occurrence(saved['id'], registration['revision'], 'cancel-started', 1060)['status'] == 'uncertain'


def test_cancellation_alias_stops_same_native_occurrence(store):
    saved = job(store)
    revision = acknowledge(store)['revision']
    run = store.accept_occurrence(saved['id'], revision, 'original', 1060, now=1060)
    assert store.claim(now=1060)['id'] == run['id']
    store.mark_running(run['id'], 'thread')
    assert store.cancel_occurrence(saved['id'], revision, 'alias', 1060)['status'] == 'running'
    assert store.cancellation_requested(run['id'])
    assert store.accept_occurrence(saved['id'], revision, 'original', 1060, now=1061)['id'] == run['id']


def test_timely_external_admission_survives_startup_latency(store):
    saved = job(store)
    registration = acknowledge(store)
    receipt = store.accept_occurrence(saved['id'], registration['revision'], 'cold-start', 1060,
                                     admitted_at=1061, now=1120)
    assert receipt['status'] == 'pending'
    assert store.claim(now=1121)['id'] == receipt['id']
    assert store.accept_occurrence(saved['id'], registration['revision'], 'cold-start', 1060,
                                   admitted_at=1061, now=1200)['id'] == receipt['id']


def test_genuinely_late_external_admission_still_misses(store):
    saved = job(store)
    registration = acknowledge(store)
    assert store.accept_occurrence(saved['id'], registration['revision'], 'late-admission', 1060,
                                   admitted_at=1100, now=1961)['status'] == 'missed'


def test_external_quarantine_never_replays_and_requires_stopped_process(store):
    saved = job(store)
    registration = acknowledge(store)
    receipt = store.accept_occurrence(saved['id'], registration['revision'], 'unknown', 1060, now=1060)
    claimed = store.claim(now=1061)
    assert claimed['id'] == receipt['id']
    store.record_host(claimed['id'], 999999, 'synthetic-start')
    store.finish(claimed['id'], 'uncertain', now=1062)
    with pytest.raises(ValueError, match='previous execution process'):
        store.quarantine_occurrence(saved['id'], registration['revision'], 'unknown', 1060)
    store.clear_host(claimed['id'])
    assert store.quarantine_occurrence(saved['id'], registration['revision'], 'unknown', 1060)['status'] == 'dismissed'
    assert store.accept_occurrence(saved['id'], registration['revision'], 'unknown', 1060, now=1100)['status'] == 'dismissed'
    assert store.claim(now=1101) is None


@pytest.mark.parametrize('delay,expected', [(899, 'pending'), (900, 'pending'), (901, 'missed')])
def test_external_startup_grace_is_fifteen_minutes(store, delay, expected):
    saved = job(store)
    registration = acknowledge(store)
    receipt = store.accept_occurrence(saved['id'], registration['revision'], 'grace', 1060,
                                      admitted_at=1061, now=1060 + delay)
    assert receipt['status'] == expected
    assert store.accept_occurrence(saved['id'], registration['revision'], 'grace', 1060,
                                   admitted_at=1061, now=5000)['status'] == expected


def test_one_shot_late_without_catchup_is_not_run_again(store):
    saved = store.create('Once', 'Check', {'kind': 'once', 'at': datetime.fromtimestamp(1060, UTC).isoformat()}, now=1000)
    registration = acknowledge(store)
    assert store.accept_occurrence(saved['id'], registration['revision'], 'once-late', 1060,
                                   admitted_at=1060, now=1961)['status'] == 'missed'
    assert store.claim(now=1962) is None
    assert store.get(saved['id'])['next_run'] is None


def test_admitted_catchup_can_start_after_next_recurrence(store):
    saved = job(store, catch_up=True)
    revision = acknowledge(store)['revision']
    accepted = store.accept_occurrence(saved['id'], revision, 'queued', 1060, now=1959)
    assert store.get(saved['id'])['next_run'] == 1960
    assert store.claim(now=5000)['id'] == accepted['id']
    assert store.claim(now=5001) is None


@pytest.mark.parametrize('delay,expected', [(900, 'starting'), (901, 'missed'), (3940, 'missed')])
def test_external_start_deadline_is_checked_when_claimed(store, delay, expected):
    saved = job(store, catch_up=False)
    revision = acknowledge(store)['revision']
    accepted = store.accept_occurrence(saved['id'], revision, 'queued', 1060, now=1959)
    claimed = store.claim(now=1060 + delay)
    assert bool(claimed) == (expected == 'starting')
    assert store.accept_occurrence(saved['id'], revision, 'queued', 1060, now=6000)['status'] == expected
    assert store._run(accepted['id'])['status'] == expected


def test_expired_external_work_does_not_expire_manual_work(store):
    saved = job(store, catch_up=False)
    run = store.enqueue(saved['id'], now=1060)
    assert store.claim(now=5000)['id'] == run['id']


def test_early_external_delivery_is_retryable_without_changing_registration(store):
    from inkbox_codex.schedules import OccurrenceRejected
    saved = job(store)
    registration = acknowledge(store)
    with pytest.raises(ValueError) as failure:
        store.accept_occurrence(saved['id'], registration['revision'], 'early', 1060, now=1058)
    assert not isinstance(failure.value, OccurrenceRejected)
    assert store.registrations() == [registration | {'registered': True}]
    accepted = store.accept_occurrence(saved['id'], registration['revision'], 'early', 1060, now=1060)
    assert store.claim(now=1060)['id'] == accepted['id']


def test_registration_batches_retire_acknowledged_history_and_keep_revisions(store):
    import json
    for _ in range(257):
        saved = job(store)
        store.delete(saved['id'])
    saved = job(store)
    seen = set()
    while batch := store.registrations(pending_only=True):
        assert len(batch) <= 128
        assert len(json.dumps({'schedules': batch}).encode()) < 65536
        for item in batch:
            assert item['job_id'] not in seen
            seen.add(item['job_id'])
            store.acknowledge_registration(item['job_id'], item['revision'])
    assert len(seen) == 258
    assert len(store.registrations()) == 258
    store.update(saved['id'], prompt='Changed', now=1020)
    pending, = store.registrations(pending_only=True)
    store.update(saved['id'], prompt='Changed again', now=1021)
    with pytest.raises(ValueError):
        store.acknowledge_registration(saved['id'], pending['revision'])
    assert len(store.registrations(pending_only=True)) == 1


def test_exact_occurrence_token_survives_precision_loss_restart_and_consecutive_runs(tmp_path):
    import json
    original = 1794215665.6857781
    rounded = 1794215665.685778
    assert original != rounded
    path = tmp_path / 'exact.sqlite3'
    with ScheduleStore(path) as store:
        store.use_external_timer()
        saved = store.create('Example', 'Read notes', {'kind': 'interval', 'seconds': 600}, now=original-600)
        store.db.execute('UPDATE jobs SET next_run=? WHERE id=?', (original,saved['id']))
        for index in range(2):
            registration, = store.registrations(pending_only=True)
            store.acknowledge_registration(saved['id'], registration['revision'])
            token = registration['next_due_token']
            assert isinstance(token, str)
            due = float(token)
            if index == 0:
                assert due == original
                with pytest.raises(ValueError, match='not due'):
                    store.accept_occurrence(saved['id'], registration['revision'], 'wrong', rounded, now=due+1)
            command = json.loads(json.dumps({'job_id':saved['id'],'revision':registration['revision'],
                'occurrence_id':f'exact-{index}','due':token}))
            receipt = store.accept_occurrence(**command, now=due+1)
            assert store.accept_occurrence(**command, now=due+2)['id'] == receipt['id']
            claimed = store.claim(now=due+1)
            assert claimed['id'] == receipt['id']
            store.finish(claimed['id'],'succeeded',now=due+2)
            assert store.get(saved['id'])['next_run'] == due+600
            with ScheduleStore(path) as restarted:
                assert restarted.accept_occurrence(**command,now=due+3)['id'] == receipt['id']
        assert len(store.runs(saved['id'])) == 2
