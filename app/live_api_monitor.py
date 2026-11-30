"""Independent LIVE API data-quality monitor.

Tracks WebSocket / REST / M1 candle freshness without touching neural cores,
Shadow, or open-position logic. Hot-path ``note_*`` methods are O(1) deque
appends and never block on disk — CSV rows buffer in memory and flush from a
daemon thread.
"""
from __future__ import annotations

import csv
import math
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

# Rolling windows kept in RAM (not neural state).
_WS_WINDOW = 240
_REST_WINDOW = 120
_M1_WINDOW = 90
_GAP_WINDOW = 120
_CORR_WINDOW = 120
_CSV_BUFFER = 256
_QUOTE_RATE_SECS = 10.0
_STATUS_WINDOW = timedelta(minutes=60)
_WS_CSV_EVERY = 8

# Quality bands — latency-like metrics: lower is better.
# quotes_per_sec is inverted (higher is better).
THRESHOLDS = {
    'ws_latency_ms': {'green': 200.0, 'yellow': 800.0},
    'rest_ms': {'green': 400.0, 'yellow': 1500.0},
    'quotes_per_sec': {'green': 1.0, 'yellow': 0.2},
    'm1_publish_ms': {'green': 5_000.0, 'yellow': 30_000.0},
    'gaps_recent': {'green': 0.0, 'yellow': 2.0},
    'corrections_recent': {'green': 0.0, 'yellow': 3.0},
}

CSV_FIELDS = (
    'utc_received', 'event', 'epic', 'broker_ts_utc', 'latency_ms',
    'rest_ms', 'method', 'path', 'status', 'quotes_per_sec',
    'bar_at', 'detail',
)


def _utc_now(clock=None) -> datetime:
    if callable(clock):
        try:
            dt = clock()
            if isinstance(dt, datetime):
                if dt.tzinfo is None:
                    return dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
        except Exception:
            pass
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def parse_broker_ts(value) -> Optional[datetime]:
    """Parse Capital.com / broker timestamps → aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        n = float(value)
        if not math.isfinite(n) or n <= 0:
            return None
        # Heuristic: ms vs seconds epoch.
        if n > 1e12:
            n /= 1000.0
        elif n > 1e11:
            n /= 1000.0
        try:
            return datetime.fromtimestamp(n, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if s.isdigit() or (s.replace('.', '', 1).isdigit() and s.count('.') <= 1):
        try:
            return parse_broker_ts(float(s))
        except ValueError:
            pass
    try:
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _status_lower_better(value: Optional[float], green: float, yellow: float) -> str:
    if value is None or not math.isfinite(float(value)):
        return 'unknown'
    v = float(value)
    if v <= green:
        return 'green'
    if v <= yellow:
        return 'yellow'
    return 'red'


def _status_higher_better(value: Optional[float], green: float, yellow: float) -> str:
    if value is None or not math.isfinite(float(value)):
        return 'unknown'
    v = float(value)
    if v >= green:
        return 'green'
    if v >= yellow:
        return 'yellow'
    return 'red'


def _agg(samples: list[float]) -> dict:
    if not samples:
        return {'min': None, 'avg': None, 'max': None, 'n': 0}
    return {
        'min': round(min(samples), 3),
        'avg': round(sum(samples) / len(samples), 3),
        'max': round(max(samples), 3),
        'n': len(samples),
    }


class LiveApiMonitor:
    """Per-client LIVE feed quality tracker (no neural coupling)."""

    def __init__(self, csv_path, *, client_id=None, epic=None):
        self.csv_path = Path(csv_path)
        self.client_id = client_id
        self.epic = epic
        self._lock = threading.Lock()
        self._ws_latencies = deque(maxlen=_WS_WINDOW)
        self._rest_latencies = deque(maxlen=_REST_WINDOW)
        self._m1_publish = deque(maxlen=_M1_WINDOW)
        self._quote_times = deque(maxlen=400)
        self._gaps = deque(maxlen=_GAP_WINDOW)
        self._corrections = deque(maxlen=_CORR_WINDOW)
        self._csv_buf: deque = deque()
        self._last_ws_at: Optional[datetime] = None
        self._last_rest_at: Optional[datetime] = None
        self._last_m1_at: Optional[str] = None
        self._seen_m1_bars: set[str] = set()
        self._seen_gap_keys: set[str] = set()
        self._seen_corr_keys: set[str] = set()
        self._ws_quote_count = 0
        self._ws_connected = False
        self._ws_error: Optional[str] = None
        self._flush_lock = threading.Lock()
        self._flushing = False
        self._flush_thread: Optional[threading.Thread] = None
        self._closed = False
        self._clock = None  # optional callable for tests: () -> aware UTC datetime
        try:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    # —— hot path (never raise, never sync I/O) ————————————————————————

    def set_epic(self, epic):
        if epic:
            self.epic = str(epic)

    def set_ws_connected(self, connected: bool, error: Optional[str] = None):
        with self._lock:
            self._ws_connected = bool(connected)
            if error is not None:
                self._ws_error = str(error)
            elif connected:
                self._ws_error = None

    def note_ws_quote(self, *, broker_ts=None, received_utc=None, epic=None,
                      bid=None, ask=None) -> Optional[float]:
        """Record one WS quote. Returns latency_ms or None.

        CSV keeps every ``_WS_CSV_EVERY``-th quote via total receive counter
        (``total_count % 8 == 0``), independent of deque maxlen.
        """
        try:
            recv = received_utc or _utc_now(self._clock)
            if not isinstance(recv, datetime):
                recv = _utc_now(self._clock)
            elif recv.tzinfo is None:
                recv = recv.replace(tzinfo=timezone.utc)
            broker_dt = parse_broker_ts(broker_ts)
            latency = None
            if broker_dt is not None:
                latency = (recv - broker_dt).total_seconds() * 1000.0
                # Clock skew / future stamps → clamp display noise.
                if latency < -5_000 or latency > 600_000:
                    latency = None
            mono = time.monotonic()
            with self._lock:
                if epic:
                    self.epic = str(epic)
                self._ws_connected = True
                self._last_ws_at = recv
                self._ws_quote_count += 1
                count = self._ws_quote_count
                self._quote_times.append(mono)
                if latency is not None and math.isfinite(latency):
                    self._ws_latencies.append(float(latency))
                qps = self._quotes_per_sec_unlocked(mono)
            if count % _WS_CSV_EVERY == 0:
                self._enqueue_csv({
                    'utc_received': _iso(recv),
                    'event': 'ws_quote',
                    'epic': epic or self.epic,
                    'broker_ts_utc': _iso(broker_dt),
                    'latency_ms': round(latency, 3) if latency is not None else '',
                    'rest_ms': '',
                    'method': '',
                    'path': '',
                    'status': '',
                    'quotes_per_sec': round(qps, 3) if qps is not None else '',
                    'bar_at': '',
                    'detail': f'bid={bid};ask={ask};n={count}' if bid is not None
                              else f'n={count}',
                })
            return latency
        except Exception:
            return None

    def note_rest(self, *, method, path, duration_ms, status=None,
                  received_utc=None, epic=None) -> None:
        try:
            recv = received_utc or _utc_now()
            ms = float(duration_ms)
            if not math.isfinite(ms) or ms < 0:
                return
            with self._lock:
                self._rest_latencies.append(ms)
                self._last_rest_at = recv if isinstance(recv, datetime) else _utc_now()
                if epic:
                    self.epic = str(epic)
            self._enqueue_csv({
                'utc_received': _iso(recv if isinstance(recv, datetime) else _utc_now()),
                'event': 'rest',
                'epic': epic or self.epic,
                'broker_ts_utc': '',
                'latency_ms': '',
                'rest_ms': round(ms, 3),
                'method': str(method or ''),
                'path': str(path or '')[:160],
                'status': '' if status is None else str(status),
                'quotes_per_sec': '',
                'bar_at': '',
                'detail': '',
            })
            self._schedule_flush()
        except Exception:
            return

    def note_m1_publish(self, *, bar_at, received_utc=None, epic=None,
                        source='LIVE') -> Optional[float]:
        """M1 close→receive delay. ``bar_at`` is candle open UTC.

        Still-open bars (recv before open+1m) are skipped and NOT marked measured.
        ``source='BOOTSTRAP'`` is logged to CSV but excluded from LIVE status avg.
        """
        try:
            recv = received_utc or _utc_now(self._clock)
            if not isinstance(recv, datetime):
                recv = _utc_now(self._clock)
            elif recv.tzinfo is None:
                recv = recv.replace(tzinfo=timezone.utc)
            open_dt = parse_broker_ts(bar_at)
            if open_dt is None:
                return None
            close_expected = open_dt + timedelta(minutes=1)
            # Candle still forming — zero measurements, do not mark seen.
            if recv < close_expected:
                return None
            latency = (recv - close_expected).total_seconds() * 1000.0
            if latency > 3_600_000:
                # Ignore ancient history pages.
                return None
            key = str(bar_at)
            src = str(source or 'LIVE').upper()
            with self._lock:
                if epic:
                    self.epic = str(epic)
                # One publish sample per closed bar — re-polls must not inflate avg.
                if key in self._seen_m1_bars:
                    self._last_m1_at = key
                    return None
                self._seen_m1_bars.add(key)
                if len(self._seen_m1_bars) > 500:
                    self._seen_m1_bars = set(list(self._seen_m1_bars)[-200:])
                # LIVE stream only feeds status aggregates.
                if src != 'BOOTSTRAP':
                    self._m1_publish.append({
                        'ms': float(latency),
                        'at': recv,
                        'bar_at': key,
                    })
                self._last_m1_at = key
            self._enqueue_csv({
                'utc_received': _iso(recv),
                'event': 'm1_publish',
                'epic': epic or self.epic,
                'broker_ts_utc': _iso(close_expected),
                'latency_ms': round(latency, 3),
                'rest_ms': '',
                'method': '',
                'path': '',
                'status': '',
                'quotes_per_sec': '',
                'bar_at': key,
                'detail': f'source={src}',
            })
            self._schedule_flush()
            return latency
        except Exception:
            return None

    def note_ohlc_correction(self, *, bar_at, before: dict, after: dict,
                             epic=None, received_utc=None) -> None:
        try:
            recv = received_utc or _utc_now()
            fields = []
            for k in ('open', 'high', 'low', 'close'):
                b, a = before.get(k), after.get(k)
                try:
                    bf, af = float(b), float(a)
                except (TypeError, ValueError):
                    continue
                if abs(bf - af) > 1e-12:
                    fields.append(f'{k}:{bf}->{af}')
            if not fields:
                return
            detail = ';'.join(fields)
            corr_key = f'{bar_at}|{detail}'
            if not isinstance(recv, datetime):
                recv = _utc_now(self._clock)
            elif recv.tzinfo is None:
                recv = recv.replace(tzinfo=timezone.utc)
            with self._lock:
                if epic:
                    self.epic = str(epic)
                if corr_key in self._seen_corr_keys:
                    return
                self._seen_corr_keys.add(corr_key)
                if len(self._seen_corr_keys) > 400:
                    self._seen_corr_keys = set(list(self._seen_corr_keys)[-150:])
                self._corrections.append({
                    'at': recv,
                    'at_iso': _iso(recv),
                    'bar_at': str(bar_at),
                    'detail': detail,
                })
            self._enqueue_csv({
                'utc_received': _iso(recv),
                'event': 'ohlc_correction',
                'epic': epic or self.epic,
                'broker_ts_utc': '',
                'latency_ms': '',
                'rest_ms': '',
                'method': '',
                'path': '',
                'status': '',
                'quotes_per_sec': '',
                'bar_at': str(bar_at),
                'detail': detail[:240],
            })
            self._schedule_flush()
        except Exception:
            return

    def note_gaps(self, *, missing_ats, epic=None, received_utc=None) -> None:
        try:
            if not missing_ats:
                return
            recv = received_utc or _utc_now(self._clock)
            if not isinstance(recv, datetime):
                recv = _utc_now(self._clock)
            elif recv.tzinfo is None:
                recv = recv.replace(tzinfo=timezone.utc)
            miss = [str(x) for x in missing_ats if x is not None][:40]
            if not miss:
                return
            gap_key = '|'.join(miss[:12])
            with self._lock:
                if epic:
                    self.epic = str(epic)
                if gap_key in self._seen_gap_keys:
                    return
                self._seen_gap_keys.add(gap_key)
                if len(self._seen_gap_keys) > 200:
                    self._seen_gap_keys = set(list(self._seen_gap_keys)[-80:])
                self._gaps.append({
                    'at': recv,
                    'at_iso': _iso(recv),
                    'count': len(miss),
                    'missing': miss[:12],
                })
            self._enqueue_csv({
                'utc_received': _iso(recv),
                'event': 'gap',
                'epic': epic or self.epic,
                'broker_ts_utc': '',
                'latency_ms': '',
                'rest_ms': '',
                'method': '',
                'path': '',
                'status': '',
                'quotes_per_sec': '',
                'bar_at': miss[0],
                'detail': f'count={len(miss)};missing={",".join(miss[:8])}',
            })
            self._schedule_flush()
        except Exception:
            return

    def observe_price_rows(self, epic, prices, *, store_lookup=None,
                           received_utc=None, source='LIVE') -> None:
        """Inspect a broker prices() payload for publish latency, corrections, gaps.

        ``store_lookup(at) -> dict|None`` returns prior OHLC for correction detect.
        Safe no-op on bad input — never raises into the robot poll loop.
        """
        try:
            recv = received_utc or _utc_now(self._clock)
            if not isinstance(recv, datetime):
                recv = _utc_now(self._clock)
            elif recv.tzinfo is None:
                recv = recv.replace(tzinfo=timezone.utc)
            rows = []
            for p in prices or []:
                at = p.get('snapshotTimeUTC') or p.get('snapshotTime') or p.get('at')
                open_dt = parse_broker_ts(at)
                if open_dt is None:
                    continue
                # Normalize to minute open string used by Store.
                bar_at = open_dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:00+00:00')
                def mid(name, row=p):
                    item = row.get(name) or {}
                    try:
                        b = float(item.get('bid')); a = float(item.get('ask'))
                    except (TypeError, ValueError):
                        return None
                    if not (math.isfinite(b) and math.isfinite(a) and a >= b and b > 0):
                        return None
                    return (a + b) / 2.0
                # Also accept already-normalized bars from tests / mirrors.
                if all(k in p for k in ('open', 'high', 'low', 'close')):
                    bar = {
                        'at': bar_at,
                        'open': p.get('open'), 'high': p.get('high'),
                        'low': p.get('low'), 'close': p.get('close'),
                    }
                else:
                    bar = {
                        'at': bar_at,
                        'open': mid('openPrice'), 'high': mid('highPrice'),
                        'low': mid('lowPrice'), 'close': mid('closePrice'),
                    }
                if any(bar.get(k) is None for k in ('open', 'high', 'low', 'close')):
                    continue
                rows.append((open_dt, bar))
                src = str(source or 'LIVE').upper()
                # LIVE stream: only closed bars within 15m. Bootstrap is separate.
                age_min = (recv - (open_dt + timedelta(minutes=1))).total_seconds() / 60.0
                if src == 'BOOTSTRAP':
                    if 0 <= age_min <= 15.0:
                        self.note_m1_publish(bar_at=bar_at, received_utc=recv,
                                            epic=epic, source='BOOTSTRAP')
                elif 0 <= age_min <= 15.0:
                    self.note_m1_publish(bar_at=bar_at, received_utc=recv,
                                        epic=epic, source='LIVE')
                if callable(store_lookup):
                    try:
                        prev = store_lookup(bar_at)
                    except Exception:
                        prev = None
                    if isinstance(prev, dict):
                        self.note_ohlc_correction(
                            bar_at=bar_at, before=prev, after=bar,
                            epic=epic, received_utc=recv)
            if len(rows) >= 2:
                rows.sort(key=lambda x: x[0])
                missing = []
                for i in range(1, len(rows)):
                    prev_dt, _ = rows[i - 1]
                    cur_dt, _ = rows[i]
                    gap_min = int(round((cur_dt - prev_dt).total_seconds() / 60.0))
                    if gap_min > 1:
                        for k in range(1, min(gap_min, 30)):
                            miss = prev_dt + timedelta(minutes=k)
                            missing.append(
                                miss.astimezone(timezone.utc).strftime(
                                    '%Y-%m-%dT%H:%M:00+00:00'))
                # Prefer gaps in the last hour only (bootstrap pages are noisy).
                recent = []
                for m in missing:
                    md = parse_broker_ts(m)
                    if md and (recv - md).total_seconds() <= 3600:
                        recent.append(m)
                if recent:
                    self.note_gaps(missing_ats=recent, epic=epic, received_utc=recv)
        except Exception:
            return

    # —— snapshot / CSV ————————————————————————————————————————————————

    def _quotes_per_sec_unlocked(self, now_mono: Optional[float] = None) -> Optional[float]:
        if not self._quote_times:
            return 0.0 if self._ws_connected else None
        now_m = now_mono if now_mono is not None else time.monotonic()
        cutoff = now_m - _QUOTE_RATE_SECS
        n = sum(1 for t in self._quote_times if t >= cutoff)
        return n / _QUOTE_RATE_SECS

    def snapshot(self) -> dict:
        """Admin-facing realtime card (60-minute sliding status window)."""
        now = _utc_now(self._clock)
        cutoff = now - _STATUS_WINDOW
        with self._lock:
            ws = list(self._ws_latencies)
            rest = list(self._rest_latencies)
            m1_raw = list(self._m1_publish)
            gaps = list(self._gaps)
            corrs = list(self._corrections)
            qps = self._quotes_per_sec_unlocked()
            last_ws = self._last_ws_at
            last_rest = self._last_rest_at
            last_m1 = self._last_m1_at
            connected = self._ws_connected
            ws_error = self._ws_error
            epic = self.epic
            quote_n = self._ws_quote_count
        # LIVE M1 samples (dict or legacy float).
        m1_ms = []
        for item in m1_raw:
            if isinstance(item, dict):
                at = item.get('at')
                if isinstance(at, datetime) and at < cutoff:
                    continue
                try:
                    m1_ms.append(float(item['ms']))
                except (KeyError, TypeError, ValueError):
                    continue
            else:
                try:
                    m1_ms.append(float(item))
                except (TypeError, ValueError):
                    continue
        gaps_win = [g for g in gaps
                    if isinstance(g.get('at'), datetime) and g['at'] >= cutoff]
        corrs_win = [c for c in corrs
                     if isinstance(c.get('at'), datetime) and c['at'] >= cutoff]
        ws_agg = _agg(ws)
        rest_agg = _agg(rest)
        m1_agg = _agg(m1_ms)
        gap_count = sum(int(g.get('count') or 0) for g in gaps_win)
        corr_count = len(corrs_win)
        statuses = {
            'ws_latency': _status_lower_better(
                ws_agg['avg'], **THRESHOLDS['ws_latency_ms']),
            'rest': _status_lower_better(
                rest_agg['avg'], **THRESHOLDS['rest_ms']),
            'quotes_per_sec': _status_higher_better(
                qps, **THRESHOLDS['quotes_per_sec']),
            'm1_publish': _status_lower_better(
                m1_agg['avg'], **THRESHOLDS['m1_publish_ms']),
            'gaps': _status_lower_better(
                float(gap_count), **THRESHOLDS['gaps_recent']),
            'corrections': _status_lower_better(
                float(corr_count), **THRESHOLDS['corrections_recent']),
        }
        if not connected and (qps is None or qps <= 0):
            statuses['quotes_per_sec'] = 'red'
            if statuses['ws_latency'] == 'unknown':
                statuses['ws_latency'] = 'red'
        rank = {'green': 0, 'yellow': 1, 'red': 2, 'unknown': 1}
        overall = 'green'
        for s in statuses.values():
            if rank.get(s, 1) > rank.get(overall, 0):
                overall = s

        def _pub(rows):
            out = []
            for r in reversed(rows[-8:]):
                item = dict(r)
                if isinstance(item.get('at'), datetime):
                    item['at'] = _iso(item['at'])
                out.append(item)
            return out

        return {
            'ok': True,
            'independent': True,
            'client_id': self.client_id,
            'epic': epic,
            'overall': overall,
            'ws_connected': connected,
            'ws_error': ws_error,
            'ws_quote_count': quote_n,
            'ws_latency_ms': ws_agg,
            'rest_ms': rest_agg,
            'quotes_per_sec': round(qps, 3) if qps is not None else None,
            'm1_publish_ms': m1_agg,
            'gaps_recent': gap_count,
            'gaps': _pub(gaps_win),
            'corrections_recent': corr_count,
            'corrections': _pub(corrs_win),
            'status_window_minutes': int(_STATUS_WINDOW.total_seconds() // 60),
            'last_ws_utc': _iso(last_ws),
            'last_rest_utc': _iso(last_rest),
            'last_m1_bar_at': last_m1,
            'csv_path': str(self.csv_path),
            'thresholds': THRESHOLDS,
            'status': statuses,
            'updated_utc': _iso(now),
        }

    def _enqueue_csv(self, row: dict, *, sample_every: int = 1) -> None:
        with self._lock:
            self._csv_buf.append(row)
            overflow = len(self._csv_buf) > _CSV_BUFFER
        if overflow:
            self._schedule_flush()

    def _schedule_flush(self) -> None:
        with self._flush_lock:
            if self._closed or self._flushing:
                return
            with self._lock:
                pending = bool(self._csv_buf)
            if not pending:
                return
            self._flushing = True
            t = threading.Thread(target=self._flush_csv_worker, name='live-api-csv',
                                 daemon=True)
            self._flush_thread = t
        t.start()

    def _drain_csv_rows(self) -> list:
        rows = []
        with self._lock:
            while self._csv_buf:
                rows.append(self._csv_buf.popleft())
        return rows

    def _write_csv_rows(self, rows: list) -> None:
        if not rows:
            return
        try:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            with self._lock:
                for row in reversed(rows):
                    self._csv_buf.appendleft(row)
            return
        new_file = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        try:
            with self.csv_path.open('a', newline='', encoding='utf-8') as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS,
                                        extrasaction='ignore')
                if new_file:
                    writer.writeheader()
                for row in rows:
                    writer.writerow({k: row.get(k, '') for k in CSV_FIELDS})
        except Exception:
            # Put rows back so a transient disk error does not drop them forever.
            with self._lock:
                for row in reversed(rows):
                    self._csv_buf.appendleft(row)

    def _flush_csv_worker(self) -> None:
        try:
            self._write_csv_rows(self._drain_csv_rows())
        finally:
            with self._flush_lock:
                self._flushing = False

    def flush(self) -> None:
        """Synchronous flush (tests / shutdown) — waits for any background writer."""
        # Join in-flight daemon so tempdir cleanup cannot race an open CSV.
        with self._flush_lock:
            t = self._flush_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        for _ in range(200):
            with self._flush_lock:
                busy = self._flushing
            if not busy:
                break
            time.sleep(0.01)
        with self._flush_lock:
            self._flushing = True
        try:
            self._write_csv_rows(self._drain_csv_rows())
        finally:
            with self._flush_lock:
                self._flushing = False
                self._flush_thread = None

    def close(self) -> None:
        """Drain CSV and stop scheduling background flushes (safe for tempdirs)."""
        with self._flush_lock:
            self._closed = True
        self.flush()


def empty_snapshot(*, client_id=None, reason='Monitor not started') -> dict:
    return {
        'ok': False,
        'independent': True,
        'client_id': client_id,
        'epic': None,
        'overall': 'unknown',
        'ws_connected': False,
        'ws_error': reason,
        'ws_latency_ms': {'min': None, 'avg': None, 'max': None, 'n': 0},
        'rest_ms': {'min': None, 'avg': None, 'max': None, 'n': 0},
        'quotes_per_sec': None,
        'm1_publish_ms': {'min': None, 'avg': None, 'max': None, 'n': 0},
        'gaps_recent': 0,
        'gaps': [],
        'corrections_recent': 0,
        'corrections': [],
        'last_ws_utc': None,
        'last_rest_utc': None,
        'last_m1_bar_at': None,
        'csv_path': None,
        'thresholds': THRESHOLDS,
        'status': {k: 'unknown' for k in (
            'ws_latency', 'rest', 'quotes_per_sec', 'm1_publish',
            'gaps', 'corrections')},
        'updated_utc': _iso(_utc_now()),
        'reason': reason,
    }
