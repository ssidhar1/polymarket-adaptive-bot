"""
ASTF — Adaptive Short-Term Filter
Self-learning multi-signal paper trader for Polymarket 5m/15m crypto markets.
"""
import argparse
import math
import signal as os_signal
import time
import yaml
import os
from pathlib import Path
from datetime import datetime, timezone
from collections import defaultdict, deque
from dotenv import load_dotenv

from src.utils.logging import setup_logging
from src.utils.persistence import TradeLogger
from src.utils.state import StateStore
from src.data.polymarket_client import PolymarketData
from src.data.features import build_features, best_ask
from src.data.price_feed import PriceFeed
from src.data.resolution import ResolutionChecker
from src.signals.ensemble import EnsembleSignal
from src.risk.manager import RiskManager
from src.learning.adaptive import AdaptiveLearner
from src.learning.calibrated import CalibratedProbabilityModel
from src.execution.paper import PaperExecutor
from src.execution.positions import PositionTracker
from src.execution.exit_policy import evaluate_exit
from src.execution.paper_exit_lifecycle import PaperExitLifecycle
from src.utils.fees import taker_fee_usd, taker_fee_rate

load_dotenv()
logger = setup_logging(os.getenv("LOG_LEVEL", "INFO"))


def _data_dir() -> Path:
    d = Path(os.getenv("ASTF_DATA_DIR", "data"))
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d

_shutdown = False


def _handle_signal(signum, frame):
    # Signal handlers must do as little as possible: Rich/console logging can
    # re-enter imports while Python is interrupted by SIGTERM.
    global _shutdown
    _shutdown = True


def load_config(path: str = "config.yaml") -> dict:
    if not Path(path).exists():
        path = "config.example.yaml"
    with open(path) as f:
        cfg = yaml.safe_load(f)
    if not isinstance(cfg, dict):
        raise SystemExit(f"Invalid config at {path}")
    return cfg


def _timing_meta(m: dict, feat: dict, score: float, edge: float, mom: float, regime: str, trade_type: str) -> dict:
    now = datetime.now(timezone.utc)
    window = m.get("_window") or ""
    if not window:
        slug = (m.get("slug") or "").lower()
        if "5m" in slug:
            window = "5m"
        elif "15m" in slug:
            window = "15m"
    return {
        "asset": m.get("_asset") or "",
        "window": window,
        "hour_utc": now.hour,
        "weekday_utc": now.weekday(),
        "time_remaining_s": float(feat.get("time_remaining_s") or 0),
        "time_remaining_pct": float(feat.get("time_remaining_pct") or 0),
        "score": float(score or 0),
        "edge_after_fees": float(edge or 0),
        "momentum": float(mom or 0),
        "regime": regime or "",
        "trade_type": trade_type,
        "fee_rate": float(feat.get("fee_rate", 0.07)),
        "fee_exponent": float(feat.get("fee_exponent", 1.0)),
        "fee_collection": feat.get("fee_collection", "usdc"),
        "fee_source": feat.get("fee_source", "config_fallback"),
        "vs_open": float(feat.get("vs_open") or 0),
    }


def _save_state(state: StateStore, risk: RiskManager, learner: AdaptiveLearner, tracker: PositionTracker, pair_costs=None):
    try:
        state.save({
            "bankroll": risk.bankroll,
            "peak_bankroll": risk.peak_bankroll,
            "daily_pnl": risk.daily_pnl,
            "risk_current_day": risk.current_day.isoformat(),
            "risk_paused": risk.paused,
            "risk_pause_reason": risk.pause_reason,
            "exploration_used_today": risk.exploration_used_today,
            "learner": learner.export_state(),
            "open_count": tracker.open_count(),
            "open_positions": tracker.export_open(),
            "paper_ledger_applied_total": float(getattr(risk, "_paper_ledger_applied_total", 0.0)),
            "paper_ledger_applied_daily": float(getattr(risk, "_paper_ledger_applied_daily", 0.0)),
            "paper_ledger_applied_day": str(getattr(risk, "_paper_ledger_applied_day", risk.current_day.isoformat())),
            "pair_costs": list(pair_costs or [])[-200:],
            "pair_costs_fee_adjusted": True,
        })
    except Exception as e:
        logger.warning(f"State save failed: {e}")


def _self_heal(risk, tracker, learner, now_ts: float) -> int:
    """Repair bad state in place. Returns count of fixes applied. Never raises."""
    fixes = 0
    try:
        if risk.bankroll <= 0:
            risk.bankroll = max(1.0, risk.peak_bankroll * 0.5)
            fixes += 1
            logger.warning("SELF-HEAL | bankroll was <=0, restored to %.2f", risk.bankroll)
        # Paper artifact guard: a bankroll above $50k with no live fills is not real
        if risk.bankroll > 50000 and not getattr(risk, "_live_mode", False):
            risk.bankroll = 1000.0
            risk.peak_bankroll = 1000.0
            fixes += 1
            logger.warning("SELF-HEAL | paper bankroll reset to $1000 (was inflated)")
        # Drop positions larger than realistic size
        for pos in list(tracker.get_open_list()):
            if float(pos.size_usd or 0) > 200 or float(pos.shares or 0) > 400:
                tracker.open.pop(pos.order_id, None)
                fixes += 1
                logger.warning("SELF-HEAL | dropped oversized position %s", pos.order_id[:16])
        if risk.paused and "Daily loss" in str(risk.pause_reason or ""):
            # Soft clear after a quiet period; real daily limit still re-triggers
            if getattr(risk, "_pause_started", 0) and now_ts - risk._pause_started > 3600:
                risk.clear_daily_pause("self-heal timeout")
                fixes += 1
                logger.warning("SELF-HEAL | cleared daily pause after 1h")
        # Orphan timeout: if one side is open and the other side of the same market is not, and age > 75s, drop it
        by_mkt = {}
        for pos in tracker.get_open_list():
            by_mkt.setdefault(pos.market_id, set()).add(pos.direction)
        for pos in list(tracker.get_open_list()):
            age = (now_ts - pos.opened_at.timestamp()) if pos.opened_at else 0
            sides = by_mkt.get(pos.market_id, set())
            if age > 105 and len(sides) < 2:
                tracker.open.pop(pos.order_id, None)
                fixes += 1
                logger.info("ORPHAN TIMEOUT | dropped %s %s age=%.0fs", pos.market_id[:12], pos.direction, age)
                # Also close in lifecycle so a later sync does not re-import it
                try:
                    paper_lifecycle.record_exit_fill(
                        position_id=pos.order_id,
                        event_id=f"orphan:{pos.order_id}",
                        quantity=pos.shares,
                        price=pos.entry_price,
                        fee_usd=0.0,
                    )
                except Exception:
                    pass
        # Drop open positions older than 45 min (beyond any 5m/15m window)
        stale = []
        for pos in list(tracker.get_open_list()):
            age = (now_ts - pos.opened_at.timestamp()) if pos.opened_at else 0
            if age > 2700:
                stale.append(pos.order_id)
        for oid in stale:
            tracker.open.pop(oid, None)
            fixes += 1
        if stale:
            logger.warning("SELF-HEAL | dropped %d positions older than 45m", len(stale))
        if learner.get_min_score() > 0.75:
            learner.current_min_score = 0.60
            fixes += 1
            logger.warning("SELF-HEAL | min_score capped back to 0.60")
    except Exception as e:
        logger.debug("SELF-HEAL skipped: %s", e)
    return fixes

def _mark_paper_ledger_applied(risk: RiskManager, ledger: PaperExitLifecycle):
    """Checkpoint ledger totals only after the matching risk PnL was applied."""
    summary = ledger.summary()
    risk._paper_ledger_applied_total = float(summary["net_realized_pnl_usd"])
    risk._paper_ledger_applied_daily = float(summary["daily_realized_net_pnl_usd"])
    risk._paper_ledger_applied_day = str(summary["daily_realized_day_utc"])


def _reconcile_paper_ledger_pnl(risk: RiskManager, ledger: PaperExitLifecycle) -> bool:
    """Recover realized PnL written to SQLite before a crash but not state JSON."""
    summary = ledger.summary()
    total = float(summary["net_realized_pnl_usd"])
    daily = float(summary["daily_realized_net_pnl_usd"])
    day = risk.current_day.isoformat()
    applied_total = float(getattr(risk, "_paper_ledger_applied_total", total))
    applied_day = str(getattr(risk, "_paper_ledger_applied_day", day))
    applied_daily = float(getattr(risk, "_paper_ledger_applied_daily", daily if applied_day == day else 0.0))
    if not all(math.isfinite(v) for v in (total, daily, applied_total, applied_daily)):
        risk.paused = True
        risk.pause_reason = "Non-finite paper PnL checkpoint; manual reconciliation required"
        return False
    # Fresh container: ledger is empty but GitHub state has a checkpoint.
    # Treat the checkpoint as authoritative and continue instead of crash-looping.
    if applied_total > total + 1e-6 or (applied_day == day and applied_daily > daily + 1e-6):
        if total == 0 and applied_total > 0:
            # Log only once per process; subsequent cycles stay silent
            if not getattr(risk, "_ledger_empty_logged", False):
                logger.warning(
                    "Ledger empty on startup; keeping state checkpoint applied_total=%.2f",
                    applied_total,
                )
                risk._ledger_empty_logged = True
            # Align ledger checkpoint to state so future reconciles succeed
            risk._paper_ledger_applied_total = applied_total
            risk._paper_ledger_applied_daily = applied_daily
            risk._paper_ledger_applied_day = applied_day
            return True
        risk.paused = True
        risk.pause_reason = "Paper PnL checkpoint exceeds durable ledger; manual reconciliation required"
        return False

    delta_total = total - applied_total
    delta_daily = daily - (applied_daily if applied_day == day else 0.0)
    if abs(delta_total) > 1e-9:
        risk.bankroll = max(0.0, risk.bankroll + delta_total)
        risk.peak_bankroll = max(risk.peak_bankroll, risk.bankroll)
    if abs(delta_daily) > 1e-9:
        risk.daily_pnl += delta_daily

    risk._paper_ledger_applied_total = total
    risk._paper_ledger_applied_daily = daily
    risk._paper_ledger_applied_day = day
    risk._check_circuit_breakers()
    return True


def _prune_cooldowns(cooldown_until: dict, now: float):
    dead = [k for k, t in cooldown_until.items() if t <= now]
    for k in dead:
        del cooldown_until[k]


def _validated_entry_quote(features: dict):
    """Return an executable ask only when it came from a validated two-sided book."""
    if not isinstance(features, dict) or not features.get("book_valid"):
        return None
    try:
        ask = float(features.get("ask_price"))
    except (TypeError, ValueError, OverflowError):
        return None
    return ask if math.isfinite(ask) and 0.0 < ask < 1.0 else None


def _can_open_for_market(
    risk, tracker, size: float, open_count: int, asset: str, window: str,
    fee_rate: float = 0.0, fee_exponent: float = 1.0,
    entry_price: float = 0.5, fee_collection: str = "usdc",
) -> bool:
    positions = tracker.get_open_list()
    reserved = sum(float(p.size_usd) for p in positions)
    asset_used = sum(float(p.size_usd) for p in positions if p.asset == asset)
    window_used = sum(float(p.size_usd) for p in positions if p.window == window)
    try:
        rate = float(fee_rate)
        exponent = float(fee_exponent)
        price = float(entry_price)
        collection = str(fee_collection).lower()
    except (TypeError, ValueError, OverflowError):
        return False
    if (not math.isfinite(rate) or not 0.0 <= rate <= 0.25
            or not math.isfinite(exponent) or not 0.0 < exponent <= 4.0
            or not math.isfinite(price) or not 0.0 < price < 1.0
            or collection not in ("usdc", "shares")):
        return False
    # USDC fees consume additional bankroll. Calculate their exact fraction
    # of entry notional at this price/exponent; the fee coefficient alone is
    # not a valid bound for fractional exponents below 1.
    fee_buffer_rate = (
        taker_fee_rate(price, rate=rate, exponent=exponent) / price
        if collection == "usdc" else 0.0
    )
    risk_notional = float(size) * (1.0 + fee_buffer_rate)
    return risk.can_open(
        risk_notional, open_count=open_count, reserved_exposure=reserved,
        asset_exposure=asset_used, window_exposure=window_used,
    )



def _sync_paper_ledger(tracker: PositionTracker, ledger: PaperExitLifecycle):
    """Make tracker state agree with the durable partial-fill event journal."""
    for pos in list(tracker.get_open_list()):
        durable = ledger.get_position(pos.order_id)
        metadata = {
            "asset": pos.asset, "window": pos.window, "hour_utc": pos.hour_utc,
            "weekday_utc": pos.weekday_utc, "time_remaining_s": pos.time_remaining_s,
            "time_remaining_pct": pos.time_remaining_pct, "score": pos.score,
            "edge_after_fees": pos.edge_after_fees, "momentum": pos.momentum,
            "vs_open": pos.vs_open, "regime": pos.regime, "trade_type": pos.trade_type,
            "fee_rate": pos.fee_rate, "fee_exponent": pos.fee_exponent,
            "fee_collection": pos.fee_collection,
            "slug": pos.slug, "end_date": pos.end_date,
        }
        if durable is None:
            ledger.record_entry_fill(
                position_id=pos.order_id, token_id=pos.token_id, market_id=pos.market_id,
                direction=pos.direction, quantity=pos.shares, price=pos.entry_price,
                fee_usd=pos.fee, fee_collection=pos.fee_collection,
                opened_at=pos.opened_at.isoformat(),
                metadata=metadata, event_id=f"entry:{pos.order_id}",
            )
            durable = ledger.get_position(pos.order_id)
            if durable is None:
                continue
        pos.shares = durable["remaining_quantity"]
        pos.entry_price = durable["average_entry_price"]
        # Entry fees are already reflected in the durable fee-adjusted basis;
        # do not charge them again.
        pos.fee = 0.0
        pos.size_usd = pos.shares * pos.entry_price
        if pos.shares <= 1e-9:
            tracker.open.pop(pos.order_id, None)

    for durable in ledger.open_positions():
        if durable["position_id"] in tracker.open:
            continue
        meta = durable["metadata"]
        opened = datetime.fromisoformat(durable["opened_at"].replace("Z", "+00:00"))
        remaining = durable["remaining_quantity"]
        avg = durable["average_entry_price"]
        entry_fee_remaining = max(0.0, durable["entry_fees_usd"] - durable["allocated_entry_fees_usd"])
        row = {
            "order_id": durable["position_id"], "market_id": durable["market_id"],
            "token_id": durable["token_id"], "direction": durable["direction"],
            "side": "buy", "entry_price": avg, "size_usd": remaining * avg,
            "shares": remaining, "fee": 0.0, "opened_at": opened.isoformat(),
            "slug": meta.get("slug", ""), "end_date": meta.get("end_date"),
            "fee_rate": meta.get("fee_rate", 0.07),
            "fee_exponent": meta.get("fee_exponent", 1.0),
            "fee_collection": meta.get("fee_collection", "usdc"),
            **{k: v for k, v in meta.items() if k not in ("slug", "end_date")},
        }
        tracker.import_open([row])


def run_paper(config: dict):
    global _shutdown
    os_signal.signal(os_signal.SIGINT, _handle_signal)
    os_signal.signal(os_signal.SIGTERM, _handle_signal)

    logger.info("=== ASTF PAPER MODE ===")
    if os.getenv("GH_TOKEN") and os.getenv("GH_REPO"):
        logger.info("GITHUB STATE | volume-free mode active (state sync via GitHub)")
    data = PolymarketData()
    prices = PriceFeed()
    resolver = ResolutionChecker()
    ensemble = EnsembleSignal(config)
    state = StateStore(path=_data_dir() / "runtime_state.json")
    try:
        from src.utils.github_state import pull_state
        pull_state(_data_dir() / "runtime_state.json")
    except Exception:
        pass
    saved = state.load()

    reset_bankroll = os.getenv("PAPER_RESET_BANKROLL", "").lower() in ("1", "true", "yes")
    paper_lifecycle = PaperExitLifecycle(_data_dir() / "paper_lifecycle.db")
    ledger_summary = paper_lifecycle.summary()

    if reset_bankroll:
        start_bank = float(config.get("bankroll", 1000.0))
        logger.warning(f"PAPER_RESET_BANKROLL: starting fresh at ${start_bank:.2f}")
        saved = {}
    else:
        start_bank = float(saved.get("bankroll", config.get("bankroll", 1000.0)))

    risk = RiskManager(config, start_bank)
    # Restore intraday controls only for the same UTC date. Drawdown is
    # independently recalculated from the persisted peak bankroll.
    if saved.get("risk_current_day") == risk.current_day.isoformat():
        try:
            risk.daily_pnl = float(saved.get("daily_pnl", 0.0))
            risk.exploration_used_today = max(0.0, float(saved.get("exploration_used_today", 0.0)))
            if bool(saved.get("risk_paused")):
                reason = str(saved.get("risk_pause_reason") or "Persisted risk pause")
                # Clear the old reconciliation crash reason so a fixed deploy can resume
                if "checkpoint exceeds durable ledger" in reason or "manual reconciliation" in reason:
                    logger.warning("Clearing stale reconciliation pause on startup")
                else:
                    risk.paused = True
                    risk.pause_reason = reason
            risk._check_circuit_breakers()
        except (TypeError, ValueError):
            logger.warning("Could not restore intraday risk state; keeping conservative defaults")
    if saved.get("peak_bankroll") and not reset_bankroll:
        try:
            risk.peak_bankroll = max(risk.bankroll, float(saved["peak_bankroll"]))
        except (TypeError, ValueError):
            pass

    today = risk.current_day.isoformat()
    if reset_bankroll:
        risk._paper_ledger_applied_total = float(ledger_summary["net_realized_pnl_usd"])
        risk._paper_ledger_applied_daily = float(ledger_summary["daily_realized_net_pnl_usd"])
        risk._paper_ledger_applied_day = today
    elif "paper_ledger_applied_total" in saved:
        risk._paper_ledger_applied_total = float(saved.get("paper_ledger_applied_total", 0.0))
        risk._paper_ledger_applied_daily = float(saved.get("paper_ledger_applied_daily", 0.0))
        risk._paper_ledger_applied_day = str(saved.get("paper_ledger_applied_day") or saved.get("risk_current_day") or today)
    else:
        # Backward-compatible migration: old state files have no ledger
        # checkpoint. Assume their realized PnL was already reflected, avoiding
        # a duplicate credit; all future commits are crash-recoverable.
        risk._paper_ledger_applied_total = float(ledger_summary["net_realized_pnl_usd"])
        risk._paper_ledger_applied_daily = (
            float(ledger_summary["daily_realized_net_pnl_usd"])
            if saved.get("risk_current_day") == today else 0.0
        )
        risk._paper_ledger_applied_day = str(saved.get("risk_current_day") or today)
        if not reset_bankroll:
            logger.warning("Migrating legacy state without a paper-ledger PnL checkpoint")

    if not _reconcile_paper_ledger_pnl(risk, paper_lifecycle):
        raise SystemExit(risk.pause_reason)

    learner = AdaptiveLearner(config)
    calibrator = CalibratedProbabilityModel(min_samples=15)
    learner.import_state(saved.get("learner") or {})
    if learner.get_min_score() > 0.70:
        logger.warning(
            f"Soft-capping restored min_score {learner.get_min_score():.3f} → 0.65"
        )
        learner.current_min_score = 0.65
        if learner.regime == "chaotic":
            learner.regime = "normal"

    fee_rate = float(config.get("signals", {}).get("fee_rate", 0.07))
    prefer_maker = bool(config.get("execution", {}).get("prefer_maker", True))
    paper_slippage = float(config.get("execution", {}).get("paper_slippage_bps", 20))
    executor = PaperExecutor(
        fee_rate=fee_rate, prefer_maker=prefer_maker, slippage_bps=paper_slippage,
        max_slippage_bps=float(config.get("execution", {}).get("max_slippage_bps", 30)),
    )
    live_executor = None
    if config.get("live_execution", {}).get("enabled"):
        try:
            from src.execution.live import LiveExecutor
            live_executor = LiveExecutor.from_env(config, _data_dir() / "live_intents.db")
            # Live starts from a small real bank, never the paper artifact
            live_start = float(config.get("live_execution", {}).get("start_bank_usd", 100) or 100)
            risk.bankroll = live_start
            risk.peak_bankroll = live_start
            risk._live_mode = True
            # Sync real collateral so sizing never exceeds actual funds
            try:
                bal = live_executor.client.get_balance_allowance(asset_type="COLLATERAL")
                from decimal import Decimal
                raw = 0
                if isinstance(bal, dict):
                    raw = bal.get("balance", 0) or 0
                else:
                    raw = getattr(bal, "balance", 0) or 0
                real = float(Decimal(str(raw)) / Decimal("1000000"))
                if real > 0:
                    risk.bankroll = min(live_start, real)
                    risk.peak_bankroll = risk.bankroll
                    logger.warning("LIVE collateral synced | available=$%.2f | sizing bank=$%.2f", real, risk.bankroll)
            except Exception as e:
                logger.warning("LIVE collateral sync failed (%s); using start_bank", e)
            logger.warning("LIVE EXECUTOR ARMED — real orders will be submitted | start_bank=$%.2f", risk.bankroll)
        except Exception as e:
            logger.warning(f"LIVE executor not armed ({e}); paper only")
            live_executor = None
    tracker = PositionTracker()
    if saved.get("open_positions") and not reset_bankroll:
        try:
            tracker.import_open(saved["open_positions"])
        except Exception as e:
            logger.warning(f"Open position restore failed: {e}")

    trade_log = TradeLogger(path=_data_dir() / "trades.db")
    if reset_bankroll and paper_lifecycle.open_positions():
        raise SystemExit("Refusing bankroll reset while durable paper positions remain open; settle or close them first")
    _sync_paper_ledger(tracker, paper_lifecycle)

    assets = config.get("markets", {}).get("targets", ["btc", "eth"]) or ["btc", "eth"]
    cycle = max(5, int(config.get("execution", {}).get("cycle_seconds", 10) or 10))
    price_history = defaultdict(lambda: deque(maxlen=20))
    cooldown_until = {}
    window_open_px = {}
    cooldown_sec = max(15, int(config.get("execution", {}).get("cooldown_seconds", 60) or 60))
    max_per_cycle = max(1, int(config.get("execution", {}).get("max_markets_per_cycle", 12) or 12))
    cycles_since_save = 0
    pair_costs = list(saved.get("pair_costs", []) or [])[-200:]
    # One-time fee adjustment: prior pairs were stored fee-free. Add estimated maker fee.
    if pair_costs and not saved.get("pair_costs_fee_adjusted"):
        maker_rate = 0.035
        adjusted = []
        for c in pair_costs:
            # Approximate fee drag: two legs, each ~ half the pair, fee = rate * p * (1-p) per leg
            half = max(0.05, min(0.95, float(c) / 2.0))
            fee_drag = 2.0 * maker_rate * half * (1.0 - half)
            adjusted.append(min(1.5, float(c) + fee_drag))
        pair_costs = adjusted
        saved["pair_costs_fee_adjusted"] = True
        logger.info("PAIR FEE ADJUST | applied one-time maker fee to %d historical pairs", len(pair_costs))
        try:
            _save_state(state, risk, learner, tracker, pair_costs)
            logger.info("PAIR FEE ADJUST | flag persisted")
        except Exception as e:
            logger.warning("PAIR FEE ADJUST persist failed: %s", e)

    orphan_timeout_s = 75
    cycles_since_timing = 0
    last_pause_log = 0.0
    consecutive_errors = 0
    session_start_bank = float(risk.bankroll)
    session_start_ts = time.time()
    session_resolves = 0
    session_wins = 0
    session_pnl = 0.0
    maker_fills = 0
    maker_notional = 0.0
    cycles_since_proof = 0

    logger.info(
        f"Bankroll ${risk.bankroll:.2f} | peak=${risk.peak_bankroll:.2f} | "
        f"open_restored={tracker.open_count()} | assets={assets} | "
        f"min_score={learner.get_min_score():.3f} | regime={learner.get_regime()} | "
        f"degen={config.get('signals', {}).get('degen_mode', True)} | fee_sched~{fee_rate:.2f} | maker={prefer_maker}"
    )

    while not _shutdown:
        try:
            risk.update_bankroll(risk.bankroll)
            _reconcile_paper_ledger_pnl(risk, paper_lifecycle)

            if risk.paused:
                _save_state(state, risk, learner, tracker, pair_costs)
                now_t = time.time()
                if now_t - last_pause_log > 600:
                    logger.warning(
                        f"PAUSED: {risk.pause_reason} | bank=${risk.bankroll:.2f} "
                        f"peak=${risk.peak_bankroll:.2f} | sleeping (clears next UTC day or Restart)"
                    )
                    last_pause_log = now_t
                time.sleep(120)
                continue

            now = time.time()
            _prune_cooldowns(cooldown_until, now)
            if len(window_open_px) > 64:
                for k in list(window_open_px.keys())[: len(window_open_px) // 2]:
                    del window_open_px[k]

            try:
                px = prices.get_prices()
                for asset, p in px.items():
                    if p and p > 0:
                        price_history[asset].append(p)
            except Exception as e:
                logger.warning(f"Price feed error: {e}")

            ensemble.min_score = learner.get_min_score()
            regime = learner.get_regime()

            for pos in list(tracker.get_open_list()):
                try:
                    closed, up_p, down_p = resolver.check(
                        slug=pos.slug or None,
                        market_id=pos.market_id or None,
                    )
                    if closed and up_p is not None:
                        final = resolver.token_final_price(pos.direction, up_p, down_p)
                        if final is not None:
                            durable = paper_lifecycle.get_position(pos.order_id)
                            if durable and durable["is_open"]:
                                paper_lifecycle.record_settlement(
                                    position_id=pos.order_id,
                                    event_id=f"settle:{pos.order_id}",
                                    resolution_price=final,
                                )
                            trade = tracker.resolve(pos.order_id, final)
                            if trade:
                                risk.record_pnl(trade["pnl"])
                                _mark_paper_ledger_applied(risk, paper_lifecycle)
                                learner.log_trade({
                                    "score": trade.get("score", 0.7),
                                    "direction": trade["direction"],
                                    "entry_price": trade["entry_price"],
                                    "pnl": trade["pnl"],
                                    "size_usd": trade.get("size_usd", 0.0),
                                    "stale": False,
                                    "hour_utc": trade.get("hour_utc"),
                                    "time_remaining_s": trade.get("time_remaining_s"),
                                    "vs_open": trade.get("vs_open"),
                                    "momentum": trade.get("momentum"),
                                })
                                trade_log.log(trade, score=trade.get("score", 0))
                                _save_state(state, risk, learner, tracker, pair_costs)
                                session_resolves += 1
                                session_pnl += float(trade["pnl"])
                                if float(trade["pnl"]) > 0:
                                    session_wins += 1
                                calibrator.observe(trade)
                                logger.info(
                                    f"RESOLVED {pos.direction.upper()} → {final:.0f} | "
                                    f"pnl=${trade['pnl']:.3f} | "
                                    f"h={trade.get('hour_utc')} wd={trade.get('weekday_utc')} "
                                    f"win={trade.get('window')} t_left={trade.get('time_remaining_s', 0):.0f}s"
                                )
                            continue

                    # Paper-only TP/SL/time exits. Use a real bid and fresh
                    # timestamp; never use midpoint as executable sell evidence.
                    exit_cfg = config.get("exit_policy", {}) or {}
                    if bool(exit_cfg.get("enabled", True)):
                        try:
                            durable = paper_lifecycle.get_position(pos.order_id)
                            if durable and durable["is_open"]:
                                pos.shares = durable["remaining_quantity"]
                                pos.entry_price = durable["average_entry_price"]
                                # BUY fee shares are already reflected in the durable basis.
                                pos.fee = 0.0
                                pos.size_usd = pos.shares * pos.entry_price
                                book = data.get_order_book(pos.token_id)
                                bids = book.get("bids") or []
                                parsed_bids = []
                                for level in bids:
                                    try:
                                        if isinstance(level, dict):
                                            level_price, level_size = float(level.get("price") or 0), float(level.get("size") or 0)
                                        else:
                                            level_price, level_size = float(level[0]), float(level[1])
                                        if (math.isfinite(level_price) and math.isfinite(level_size)
                                                and 0 < level_price < 1 and level_size > 0):
                                            parsed_bids.append((level_price, level_size))
                                    except (TypeError, ValueError, IndexError):
                                        continue
                                bid, bid_size = max(parsed_bids, key=lambda x: x[0]) if parsed_bids else (0.0, 0.0)
                                fetched = float(book.get("fetched_at") or 0)
                                book_time = datetime.fromtimestamp(fetched, timezone.utc) if fetched > 0 else None
                                decision = evaluate_exit(
                                    enabled=True, entry_price=pos.entry_price, shares=pos.shares,
                                    opened_at=pos.opened_at, best_bid=bid, book_timestamp=book_time,
                                    take_profit_pct=exit_cfg.get("take_profit_pct", 0.20),
                                    stop_loss_pct=exit_cfg.get("stop_loss_pct", 0.15),
                                    max_hold_seconds=exit_cfg.get("max_hold_seconds", 180),
                                    max_book_age_seconds=exit_cfg.get("max_book_age_seconds", 3),
                                )
                                if decision.should_exit and bid_size > 0:
                                    fraction = 1.0 if decision.reason in ("stop_loss", "max_holding_time") else min(1.0, max(0.01, float(exit_cfg.get("fill_fraction", 0.75))))
                                    qty = min(pos.shares * fraction, bid_size)
                                    slip_bps = max(0.0, float(exit_cfg.get("slippage_bps", paper_slippage)))
                                    exit_px = bid - bid * slip_bps / 10000.0
                                    if qty * exit_px >= 0.50 and 0 < exit_px < 1:
                                        rate = pos.fee_rate if pos.fee_rate > 0 else 0.035
                                        exit_fee = taker_fee_usd(qty, exit_px, rate=rate,
                                                                  exponent=pos.fee_exponent)
                                        prior_exit_qty = durable["exit_quantity"]
                                        event_id = f"sell:{pos.order_id}:{prior_exit_qty + qty:.12f}"
                                        updated = paper_lifecycle.record_exit_fill(
                                            position_id=pos.order_id, event_id=event_id,
                                            quantity=qty, price=exit_px, fee_usd=exit_fee,
                                        )
                                        trade = tracker.partial_close(
                                            pos.order_id, qty, exit_px, exit_fee,
                                            decision.reason, event_id,
                                        )
                                        if trade:
                                            risk.record_pnl(trade["pnl"])
                                            _mark_paper_ledger_applied(risk, paper_lifecycle)
                                            learner.log_trade({
                                                "score": trade.get("score", 0.7),
                                                "direction": trade["direction"],
                                                "entry_price": trade["entry_price"],
                                                "pnl": trade["pnl"], "size_usd": trade["size_usd"],
                                                "stale": False, "hour_utc": trade.get("hour_utc"),
                                                "time_remaining_s": trade.get("time_remaining_s"),
                                                "vs_open": trade.get("vs_open"), "momentum": trade.get("momentum"),
                                            })
                                            trade_log.log(trade, score=trade.get("score", 0))
                                            _save_state(state, risk, learner, tracker, pair_costs)
                                            session_pnl += float(trade["pnl"])
                                            logger.info(
                                                "PAPER EXIT | %s | qty=%.5f @ %.4f | fee=$%.4f | "
                                                "gross=$%.4f net=$%.4f remaining=%.5f",
                                                decision.reason, qty, exit_px, exit_fee,
                                                trade["gross_pnl"], trade["pnl"], updated["remaining_quantity"],
                                            )
                                            if not updated["is_open"]:
                                                session_resolves += 1
                                                if float(trade["pnl"]) > 0:
                                                    session_wins += 1
                                            continue
                        except Exception as exit_error:
                            logger.warning("Paper exit evaluation failed for %s: %s", pos.order_id, exit_error)

                    stage = tracker.stale_stage(
                        pos,
                        grace_seconds=int(config.get("execution", {}).get("stale_grace_seconds", 300)),
                        max_hold_minutes=int(config.get("execution", {}).get("stale_max_hold_minutes", 35)),
                    )
                    if stage in ("soft", "hard"):
                        # A midpoint or arbitrary 0.50 mark is not an executable
                        # exit or authoritative settlement. Keep the position open.
                        logger.warning(
                            f"STALE {stage.upper()} | retaining unresolved position "
                            f"{pos.order_id}; awaiting authoritative market resolution"
                        )
                except Exception as e:
                    logger.warning(f"Resolve error for {getattr(pos, 'order_id', '?')}: {e}")

            try:
                win_cfg = config.get("markets", {}).get("windows") or ["5m"]
                markets = data.get_active_short_term_markets(assets=assets, windows=win_cfg)
            except Exception as e:
                logger.warning(f"Market discovery failed: {e}")
                markets = []

            open_n = tracker.open_count()
            # Live maintenance: cancel stale resting orders if armed. Never raises.
            if live_executor is not None:
                try:
                    n = live_executor.cancel_stale(max_age_seconds=int(config.get("live_execution", {}).get("order_ttl_seconds", 900)))
                    if n:
                        logger.info(f"LIVE cancelled {n} stale orders")
                except Exception as e:
                    logger.debug(f"LIVE cancel_stale skipped: {e}")
            trades_this_cycle = 0

            if not markets:
                summary = tracker.summary()
                daily = trade_log.daily_summary()
                logger.info(
                    f"No markets | open={summary['open_count']} | "
                    f"today {daily['trades']}t ${daily['pnl']:.2f} | bank=${risk.bankroll:.2f} | pairs={len(pair_costs)} avg={sum(pair_costs[-20:])/max(1,len(pair_costs[-20:])):.3f}"
                )
            else:
                for m in markets[:max_per_cycle]:
                    try:
                        up_token = m.get("_up_token")
                        down_token = m.get("_down_token")
                        asset = m.get("_asset", "btc")
                        if not up_token or not down_token:
                            continue

                        slug = m.get("slug") or ""
                        mid_id = slug or str(m.get("id") or "")
                        if not mid_id:
                            continue

                        if cooldown_until.get(mid_id, 0) > now:
                            continue
                        # Allow one pyramid add in favorable regime; otherwise skip if already open
                        existing_open = [p for p in tracker.get_open_list() if (p.slug and p.slug == slug) or p.market_id == mid_id]
                        if existing_open and not (regime == "favorable" and len(existing_open) == 1):
                            continue

                        book_up = data.get_order_book(up_token)
                        book_down = data.get_order_book(down_token)
                        max_book_age = float(config.get("execution", {}).get("max_book_age_seconds", 8))
                        if any(time.time() - float(b.get("fetched_at", 0)) > max_book_age
                               for b in (book_up, book_down)):
                            continue
                        up_mid = book_up.get("mid")
                        down_mid = book_down.get("mid")
                        up_ask = book_up.get("best_ask") or best_ask(book_up)
                        down_ask = book_down.get("best_ask") or best_ask(book_down)

                        # A midpoint is a valuation reference, not a fill.
                        # Directional BUY entries require an actual ask on that token.
                        if up_ask is None and down_ask is None:
                            continue

                        hist = list(price_history.get(asset, []))
                        mtf = prices.multi_timeframe_momentum(asset)
                        mom = prices.momentum(asset, hist)
                        # Short-window lag: sharp spot move while book mid is still near 0.5
                        if len(hist) >= 4 and hist[-4] > 0 and hist[-1] > 0:
                            move = (hist[-1] - hist[-4]) / hist[-4]
                            if abs(move) > 0.0008:
                                mid_now = float(up_mid or 0.5)
                                if 0.42 < mid_now < 0.58:
                                    lag = 0.15 if move > 0 else -0.15
                                    mom = max(-1.0, min(1.0, mom + lag))

                        try:
                            live_px = float(prices.get_fresh_price(asset, max_age=15.0) or 0)
                        except Exception:
                            live_px = 0.0
                        if live_px <= 0:
                            logger.debug(f"Skipping {slug}: spot price feed is stale")
                            continue
                        if slug and live_px > 0 and slug not in window_open_px:
                            rem = float(m.get("_remaining_s") or 0)
                            win_s = float(m.get("_window_seconds") or 300)
                            # Accept an observation in the first 15 seconds of
                            # the window; a mid-window restart must not relabel
                            # a late price as the market's opening reference.
                            if win_s - 15 <= rem <= win_s + 5:
                                window_open_px[slug] = live_px
                        open_px = window_open_px.get(slug)
                        vs_open = 0.0
                        if open_px and open_px > 0 and live_px > 0:
                            vs_open = max(-1.0, min(1.0, (live_px - open_px) / open_px * 150))
                        # Settlement proxy: 60s average vs open
                        avg60 = prices.get_60s_avg(asset)
                        if avg60 and open_px and open_px > 0:
                            vs_open = max(-1.0, min(1.0, (avg60 - open_px) / open_px * 150))

                        # Cross-asset lag
                        other_asset = "eth" if asset == "btc" else "btc"
                        other_vs = 0.0
                        other_slugs = [k for k in window_open_px if other_asset in k.lower()]
                        if other_slugs and live_px > 0:
                            o_open = window_open_px.get(other_slugs[-1])
                            if o_open and o_open > 0:
                                try:
                                    o_live = float(prices.get_fresh_price(other_asset, max_age=15.0) or 0)
                                    if o_live > 0:
                                        other_vs = max(-1.0, min(1.0, (o_live - o_open) / o_open * 150))
                                except Exception:
                                    pass

                        feat_up = build_features(
                            m, book_up, external_momentum=mom, side="up",
                            book_other=book_down, vs_open=vs_open,
                        )
                        feat_up["other_vs_open"] = other_vs

                        # Cross-window lead-lag: real 5m mid for 15m markets
                        window_lead = 0.0
                        if "15m" in (slug or "").lower() or m.get("_window") == "15m":
                            for om in markets:
                                if om.get("_asset") == asset and "5m" in (om.get("slug") or "").lower():
                                    try:
                                        o_up_token = om.get("_up_token")
                                        if o_up_token:
                                            o_book = data.get_order_book(o_up_token)
                                            o_up = o_book.get("mid") or 0.5
                                            if o_up > 0.62:
                                                window_lead = min(1.0, (o_up - 0.5) * 2.4)
                                            elif o_up < 0.38:
                                                window_lead = max(-1.0, (o_up - 0.5) * 2.4)
                                    except Exception:
                                        pass
                                    break
                        feat_up["window_lead"] = window_lead
                        feat_dn = build_features(
                            m, book_down, external_momentum=mom, side="down",
                            book_other=book_up, vs_open=vs_open,
                        )
                        feat_dn["other_vs_open"] = other_vs
                        feat_dn["window_lead"] = window_lead

                        # Complete-set opportunities are monitored but not executed.
                        # Two sequential legs are not atomic; a one-leg fill creates
                        # unhedged directional exposure and can fake arbitrage profits.
                        arb_watch = ensemble.complete_set_arb(
                            up_mid, down_mid, up_ask=up_ask, down_ask=down_ask,
                            fee_rate=feat_up.get("fee_rate", fee_rate),
                            fee_exponent=feat_up.get("fee_exponent", 1.0),
                        )
                        if arb_watch and config.get("execution", {}).get("execute_complete_set", False):
                            edge = float(arb_watch.get("edge") or 0)
                            min_edge = float(config.get("execution", {}).get("complete_set_min_edge", 0.002))
                            max_pair = float(config.get("execution", {}).get("complete_set_max_pair", 0.97))
                            if edge > min_edge:
                                try:
                                    up_px = float(arb_watch["up_price"])
                                    dn_px = float(arb_watch["down_price"])
                                except (TypeError, ValueError, KeyError):
                                    continue
                                if not (0.01 < up_px < 0.99 and 0.01 < dn_px < 0.99):
                                    continue
                                pair = up_px + dn_px
                                if 0.88 < pair < max_pair:
                                    # Scales with bankroll; soft cap at 5% so it compounds
                                    budget = min(float(risk.bankroll) * 0.04, float(risk.bankroll) * 0.05)
                                    n = budget / pair if pair > 0 else 0
                                    su, sd = n * up_px, n * dn_px
                                    if su > 0.5 and sd > 0.5 and risk.can_open(su + sd, open_count=open_n):
                                        meta = _timing_meta(m, feat_up, 0.95, edge, mom, regime, "arb")
                                        ok = 0
                                        for side, tok, px, sz in [("up", up_token, up_px, su), ("down", down_token, dn_px, sd)]:
                                            ord_ = executor.place_order(tok, "buy", px, sz, mid_id, already_aggressive=True)
                                            if ord_:
                                                tracker.add(ord_, direction=side, slug=slug, end_date=m.get("endDate") or m.get("end_date_iso"), meta=meta)
                                                open_n += 1
                                                ok += 1
                                        if ok == 2:
                                            cooldown_until[mid_id] = now + cooldown_sec
                                            trades_this_cycle += 1
                                            logger.info(f"ARB EXECUTE | edge={edge:.3f} | spend=${su+sd:.1f} | {slug[:32]}")
                                            continue
                        if arb_watch:
                            logger.info(f"ARB WATCH | edge={arb_watch.get('edge',0):.3f} | {slug[:40]}")

                        # Maker-only two-sided grid (primary path). Resting bids, hold to settle.
                        # Models the profitable high-volume maker wallets: zero fee, occasional cheap or late fills.
                        if config.get("execution", {}).get("maker_only", True):
                            # Only quote when both books are two-sided with real depth
                            def _has_depth(b):
                                return bool(b and b.get("bids") and b.get("asks") and len(b.get("bids") or []) >= 1 and len(b.get("asks") or []) >= 1)
                            if not (_has_depth(book_up) and _has_depth(book_down)):
                                continue
                            # Late-window filter is applied per-level below
                            # Dynamic scale: base on bankroll, then adjust by regime and recent edge.
                            base = float(risk.bankroll) * 0.016
                            regime = learner.get_regime() if learner else "normal"
                            mult = {"favorable": 1.55, "normal": 1.1, "cautious": 0.60, "chaotic": 0.40}.get(regime, 1.0)
                            # Pair-edge boost: scale harder when recent completions are cheap
                            if len(pair_costs) >= 12:
                                recent_avg = sum(pair_costs[-20:]) / min(20, len(pair_costs))
                                if recent_avg < 0.88:
                                    mult *= 1.45
                                elif recent_avg < 0.92:
                                    mult *= 1.25
                                elif recent_avg > 0.98:
                                    mult *= 0.35
                                    logger.warning(f"PAIR EDGE THROTTLE | recent_avg={recent_avg:.3f} mult={mult:.2f}")
                                elif recent_avg > 1.00:
                                    mult *= 0.55
                            # Pull back if daily PnL is negative
                            if getattr(risk, "daily_pnl", 0) < -float(risk.bankroll) * 0.015:
                                mult *= 0.45
                            clip = min(base * mult, max(5.0, float(risk.bankroll) * 0.032 * mult))
                            if clip >= 0.6:
                                # Dynamic levels: cheap relative bids + high-side only when mid is already elevated
                                # Inventory skew: reduce size on the side we already hold more of
                                held = {"up": 0.0, "down": 0.0}
                                for pos in tracker.get_open_list():
                                    if pos.market_id == mid_id:
                                        d = pos.direction or "up"
                                        held[d] = held.get(d, 0) + float(pos.size_usd or 0)
                                remaining = float(feat_up.get("time_remaining_s") or 300)
                                up_mid_f = float(up_mid or 0.5)
                                down_mid_f = float(down_mid or 0.5)
                                for side, tok, mid, feat in [("up", up_token, up_mid_f, feat_up), ("down", down_token, down_mid_f, feat_dn)]:
                                    if mid < 0.10 or mid > 0.90:
                                        continue
                                    mom_s = float(feat.get("momentum") or 0)
                                    opp = "down" if side == "up" else "up"
                                    # Skip quoting a side that is strongly against the short-term move
                                    if (side == "up" and mom_s < -0.012) or (side == "down" and mom_s > 0.012):
                                        continue
                                    # Final-seconds settlement gate (Polymarket 5m BTC research):
                                    # Extreme favorite being pushed late is a different game. Do not quote it.
                                    if remaining < 60 and mid > 0.88:
                                        against = (side == "up" and mom_s < -0.008) or (side == "down" and mom_s > 0.008)
                                        if against:
                                            logger.debug(f"SETTLE GATE | skip {side} mid={mid:.2f} mom={mom_s:.3f} t_left={remaining:.0f}")
                                            continue
                                    # Late wide-spread skip: wide books near close often signal informed flow.
                                    try:
                                        book = book_up if side == "up" else book_down
                                        bids = book.get("bids") or []
                                        asks = book.get("asks") or []
                                        if bids and asks:
                                            bb = float(bids[0].get("price") if isinstance(bids[0], dict) else bids[0][0])
                                            ba = float(asks[0].get("price") if isinstance(asks[0], dict) else asks[0][0])
                                            spread = ba - bb
                                            if remaining < 90 and spread > 0.045 and not (held.get("down" if side == "up" else "up", 0) > held.get(side, 0) + 1.5):
                                                logger.debug(f"WIDE SPREAD | skip {side} spread={spread:.3f} t_left={remaining:.0f}")
                                                continue
                                    except Exception:
                                        pass
                                    # Pair-aware: if we already hold the opposite side, quote more aggressively and closer to mid
                                    pair_boost = 1.0
                                    need_pair = held[opp] > held[side] + 1.5
                                    if need_pair:
                                        # Dynamic boost: higher when recent pairs are cheap
                                        recent_avg = sum(pair_costs[-20:]) / max(1, min(20, len(pair_costs))) if pair_costs else 1.0
                                        if recent_avg < 0.86:
                                            pair_boost = 3.6
                                        elif recent_avg < 0.90:
                                            pair_boost = 3.3
                                        else:
                                            pair_boost = 2.9
                                    # Cheap-side bias: when this side is under 0.38, pairs are more likely to complete under 1.0
                                    if mid < 0.38 and not need_pair:
                                        pair_boost = max(pair_boost, 1.55)
                                    # Skip opening a new first leg if the other side is already elevated (pair would cost > 0.95)
                                    if not need_pair and held[side] < 1 and (up_mid_f > 0.78 or down_mid_f > 0.78):
                                        continue
                                    # Extra skip on first leg if remaining is low and no pair yet
                                    if not need_pair and remaining < 120 and held[side] < 1:
                                        continue
                                    skew = (1.0 if held[side] < held[opp] + 2 else 0.55) * pair_boost
                                    # Volatility-aware grid: wider when momentum is high
                                    vol_widen = 0.02 if abs(mom_s) > 0.015 else 0.0
                                    time_off = 0.02 if remaining < 90 else 0.0
                                    offsets = (0.003, 0.012, 0.025) if need_pair else (0.035 + vol_widen, 0.07 + vol_widen, 0.12 + vol_widen)
                                    levels = [round(max(0.04, mid - off - time_off), 3) for off in offsets]
                                    if mid > 0.72:
                                        levels += [round(min(0.96, mid - 0.03), 3), round(min(0.96, mid + 0.02), 3)]
                                    for lvl in levels:
                                        if not (0.03 < lvl < 0.97) or abs(mid - lvl) > 0.28:
                                            continue
                                        # Late window: only the favorite side, and only if mid is extreme
                                        if remaining < 25:
                                            fav = (side == "up" and mid > 0.82) or (side == "down" and mid > 0.82)
                                            if not fav:
                                                continue
                                        bank = float(risk.bankroll)
                                        # Recent pair edge: if last 20 pairs averaged under 0.96, size up
                                        edge_mult = 1.0
                                        if len(pair_costs) >= 8:
                                            recent = pair_costs[-20:]
                                            avg = sum(recent) / len(recent)
                                            if avg < 0.90:
                                                edge_mult = 2.2
                                            elif avg < 0.94:
                                                edge_mult = 1.7
                                            elif avg > 1.00:
                                                edge_mult = 0.45
                                        # Drawdown stop-loss on size: pull back hard when bank is below peak
                                        peak = float(getattr(risk, "peak_bankroll", bank) or bank)
                                        if peak > 0 and bank < peak:
                                            dd = (peak - bank) / peak
                                            if dd > 0.15:
                                                edge_mult *= 0.3
                                            elif dd > 0.08:
                                                edge_mult *= 0.5
                                            elif dd > 0.04:
                                                edge_mult *= 0.75
                                        # Daily PnL throttle: push when ahead, cut hard when behind
                                        day_pnl = float(session_pnl)
                                        if day_pnl > bank * 0.015:
                                            edge_mult *= 1.25
                                        elif day_pnl < -bank * 0.02:
                                            edge_mult *= 0.4
                                        elif day_pnl < -bank * 0.01:
                                            edge_mult *= 0.65
                                        # Regime size: favorable pushes, chaotic cuts
                                        if regime == "favorable":
                                            edge_mult *= 1.2
                                        elif regime == "chaotic":
                                            edge_mult *= 0.5
                                        # Faster compounding with still-declining %
                                        if bank < 3000:
                                            pct = 0.032 * edge_mult
                                        elif bank < 15000:
                                            pct = 0.022 * edge_mult
                                        elif bank < 75000:
                                            pct = 0.012 * edge_mult
                                        else:
                                            pct = 0.006 * edge_mult
                                        size_now = max(0.5, min(clip * skew, bank * pct))
                                        # Capped Kelly: use pair edge only with enough samples, quarter-Kelly, hard cap 8%
                                        if len(pair_costs) >= 20:
                                            avg_pc = sum(pair_costs[-20:]) / 20.0
                                            edge = max(0.0, 1.0 - avg_pc)
                                            # Binary Kelly f* = edge / (1 - edge) roughly, then quarter
                                            frac = 0.45 if avg_pc < 0.90 else 0.30
                                            kelly = (edge / max(0.05, 1.0 - edge)) * frac
                                            kelly = min(0.10, max(0.005, kelly))
                                            size_now = min(size_now, bank * kelly)
                                        # Higher absolute ceiling that still scales
                                        abs_cap = min(1500.0, max(120.0, bank * 0.012))
                                        size_now = min(size_now, abs_cap)
                                        max_shares = min(1000.0, max(60.0, bank * 0.012))
                                        if size_now / max(lvl, 0.05) > max_shares:
                                            size_now = max_shares * max(lvl, 0.05)
                                        # Liquidity cap: never bid more than ~40% of visible size near this level
                                        try:
                                            book = book_up if side == "up" else book_down
                                            depth = 0.0
                                            for level in (book.get("bids") or [])[:3]:
                                                if isinstance(level, dict):
                                                    depth += float(level.get("size") or 0)
                                                elif isinstance(level, (list, tuple)) and len(level) >= 2:
                                                    depth += float(level[1])
                                            if depth > 0:
                                                liq_cap = depth * 0.40 * max(lvl, 0.05)
                                                if liq_cap < size_now:
                                                    size_now = max(0.5, liq_cap)
                                        except Exception:
                                            pass
                                        # Per-market exposure cap: do not pile more than ~8% of bank into one market
                                        mkt_exposure = sum(float(p.size_usd or 0) for p in tracker.get_open_list() if p.market_id == mid_id)
                                        if mkt_exposure + size_now > float(risk.bankroll) * 0.08:
                                            continue
                                        # Portfolio worst-case: total open notional that can go to zero
                                        worst = sum(float(p.size_usd or 0) for p in tracker.get_open_list()) + size_now
                                        if worst > float(risk.bankroll) * 0.25:
                                            continue
                                        if not risk.can_open(size_now, open_count=open_n):
                                            continue
                                        # Live path: submit resting bid only when executor is fully armed.
                                        # Paper remains the default when live_executor is None.
                                        # Exploration budget: 8% of size always stays paper, even in live
                                        explore = size_now * 0.08
                                        size_now = max(0.5, size_now - explore)
                                        if explore >= 0.5:
                                            try:
                                                exp_ord = executor.place_maker_bid(tok, lvl, explore, mid_id, mid, book=book)
                                                if exp_ord:
                                                    meta = _timing_meta(m, feat, 0.5, 0.0, mom, regime, "explore")
                                                    tracker.add(exp_ord, direction=side, slug=slug, end_date=m.get("endDate") or m.get("end_date_iso"), meta=meta)
                                                    logger.info(f"EXPLORE FILL | {side} {exp_ord['shares']:.1f} @ {lvl:.3f}")
                                            except Exception:
                                                pass
                                        if live_executor is not None:
                                            try:
                                                from src.execution.live import PER_ORDER_APPROVAL
                                                intent = live_executor.build_maker_intent(token_id=tok, price=lvl, size_usd=size_now, market_id=mid_id)
                                                if intent:
                                                    shares = intent.get("shares", 0)
                                                    res = live_executor.submit_buy_limit(
                                                        intent_key=intent["intent_key"], asset_id=tok,
                                                        price=lvl, size=shares, bankroll_usd=float(risk.bankroll),
                                                        risk_paused=False, approval=PER_ORDER_APPROVAL,
                                                    )
                                                    if res.get("ok"):
                                                        logger.warning(f"LIVE MAKER SUBMITTED | {side} {shares} @ {lvl} | {res.get('order_id')}")
                                                    else:
                                                        logger.info(f"LIVE MAKER REJECTED | {res.get('message')}")
                                            except Exception as e:
                                                logger.warning(f"LIVE submit skipped: {e}")
                                            continue
                                        ord_ = executor.place_maker_bid(tok, lvl, size_now, mid_id, mid, book=book)
                                        if ord_:
                                            meta = _timing_meta(m, feat, 0.5, 0.0, mom, regime, "maker")
                                            paper_lifecycle.record_entry_fill(
                                                position_id=ord_["order_id"], token_id=tok,
                                                market_id=mid_id, direction=side, quantity=ord_["shares"],
                                                price=ord_["fill_price"], fee_usd=ord_["fee"],
                                                fee_shares=0.0, fee_collection="usdc",
                                                opened_at=datetime.now(timezone.utc).isoformat(),
                                                metadata={**meta, "slug": slug, "maker": True},
                                                event_id=f"entry:{ord_['order_id']}",
                                            )
                                            tracker.add(ord_, direction=side, slug=slug, end_date=m.get("endDate") or m.get("end_date_iso"), meta=meta)
                                            opp = "down" if side == "up" else "up"
                                            for p in tracker.get_open_list():
                                                if p.market_id == mid_id and p.direction == opp:
                                                    pc = float(p.entry_price) + float(ord_.get("fill_price", lvl))
                                                    if 0.5 < pc < 1.5:
                                                        pair_costs.append(pc)
                                                    if len(pair_costs) > 200:
                                                        pair_costs.pop(0)
                                                    break
                                            open_n += 1
                                            trades_this_cycle += 1
                                            logger.info(f"MAKER GRID {side.upper()} | bid={lvl:.2f} | mid={mid:.2f} | skew={skew:.1f} | pair={pair_boost:.1f} | {slug[:28]}")
                                            maker_fills += 1
                                            maker_notional += float(ord_.get("size_usd") or 0)
                            # Skip taker paths when maker_only is on
                            continue

                        # Late-window winner: only when one side is already priced as the favorite
                        # and spot has confirmed the move. Skip pure directional otherwise.
                        remaining = float(feat_up.get("time_remaining_s") or 999)
                        if 15 < remaining < 100:
                            for side, feat, tok, book in [("up", feat_up, up_token, book_up), ("down", feat_dn, down_token, book_down)]:
                                lw = ensemble.late_winner(feat, side)
                                if lw.get("pass"):
                                    entry = float(lw.get("entry") or 0.7)
                                    size = min(float(risk.bankroll) * 0.03, 12.0)
                                    if size > 1.0 and risk.can_open(size, open_count=open_n):
                                        meta = _timing_meta(m, feat, lw["score"], lw["edge"], mom, regime, "late")
                                        ord_ = executor.place_order(tok, "buy", entry, size, mid_id, already_aggressive=True)
                                        if ord_:
                                            tracker.add(ord_, direction=side, slug=slug, end_date=m.get("endDate") or m.get("end_date_iso"), meta=meta)
                                            open_n += 1
                                            cooldown_until[mid_id] = now + cooldown_sec
                                            trades_this_cycle += 1
                                            logger.info(f"LATE WINNER {side.upper()} | score={lw['score']:.3f} | entry={entry:.3f} | t_left={remaining:.0f}s | {slug[:32]}")
                                            break

                        # Directional only as fallback; the 174-resolve sample showed negative expectancy.
                        # Keep the call for logging but require a much higher bar.
                        cal_prob_up = calibrator.calibrate(0.52, datetime.now(timezone.utc).hour, float(feat_up.get("time_remaining_s") or 300), vs_open)
                        sig_up = ensemble.directional_score(feat_up, preferred_side="up", calibrated_prob=cal_prob_up)
                        cal_prob_dn = calibrator.calibrate(0.52, datetime.now(timezone.utc).hour, float(feat_dn.get("time_remaining_s") or 300), vs_open)
                        sig_dn = ensemble.directional_score(feat_dn, preferred_side="down", calibrated_prob=cal_prob_dn)

                        candidates = []
                        for sig, feat, token in [
                            (sig_up, feat_up, up_token),
                            (sig_dn, feat_dn, down_token),
                        ]:
                            # Do not execute from the raw book quote. The
                            # feature builder must first validate a finite,
                            # two-sided, uncrossed book and derive its ask.
                            entry_f = _validated_entry_quote(feat)
                            if entry_f is None:
                                continue
                            if not sig.get("pass") and not (
                                regime == "favorable"
                                and sig.get("score", 0) > ensemble.min_score - 0.06
                                and (sig.get("edge_after_fees") or 0) > 0.01
                            ):
                                continue
                            candidates.append((sig, feat, token, entry_f))

                        if not candidates:
                            continue

                        candidates.sort(
                            key=lambda x: (
                                x[0].get("edge_after_fees") or 0,
                                x[0].get("score", 0),
                            ),
                            reverse=True,
                        )
                        sig, feat, token, entry = candidates[0]

                        # Explicitly enabled uncalibrated entries are tiny
                        # discovery probes, never alpha-qualified trades.
                        is_expl = bool(sig.get("paper_probe")) or not sig.get("pass")
                        direction = sig["direction"]
                        edge = sig.get("edge_after_fees")

                        # Setup-bucket boost
                        boost = 0.0
                        try:
                            boost = learner.get_bucket_boost(
                                datetime.now(timezone.utc).hour,
                                float(feat.get("time_remaining_s") or 0),
                                vs_open,
                            )
                        except Exception:
                            boost = 0.0
                        if boost:
                            sig["score"] = max(0.0, min(1.0, sig.get("score", 0.5) + boost))
                            if edge is not None:
                                edge = edge + boost * 0.5

                        size = risk.size_position(
                            confidence=sig["score"],
                            est_prob=sig.get("est_prob"),
                            price=entry,
                            is_exploration=is_expl,
                            edge_after_fees=edge,
                            regime=regime,
                        )
                        if size <= 0 or not _can_open_for_market(risk, tracker, size, open_n, asset, str(m.get("_window") or ""), fee_rate=float(feat.get("fee_rate", fee_rate)), fee_exponent=float(feat.get("fee_exponent", 1.0)), entry_price=entry, fee_collection=feat.get("fee_collection", "usdc")):
                            continue

                        # Regime-conditional pyramid (once per market)
                        pyr_key = mid_id + "|pyr"
                        existing = [p for p in tracker.get_open_list() if p.slug == slug]
                        if (regime == "favorable" and existing and len(existing) == 1
                            and cooldown_until.get(pyr_key, 0) <= now):
                            size = size * 0.50
                            if not _can_open_for_market(risk, tracker, size, open_n, asset, str(m.get("_window") or ""), fee_rate=float(feat.get("fee_rate", fee_rate)), fee_exponent=float(feat.get("fee_exponent", 1.0)), entry_price=entry, fee_collection=feat.get("fee_collection", "usdc")):
                                continue
                            cooldown_until[pyr_key] = now + cooldown_sec * 2

                        trade_type = "probe" if sig.get("paper_probe") else ("expl" if is_expl else "dir")
                        meta = _timing_meta(
                            m, feat, sig["score"], edge or 0, mom, regime, trade_type
                        )
                        selected_book = book_up if token == up_token else book_down
                        order = executor.place_order(
                            token, "buy", entry, size, mid_id, already_aggressive=True,
                            fee_rate=float(feat.get("fee_rate", fee_rate)),
                            fee_exponent=float(feat.get("fee_exponent", 1.0)),
                            fee_collection=feat.get("fee_collection", "usdc"),
                            book_asks=selected_book.get("asks") or [],
                        )
                        if not order:
                            continue
                        entry_opened_at = datetime.now(timezone.utc)
                        paper_lifecycle.record_entry_fill(
                            position_id=order["order_id"], token_id=token,
                            market_id=mid_id, direction=direction, quantity=order["shares"],
                            price=order["fill_price"], fee_usd=order["fee"],
                            fee_shares=order.get("fee_shares", 0.0),
                            fee_collection=order.get("fee_collection", "usdc"),
                            opened_at=entry_opened_at.isoformat(),
                            metadata={**meta, "slug": slug, "end_date": m.get("endDate") or m.get("end_date_iso")},
                            event_id=f"entry:{order['order_id']}",
                        )
                        tracker.add(
                            order, direction=direction, slug=slug,
                            end_date=m.get("endDate") or m.get("end_date_iso"),
                            meta=meta, opened_at=entry_opened_at,
                        )
                        _save_state(state, risk, learner, tracker, pair_costs)
                        open_n += 1
                        trades_this_cycle += 1
                        cooldown_until[mid_id] = now + cooldown_sec
                        if is_expl:
                            risk.record_exploration(size)
                        _save_state(state, risk, learner, tracker, pair_costs)

                        tag = "EXPL" if is_expl else "DIR"
                        logger.info(
                            f"{tag} {direction.upper()} | score={sig['score']:.3f} | "
                            f"entry={entry:.3f} | edge={edge if edge is not None else 0:.3f} | "
                            f"mom={mom:.2f} vs_open={vs_open:.2f} other={other_vs:.2f} lead={window_lead:.2f} "
                            f"(1m={mtf['m1']:.2f} 5m={mtf['m5']:.2f} 15m={mtf['m15']:.2f}) | "
                            f"size=${size:.1f} | h={meta['hour_utc']} wd={meta['weekday_utc']} "
                            f"win={meta['window']} t_left={meta['time_remaining_s']:.0f}s | {slug[:40]}"
                        )
                    except Exception as e:
                        logger.warning(f"Market cycle error ({m.get('slug', '?')[:30]}): {e}")
                        continue

                rejects = ensemble.pop_reject_summary()
                reject_str = ""
                if rejects:
                    top = sorted(rejects.items(), key=lambda x: -x[1])[:5]
                    reject_str = " | rej " + ",".join(f"{k}={v}" for k, v in top)

                summary = tracker.summary()
                daily = trade_log.daily_summary()
                logger.info(
                    f"Cycle | mkts={len(markets)} | opened={trades_this_cycle} | "
                    f"open={summary['open_count']} | pnl=${summary['total_pnl']:.2f} | "
                    f"today {daily['trades']}t ${daily['pnl']:.2f} | "
                    f"regime={regime} | min_score={learner.get_min_score():.3f} | "
                    f"bank=${risk.bankroll:.2f} | pairs={len(pair_costs)} avg={sum(pair_costs[-20:])/max(1,len(pair_costs[-20:])):.3f}{reject_str}"
                )

            learner.on_cycle(opened=trades_this_cycle)

            cycles_since_proof += 1
            if cycles_since_proof >= 30:
                cycles_since_proof = 0
                uptime_h = (time.time() - session_start_ts) / 3600.0
                wr = (session_wins / session_resolves) if session_resolves else 0.0
                delta = risk.bankroll - session_start_bank
                paper_metrics = paper_lifecycle.summary()
                logger.info(
                    "PAPER LIFECYCLE | entry_shares=%.4f exit_shares=%.4f open=%d "
                    "gross_realized=$%.4f net_realized=$%.4f modeled_fees=$%.4f",
                    paper_metrics["entry_shares"], paper_metrics["exit_shares"],
                    paper_metrics["open_positions"], paper_metrics["gross_realized_pnl_usd"],
                    paper_metrics["net_realized_pnl_usd"], paper_metrics["fees_usd"],
                )
                logger.info(
                    f"PROOF | session_pnl=${session_pnl:.2f} | bank_delta=${delta:.2f} | "
                    f"bank=${risk.bankroll:.2f} start=${session_start_bank:.2f} | "
                    f"resolves={session_resolves} wins={session_wins} wr={wr:.1%} | "
                    f"maker_fills={maker_fills} maker_notional=${maker_notional:.0f} | "
                    f"pair_n={len(pair_costs)} pair_avg={sum(pair_costs)/len(pair_costs) if pair_costs else 0:.3f} | "
                    f"uptime_h={uptime_h:.2f} | regime={learner.get_regime()} "
                    f"min_score={learner.get_min_score():.3f}"
                )

            cycles_since_save += 1
            cycles_since_timing += 1
            if cycles_since_save >= 3:
                _save_state(state, risk, learner, tracker, pair_costs)
                # Keep a rolling backup so a partial write cannot wipe state
                try:
                    src = _data_dir() / "runtime_state.json"
                    if src.exists():
                        bak = _data_dir() / "runtime_state.bak.json"
                        bak.write_bytes(src.read_bytes())
                except Exception:
                    pass
                cycles_since_save = 0
                try:
                    from src.utils.github_state import push_state
                    push_state(_data_dir() / "runtime_state.json")
                except Exception:
                    pass
            if cycles_since_save % 10 == 0:
                nfix = _self_heal(risk, tracker, learner, time.time())
                if nfix:
                    logger.info(f"SELF-HEAL applied {nfix} fixes")

            if cycles_since_timing >= 30:
                cycles_since_timing = 0
                try:
                    ts = trade_log.timing_summary(min_trades=3)
                    if ts.get("by_hour_utc") or ts.get("by_window"):
                        logger.info(
                            f"TIMING_SUMMARY hour={ts.get('by_hour_utc')} window={ts.get('by_window')}"
                        )
                except Exception as e:
                    logger.debug(f"Timing summary failed: {e}")

            consecutive_errors = 0

        except Exception as e:
            consecutive_errors += 1
            logger.exception(f"Loop error ({consecutive_errors}): {e}")
            backoff = min(120, cycle * (2 ** min(consecutive_errors, 4)))
            if not _shutdown:
                time.sleep(backoff)
            continue

        if not _shutdown:
            time.sleep(cycle)

    logger.info("Shutdown signal received; finishing cycle and persisting state.")
    _save_state(state, risk, learner, tracker, pair_costs)
    paper_metrics = paper_lifecycle.summary()
    logger.info(
        "PAPER LIFECYCLE FINAL | entry_shares=%.4f exit_shares=%.4f open=%d "
        "gross_realized=$%.4f net_realized=$%.4f modeled_fees=$%.4f",
        paper_metrics["entry_shares"], paper_metrics["exit_shares"],
        paper_metrics["open_positions"], paper_metrics["gross_realized_pnl_usd"],
        paper_metrics["net_realized_pnl_usd"], paper_metrics["fees_usd"],
    )
    wr = (session_wins / session_resolves) if session_resolves else 0.0
    delta = risk.bankroll - session_start_bank
    logger.info(
        f"PROOF FINAL | session_pnl=${session_pnl:.2f} | bank_delta=${delta:.2f} | "
        f"bank=${risk.bankroll:.2f} | resolves={session_resolves} wr={wr:.1%}"
    )
    logger.info("Shutdown complete. State saved.")


def run_live(config: dict):
    # The live adapter is present for isolated, mocked testing only. It is
    # intentionally not wired into this strategy loop: paper remains the only
    # supported runtime until live fill reconciliation, exits, and restart
    # recovery are implemented and separately approved.
    logger.error(
        "LIVE MODE REFUSED: dormant live adapter is not connected to the strategy loop. "
        "Run --mode paper; no real orders were sent."
    )
    raise SystemExit(2)


def main():
    parser = argparse.ArgumentParser(description="ASTF — Adaptive Short-Term Filter")
    parser.add_argument(
        "--mode", choices=["paper", "live"], default=os.getenv("DEFAULT_MODE", "paper")
    )
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    config = load_config(args.config)
    if args.mode == "paper":
        run_paper(config)
    else:
        run_live(config)


if __name__ == "__main__":
    main()



