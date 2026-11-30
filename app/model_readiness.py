"""Prep/eval gate for new or reset neural models before LIVE OPEN (audit #22).

Stages are intentionally separate:
  1. load_candles  — ingest chronological OHLC only (no weight updates)
  2. train         — fit only on the earlier chronological train split
  3. evaluate      — score the later holdout; never feed holdout bars into train

No future leak: holdout bars are never used as training features or labels.
Passing readiness is required before autonomous LIVE OPEN; a raw softmax edge
is not trading permission.
"""
from __future__ import annotations

import math
from datetime import timedelta

import numpy as np

from .market_context import market_features, candle_time, FEATURE_DIM, MIN_BARS

STORE_PREFIX = 'prep_eval:'

# Seed aliases only — operating floors live in self_params Store and evolve.
MIN_PREP_CANDLES = 96
TRAIN_FRAC = 0.70
# Holdout must be large enough for a meaningful minute-direction check.
MIN_HOLDOUT_BARS = 24
# Online warm path: enough delayed labels already collected on this epic.
MIN_ONLINE_LABELED = 64
# Holdout minute-direction hit-rate floor (3-class; not a profit probability).
MIN_HOLDOUT_MINUTE_ACC = 0.34


def floors(store=None) -> dict:
    """LIVE OPEN prep/eval floors from self_params — seeds until the robot evolves them."""
    from .self_params import DEFAULTS, load
    src = load(store) if store is not None else DEFAULTS
    return {
        'min_prep_candles': int(src.get('min_prep_candles', DEFAULTS['min_prep_candles'])),
        'train_frac': float(src.get('train_frac', DEFAULTS['train_frac'])),
        'min_holdout_bars': int(src.get('min_holdout_bars', DEFAULTS['min_holdout_bars'])),
        'min_online_labeled': int(src.get('min_online_labeled', DEFAULTS['min_online_labeled'])),
        'min_holdout_minute_acc': float(src.get(
            'min_holdout_minute_acc', DEFAULTS['min_holdout_minute_acc'])),
    }


def _key(epic):
    return f'{STORE_PREFIX}{epic or ""}'


def _empty(epic=None, *, reason='Prep/eval not started'):
    return {
        # ready mirrors execution_allowed for legacy LIVE OPEN gates.
        'ready': False,
        'execution_allowed': False,
        'validation_passed': False,
        'permission_reason': reason,
        'stage': 'idle',
        'epic': epic,
        'candles_loaded': 0,
        'train_bars': 0,
        'eval_bars': 0,
        'train_steps': 0,
        'minute_direction_accuracy': None,
        'holdout_net_bps_mean': None,
        'data_load_separate_from_train': True,
        'chronological_split': True,
        'future_leak': False,
        'reason': reason,
    }


def _apply_permission(state, *, execution_allowed, validation_passed,
                      permission_reason, reason=None):
    """Single writer for the split readiness fields + legacy ``ready`` mirror."""
    state['execution_allowed'] = bool(execution_allowed)
    state['validation_passed'] = bool(validation_passed)
    state['permission_reason'] = str(permission_reason or '')
    state['ready'] = bool(execution_allowed)
    if reason is not None:
        state['reason'] = reason
    elif not state.get('reason'):
        state['reason'] = state['permission_reason']
    return state


def load_state(store, epic):
    if not epic or store is None:
        return _empty(epic)
    raw = store.get(_key(epic))
    if not isinstance(raw, dict):
        return _empty(epic)
    out = _empty(epic)
    out.update({k: raw[k] for k in out if k in raw})
    out['stage'] = str(raw.get('stage') or 'idle')
    out['cold_start_open'] = bool(raw.get('cold_start_open'))
    out['data_load_separate_from_train'] = True
    out['chronological_split'] = True
    out['future_leak'] = False
    if 'execution_allowed' in raw:
        execution = bool(raw.get('execution_allowed'))
    else:
        execution = bool(raw.get('ready'))
    if 'validation_passed' in raw:
        validation = bool(raw.get('validation_passed'))
    else:
        # Legacy: ready without cold-start ⇒ treated as validation ok.
        validation = bool(raw.get('ready')) and not bool(raw.get('cold_start_open'))
    perm = (raw.get('permission_reason') or raw.get('reason')
            or out.get('reason') or 'Prep/eval not started')
    return _apply_permission(
        out, execution_allowed=execution, validation_passed=validation,
        permission_reason=perm, reason=raw.get('reason') or out.get('reason'))


def save_state(store, epic, state):
    if store is None or not epic:
        return state
    clean = dict(state)
    clean['data_load_separate_from_train'] = True
    clean['chronological_split'] = True
    clean['future_leak'] = False
    # Prefer explicit split fields; fall back to legacy ready records.
    if 'execution_allowed' in clean:
        execution = bool(clean.get('execution_allowed'))
    else:
        execution = bool(clean.get('ready'))
    if 'validation_passed' in clean:
        validation = bool(clean.get('validation_passed'))
    else:
        # Legacy ready without cold-start ⇒ validation assumed passed.
        validation = bool(execution) and not bool(clean.get('cold_start_open'))
    perm = (clean.get('permission_reason') or clean.get('reason')
            or 'Prep/eval not started')
    _apply_permission(
        clean, execution_allowed=execution, validation_passed=validation,
        permission_reason=perm, reason=clean.get('reason'))
    store.set(_key(epic), clean)
    return clean


def reset_state(store, epic, *, reason='Model reset — prep/eval required before LIVE OPEN'):
    return save_state(store, epic, _empty(epic, reason=reason))


def _sorted_candles(candles):
    rows = []
    for raw in candles or []:
        dt = candle_time(raw.get('at'))
        if dt is None:
            continue
        try:
            o, h, l, c = (float(raw[k]) for k in ('open', 'high', 'low', 'close'))
        except (TypeError, ValueError, KeyError):
            continue
        if not all(math.isfinite(v) for v in (o, h, l, c)) or min(o, h, l, c) <= 0:
            continue
        if h < max(o, c, l) or l > min(o, c, h):
            continue
        sp = raw.get('spread')
        try:
            spread = float(sp) if sp is not None else None
        except (TypeError, ValueError):
            spread = None
        if spread is not None and (not math.isfinite(spread) or spread < 0):
            spread = None
        rows.append({'at': dt.isoformat(), 'open': o, 'high': h, 'low': l, 'close': c,
                     'spread': spread, '_dt': dt})
    rows.sort(key=lambda r: r['_dt'])
    # Deduplicate by minute (last write wins).
    by = {}
    for r in rows:
        by[r['_dt']] = r
    return [by[k] for k in sorted(by)]


def chronological_split(candles, *, train_frac=None, store=None,
                        min_prep_candles=None, min_holdout_bars=None):
    """Earlier bars = train, later bars = eval. Never reverse or shuffle."""
    fl = floors(store)
    frac = float(train_frac if train_frac is not None else fl['train_frac'])
    need = int(min_prep_candles if min_prep_candles is not None else fl['min_prep_candles'])
    hold_min = int(min_holdout_bars if min_holdout_bars is not None else fl['min_holdout_bars'])
    rows = _sorted_candles(candles)
    n = len(rows)
    if n < need:
        return [], [], rows
    cut = int(n * frac)
    # Keep a contiguous embargo so the last train label cannot use first eval close.
    cut = max(MIN_BARS + 8, min(n - hold_min, cut))
    train = rows[:cut]
    holdout = rows[cut:]
    return train, holdout, rows


def _feature_at(rows_prefix, *, spread_fallback=0.):
    """Features for the last bar of prefix — cutoff is one minute after that bar."""
    if len(rows_prefix) < MIN_BARS:
        return None
    last = rows_prefix[-1]
    now_utc = last['_dt'] + timedelta(minutes=1)
    spread = last.get('spread')
    if spread is None:
        spread = spread_fallback
    snap = market_features(rows_prefix, now_utc=now_utc, spread=float(spread or 0.),
                           epic=None)
    if not snap.get('ready') or not snap.get('features'):
        return None
    if len(snap['features']) < FEATURE_DIM:
        return None
    return snap


def period_x_at(rows_prefix, *, spread_fallback=0., store=None, epic=None):
    """Shared LIVE/historical MTF period evidence (length-5) for NeuralCore.

    Same path LIVE uses: ``mtf_momentum.analyze`` → ``period_evidence``.
    Returns None only on unexpected failure; callers may pass None through to
    the core (which then uses a zero vector — same as LIVE when MTF is cold).
    """
    if not rows_prefix:
        return None
    try:
        from . import mtf_momentum
        candles = [
            {k: v for k, v in r.items() if k != '_dt'}
            for r in rows_prefix
        ]
        last = rows_prefix[-1]
        sp = last.get('spread')
        spread = float(sp) if sp is not None else float(spread_fallback or 0.)
        analysis = mtf_momentum.analyze(
            candles, spread=spread, store=store, epic=epic)
        return mtf_momentum.period_evidence(analysis)
    except Exception:
        return None


def _next_label(rows, i):
    """Direction label from bar i close → bar i+1 close, cost = max spreads."""
    if i + 1 >= len(rows):
        return None
    a, b = rows[i], rows[i + 1]
    # Contiguous minutes only — gap would leak or invent path.
    if (b['_dt'] - a['_dt']).total_seconds() != 60:
        return None
    delta = float(b['close']) - float(a['close'])
    sa = float(a['spread']) if a.get('spread') is not None else 0.
    sb = float(b['spread']) if b.get('spread') is not None else sa
    cost = max(sa, sb, 0.)
    if delta > cost:
        return 0  # BUY
    if delta < -cost:
        return 1  # SELL
    return 2  # HOLD


def _net_bps(rows, i, action):
    """One-bar spread-adjusted mid move in bps (economic utility proxy)."""
    if action not in ('BUY', 'SELL') or i + 1 >= len(rows):
        return None
    a, b = rows[i], rows[i + 1]
    if (b['_dt'] - a['_dt']).total_seconds() != 60:
        return None
    entry = float(a['close']); exit_px = float(b['close'])
    if entry <= 0:
        return None
    try:
        from .trade_costs import net_forward_bps
        sa = float(a['spread']) if a.get('spread') is not None else 0.
        sb = float(b['spread']) if b.get('spread') is not None else sa
        # Convert price spread → bps of mid when possible.
        sp_bps_a = (sa / entry) * 10000. if entry else 0.
        sp_bps_b = (sb / exit_px) * 10000. if exit_px else sp_bps_a
        return net_forward_bps(action, entry, exit_px,
                               spread_bps_entry=sp_bps_a, spread_bps_exit=sp_bps_b)
    except Exception:
        sign = 1. if action == 'BUY' else -1.
        sa = float(a['spread']) if a.get('spread') is not None else 0.
        sb = float(b['spread']) if b.get('spread') is not None else sa
        signed = sign * (exit_px - entry) * 10000. / entry
        return signed - 0.5 * ((sa / entry) * 10000. + (sb / max(exit_px, 1e-12)) * 10000.)


def trading_readiness(store, brain):
    """Public readiness snapshot used by engine / UI / evaluate_neural_entry.

    ``ready`` / ``execution_allowed`` — may the robot OPEN live.
    ``validation_passed`` — chronological holdout or warm-path accuracy floor.
    ``permission_reason`` — why execution is (or is not) allowed.
    """
    epic = getattr(brain, 'epic', None)
    state = load_state(store, epic)
    fl = floors(store)
    online_need = int(fl['min_online_labeled'])
    acc_floor = float(fl['min_holdout_minute_acc'])
    labeled = int(getattr(brain, 'labeled', 0) or 0)
    correct = int(getattr(brain, 'correct', 0) or 0)
    minute_acc = (correct / labeled) if labeled else None
    # Persist online minute-direction accuracy separately from trade win rate.
    state['online_minute_direction_accuracy'] = (
        round(minute_acc, 4) if minute_acc is not None else None)
    state['online_labeled_samples'] = labeled
    state['min_online_labeled'] = online_need
    if state.get('execution_allowed') or state.get('ready'):
        state['reason'] = state.get('reason') or 'Prep/eval passed — LIVE OPEN permitted'
        return state
    # Warm continue: prior online labels stand in for cold prep ONLY when
    # minute-direction accuracy clears the same floor as chronological holdout.
    # (Previously 64 labels with 0 correct still set ready=True.)
    if (labeled >= online_need and minute_acc is not None
            and state.get('stage') in ('ready', 'evaluated', 'trained', 'idle', 'blocked')):
        state = dict(state)
        state['minute_direction_accuracy'] = round(minute_acc, 4)
        if minute_acc >= acc_floor:
            _apply_permission(
                state,
                execution_allowed=True,
                validation_passed=True,
                permission_reason='online_warm_path_validation',
                reason=(f'Online warm path: {labeled} delayed minute labels '
                        f'(minute-direction accuracy {minute_acc:.1%} — not trade win rate)'),
            )
            state['stage'] = 'ready'
            return save_state(store, epic, state)
        _apply_permission(
            state,
            execution_allowed=False,
            validation_passed=False,
            permission_reason='online_warm_path_failed_accuracy',
            reason=(f'Online warm path blocked: minute-direction {minute_acc:.1%} '
                    f'< {acc_floor:.0%} floor after {labeled} labels'),
        )
        return state
    if state['stage'] == 'idle':
        state['reason'] = 'Waiting to load historical candles (prep stage 1 of 3)'
    return state


def mark_candles_loaded(store, epic, candles):
    """Stage 1 — record chronological load only; does not train."""
    fl = floors(store)
    need = int(fl['min_prep_candles'])
    _train, _hold, rows = chronological_split(candles, store=store)
    state = load_state(store, epic)
    if state.get('ready'):
        return state
    reason = (f'Historical candles loaded ({len(rows)}) — training not started yet'
              if len(rows) >= need else
              f'Need ≥{need} chronological candles for prep ({len(rows)} loaded)')
    state.update({
        'stage': 'candles_loaded',
        'candles_loaded': len(rows),
        'train_bars': len(_train),
        'eval_bars': len(_hold),
    })
    _apply_permission(
        state,
        execution_allowed=False,
        validation_passed=False,
        permission_reason='candles_loaded_awaiting_train',
        reason=reason,
    )
    return save_state(store, epic, state)


def run_prep_eval(store, brain, candles, *, tick_size=0.01, spread_fallback=0.0):
    """Run stages 1→2→3 on a copy-safe walk. Mutates brain weights when training.

    Returns readiness dict. Blocks LIVE OPEN until ready=True.
    """
    epic = getattr(brain, 'epic', None) or (brain._activate and None)
    if not getattr(brain, 'epic', None):
        # Caller should activate epic first.
        return _empty(None, reason='No instrument activated for prep/eval')
    epic = brain.epic
    existing = load_state(store, epic)
    if existing.get('ready'):
        return existing

    fl = floors(store)
    need = int(fl['min_prep_candles'])
    hold_min = int(fl['min_holdout_bars'])
    acc_floor = float(fl['min_holdout_minute_acc'])
    train, holdout, rows = chronological_split(candles, store=store)
    state = mark_candles_loaded(store, epic, candles)
    if len(rows) < need or len(train) < MIN_BARS + 8 or len(holdout) < hold_min:
        state['stage'] = 'candles_loaded'
        _apply_permission(
            state,
            execution_allowed=False,
            validation_passed=False,
            permission_reason='insufficient_chronological_history',
            reason=(f'Insufficient chronological history for prep/eval '
                    f'(have {len(rows)}, need ≥{need} with holdout)'),
        )
        return save_state(store, epic, state)

    # --- Stage 2: TRAIN on earlier split only ---
    state['stage'] = 'training'
    state['reason'] = 'Training on chronological train split (holdout untouched)'
    save_state(store, epic, state)

    # Fresh core for cold prep when this epic has almost no online labels.
    cold = int(getattr(brain, 'labeled', 0) or 0) < 8 and int(getattr(brain.core, 'steps', 0) or 0) < 8
    if cold:
        from .core import NeuralCore
        brain.core = NeuralCore(n=brain.initial_neurons, d=brain.ohlc_dim, seed=brain.init_seed)
        brain.feature_schema = brain.ohlc_schema
        brain.history.clear(); brain.pending.clear()
        brain.correct = 0; brain.labeled = 0
        brain.last_mid = None; brain.last_change = 0.

    tick = float(tick_size) if tick_size and tick_size > 0 else 0.01
    train_steps = 0
    # Walk train bars with features + period_x built only from past+current train.
    for i in range(MIN_BARS - 1, len(train) - 1):
        prefix = train[:i + 1]
        snap = _feature_at(prefix, spread_fallback=spread_fallback)
        if snap is None:
            continue
        mid = float(train[i]['close'])
        sp = train[i].get('spread')
        spread = float(sp) if sp is not None else float(spread_fallback or 0.)
        feats = list(snap['features'][:brain.ohlc_dim])
        if len(feats) != brain.ohlc_dim:
            continue
        px = period_x_at(prefix, spread_fallback=spread_fallback,
                         store=store, epic=epic)
        # Same bar-time dt as LIVE/shadow (not wall-clock 60s).
        result = brain.tick(mid, spread, tick, epic, dt=1.0, features=feats,
                            bar_time=train[i]['at'], external_features=None,
                            period_x=px)
        if result is not None:
            train_steps += 1

    state.update({
        'stage': 'evaluating',
        'train_bars': len(train),
        'train_steps': train_steps,
        'reason': 'Evaluating chronological holdout (no train updates on holdout bars)',
    })
    save_state(store, epic, state)

    # --- Stage 3: EVALUATE holdout on a state copy — never leave LIVE mutated ---
    # Post-train snapshot is the warm state LIVE should keep. Holdout runs with
    # core.step (mutates h/c/mu/nu/age/steps/last_transition); we restore after.
    combined = train + holdout
    train_len = len(train)
    correct = 0; total = 0; nets = []
    post_train_snap = brain._core_snapshot()
    weight_r = float(np.sum(np.abs(brain.core.R)))
    weight_p = float(np.sum(np.abs(brain.core.P)))
    weights_unchanged = True
    holdout_used_period_x = 0
    holdout_error = None

    try:
        for j in range(len(holdout) - 1):
            i = train_len + j
            prefix = combined[:i + 1]
            snap = _feature_at(prefix, spread_fallback=spread_fallback)
            if snap is None:
                continue
            feats = np.asarray(snap['features'][:brain.ohlc_dim], dtype=float)
            if feats.shape != (brain.ohlc_dim,) or not np.isfinite(feats).all():
                continue
            px = period_x_at(prefix, spread_fallback=spread_fallback,
                             store=store, epic=epic)
            if px is not None:
                holdout_used_period_x += 1
            # Predict-only: forward step with same period_x LIVE would see.
            try:
                scores = brain.core.step(list(feats), 1.0, period_x=px)['scores']
            except Exception:
                continue
            action = max(('BUY', 'SELL', 'HOLD'), key=lambda a: float(scores.get(a, 0)))
            label = _next_label(combined, i)
            if label is None:
                continue
            expected = ('BUY', 'SELL', 'HOLD')[label]
            total += 1
            correct += int(action == expected)
            if action in ('BUY', 'SELL'):
                net = _net_bps(combined, i, action)
                if net is not None and math.isfinite(net):
                    nets.append(net)
        weights_unchanged = (
            abs(float(np.sum(np.abs(brain.core.R))) - weight_r) < 1e-9
            and abs(float(np.sum(np.abs(brain.core.P))) - weight_p) < 1e-9
        )
    except Exception as exc:
        # Keep going after restore — error must not leave LIVE core mutated.
        holdout_error = type(exc).__name__
        weights_unchanged = (
            abs(float(np.sum(np.abs(brain.core.R))) - weight_r) < 1e-9
            and abs(float(np.sum(np.abs(brain.core.P))) - weight_p) < 1e-9
        )
    finally:
        # Explicit handover even on error: restore h/c/mu/nu/steps/last_z/transition.
        brain._apply_core_snapshot(post_train_snap)

    minute_acc = (correct / total) if total else None
    mean_net = (sum(nets) / len(nets)) if nets else None
    # Ready when holdout has enough samples and minute-direction clears floor.
    passed = (
        holdout_error is None
        and total >= hold_min
        and minute_acc is not None
        and minute_acc >= acc_floor
        and (mean_net is None or mean_net >= 0. or len(nets) < 8)
    )
    # Stricter when we have enough economic samples: require non-negative mean.
    if len(nets) >= 8 and mean_net is not None and mean_net < 0:
        passed = False

    reason = (
        'Prep/eval passed on chronological holdout — LIVE OPEN permitted'
        if passed else
        (f'Prep/eval holdout failed: minute-direction={minute_acc!s}, '
         f'net_bps_mean={mean_net!s}, samples={total}/{hold_min}')
    )
    state.update({
        'stage': 'ready' if passed else 'blocked',
        'eval_bars': len(holdout),
        'eval_samples': total,
        'minute_direction_accuracy': round(minute_acc, 4) if minute_acc is not None else None,
        'holdout_net_bps_mean': round(mean_net, 4) if mean_net is not None else None,
        'train_steps': train_steps,
        'candles_loaded': len(rows),
        'min_holdout_bars': hold_min,
        'min_holdout_minute_acc': acc_floor,
        'holdout_weights_unchanged': bool(weights_unchanged),
        'holdout_state_restored': True,
        'holdout_period_x_steps': holdout_used_period_x,
        'holdout_error': holdout_error,
    })
    _apply_permission(
        state,
        execution_allowed=bool(passed),
        validation_passed=bool(passed),
        permission_reason=('chronological_holdout_passed' if passed
                           else 'chronological_holdout_failed'),
        reason=reason,
    )
    save_state(store, epic, state)
    store.event('learning',
                'Prep/eval '+('PASSED' if passed else 'BLOCKED')+' for LIVE OPEN',
                {'epic': epic, 'train_steps': train_steps, 'eval_samples': total,
                 'minute_direction_accuracy': state['minute_direction_accuracy'],
                 'holdout_net_bps_mean': state['holdout_net_bps_mean'],
                 'holdout_weights_unchanged': bool(weights_unchanged),
                 'holdout_period_x_steps': holdout_used_period_x,
                 'floors': {'min_prep_candles': need, 'min_holdout_bars': hold_min,
                            'min_holdout_minute_acc': acc_floor}})
    return state


def grant_cold_start_open(store, brain, *, reason=None) -> dict:
    """Unblock LIVE OPEN after first manual close when cold prep holdout trapped us.

    Zero-start flow: operator opens one manual trade → it closes → robot must be
    allowed to OPEN. A failed chronological holdout must not freeze the session
    forever while online minute labels are still near zero.
    """
    epic = getattr(brain, 'epic', None)
    if not epic:
        return _empty(None, reason='No instrument for cold-start open grant')
    state = load_state(store, epic)
    if state.get('ready'):
        return state
    fl = floors(store)
    labeled = int(getattr(brain, 'labeled', 0) or 0)
    online_need = int(fl['min_online_labeled'])
    # If warm path already has enough labels, let trading_readiness promote —
    # do not override a real holdout failure on a warm brain.
    if labeled >= online_need:
        return trading_readiness(store, brain)
    msg = (reason or
           'Cold-start OPEN after first manual close — live £ teaches; '
           'prep holdout no longer hard-blocks this session')
    state = dict(state)
    state['stage'] = 'ready'
    state['cold_start_open'] = True
    # Execution permission without claiming validation passed.
    _apply_permission(
        state,
        execution_allowed=True,
        validation_passed=False,
        permission_reason='cold_start_after_manual_close',
        reason=msg,
    )
    save_state(store, epic, state)
    if store is not None:
        store.event('learning', 'Cold-start prep release — LIVE OPEN permitted',
                    {'epic': epic, 'online_labeled': labeled,
                     'online_need': online_need, 'reason': msg,
                     'execution_allowed': True, 'validation_passed': False})
    return state


def ensure_prep_eval(store, brain, candles, *, tick_size=0.01, spread_fallback=0.0):
    """Idempotent: return current readiness or run prep when needed."""
    status = trading_readiness(store, brain)
    if status.get('ready'):
        return status
    if not candles or not getattr(brain, 'epic', None):
        return status
    # Avoid retraining every poll after a failed holdout; retry when a handful
    # more bars arrive (was +32 — left zero-start sessions stuck too long).
    if status.get('stage') == 'blocked':
        # Operator already granted cold-start OPEN for this epic — keep it.
        if status.get('cold_start_open'):
            return grant_cold_start_open(store, brain, reason=status.get('reason'))
        rows = _sorted_candles(candles)
        prev = int(status.get('candles_loaded') or 0)
        if len(rows) < prev + 8:
            return status
    return run_prep_eval(store, brain, candles, tick_size=tick_size,
                         spread_fallback=spread_fallback)
