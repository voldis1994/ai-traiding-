"""Deep audit fixes: period_x parity, readiness split, holdout state, slip_ratio units."""
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from app import forward_live
from app import model_readiness as mr
from app.core import PERIOD_N
from app.engine import AdaptiveBrain, SingleTradeEngine, Store
from tests.test_learning_integrity import new_brain


def _candles(n=750, *, start=None, trend=0.08, spread=0.2, base=2000.0):
    """Long enough M1 tape for MTF period_evidence (default min ~720 bars)."""
    start = start or datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
    rows = []
    px = float(base)
    for i in range(n):
        o = px
        c = px + trend
        h = max(o, c) + 0.15
        l = min(o, c) - 0.15
        rows.append({
            'at': (start + timedelta(minutes=i)).isoformat(),
            'open': o, 'high': h, 'low': l, 'close': c, 'spread': spread,
        })
        px = c
    return rows


def test_period_x_shared_helper_matches_mtf_live_path():
    """Historical prep and LIVE must compute the same period_x from one tape."""
    with tempfile.TemporaryDirectory() as d:
        store = Store(Path(d) / 'db.sqlite3')
        rows = mr._sorted_candles(_candles(750, trend=0.08, spread=0.15))
        px = mr.period_x_at(rows, spread_fallback=0.15, store=store, epic='GOLD')
        assert px is not None
        assert len(px) == PERIOD_N
        from app import mtf_momentum
        candles = [{k: v for k, v in r.items() if k != '_dt'} for r in rows]
        live = mtf_momentum.period_evidence(
            mtf_momentum.analyze(candles, spread=0.15, store=store, epic='GOLD'))
        assert px == live
        # Trending tape with enough M1 history should not be the all-zero fallback.
        assert any(abs(v) > 1e-9 for v in px)


def test_live_vs_historical_buy_sell_hold_parity_same_period_x():
    """Same core + features + period_x → identical BUY/SELL/HOLD scores."""
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        brain._activate('GOLD')
        brain._switch_to_market_features()
        rows = mr._sorted_candles(_candles(750, trend=0.08, spread=0.15))
        snap = mr._feature_at(rows, spread_fallback=0.15)
        assert snap and snap.get('features')
        feats = list(snap['features'][:brain.ohlc_dim])
        assert len(feats) == brain.core.d
        px = mr.period_x_at(rows, spread_fallback=0.15, store=store, epic='GOLD')
        assert px is not None and any(abs(v) > 1e-9 for v in px)
        # Asymmetric period gate so a zero-vector omission changes softmax
        # (identical rows would only shift logits by a constant → same probs).
        brain.core.ensure_period_params()
        brain.core.period_V[:] = 0.0
        brain.core.period_V[0, :] = 0.8
        brain.core.period_V[1, :] = -0.5

        s0 = brain._core_snapshot()
        last_tr = getattr(brain.core, 'last_transition', None)
        live = brain.core.step(list(feats), 1.0, period_x=px)
        brain._apply_core_snapshot(s0)
        brain.core.last_transition = last_tr
        hist = brain.core.step(list(feats), 1.0, period_x=px)
        for a in ('BUY', 'SELL', 'HOLD'):
            assert live['scores'][a] == pytest.approx(hist['scores'][a], abs=1e-12)

        brain._apply_core_snapshot(s0)
        brain.core.last_transition = last_tr
        zeroed = brain.core.step(list(feats), 1.0, period_x=None)
        # Zero-vector fallback must be able to change the ranking vs real period_x.
        assert live['scores'] != zeroed['scores']


def test_prep_holdout_restores_active_core_state():
    """Holdout may call core.step but must restore post-train h/c/steps."""
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        brain._activate('GOLD')
        candles = _candles(160, trend=0.04, spread=0.02)
        mr.reset_state(store, 'GOLD')
        state = mr.run_prep_eval(store, brain, candles, tick_size=0.01,
                                 spread_fallback=0.02)
        assert state.get('holdout_state_restored') is True
        assert state.get('holdout_weights_unchanged') is True
        # Post-holdout steps equal train walk — not train + holdout mutations.
        assert brain.core.steps == int(state['train_steps'])
        assert int(state.get('holdout_period_x_steps') or 0) > 0
        _, hold, _ = mr.chronological_split(candles, store=store)
        assert len(hold) >= mr.floors(store)['min_holdout_bars']
        # Skipping restore would leave steps ≈ train_steps + holdout scored bars.
        assert brain.core.steps < int(state['train_steps']) + max(1, len(hold) - 1)


def test_warm_path_64_labels_zero_correct_not_ready():
    """ready must not conflate sample count with validation quality."""
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        brain._activate('GOLD')
        brain.labeled = 64
        brain.correct = 0
        rd = brain.trading_readiness()
        assert rd['ready'] is False
        assert rd['execution_allowed'] is False
        assert rd['validation_passed'] is False
        assert 'blocked' in (rd.get('reason') or '').lower() or rd.get(
            'permission_reason') == 'online_warm_path_failed_accuracy'


def test_cold_start_allows_execution_without_validation():
    with tempfile.TemporaryDirectory() as d:
        store, brain = new_brain(d)
        engine = SingleTradeEngine(store, brain)
        brain._activate('GOLD')
        mr.save_state(store, 'GOLD', {
            **mr._empty('GOLD', reason='Prep/eval holdout failed'),
            'stage': 'blocked', 'ready': False,
            'execution_allowed': False, 'validation_passed': False,
            'candles_loaded': 100, 'eval_samples': 22,
            'minute_direction_accuracy': 0.20,
            'holdout_net_bps_mean': -0.63,
        })
        engine.mandate = {
            'epic': 'GOLD', 'size': '0.02',
            'initial_deal_id': 'm1', 'last_manual_deal_id': 'm1',
        }
        engine.last_closed_step = 10
        engine.positions = []
        released = engine._maybe_release_cold_start_prep()
        assert released['execution_allowed'] is True
        assert released['ready'] is True
        assert released['validation_passed'] is False
        assert released.get('cold_start_open') is True
        assert released.get('permission_reason') == 'cold_start_after_manual_close'


def test_slip_ratio_independent_of_position_size():
    """Same price move + spread, 10× size must not look like 10× better slip."""
    with tempfile.TemporaryDirectory() as d:
        store, _ = new_brain(d)
        a = forward_live.record_close(
            store, deal_id='s1', epic='GOLD', direction='BUY', pnl=1.0,
            entry=2000.0, exit_level=2010.0, spread=1.0, size=0.1,
            hold_bars=3, scratch_band=0.05)
        b = forward_live.record_close(
            store, deal_id='s2', epic='GOLD', direction='BUY', pnl=10.0,
            entry=2000.0, exit_level=2010.0, spread=1.0, size=1.0,
            hold_bars=3, scratch_band=0.05)
        assert a['slip_ratio'] == pytest.approx(b['slip_ratio'])
        assert a['spread_bps'] == pytest.approx(b['spread_bps'])
        # spread 1 / move 10 → 0.1
        assert a['slip_ratio'] == pytest.approx(0.1)
        assert a['slip_formula'] == 'spread_over_move'
        assert a['spread_bps'] == pytest.approx(5.0)  # 1/2000 * 10000
        snap = forward_live.snapshot(store)
        assert snap['avg_slip_ratio'] == pytest.approx(0.1)
        assert snap['avg_spread_bps'] == pytest.approx(5.0)

def test_utility_source_follows_permission_reason_not_validation_flag():
    """prep_eval_holdout only for chronological_holdout_passed."""
    from app.autonomy import AutoEvolution
    from app.engine import Store
    with tempfile.TemporaryDirectory() as d:
        p = AutoEvolution(Store(Path(d) / 'db.sqlite3'), Path(d) / 'pol.py')
        scores = {'BUY': 0.48, 'SELL': 0.30, 'HOLD': 0.22}
        for reason in ('operator_override', 'online_warm_path_validation',
                       'cold_start_after_manual_close'):
            out = p.evaluate_neural_entry(scores, history=[], readiness={
                'ready': True, 'execution_allowed': True,
                'validation_passed': reason != 'cold_start_after_manual_close',
                'permission_reason': reason,
                'cold_start_open': reason.startswith('cold'),
            })
            assert out['economic_utility']['source'] == 'execution_permission'
        ok = p.evaluate_neural_entry(scores, history=[], readiness={
            'ready': True, 'execution_allowed': True, 'validation_passed': True,
            'permission_reason': 'chronological_holdout_passed',
            'eval_samples': 30, 'minute_direction_accuracy': 0.4,
            'holdout_net_bps_mean': 0.1,
        })
        assert ok['economic_utility']['source'] == 'prep_eval_holdout'

