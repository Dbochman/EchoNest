import importlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class EndLoop(Exception):
    pass


@pytest.fixture
def fake_redis():
    try:
        import fakeredis
    except ImportError:
        pytest.skip("fakeredis not installed")
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def db(fake_redis, monkeypatch):
    monkeypatch.setenv("SKIP_SPOTIFY_PREFETCH", "1")
    from db import DB

    return DB(init_history_to_redis=False, redis_client=fake_redis)


def test_clear_now_playing_state_removes_all_player_keys(db, fake_redis):
    fake_redis.set(db._key("MISC|now-playing"), "1")
    fake_redis.set(db._key("MISC|current-done"), "done")
    fake_redis.set(db._key("MISC|started-on"), "started")
    fake_redis.set(db._key("MISC|now-playing-done"), "legacy")

    db._clear_now_playing_state()

    assert fake_redis.exists(db._key("MISC|now-playing")) == 0
    assert fake_redis.exists(db._key("MISC|current-done")) == 0
    assert fake_redis.exists(db._key("MISC|started-on")) == 0
    assert fake_redis.exists(db._key("MISC|now-playing-done")) == 0


def test_get_now_playing_stale_reference_clears_player_state(db, fake_redis):
    fake_redis.set(db._key("MISC|now-playing"), "1")
    fake_redis.set(db._key("MISC|current-done"), "done")
    fake_redis.set(db._key("MISC|started-on"), "started")

    assert db.get_now_playing() == {"paused": False}
    assert fake_redis.exists(db._key("MISC|now-playing")) == 0
    assert fake_redis.exists(db._key("MISC|current-done")) == 0
    assert fake_redis.exists(db._key("MISC|started-on")) == 0


def test_queue_size_with_purge_filters_stale_members(db, fake_redis):
    fake_redis.zadd(db._key("MISC|priority-queue"), {"1": 10, "2": 20})
    fake_redis.hset(db._key("QUEUE|2"), mapping={"trackid": "spotify:track:2"})

    assert db.queue_size(purge_stale=True) == 1
    assert fake_redis.zrange(db._key("MISC|priority-queue"), 0, -1) == ["2"]


def test_master_player_short_track_uses_explicit_cleanup(db, monkeypatch):
    monkeypatch.setattr(db, "get_now_playing", lambda: {})

    songs = iter([{"id": "1", "trackid": "spotify:track:abc", "duration": 4, "src": "spotify"}])

    def fake_pop_next():
        try:
            return next(songs)
        except StopIteration:
            raise EndLoop

    calls = []
    monkeypatch.setattr(db, "pop_next", fake_pop_next)
    monkeypatch.setattr(db, "_complete_song", lambda song: calls.append(("complete", song["id"])))
    monkeypatch.setattr(db, "_clear_now_playing_state", lambda: calls.append(("clear", None)))

    with pytest.raises(EndLoop):
        db.master_player()

    assert calls == [("complete", "1"), ("clear", None)]


@pytest.fixture
def timed_track(db, fake_redis, monkeypatch):
    db.nest_id = 'clock-test'
    clock = [1_800_000_000_000]
    monkeypatch.setattr(db, '_millis', lambda sample: clock[0])
    db.set_song_in_queue('1', dict(id='1', trackid='spotify:track:test', src='spotify',
                                   user='the@echonest.com', duration=6, duration_ms=6573))
    fake_redis.zadd(db._key('MISC|priority-queue'), {'1': 10})
    return clock


def test_position_freezes_and_resumes_at_exact_millisecond(db, timed_track):
    db.pop_next()
    timed_track[0] += 2345
    playing = db.get_now_playing()
    assert playing['pos'] == 2
    assert playing['pos_ms'] == 2345
    assert playing['duration_ms'] == 6573
    assert playing['server_ms'] == timed_track[0]
    db.pause('user')
    timed_track[0] += 100
    db.pause('user')
    timed_track[0] += 35017
    assert db.get_now_playing()['pos_ms'] == 2345
    db.unpause('user')
    db.unpause('user')
    timed_track[0] += 126
    assert db.get_now_playing()['pos_ms'] == 2471


def test_upgrade_preserves_legacy_pause_after_deadline_expired(db, fake_redis, timed_track):
    from datetime import datetime, timedelta
    from db import pickle_dump_b64

    db.pop_next()
    start = datetime.fromisoformat(fake_redis.get(db._key("MISC|started-on")))
    fake_redis.set(db._key("MISC|player-now"), pickle_dump_b64(start + timedelta(seconds=2)))
    fake_redis.set(db._key("MISC|paused"), 1)
    fake_redis.delete(db._key("MISC|current-done"))
    timed_track[0] += 90000
    db._upgrade_paused_clock()
    assert db.get_now_playing()["paused"]
    timed_track[0] += 12345
    db._upgrade_paused_clock()
    assert db.get_now_playing()["pos_ms"] == 2000
    db.unpause("user")
    timed_track[0] += 567
    assert db.get_now_playing()["pos_ms"] == 2567


def test_player_measures_elapsed_time_instead_of_counting_ticks(db, timed_track, monkeypatch):
    import db as db_module

    messages = []
    monkeypatch.setattr(db, '_msg', messages.append)
    monkeypatch.setattr(db, 'ensure_queue_depth', lambda: None)
    monkeypatch.setattr(db, '_peek_next_fill_song', lambda: None)
    monkeypatch.setattr(db, '_complete_song', lambda song: (_ for _ in ()).throw(EndLoop()))
    sleeps = []

    def delayed_sleep(seconds):
        sleeps.append(seconds)
        timed_track[0] += round(seconds * 1000) + (237 if len(sleeps) == 1 else 0)

    monkeypatch.setattr(db_module.time, 'sleep', delayed_sleep)
    with pytest.raises(EndLoop):
        db.master_player()
    positions = [message.split('|')[3:] for message in messages if message.startswith('pp|')]
    assert positions[1] == ['1', '1237', '1800000001237']
    assert len(positions) == 7
    assert sleeps[-1] == pytest.approx(0.336)
    assert timed_track[0] == 1_800_000_006_573


@pytest.mark.parametrize('marker,should_skip', [('track:1', True), ('track:2', False), ('1', True)])
def test_master_player_skips_only_the_requested_play(db, timed_track, monkeypatch, marker, should_skip):
    import db as db_module

    db.pop_next()
    db._r.set(db._key('MISC|force-jump'), marker)
    monkeypatch.setattr(db, 'ensure_queue_depth', lambda: None)
    monkeypatch.setattr(db, '_peek_next_fill_song', lambda: None)
    def advance(seconds):
        timed_track[0] += round(seconds * 1000)
    monkeypatch.setattr(db_module.time, 'sleep', advance)
    start = timed_track[0]
    def completed(song):
        raise EndLoop
    monkeypatch.setattr(db, '_complete_song', completed)
    with pytest.raises(EndLoop):
        db.master_player()
    assert (timed_track[0] == start) == should_skip


def test_master_player_stale_song_cleanup_runs_before_advancing(db, monkeypatch):
    monkeypatch.setattr(db, "get_now_playing", lambda: {"id": "1", "trackid": "spotify:track:abc", "src": "spotify"})

    calls = []
    monkeypatch.setattr(db, "_complete_song", lambda song: calls.append(("complete", song["id"])))
    monkeypatch.setattr(db, "_clear_now_playing_state", lambda: calls.append(("clear", None)))
    monkeypatch.setattr(db, "pop_next", lambda: (_ for _ in ()).throw(EndLoop()))

    with pytest.raises(EndLoop):
        db.master_player()

    assert calls == [("complete", "1"), ("clear", None)]


def test_master_player_bender_fill_failures_back_off(db, monkeypatch):
    from config import CONF
    import db as db_module

    monkeypatch.setattr(CONF, "USE_BENDER", True, raising=False)
    monkeypatch.setattr(CONF, "MAX_BENDER_MINUTES", 999, raising=False)
    monkeypatch.setattr(db, "get_now_playing", lambda: {})
    monkeypatch.setattr(db, "pop_next", lambda: {})
    monkeypatch.setattr(db, "bender_streak", lambda: 0)
    monkeypatch.setattr(db, "get_fill_song", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise EndLoop

    monkeypatch.setattr(db_module.time, "sleep", fake_sleep)

    with pytest.raises(EndLoop):
        db.master_player()

    assert sleeps == [2, 4, 6]


def test_nest_cleanup_loop_uses_effective_queue_size(monkeypatch):
    monkeypatch.setenv("SKIP_SPOTIFY_PREFETCH", "1")
    mp = importlib.import_module("master_player")

    calls = {"queue_size": [], "deleted": [], "queue_sizes": []}

    class FakeDB:
        def __init__(self, nest_id, init_history_to_redis=False, redis_client=None):
            self.nest_id = nest_id
            calls["queue_size"].append((nest_id, init_history_to_redis, redis_client))

        def queue_size(self, purge_stale=False):
            calls["queue_sizes"].append((self.nest_id, purge_stale))
            return 0

    class FakeManager:
        def __init__(self):
            self._r = object()

        def list_nests(self):
            return [
                ("nest1", {"is_main": False, "last_activity": "2026-03-10T00:00:00"}),
                ("main", {"is_main": True}),
            ]

        def delete_nest(self, nest_id):
            calls["deleted"].append(nest_id)

    monkeypatch.setattr(mp, "DB", FakeDB)
    monkeypatch.setattr(mp, "count_active_members", lambda redis_client, nest_id: 0)
    monkeypatch.setattr(mp, "should_delete_nest", lambda metadata, members, queue_size, now: queue_size == 0)
    monkeypatch.setattr(mp.time, "sleep", lambda seconds: (_ for _ in ()).throw(EndLoop()))

    with pytest.raises(EndLoop):
        mp.nest_cleanup_loop(nest_manager=FakeManager(), interval_seconds=60)

    assert calls["queue_sizes"] == [("nest1", True)]
    assert calls["deleted"] == ["nest1"]
