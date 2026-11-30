"""Acceptance regressions for audit #318 + LIVE API monitor #319 refinements."""
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from app import forward_live
from app import model_readiness as mr
from app import mtf_momentum
from app.autonomy import AutoEvolution
from app.core import PERIOD_N
from app.engine import AdaptiveBrain, SingleTradeEngine, Store
from app.live_api_monitor import LiveApiMonitor
from tests.test_learning_integrity import new_brain


def _candles(n=750, *, start=None, trend=0.08, spread=0.15, base=2000.0):
    start = start or datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
    rows, px = [], float(base)
    for i in range(n):
        o, c = px, px + trend
        rows.append({
            'at': (start + timedelta(minutes=i)).isoformat(),
            'open': o, 'high': max(o, c) + 0.15, 'low': min(o, c) - 0.15,
            'close': c, 'spread': spread,
        })
        px = c
    return rows


# —— 1. period_x through LIVE + historical paths ————————————————

def test_period_x_live_and_historical_paths_same_scores():
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        brain._activate('GOLD')
        brain._switch_to_market_features()
        rows = mr._sorted_candles(_candles(750))
        feats = list(mr._feature_at(rows, spread_fallback=0.15)['features'][:brain.ohlc_dim])
        px_hist = mr.period_x_at(rows, spread_fallback=0.15, store=store, epic='GOLD')
        # LIVE path: same analyze → period_evidence (sticky/peer uses same evidence fn).
        candles = [{k: v for k, v in r.items() if k != '_dt'} for r in rows]
        analysis = mtf_momentum.analyze(candles, spread=0.15, store=store, epic='GOLD')
        px_live = mtf_momentum.period_evidence(analysis)
        assert px_hist == px_live
        assert any(abs(v) > 1e-9 for v in px_live)
        brain.core.ensure_period_params()
        brain.core.period_V[:] = 0
        brain.core.period_V[0, :] = 0.7
        brain.core.period_V[1, :] = -0.4
        s0 = brain._core_snapshot()
        a = brain.core.step(feats, 1.0, period_x=px_live)['scores']
        brain._apply_core_snapshot(s0)
        b = brain.core.step(feats, 1.0, period_x=px_hist)['scores']
        for k in ('BUY', 'SELL', 'HOLD'):
            assert a[k] == pytest.approx(b[k], abs=1e-12)


def test_period_x_sticky_peer_analysis_still_feeds_evidence():
    """LIVE sticky/peer analysis uses the same period_evidence helper."""
    sticky = {
        'ready': True, 'sticky': True, 'epic': 'GOLD',
        'tf': {
            'm1': {'structure_break': 'UP', 'pressure': {'mean': 0.4}},
            'm5': {'kama_up': True}, 'm15': {'kama_up': True},
            'm30': {'kama_up': True}, 'm60': {'kama_up': True},
        },
    }
    px = mtf_momentum.period_evidence(sticky)
    assert len(px) == PERIOD_N
    assert any(abs(v) > 1e-9 for v in px)


# —— 2. execution_allowed / validation_passed / permission_reason ———

def test_prep_eval_holdout_source_requires_validation_passed():
    with tempfile.TemporaryDirectory() as d:
        p = AutoEvolution(Store(Path(d) / 'db.sqlite3'), Path(d) / 'pol.py')
        scores = {'BUY': 0.48, 'SELL': 0.30, 'HOLD': 0.22}
        # Cold-start ready without validation → must NOT claim prep_eval_holdout.
        cold = p.evaluate_neural_entry(scores, history=[], readiness={
            'ready': True, 'execution_allowed': True, 'validation_passed': False,
            'cold_start_open': True,
            'permission_reason': 'cold_start_after_manual_close',
            'reason': 'Cold-start OPEN',
        })
        assert cold['action'] == 'BUY'
        assert cold['economic_utility']['source'] != 'prep_eval_holdout'
        assert cold['economic_utility']['permission_reason'] == 'cold_start_after_manual_close'
        # Chronological validation → prep_eval_holdout OK.
        ok = p.evaluate_neural_entry(scores, history=[], readiness={
            'ready': True, 'execution_allowed': True, 'validation_passed': True,
            'permission_reason': 'chronological_holdout_passed',
            'eval_samples': 30, 'minute_direction_accuracy': 0.4,
            'holdout_net_bps_mean': 0.1,
        })
        assert ok['economic_utility']['source'] == 'prep_eval_holdout'


def test_operator_and_legacy_ready_permission_fields():
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        brain._activate('GOLD')
        # Legacy ready=True without split fields → validation assumed unless cold_start.
        mr.save_state(store, 'GOLD', {
            'ready': True, 'stage': 'ready', 'reason': 'legacy ready',
        })
        st = mr.load_state(store, 'GOLD')
        assert st['execution_allowed'] is True
        assert st['validation_passed'] is True
        brain.mark_prep_ready(reason='operator override')
        st2 = brain.trading_readiness()
        assert st2['permission_reason'] == 'operator_override'
        assert st2['validation_passed'] is True


# —— 3. Full core restore including last_z ————————————————

def test_holdout_restores_last_z_and_transition_even_on_error():
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        brain._activate('GOLD')
        brain._switch_to_market_features()
        # Non-zero last_z before holdout.
        brain.core.last_z = np.linspace(0.1, 0.9, brain.core.d)
        brain.core.last_transition = {
            'z': brain.core.last_z.copy(), 'h': brain.core.h.copy(),
            'c': brain.core.c.copy(), 'dt': 1.0,
            'neuron_ids': brain.core.neuron_ids.copy(),
            'period_x': np.ones(PERIOD_N),
        }
        before = brain._core_snapshot()
        assert float(np.linalg.norm(before['arrays']['last_z'])) > 0.1
        # Mutate as holdout would, then restore.
        brain.core.step(list(np.zeros(brain.core.d)), 1.0)
        brain.core.last_z[:] = 0
        brain._apply_core_snapshot(before)
        assert np.allclose(brain.core.last_z, before['arrays']['last_z'])
        assert brain.core.steps == before['steps']
        assert np.allclose(brain.core.h, before['arrays']['h'])
        assert np.allclose(brain.core.mu, before['arrays']['mu'])
        assert brain.core.last_transition is not None
        assert np.allclose(brain.core.last_transition['period_x'], np.ones(PERIOD_N))


# —— 4. slip_ratio / spread_bps meanings ————————————————

def test_slip_ratio_none_without_move_and_size_independent():
    with tempfile.TemporaryDirectory() as d:
        store, _ = new_brain(d)
        zero = forward_live.record_close(
            store, deal_id='z', direction='BUY', pnl=1.0,
            entry=2000.0, exit_level=2000.0, spread=1.0, size=0.1)
        assert zero['slip_ratio'] is None
        assert zero['slip_formula'] is None
        assert zero['spread_bps'] == pytest.approx(5.0)
        missing = forward_live.record_close(
            store, deal_id='m', direction='BUY', pnl=1.0,
            entry=2000.0, exit_level=None, spread=1.0, size=0.1)
        assert missing['slip_ratio'] is None
        a = forward_live.record_close(
            store, deal_id='a', direction='BUY', pnl=1.0,
            entry=2000.0, exit_level=2010.0, spread=1.0, size=0.1)
        b = forward_live.record_close(
            store, deal_id='b', direction='BUY', pnl=10.0,
            entry=2000.0, exit_level=2010.0, spread=1.0, size=1.0)
        assert a['slip_ratio'] == pytest.approx(0.1)
        assert a['slip_ratio'] == pytest.approx(b['slip_ratio'])
        assert a['slip_formula'] == 'spread_over_move'
        # Legacy row without formula must not enter avg_slip_ratio.
        bag = store.get(forward_live.STORE_KEY)
        bag['rows'].append({
            'slip_ratio': 99.0, 'slip_formula': None, 'pnl': 1.0,
            'false_signal': False, 'scratch': False, 'hairline_sl': False,
            'side_conflict': False,
        })
        store.set(forward_live.STORE_KEY, bag)
        snap = forward_live.snapshot(store)
        assert snap['avg_slip_ratio'] == pytest.approx(0.1)
        assert snap['avg_spread_bps'] == pytest.approx(5.0)


# —— 5–7. LIVE API monitor acceptance ————————————————

def test_m1_latency_only_after_candle_close_no_duplicates():
    with tempfile.TemporaryDirectory() as d:
        mon = LiveApiMonitor(Path(d) / 'm.csv', client_id=1)
        # Anchor clock near the candle so 60m status window still includes it.
        open_dt = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        open_at = open_dt.strftime('%Y-%m-%dT%H:%M:00+00:00')
        clock = {'now': open_dt + timedelta(minutes=1, seconds=2)}
        mon._clock = lambda: clock['now']
        # Still open at 12:00:10 → 0 measurements, not marked.
        assert mon.note_m1_publish(
            bar_at=open_at,
            received_utc=open_dt + timedelta(seconds=10),
            source='LIVE') is None
        assert mon.snapshot()['m1_publish_ms']['n'] == 0
        # After close at 12:01:02 → +2000 ms once.
        lat = mon.note_m1_publish(
            bar_at=open_at,
            received_utc=open_dt + timedelta(minutes=1, seconds=2),
            source='LIVE')
        assert lat == pytest.approx(2000.0)
        assert mon.snapshot()['m1_publish_ms']['n'] == 1
        # Re-poll must not duplicate.
        assert mon.note_m1_publish(
            bar_at=open_at,
            received_utc=open_dt + timedelta(minutes=1, seconds=5),
            source='LIVE') is None
        assert mon.snapshot()['m1_publish_ms']['n'] == 1
        # Bootstrap does not inflate LIVE status avg.
        mon.note_m1_publish(
            bar_at=(open_dt - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:00+00:00'),
            received_utc=open_dt + timedelta(minutes=1, seconds=2),
            source='BOOTSTRAP')
        assert mon.snapshot()['m1_publish_ms']['n'] == 1
        mon.close()


def test_csv_every_eighth_ws_quote_by_total_count():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / 'w.csv'
        mon = LiveApiMonitor(path, client_id=2)
        recv = datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc)
        broker = recv - timedelta(milliseconds=50)
        for i in range(480):
            mon.note_ws_quote(broker_ts=broker, received_utc=recv, epic='GOLD',
                              bid=1.0, ask=1.1)
        mon.close()
        rows = [ln for ln in path.read_text().splitlines() if ',ws_quote,' in ln]
        assert len(rows) == 60
        assert mon._ws_quote_count == 480


def test_gaps_corrections_status_uses_60_minute_window():
    with tempfile.TemporaryDirectory() as d:
        mon = LiveApiMonitor(Path(d) / 'g.csv', client_id=3)
        t0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        clock = {'now': t0}

        def _now():
            return clock['now']

        mon._clock = _now
        mon.note_gaps(missing_ats=['2026-10-01T11:50:00+00:00'], received_utc=t0)
        mon.note_ohlc_correction(
            bar_at='2026-10-01T11:55:00+00:00',
            before={'open': 1, 'high': 2, 'low': 0.5, 'close': 1.5},
            after={'open': 1, 'high': 2.2, 'low': 0.5, 'close': 1.5},
            received_utc=t0)
        snap = mon.snapshot()
        assert snap['status_window_minutes'] == 60
        assert snap['gaps_recent'] >= 1
        assert snap['corrections_recent'] == 1
        assert snap['status']['gaps'] in ('yellow', 'red')
        # 61 minutes later — old incidents leave current status.
        clock['now'] = t0 + timedelta(minutes=61)
        snap2 = mon.snapshot()
        assert snap2['gaps_recent'] == 0
        assert snap2['corrections_recent'] == 0
        assert snap2['status']['gaps'] == 'green'
        assert snap2['status']['corrections'] == 'green'
        mon.close()
        csv = Path(d).joinpath('g.csv').read_text()
        assert 'gap' in csv and 'ohlc_correction' in csv
