"""Independent LIVE API monitor — latency, gaps, corrections, CSV, status bands."""
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.live_api_monitor import (
    LiveApiMonitor, parse_broker_ts, empty_snapshot, THRESHOLDS,
)


def test_parse_broker_ts_epoch_and_iso():
    ms = 1_700_000_000_123
    dt = parse_broker_ts(ms)
    assert dt is not None and dt.tzinfo is not None
    assert abs(dt.timestamp() * 1000 - ms) < 2
    iso = parse_broker_ts('2026-10-01T12:00:00Z')
    assert iso == datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


def test_ws_latency_quotes_per_sec_and_status_bands():
    with tempfile.TemporaryDirectory() as d:
        mon = LiveApiMonitor(Path(d) / 'm.csv', client_id=7, epic='GOLD')
        recv = datetime(2026, 10, 1, 12, 0, 0, 150000, tzinfo=timezone.utc)
        broker = datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc)
        lat = mon.note_ws_quote(broker_ts=broker, received_utc=recv,
                                epic='GOLD', bid=2000.0, ask=2000.3)
        assert lat == pytest.approx(150.0, abs=0.1)
        for _ in range(12):
            mon.note_ws_quote(
                broker_ts=recv - timedelta(milliseconds=80),
                received_utc=recv, epic='GOLD')
        snap = mon.snapshot()
        assert snap['ok'] is True
        assert snap['independent'] is True
        assert snap['ws_latency_ms']['n'] >= 10
        assert snap['ws_latency_ms']['min'] is not None
        assert snap['ws_latency_ms']['avg'] is not None
        assert snap['ws_latency_ms']['max'] is not None
        assert snap['quotes_per_sec'] is not None
        assert snap['status']['ws_latency'] in ('green', 'yellow', 'red')
        assert snap['overall'] in ('green', 'yellow', 'red', 'unknown')


def test_rest_latency_recorded():
    with tempfile.TemporaryDirectory() as d:
        mon = LiveApiMonitor(Path(d) / 'm.csv', client_id=1)
        mon.note_rest(method='GET', path='/api/v1/markets/GOLD', duration_ms=220, status=200)
        mon.note_rest(method='GET', path='/api/v1/prices/GOLD', duration_ms=900, status=200)
        snap = mon.snapshot()
        assert snap['rest_ms']['n'] == 2
        assert snap['rest_ms']['min'] == pytest.approx(220)
        assert snap['rest_ms']['max'] == pytest.approx(900)
        assert snap['status']['rest'] in ('green', 'yellow')
        mon.flush()


def test_m1_publish_gaps_corrections_and_csv():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / 'hist.csv'
        mon = LiveApiMonitor(path, client_id=3, epic='GOLD')
        open_dt = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        recv = open_dt + timedelta(minutes=1, seconds=2)
        mon._clock = lambda: recv
        # Still open — no measurement.
        assert mon.note_m1_publish(
            bar_at='2026-10-01T12:00:00+00:00',
            received_utc=open_dt + timedelta(seconds=10),
            source='LIVE') is None
        # Bar open 12:00 → close expected 12:01 → latency 2s.
        mon.note_m1_publish(bar_at='2026-10-01T12:00:00+00:00', received_utc=recv,
                            source='LIVE')
        # Duplicate bar must not double-count.
        mon.note_m1_publish(bar_at='2026-10-01T12:00:00+00:00', received_utc=recv,
                            source='LIVE')
        assert mon.snapshot()['m1_publish_ms']['n'] == 1
        assert mon.snapshot()['m1_publish_ms']['avg'] == pytest.approx(2000.0)

        mon.note_gaps(missing_ats=[
            '2026-10-01T11:58:00+00:00', '2026-10-01T11:59:00+00:00'],
            received_utc=recv)
        mon.note_ohlc_correction(
            bar_at='2026-10-01T12:00:00+00:00',
            before={'open': 1.0, 'high': 1.2, 'low': 0.9, 'close': 1.1},
            after={'open': 1.0, 'high': 1.25, 'low': 0.9, 'close': 1.1},
            received_utc=recv)
        snap = mon.snapshot()
        assert snap['gaps_recent'] == 2
        assert snap['corrections_recent'] == 1
        assert snap['status_window_minutes'] == 60
        assert snap['status']['gaps'] in ('yellow', 'red')
        mon.flush()
        text = path.read_text(encoding='utf-8')
        assert 'utc_received' in text
        assert 'm1_publish' in text
        assert 'gap' in text
        assert 'ohlc_correction' in text
        assert 'high:1.2->1.25' in text


def test_observe_price_rows_detects_gap_and_correction():
    with tempfile.TemporaryDirectory() as d:
        mon = LiveApiMonitor(Path(d) / 'm.csv', client_id=2)
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        t0 = now - timedelta(minutes=5)
        t2 = now - timedelta(minutes=3)  # missing t0+1m

        def bar(dt, o=100.0, h=101.0, l=99.0, c=100.5):
            return {
                'snapshotTimeUTC': dt.strftime('%Y-%m-%dT%H:%M:%S'),
                'openPrice': {'bid': o - 0.05, 'ask': o + 0.05},
                'highPrice': {'bid': h - 0.05, 'ask': h + 0.05},
                'lowPrice': {'bid': l - 0.05, 'ask': l + 0.05},
                'closePrice': {'bid': c - 0.05, 'ask': c + 0.05},
            }

        prev = {'open': 100.0, 'high': 101.0, 'low': 99.0, 'close': 100.5}

        def lookup(at):
            # Only the first closed bar already stored with different high.
            if 'T' in str(at) and str(at).startswith(t0.strftime('%Y-%m-%dT%H:%M')):
                return {'open': 100.0, 'high': 100.8, 'low': 99.0, 'close': 100.5}
            return None

        mon.observe_price_rows(
            'GOLD',
            [bar(t0, h=101.0), bar(t2, h=102.0)],
            store_lookup=lookup,
            received_utc=now,
        )
        snap = mon.snapshot()
        assert snap['corrections_recent'] >= 1
        assert snap['gaps_recent'] >= 1
        mon.flush()  # sync CSV so tempdir cleanup is not racing a daemon write


def test_empty_snapshot_and_thresholds_present():
    empty = empty_snapshot(client_id=9)
    assert empty['ok'] is False
    assert empty['independent'] is True
    assert 'ws_latency' in empty['status']
    assert THRESHOLDS['ws_latency_ms']['green'] < THRESHOLDS['ws_latency_ms']['yellow']


def test_note_methods_never_raise_on_garbage():
    with tempfile.TemporaryDirectory() as d:
        mon = LiveApiMonitor(Path(d) / 'm.csv')
        mon.note_ws_quote(broker_ts='not-a-time', received_utc='also-bad')
        mon.note_rest(method=None, path=None, duration_ms=float('nan'))
        mon.note_m1_publish(bar_at=None)
        mon.note_ohlc_correction(bar_at='x', before={}, after={})
        mon.note_gaps(missing_ats=None)
        mon.observe_price_rows('X', None)
        assert mon.snapshot()['ok'] is True
