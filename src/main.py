import argparse
import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path
from pprint import pformat
from typing import Any, Callable

import ccxt
from dotenv import load_dotenv
from langgraph.graph import END, StateGraph

from adapters.nexus_adapter import get_nexus_adapter
from agents.governance.policy_orchestrator import PolicyOrchestratorAgent
from agents.governance.risk_guard import RiskGuardAgent
from agents.liquidity_order_flow import LiquidityOrderFlowAgent
from agents.market_scan import MarketScanAgent
from agents.monetary_sentinel import MonetarySentinelAgent
from agents.news_narrative_miner import NewsNarrativeMinerAgent
from agents.pattern_recognition_bot import PatternRecognitionBotAgent
from agents.pro_bias_analyst import ProBiasAnalystAgent
from agents.retail_hype_tracker import RetailHypeTrackerAgent
from agents.risk_management import RiskManagementAgent
from agents.statistical_alpha_engine import StatisticalAlphaEngineAgent
from agents.technical_ta_engine import TechnicalTaEngineAgent
from agents.whale_behavior_analyst import WhaleBehaviorAnalystAgent
from config.agent_run_mode import is_agent_llm_mode
from config.app_settings import apply_strategy_env_defaults_from_settings, load_app_settings
from config.fund_policy import load_fund_policy
from config.llm_env import require_llm_key
from config.run_mode import RunMode, load_run_mode
from flow_log import FlowEventRepo, get_flow_repo, set_flow_repo
from leadpage_local_scan import append_local_scan_result
from llm.portfolio_llm import llm_portfolio_execute, llm_portfolio_proposal
from market.universe import augment_universe_with_oi, select_universe_from_tickers
from nexus_data.adanos import adanos_feeds_enabled, fetch_adanos_crypto_sentiment_bundle
from nexus_data.client import NexusDataClient
from nexus_data.feeds import (
    fetch_nexus_global_bundle,
    nexus_feeds_enabled,
    oi_ccxt_candidates,
)
from run_index import append_run_index
from runs_retention import enforce_backtests_retention, enforce_runs_retention
from schemas.flow_events import FlowEvent
from schemas.state import HedgeFundState, initial_hedge_fund_state
from schemas.tier0_contract import build_tier0_contract_json
from telemetry.logger import LogPublisher, get_log_publisher, set_log_publisher
from tier1 import effective_portfolio_desk_bridge
from trading.desk_inputs import quant_analysis_for_portfolio
from workflow.desk_debate import desk_debate
from workflow.routing import route_after_risk_guard, route_after_risk_guard_mapping
from workflow.weighted_arbitrator import weighted_arbitrator_node

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
logger = logging.getLogger(__name__)
load_dotenv()
apply_strategy_env_defaults_from_settings(load_app_settings())


def _emit_flow(repo: FlowEventRepo | None, event: FlowEvent) -> None:
    if repo:
        repo.emit(event)


def _reasoning_entry(
    *,
    node: str,
    thought: str,
    decision: Any | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified reasoning payload for state + FlowEvent."""
    detail = thought.strip() if isinstance(thought, str) else str(thought)
    return {
        "node": node,
        "reasoning_chain": detail,
        "thought_process": detail,
        "decision": decision,
        "extra": extra or {},
    }


NodeFn = Callable[[HedgeFundState], dict[str, Any]]


def _tier0_nexus_context(state: HedgeFundState) -> dict[str, Any] | None:
    sm = state.get("shared_memory")
    if not isinstance(sm, dict):
        return None
    nx = sm.get("nexus")
    return nx if isinstance(nx, dict) else None


def _flow_bt_extra(state: HedgeFundState) -> dict[str, Any]:
    """Attach synthetic bar step/time to FlowEvents during backtest (for UI timelines)."""
    sm = state.get("shared_memory")
    if not isinstance(sm, dict):
        return {}
    bt = sm.get("backtest")
    if not isinstance(bt, dict):
        return {}
    out: dict[str, Any] = {}
    if "step" in bt:
        out["bar_step"] = bt["step"]
    if "run_id" in bt:
        out["backtest_run_id"] = bt["run_id"]
    ticker = state.get("ticker")
    md = state.get("market_data") or {}
    if isinstance(ticker, str) and isinstance(md, dict):
        pair = md.get(ticker)
        if isinstance(pair, dict):
            ohlcv = pair.get("ohlcv")
            if isinstance(ohlcv, list) and ohlcv:
                last = ohlcv[-1]
                if isinstance(last, (list, tuple)) and len(last) > 0:
                    try:
                        ts_ms = float(last[0])
                        out["bar_ts_ms"] = ts_ms
                        out["bar_time_utc"] = time.strftime(
                            "%Y-%m-%d %H:%M UTC",
                            time.gmtime(ts_ms / 1000.0),
                        )
                    except (TypeError, ValueError, OSError):
                        pass
    return out


def _instrument_node(node_name: str, node_fn: NodeFn) -> NodeFn:
    """Wrap graph nodes with start/end + reasoning telemetry."""

    def _compact_decision(decision: Any) -> Any:
        """Reduce low-value bulk in flow logs (events.jsonl) while keeping auditability."""

        try:
            detail = load_app_settings().flow.detail
        except Exception:
            detail = "standard"
        if detail == "full":
            return decision
        if not isinstance(decision, dict):
            return decision

        d = dict(decision)

        # Common bulk: tool_events with large `result` payloads.
        if isinstance(d.get("params"), dict) and isinstance(d["params"].get("tool_events"), list):
            if detail in {"standard", "compact"}:
                te_out = []
                for ev in d["params"]["tool_events"]:
                    if not isinstance(ev, dict):
                        continue
                    ev2 = {k: ev.get(k) for k in ("name", "wire_name", "args") if k in ev}
                    if detail == "standard":
                        # Keep a tiny hint that a result existed, without storing it.
                        ev2["result_omitted"] = True
                    te_out.append(ev2)
                d["params"] = dict(d["params"])
                d["params"]["tool_events"] = te_out

        # Drop giant strategy context blobs in compact mode.
        if detail == "compact" and "strategy_context" in d:
            d.pop("strategy_context", None)

        return d

    def wrapped(state: HedgeFundState) -> dict[str, Any]:
        repo = get_flow_repo()
        run_id = getattr(repo, "run_id", None) if repo else None
        bt_x = _flow_bt_extra(state)
        _emit_flow(
            repo,
            FlowEvent.node_start(node_name, run_id=run_id, ticker=state.get("ticker"), **bt_x),
        )
        try:
            out = node_fn(state)
        except Exception as e:
            _emit_flow(
                repo,
                FlowEvent.node_end(
                    node_name,
                    run_id=run_id,
                    summary="error",
                    error=str(e),
                    **bt_x,
                ),
            )
            raise

        output_keys = list(out.keys())
        _emit_flow(
            repo,
            FlowEvent.node_end(
                node_name,
                run_id=run_id,
                summary="ok",
                output_keys=output_keys,
                **bt_x,
            ),
        )
        for entry in out.get("reasoning_logs") or []:
            flow_extra: dict[str, Any] = dict(bt_x)
            ent_ex = entry.get("extra")
            if isinstance(ent_ex, dict) and ent_ex:
                flow_extra = {**ent_ex, **flow_extra}
            _emit_flow(
                repo,
                FlowEvent.reasoning(
                    agent=str(entry.get("node", node_name)),
                    role="agent",
                    thought=str(entry.get("thought_process", "")),
                    decision=_compact_decision(entry.get("decision")),
                    run_id=run_id,
                    node=node_name,
                    **flow_extra,
                ),
            )
        return out

    return wrapped


def _final_state_summary(state: HedgeFundState) -> dict[str, Any]:
    """Compact summary for INFO logs."""
    market_data = state.get("market_data") or {}
    market_context = state.get("market_context") or []
    reasoning_logs = state.get("reasoning_logs") or []
    risk_report = state.get("risk_report") or {}
    execution_result = state.get("execution_result") or {}
    proposal = state.get("proposal") or {}
    return {
        "ticker": state.get("ticker"),
        "run_mode": state.get("run_mode"),
        "is_vetoed": state.get("is_vetoed"),
        "veto_reason": state.get("veto_reason"),
        "risk_status": risk_report.get("status"),
        "execution_status": execution_result.get("status"),
        "proposal_status": proposal.get("status"),
        "market_symbols_count": len(market_data),
        "market_context_count": len(market_context),
        "reasoning_logs_count": len(reasoning_logs),
    }


def market_scan(state: HedgeFundState) -> dict[str, Any]:
    logger.debug("Running market_scan node with state: %s", state)
    ticker = state.get("ticker")
    if not ticker or not isinstance(ticker, str):
        logger.error("Invalid or missing ticker, using default BTC/USDT")
        ticker = "BTC/USDT"

    data = dict(state.get("market_data") or {})
    run_mode = str(state.get("run_mode") or "paper").lower()
    s = load_app_settings()
    desired_universe_size = int(s.market.universe_size)
    requested = list(s.market.universe_symbols)

    sm_out = dict(state.get("shared_memory") or {})

    if run_mode == RunMode.BACKTEST.value:
        # Backtest: deterministic offline path. Nexus via HistoricalNexusProvider only.
        meme_coins: list[dict[str, Any]] = []
        if ticker not in data:
            data[ticker] = {"status": "backtest", "note": "no market_data provided"}
        universe = requested or list(data.keys()) or [ticker]
        universe = [ticker] + [s for s in universe if s != ticker]
        universe = universe[: max(1, desired_universe_size)]
        pairs = [
            [a, b]
            for a, b in select_universe_from_tickers(None, primary=ticker, size=len(universe)).pairs
        ]
        as_of_ms = None
        bt = sm_out.get("backtest")
        if isinstance(bt, dict) and bt.get("window_last_ts_ms") is not None:
            try:
                as_of_ms = int(float(bt["window_last_ts_ms"]))
            except (TypeError, ValueError):
                as_of_ms = None
        existing_nexus = sm_out.get("nexus")
        seeded = isinstance(existing_nexus, dict) and bool(existing_nexus.get("endpoints"))
        try:
            if seeded:
                nexus_attached = True
                nexus_source = str(existing_nexus.get("source") or "seeded")
            else:
                from nexus_data.provider import resolve_nexus_provider

                hist = resolve_nexus_provider(run_mode=run_mode)
                sm_out["nexus"] = hist.get_bundle(
                    as_of_ms=as_of_ms,
                    universe=universe,
                    market_data=data,
                    primary=ticker,
                )
                nexus_attached = True
                nexus_source = "historical"
        except Exception as e:
            logger.warning("Historical Nexus provider failed: %s", e)
            nexus_attached = False
            nexus_source = "historical"
        scan_decision: dict[str, Any] = {
            "symbols": len(data),
            "meme_candidates": len(meme_coins),
            "universe_source": "backtest_provided",
            "nexus_attached": nexus_attached,
            "nexus_source": nexus_source,
        }
    else:
        agent = MarketScanAgent(testnet=True)
        markets_keys = set(agent.exchange.markets.keys())
        tickers = None
        try:
            tickers = agent.exchange.fetch_tickers()
        except Exception:
            tickers = None
        try:
            data[ticker] = agent.fetch_data(ticker)
            logger.debug("Fetched data for %s: %s", ticker, data[ticker])
        except Exception as e:
            logger.error("Failed to fetch data for %s: %s", ticker, e)
            data[ticker] = {"status": "error", "error": str(e)}

        try:
            data[ticker]["nexus_depth"] = get_nexus_adapter().fetch_market_depth(
                symbol=ticker,
                limit=5,
            )
        except Exception as e:
            data[ticker]["nexus_depth"] = {"status": "error", "error": str(e)}

        meme_coins = agent.scan_meme_coins()
        for coin in meme_coins[:2]:
            if coin["symbol"] in agent.exchange.markets:
                try:
                    data[coin["symbol"]] = agent.fetch_data(coin["symbol"])
                except Exception as e:
                    logger.error("Failed to fetch data for %s: %s", coin["symbol"], e)
                    data[coin["symbol"]] = {"status": "error", "error": str(e)}

        nexus_bundle: dict[str, Any] | None = None
        nxc: NexusDataClient | None = None
        gb: dict[str, Any] = {}
        oi_ccxt: list[str] = []
        universe_source = "tickers_volume_rank"

        if nexus_feeds_enabled():
            try:
                nxc = NexusDataClient()
                gb = fetch_nexus_global_bundle(nxc)
                oi_ccxt = oi_ccxt_candidates(gb)
            except Exception as e:
                logger.warning("Nexus global feeds failed: %s", e)
                gb = {"endpoints": {}, "errors": [str(e)], "fetched_at_epoch": time.time()}
                oi_ccxt = []

        if requested:
            universe = [ticker] + [s for s in requested if s != ticker]
            universe = universe[: max(1, desired_universe_size)]
            pairs = [[a, b] for i, a in enumerate(universe) for b in universe[i + 1 :]][:21]
            universe_source = "env_aimm_universe"
        else:
            sel = augment_universe_with_oi(
                oi_ccxt,
                primary=ticker,
                tickers=tickers,
                size=max(1, desired_universe_size),
                markets=markets_keys,
            )
            universe = sel.universe
            pairs = [[a, b] for a, b in sel.pairs]
            universe_source = sel.source

        for sym in universe:
            if sym not in data and sym in markets_keys:
                try:
                    data[sym] = agent.fetch_data(sym)
                except Exception as e:
                    logger.error("Failed to fetch data for %s: %s", sym, e)
                    data[sym] = {"status": "error", "error": str(e)}
            blob = data.get(sym)
            if isinstance(blob, dict) and "nexus_depth" not in blob and sym in markets_keys:
                try:
                    blob["nexus_depth"] = get_nexus_adapter().fetch_market_depth(
                        symbol=sym, limit=5
                    )
                except Exception as e:
                    blob["nexus_depth"] = {"status": "error", "error": str(e)}

        # Live Nexus via provider (same contract as historical).
        try:
            from nexus_data.provider import resolve_nexus_provider

            live = resolve_nexus_provider(run_mode=run_mode)
            nexus_bundle = live.get_bundle(
                universe=universe,
                market_data=data,
                primary=ticker,
            )
            # Prefer richer global+per merge when feeds already partially loaded
            if gb and (gb.get("endpoints") or {}) and not (nexus_bundle.get("endpoints") or {}):
                nexus_bundle = gb
            sm_out["nexus"] = nexus_bundle
            ne = len(nexus_bundle.get("errors") or [])
            if ne:
                logger.info("Nexus bundle attached with %d partial endpoint errors", ne)
        except Exception as e:
            logger.warning("Live Nexus provider failed: %s", e)
            if gb:
                sm_out["nexus"] = gb
                nexus_bundle = gb
            else:
                nexus_bundle = None

        if adanos_feeds_enabled():
            if nexus_bundle is None:
                nexus_bundle = {
                    "fetched_at_epoch": time.time(),
                    "source": "live",
                    "endpoints": {},
                    "errors": [],
                }
            try:
                adanos_block = fetch_adanos_crypto_sentiment_bundle(universe)
            except Exception as e:
                adanos_block = {"ok": False, "data": None, "error": str(e)}
            nexus_bundle.setdefault("endpoints", {})["adanos_crypto_sentiment"] = adanos_block
            if adanos_block.get("error"):
                nexus_bundle.setdefault("errors", []).append(
                    f"adanos_crypto_sentiment: {adanos_block['error']}"
                )
            sm_out["nexus"] = nexus_bundle

        scan_decision = {
            "symbols": len(data),
            "meme_candidates": len(meme_coins),
            "universe_source": universe_source,
            "nexus_attached": nexus_bundle is not None,
            "nexus_source": "live",
        }

    return {
        "ticker": ticker,
        "universe": universe,
        "universe_pairs": pairs,
        "market_data": data,
        "market_scan": meme_coins,
        "shared_memory": sm_out,
        "market_context": [
            {
                "node": "market_scan",
                "ticker": ticker,
                "symbols": universe,
            }
        ],
        "reasoning_logs": [
            _reasoning_entry(
                node="market_scan",
                thought=(
                    f"Scanned {len(data)} symbols and identified {len(meme_coins)} meme candidates."
                    if run_mode != RunMode.BACKTEST.value
                    else f"Backtest mode: using provided market_data (symbols={len(data)})."
                ),
                decision=scan_decision,
            )
        ],
    }


def policy_orchestrator(state: HedgeFundState) -> dict[str, Any]:
    """Supervisor layer: select policy config/preset across runs (persistent memory)."""
    agent = PolicyOrchestratorAgent()
    out = _run_async(
        agent.process({"run_mode": state.get("run_mode"), "ticker": state.get("ticker")})
    )
    # Initialize paper account snapshot early so downstream nodes (execution_intent) can
    # include cash/position context in a consistent contract.
    sm_out: dict[str, Any] = dict(state.get("shared_memory") or {})
    try:
        if str(state.get("run_mode") or "").lower() == "paper":
            h = get_nexus_adapter().get_portfolio_health(account_id="default")
            snap = h.get("paper_account") if isinstance(h, dict) else None
            if isinstance(snap, dict):
                pos_list = snap.get("positions") or []
                pos_map: dict[str, dict[str, float]] = {}
                if isinstance(pos_list, list):
                    for row in pos_list:
                        if not isinstance(row, dict):
                            continue
                        sym = str(row.get("symbol") or "")
                        if not sym:
                            continue
                        if "qty_signed" in row:
                            pos_map[sym] = {
                                "qty_signed": float(row.get("qty_signed") or 0.0),
                                "avg_entry": float(row.get("avg_entry") or 0.0),
                                "margin_locked_usdt": float(row.get("margin_locked_usdt") or 0.0),
                            }
                        else:
                            pos_map[sym] = {
                                "qty": float(row.get("qty") or 0.0),
                                "avg_entry": float(row.get("avg_entry") or 0.0),
                            }
                sm_out["paper"] = {
                    "cash_usdt": float(snap.get("cash_usdt") or 0.0),
                    "instrument": str(snap.get("instrument") or "spot"),
                    "positions": pos_map,
                    "updated_ts": int(snap.get("updated_ts") or 0),
                }
    except Exception:
        pass
    return {
        "shared_memory": sm_out,
        "policy_decision": out.get("policy_decision") if isinstance(out, dict) else {},
        "reasoning_logs": [
            _reasoning_entry(
                node="policy_orchestrator",
                thought=str(
                    (out.get("reasoning") or {}).get("thought")
                    if isinstance(out, dict)
                    else "Policy orchestrator ran."
                ),
                decision=out.get("policy_decision") if isinstance(out, dict) else {},
            )
        ],
    }


def monetary_sentinel(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = MonetarySentinelAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "monetary_sentinel": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("monetary_sentinel", analysis, ticker)],
        "market_context": [{"node": "monetary_sentinel", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="monetary_sentinel",
                thought="Macro liquidity + systemic beta computed.",
                decision=analysis,
            )
        ],
    }


def news_narrative_miner(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = NewsNarrativeMinerAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "news_narrative_miner": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("news_narrative_miner", analysis, ticker)],
        "market_context": [{"node": "news_narrative_miner", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="news_narrative_miner",
                thought="News narrative miner evaluated systemic shock inputs.",
                decision=analysis,
            )
        ],
    }


def pattern_recognition_bot(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = PatternRecognitionBotAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "pattern_recognition_bot": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("pattern_recognition_bot", analysis, ticker)],
        "market_context": [{"node": "pattern_recognition_bot", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="pattern_recognition_bot",
                thought="Pattern recognition computed setup confidence and regime.",
                decision=analysis,
            )
        ],
    }


def statistical_alpha_engine(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = StatisticalAlphaEngineAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "statistical_alpha_engine": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [
            build_tier0_contract_json("statistical_alpha_engine", analysis, ticker)
        ],
        "market_context": [{"node": "statistical_alpha_engine", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="statistical_alpha_engine",
                thought="Cross-sectional alpha engine executed (stubbed if no Nexus data).",
                decision=analysis,
            )
        ],
    }


def technical_ta_engine(state: HedgeFundState) -> dict[str, Any]:
    """Tier-0 Agent 2.3: OHLCV → TA-Lib bundle (``ta_*`` Tier-1 metric_ids)."""
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    agent = TechnicalTaEngineAgent()
    by_symbol = {sym: agent.analyze(ticker=sym, market_data=md) for sym in universe}
    analysis = by_symbol.get(ticker) or {}
    return {
        "technical_ta_engine": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("technical_ta_engine", analysis, ticker)],
        "market_context": [{"node": "technical_ta_engine", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="technical_ta_engine",
                thought="Classical TA bundle from OHLCV (Tier-0 contract 2.3).",
                decision=analysis,
            )
        ],
    }


def retail_hype_tracker(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = RetailHypeTrackerAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "retail_hype_tracker": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("retail_hype_tracker", analysis, ticker)],
        "market_context": [{"node": "retail_hype_tracker", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="retail_hype_tracker",
                thought="Retail hype and divergence evaluated (stubbed if no Nexus data).",
                decision=analysis,
            )
        ],
    }


def pro_bias_analyst(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = ProBiasAnalystAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "pro_bias_analyst": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("pro_bias_analyst", analysis, ticker)],
        "market_context": [{"node": "pro_bias_analyst", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="pro_bias_analyst",
                thought="Institutional flow regime evaluated (stubbed if no Nexus data).",
                decision=analysis,
            )
        ],
    }


def whale_behavior_analyst(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = WhaleBehaviorAnalystAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "whale_behavior_analyst": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("whale_behavior_analyst", analysis, ticker)],
        "market_context": [{"node": "whale_behavior_analyst", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="whale_behavior_analyst",
                thought="Whale behavior and supply-shock risk evaluated (stubbed if no Nexus data).",
                decision=analysis,
            )
        ],
    }


def liquidity_order_flow(state: HedgeFundState) -> dict[str, Any]:
    ticker = str(state.get("ticker") or "BTC/USDT")
    universe = state.get("universe") or [ticker]
    md = state.get("market_data") or {}
    nx = _tier0_nexus_context(state)
    agent = LiquidityOrderFlowAgent()
    by_symbol = {
        sym: agent.analyze(ticker=sym, market_data=md, nexus_context=nx) for sym in universe
    }
    analysis = by_symbol.get(ticker) or {}
    return {
        "liquidity_order_flow": {"primary": analysis, "by_symbol": by_symbol},
        "tier0_contracts": [build_tier0_contract_json("liquidity_order_flow", analysis, ticker)],
        "market_context": [{"node": "liquidity_order_flow", "analysis": analysis}],
        "reasoning_logs": [
            _reasoning_entry(
                node="liquidity_order_flow",
                thought="Liquidity/order-flow microstructure evaluated.",
                decision=analysis,
            )
        ],
    }


def risk(state: HedgeFundState) -> dict[str, Any]:
    logger.debug("Running risk node with state: %s", state)
    market_data = state.get("market_data") or {}
    valuation_data = state.get("valuation") or {}
    agent = RiskManagementAgent()
    risk_out = agent.analyze(market_data, valuation_data)
    return {
        "risk": risk_out,
        "reasoning_logs": [
            _reasoning_entry(
                node="risk",
                thought="Risk profile generated from market and valuation context.",
                decision=risk_out,
            )
        ],
    }


def _run_async(coro):
    """
    Run async code from a sync LangGraph node.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        # When invoked under an already-running event loop (e.g. tool-calling / hosted runtimes),
        # we cannot safely run another loop in the same thread. Execute the coroutine in a
        # dedicated thread with its own event loop and join.
        out: dict[str, Any] = {}

        def _worker() -> None:
            try:
                out["value"] = asyncio.run(coro)
            except Exception as e:  # noqa: BLE001
                out["error"] = e

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join()
        if "error" in out:
            raise out["error"]
        return out.get("value")
    return asyncio.run(coro)


def _portfolio_agent_kwargs(state: HedgeFundState) -> dict[str, Any]:
    """Pass simulated position qty into portfolio math during multi-step backtests."""

    def _coerce_bt_position_qty(v: Any) -> float:
        """``BacktestEngine`` stores perp legs as ``{size, entry}`` dicts; older paths used raw floats."""
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, dict):
            if isinstance(v.get("size"), (int, float)):
                sz = float(v["size"])
                d = v.get("direction")
                if isinstance(d, (int, float)) and float(d) < 0:
                    return -abs(sz)
                return sz
            if isinstance(v.get("qty"), (int, float)):
                return float(v["qty"])
            if isinstance(v.get("qty_signed"), (int, float)):
                return float(v["qty_signed"])
        return 0.0

    sm = state.get("shared_memory")
    bt = sm.get("backtest") if isinstance(sm, dict) and isinstance(sm.get("backtest"), dict) else {}
    out: dict[str, Any] = {"run_mode": state.get("run_mode")}
    if str(state.get("run_mode") or "").lower() == RunMode.BACKTEST.value:
        cash_raw = bt.get("cash", 0.0)
        eq_raw = bt.get("equity")
        # Portfolio target notionals are sized as a fraction of mark NAV when available.
        budget = eq_raw if isinstance(eq_raw, (int, float)) else cash_raw
        out["external_cash_usd"] = float(budget) if isinstance(budget, (int, float)) else 0.0
        if isinstance(cash_raw, (int, float)):
            out["external_free_collateral_usd"] = float(cash_raw)
        pos = bt.get("positions")
        if isinstance(pos, dict):
            ext_pos = {str(k): _coerce_bt_position_qty(v) for k, v in pos.items()}
            uni = state.get("universe")
            if isinstance(uni, list):
                for sym in uni:
                    sk = str(sym)
                    if sk not in ext_pos:
                        ext_pos[sk] = 0.0
            out["external_positions"] = ext_pos
            ea = bt.get("entry_avg_by_symbol")
            entry_map: dict[str, float] = {}
            if isinstance(ea, dict):
                for k, v in ea.items():
                    if isinstance(v, (int, float)):
                        entry_map[str(k)] = float(v)
                    elif isinstance(v, dict) and isinstance(v.get("entry"), (int, float)):
                        entry_map[str(k)] = float(v["entry"])
            elif pos:
                for k, v in pos.items():
                    if isinstance(v, dict) and isinstance(v.get("entry"), (int, float)):
                        entry_map[str(k)] = float(v["entry"])
            if isinstance(uni, list):
                for sym in uni:
                    sk = str(sym)
                    if sk not in entry_map:
                        entry_map[sk] = 0.0
            out["external_entry_avg_by_symbol"] = entry_map
        else:
            q_raw = bt.get("qty", 0.0)
            out["external_position_qty"] = float(q_raw) if isinstance(q_raw, (int, float)) else 0.0
            ea_raw = bt.get("entry_avg_price", 0.0)
            out["external_entry_avg_price"] = (
                float(ea_raw) if isinstance(ea_raw, (int, float)) else 0.0
            )
    return out


def merged_quant_analysis_for_universe(state: HedgeFundState) -> dict[str, Any]:
    """Per-symbol ``quant_analysis`` rows from Tier-0 ``by_symbol`` (multi-asset) or primary."""
    tk = str(state.get("ticker") or "BTC/USDT")
    uni = state.get("universe")
    symbols: list[str] = [str(x) for x in uni] if isinstance(uni, list) and uni else [tk]
    merged: dict[str, Any] = {}
    desk_bridge = effective_portfolio_desk_bridge()
    for sym in symbols:
        frag = quant_analysis_for_portfolio(state, sym, desk_bridge=desk_bridge)
        an = frag.get("analysis") if isinstance(frag, dict) else None
        row = an.get(sym) if isinstance(an, dict) else None
        if isinstance(row, dict):
            merged[sym] = row
    return {"status": "success", "analysis": merged}


def _intent_action(state: HedgeFundState) -> str:
    intent = state.get("trade_intent") if isinstance(state.get("trade_intent"), dict) else {}
    action = str(intent.get("action") or "HOLD").strip().lower()
    return action if action in ("buy", "sell", "hold") else "hold"


def _deterministic_portfolio_proposal(state: HedgeFundState) -> dict[str, Any]:
    """Map arbitrator trade_intent to a proposal without an LLM call."""
    tk = str(state.get("ticker") or "BTC/USDT")
    uni = state.get("universe")
    universe = [str(x) for x in uni] if isinstance(uni, list) and uni else [tk]
    action = _intent_action(state)
    return {
        "status": "success",
        "source": "deterministic_from_intent",
        "trades": {sym: {"action": action if sym == tk else "hold"} for sym in universe},
    }


def _deterministic_portfolio_execute(state: HedgeFundState) -> dict[str, Any]:
    """Engine fills from trade_intent; keep a matching no-LLM execution record."""
    tk = str(state.get("ticker") or "BTC/USDT")
    action = _intent_action(state)
    orders: list[dict[str, Any]] = []
    if action in ("buy", "sell"):
        orders.append({"symbol": tk, "side": action, "qty": 0.01})
    return {
        "status": "success",
        "source": "deterministic_from_intent",
        "smart_orders": orders,
    }


def portfolio_proposal(state: HedgeFundState) -> dict[str, Any]:
    logger.debug("Running portfolio_proposal node with state: %s", state)
    use_llm = (
        is_agent_llm_mode() and str(state.get("run_mode") or "").lower() != RunMode.BACKTEST.value
    )
    if use_llm:
        proposal = llm_portfolio_proposal(state)
        if not isinstance(proposal, dict) or proposal.get("status") == "error":
            logger.error("LLM portfolio_proposal failed (no non-LLM fallback).")
            proposal = {
                "status": "error",
                "error": "llm_portfolio_proposal_failed",
                "detail": proposal if isinstance(proposal, dict) else str(proposal),
            }
    else:
        proposal = _deterministic_portfolio_proposal(state)
    prop = proposal if isinstance(proposal, dict) else {}
    signal_context = state.get("proposed_signal") or {}
    if isinstance(prop, dict):
        prop["strategy_context"] = signal_context
    return {
        "proposal": proposal,
        "proposed_signal": {
            "action": "PROPOSAL",
            "params": prop,
            "meta": {
                "source": "portfolio_proposal",
                "upstream_signal": signal_context,
            },
        },
        "reasoning_logs": [
            _reasoning_entry(
                node="portfolio_proposal",
                thought="Portfolio desk created a proposal from Tier-1 + risk inputs.",
                decision=prop,
            )
        ],
    }


def risk_guard(state: HedgeFundState) -> dict[str, Any]:
    logger.debug("Running risk_guard node with state: %s", state)
    repo = get_flow_repo()
    run_id = getattr(repo, "run_id", None) if repo else None

    guard = RiskGuardAgent()
    decision = _run_async(
        guard.process(
            {
                "proposal": state.get("proposal") or {},
                "trade_intent": state.get("trade_intent") or {},
                "shared_memory": state.get("shared_memory") or {},
                "market_data": state.get("market_data") or {},
                "ticker": state.get("ticker"),
                "run_mode": state.get("run_mode"),
            }
        )
    )
    reasoning = decision.get("reasoning") or {}
    is_vetoed = decision.get("status") == "VETOED"
    veto_reason = ""
    if is_vetoed:
        veto_reason = str(reasoning.get("thought") or decision.get("status", "VETOED"))

    out: dict[str, Any] = {
        "risk_guard": decision,
        "risk_report": decision,
        "is_vetoed": is_vetoed,
        "veto_reason": veto_reason,
        "proposed_signal": state.get("proposed_signal") or {},
        "reasoning_logs": [
            _reasoning_entry(
                node="risk_guard",
                thought=str(reasoning.get("thought") or "Risk guard completed."),
                decision={
                    "status": decision.get("status"),
                    "risk_score": decision.get("risk_score"),
                },
            )
        ],
    }
    if is_vetoed:
        out["execution_result"] = {
            "status": "skipped",
            "message": "Execution vetoed by Risk Guard",
            "risk_guard": decision,
        }
        # Force HOLD so fills stay flat after veto.
        prev_intent = (
            state.get("trade_intent") if isinstance(state.get("trade_intent"), dict) else {}
        )
        out["trade_intent"] = {
            **prev_intent,
            "action": "HOLD",
            "confidence": float(prev_intent.get("confidence") or 0.0),
            "meta": {
                **(prev_intent.get("meta") if isinstance(prev_intent.get("meta"), dict) else {}),
                "vetoed_by": "risk_guard",
                "veto_reason": veto_reason,
            },
        }

    _emit_flow(
        repo,
        FlowEvent.risk_guard(
            status=str(decision.get("status", "APPROVED")),
            risk_score=float(decision.get("risk_score", 0.0)),
            reasoning=reasoning if isinstance(reasoning, dict) else {"raw": reasoning},
            run_id=run_id,
            **_flow_bt_extra(state),
        ),
    )

    pub = get_log_publisher()
    if pub:
        thought_process = [
            {"step": 1, "label": "Risk check", "detail": reasoning.get("thought", str(decision))}
        ]
        veto_status = {
            "checked_by": "risk-guard",
            "status": decision.get("status", "APPROVED"),
            "reason": reasoning.get("thought"),
        }
        proposal = state.get("proposal") or {}
        prop = None
        if isinstance(proposal, dict) and proposal.get("trades"):
            prop = {"action": "PROPOSAL", "params": proposal}
        pub.publish(
            actor_id="risk-guard",
            role=guard.role,
            thought_process=thought_process,
            context={"pair": state.get("ticker"), "signal": None, "confidence": None},
            proposal=prop,
            veto_status=veto_status,
            persona_ref="docs/personas/08_risk_guard.md",
        )

    logger.debug("risk_guard output: %s", out)
    return out


def portfolio_execute(state: HedgeFundState) -> dict[str, Any]:
    logger.debug("Running portfolio_execute node with state: %s", state)
    repo = get_flow_repo()
    run_id = getattr(repo, "run_id", None) if repo else None

    if state.get("is_vetoed"):
        logger.warning("portfolio_execute reached while vetoed; skipping (routing bug?)")
        return {}

    # For safety + tool-calling parity, treat this node as "execution intent" and place via adapter.
    tk = state.get("ticker", "BTC/USDT")
    portfolio_result = state.get("proposal") if isinstance(state.get("proposal"), dict) else {}
    use_llm = (
        is_agent_llm_mode() and str(state.get("run_mode") or "").lower() != RunMode.BACKTEST.value
    )
    if use_llm:
        if not portfolio_result:
            portfolio_result = llm_portfolio_proposal(state)
        exec_blk = llm_portfolio_execute(
            state, portfolio_result=portfolio_result if isinstance(portfolio_result, dict) else {}
        )
        if not isinstance(exec_blk, dict) or exec_blk.get("status") in ("error",):
            logger.error("LLM portfolio_execute failed (no non-LLM fallback).")
            exec_blk = None
    else:
        exec_blk = _deterministic_portfolio_execute(state)

    # P3: emit a safe "smart order" record via NexusAdapter (mock by default).
    # This does not place a real order yet; it provides tool-calling parity for the UI.
    smart_orders: list[dict[str, Any]] = []
    adapter = get_nexus_adapter()
    # Keep an updated paper account snapshot in state for downstream audit and intent context.
    paper_snapshot: dict[str, Any] | None = None
    try:
        health = adapter.get_portfolio_health(account_id="default")
        paper_snapshot = health.get("paper_account") if isinstance(health, dict) else None
    except Exception:
        paper_snapshot = None

    def _last_price(sym: str) -> float | None:
        md = state.get("market_data") or {}
        try:
            return float(((md.get(sym) or {}).get("ohlcv") or [])[-1][4])
        except Exception:
            return None

    def _paper_positions_map(snap: dict[str, Any] | None) -> dict[str, dict[str, float]]:
        if not isinstance(snap, dict):
            return {}
        pos_list = snap.get("positions") or []
        out: dict[str, dict[str, float]] = {}
        if isinstance(pos_list, list):
            for row in pos_list:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "")
                if not sym:
                    continue
                if "qty_signed" in row:
                    out[sym] = {
                        "qty_signed": float(row.get("qty_signed") or 0.0),
                        "avg_entry": float(row.get("avg_entry") or 0.0),
                        "margin_locked_usdt": float(row.get("margin_locked_usdt") or 0.0),
                    }
                else:
                    out[sym] = {
                        "qty": float(row.get("qty") or 0.0),
                        "avg_entry": float(row.get("avg_entry") or 0.0),
                    }
        return out

    # Mirror the paper snapshot into shared_memory in the shape `execution_intent` expects.
    sm_out: dict[str, Any] = dict(state.get("shared_memory") or {})
    if isinstance(paper_snapshot, dict):
        sm_out["paper"] = {
            "cash_usdt": float(paper_snapshot.get("cash_usdt") or 0.0),
            "instrument": str(paper_snapshot.get("instrument") or "spot"),
            "positions": _paper_positions_map(paper_snapshot),
            "updated_ts": int(paper_snapshot.get("updated_ts") or 0),
        }

    exec_notes: list[str] = []
    clamped_orders: list[dict[str, Any]] = []

    if isinstance(exec_blk, dict):
        s = load_app_settings()
        fp = load_fund_policy()
        inst = str(s.paper.instrument or "spot").lower()
        lev = min(max(1.0, float(s.paper.leverage)), max(1.0, float(fp.max_leverage)))
        fee_rate = max(0.0, float(s.paper.fee_bps)) / 10_000.0
        cash = float((sm_out.get("paper") or {}).get("cash_usdt") or 0.0)
        pm = (sm_out.get("paper") or {}).get("positions") or {}

        max_notional = max(0.0, cash * float(s.paper.max_notional_fraction))
        if inst == "perp":
            max_notional *= lev

        intent = state.get("trade_intent") if isinstance(state.get("trade_intent"), dict) else {}
        c = intent.get("constraints") if isinstance(intent.get("constraints"), dict) else {}
        cap = c.get("max_notional_usd")
        if isinstance(cap, (int, float)):
            max_notional = min(max_notional, float(cap))

        min_notional = float(s.paper.min_notional_usd)

        for row in exec_blk.get("smart_orders") or []:
            if not isinstance(row, dict):
                exec_notes.append("skip:invalid_order_shape")
                continue
            sym = str(row.get("symbol") or "")
            side = str(row.get("side") or "").lower()
            try:
                qty = float(row.get("qty") or 0.0)
            except (TypeError, ValueError):
                qty = 0.0
            px = _last_price(sym) if sym else None
            if not sym or side not in ("buy", "sell") or qty <= 0 or px is None or px <= 0:
                exec_notes.append("skip:invalid_symbol_side_qty_or_price")
                continue

            # Enforce notional caps.
            desired_notional = float(qty) * float(px)
            allowed_notional = max(0.0, float(max_notional))
            if desired_notional > allowed_notional + 1e-9:
                exec_notes.append("clamp:max_notional")
                qty = allowed_notional / float(px) if allowed_notional > 0 else 0.0
                desired_notional = qty * float(px)

            # Enforce minimum notional.
            if desired_notional + 1e-9 < min_notional:
                exec_notes.append("skip:below_min_notional")
                continue

            # Spot: cannot sell more than held.
            if inst != "perp" and side == "sell":
                p_row = pm.get(sym) if isinstance(pm, dict) else {}
                pos_spot = float(p_row.get("qty") or 0.0) if isinstance(p_row, dict) else 0.0
                if pos_spot <= 1e-12:
                    exec_notes.append("skip:spot_sell_no_position")
                    continue
                qty = min(qty, pos_spot)
                desired_notional = qty * float(px)
                if desired_notional + 1e-9 < min_notional:
                    exec_notes.append("skip:below_min_notional_after_spot_cap")
                    continue

            if inst == "perp" and side in ("buy", "sell"):
                # Max notional by cash for a fresh leg: cash >= notional/lev + fee(notional).
                denom = (1.0 / max(1.0, float(lev))) + fee_rate
                if denom > 0:
                    max_notional_by_cash = max(0.0, float(cash) / denom)
                    if desired_notional > max_notional_by_cash + 1e-9:
                        exec_notes.append("clamp:perp_cash_margin_fee")
                        qty = max_notional_by_cash / float(px) if max_notional_by_cash > 0 else 0.0
                        desired_notional = qty * float(px)
                        if desired_notional + 1e-9 < min_notional:
                            exec_notes.append("skip:below_min_notional_after_perp_cash_cap")
                            continue

            if qty <= 0:
                exec_notes.append("skip:qty_zero_after_clamps")
                continue

            clamped_orders.append(
                {
                    "symbol": sym,
                    "side": side,
                    "qty": float(qty),
                    "price": float(px),
                    "notional_usdt": float(desired_notional),
                    "source": "llm_execute",
                }
            )
            smart_orders.append(
                adapter.place_smart_order(
                    symbol=sym,
                    side=side,
                    qty=float(qty),
                    order_type="market",
                    price=float(px),
                    post_only=True,
                    max_slippage_bps=25.0,
                )
            )
    elif isinstance(portfolio_result, dict):
        trades = portfolio_result.get("trades") or {}
        for sym, trade in trades.items():
            if not isinstance(trade, dict) or trade.get("status") not in ("proposed", "success"):
                continue
            side = trade.get("action")
            qty = float(trade.get("quantity") or 0.0)
            if side in ("buy", "sell") and qty > 0:
                smart_orders.append(
                    adapter.place_smart_order(
                        symbol=str(sym),
                        side=side,
                        qty=qty,
                        order_type="market",
                        price=_last_price(str(sym)),
                        post_only=True,
                        max_slippage_bps=25.0,
                    )
                )

    if not smart_orders and str(state.get("run_mode") or "").lower() in ("paper", "backtest"):
        intent = state.get("trade_intent") if isinstance(state.get("trade_intent"), dict) else {}
        action = str(intent.get("action") or "").upper()
        sym = str(intent.get("ticker") or tk)
        px = _last_price(sym)
        if action in ("BUY", "SELL") and px is not None and px > 0:
            s = load_app_settings()
            cash = float((sm_out.get("paper") or {}).get("cash_usdt") or 0.0)
            pm = (sm_out.get("paper") or {}).get("positions") or {}
            p_row = pm.get(sym) if isinstance(pm, dict) else {}
            pos_spot = float(p_row.get("qty") or 0.0) if isinstance(p_row, dict) else 0.0
            pos_signed = (
                float(p_row.get("qty_signed") or pos_spot) if isinstance(p_row, dict) else 0.0
            )
            inst = str(s.paper.instrument or "spot").lower()
            fp = load_fund_policy()
            lev = min(max(1.0, float(s.paper.leverage)), max(1.0, float(fp.max_leverage)))
            max_notional = cash * float(s.paper.max_notional_fraction)
            if inst == "perp":
                max_notional *= lev
            c = intent.get("constraints") if isinstance(intent.get("constraints"), dict) else {}
            cap = c.get("max_notional_usd")
            if isinstance(cap, (int, float)):
                max_notional = min(max_notional, float(cap))
            notional = max(0.0, float(max_notional))
            if action == "BUY" and cash > 0 and notional >= float(s.paper.min_notional_usd):
                qty_i = notional / float(px)
                clamped_orders.append(
                    {
                        "symbol": sym,
                        "side": "buy",
                        "qty": float(qty_i),
                        "price": float(px),
                        "notional_usdt": float(notional),
                        "source": "intent_synth",
                    }
                )
                smart_orders.append(
                    adapter.place_smart_order(
                        symbol=sym,
                        side="buy",
                        qty=float(qty_i),
                        order_type="market",
                        price=float(px),
                        post_only=True,
                        max_slippage_bps=25.0,
                        client_order_id=f"{run_id or 'run'}:paper:intent",
                    )
                )
            elif action == "SELL" and notional >= float(s.paper.min_notional_usd):
                if inst == "perp":
                    if pos_signed > 1e-12:
                        q_close = min(pos_signed, notional / float(px))
                    else:
                        q_close = notional / float(px)
                    clamped_orders.append(
                        {
                            "symbol": sym,
                            "side": "sell",
                            "qty": float(q_close),
                            "price": float(px),
                            "notional_usdt": float(q_close * float(px)),
                            "source": "intent_synth",
                        }
                    )
                    smart_orders.append(
                        adapter.place_smart_order(
                            symbol=sym,
                            side="sell",
                            qty=float(q_close),
                            order_type="market",
                            price=float(px),
                            post_only=True,
                            max_slippage_bps=25.0,
                            client_order_id=f"{run_id or 'run'}:paper:intent",
                        )
                    )
                elif pos_spot > 1e-12:
                    n2 = pos_spot * float(px)
                    if n2 >= float(s.paper.min_notional_usd):
                        clamped_orders.append(
                            {
                                "symbol": sym,
                                "side": "sell",
                                "qty": float(pos_spot),
                                "price": float(px),
                                "notional_usdt": float(n2),
                                "source": "intent_synth",
                            }
                        )
                        smart_orders.append(
                            adapter.place_smart_order(
                                symbol=sym,
                                side="sell",
                                qty=float(pos_spot),
                                order_type="market",
                                price=float(px),
                                post_only=True,
                                max_slippage_bps=25.0,
                                client_order_id=f"{run_id or 'run'}:paper:intent",
                            )
                        )
                else:
                    exec_notes.append("skip:intent_sell_no_position")
            else:
                exec_notes.append("skip:intent_below_min_notional_or_no_cash")
        elif action in ("BUY", "SELL"):
            exec_notes.append("skip:intent_missing_price")

    smart_order = smart_orders[0] if smart_orders else None
    run_mode = str(state.get("run_mode") or "").strip().lower()
    if run_mode == "paper":
        booked = 0
        for o in smart_orders:
            if (
                isinstance(o, dict)
                and isinstance(o.get("paper"), dict)
                and o["paper"].get("booked") is True
            ):
                booked += 1
        exec_status = "executed" if booked > 0 else "skipped"
    else:
        exec_status = "executed" if smart_orders else "skipped"

    out = {
        "shared_memory": sm_out,
        "portfolio": portfolio_result
        if exec_blk is None
        else {**(portfolio_result or {}), "execution": exec_blk},
        "execution_result": {
            "status": exec_status,
            "portfolio": portfolio_result
            if exec_blk is None
            else {**(portfolio_result or {}), "execution": exec_blk},
            "smart_order": smart_order,
            "smart_orders": smart_orders,
            "orders_clamped": clamped_orders[:25],
            "notes": exec_notes[:25],
            "paper_account": (
                smart_order.get("paper", {}).get("account")
                if isinstance(smart_order, dict) and isinstance(smart_order.get("paper"), dict)
                else paper_snapshot
            ),
        },
        "reasoning_logs": [
            _reasoning_entry(
                node="portfolio_execute",
                thought=(
                    "Execution desk placed orders."
                    if exec_status == "executed"
                    else "Execution desk skipped placing orders."
                ),
                decision={
                    "status": exec_status,
                    "smart_orders": len(smart_orders),
                    "orders_clamped": len(clamped_orders),
                    "notes": exec_notes[:10],
                },
            )
        ],
    }
    pk = list(portfolio_result.keys()) if isinstance(portfolio_result, dict) else []
    _emit_flow(
        repo,
        FlowEvent.execution(
            status=exec_status,
            run_id=run_id,
            message="Portfolio execution completed"
            if exec_status == "executed"
            else "Portfolio execution skipped",
            extra={
                **{
                    "portfolio_keys": pk,
                    "smart_orders": len(smart_orders),
                    "notes": exec_notes[:10],
                },
                **_flow_bt_extra(state),
            },
        ),
    )
    logger.debug("portfolio_execute output: %s", out)
    return out


def audit(state: HedgeFundState) -> dict[str, Any]:
    """Audit + persistent memory write of run outcome."""
    from memory.policy_memory import PolicyMemoryStore

    store = PolicyMemoryStore()
    event = {
        "kind": "run_end",
        "ticker": state.get("ticker"),
        "run_mode": state.get("run_mode"),
        "is_vetoed": bool(state.get("is_vetoed")),
        "veto_reason": state.get("veto_reason"),
        "execution_status": (state.get("execution_result") or {}).get("status"),
        "policy_decision": state.get("policy_decision") or {},
        "risk_guard": state.get("risk_guard") or {},
    }
    store.append_event(event)
    return {
        "reasoning_logs": [
            _reasoning_entry(
                node="audit",
                thought="Audit recorded run outcome to persistent memory.",
                decision={
                    "is_vetoed": event["is_vetoed"],
                    "execution_status": event["execution_status"],
                },
            )
        ]
    }


def validate_ticker(ticker: str) -> bool:
    """Check if ticker is valid on Binance (prefer testnet; fallback to public).

    The workflow uses paper execution by default; validation should not hard-fail
    if Binance testnet is temporarily unavailable.
    """
    if (os.getenv("AIMM_SKIP_TICKER_VALIDATE") or "").strip().lower() in {"1", "true", "yes"}:
        return True

    cfg = {
        "apiKey": os.getenv("BINANCE_API_KEY"),
        "secret": os.getenv("BINANCE_API_SECRET"),
        "enableRateLimit": True,
    }

    # Prefer Binance testnet (sandbox) to match paper/testnet environments.
    try:
        ex = ccxt.binance(cfg)
        ex.set_sandbox_mode(True)
        ex.load_markets()
        return ticker in ex.markets
    except Exception as e:
        logger.error("Error validating ticker %s on Binance testnet: %s", ticker, e)

    # Fallback to public Binance so local runs still work when testnet is flaky.
    try:
        ex2 = ccxt.binance(cfg)
        ex2.load_markets()
        ok = ticker in ex2.markets
        if not ok:
            logger.error("Ticker %s not found on public Binance markets.", ticker)
        return ok
    except Exception as e:
        logger.error("Error validating ticker %s on public Binance: %s", ticker, e)
        return False


_TIER0_NODE_FNS: dict[str, Any] = {}


def _tier0_node_fns() -> dict[str, Any]:
    if not _TIER0_NODE_FNS:
        _TIER0_NODE_FNS.update(
            {
                "monetary_sentinel": monetary_sentinel,
                "news_narrative_miner": news_narrative_miner,
                "pattern_recognition_bot": pattern_recognition_bot,
                "statistical_alpha_engine": statistical_alpha_engine,
                "technical_ta_engine": technical_ta_engine,
                "retail_hype_tracker": retail_hype_tracker,
                "pro_bias_analyst": pro_bias_analyst,
                "whale_behavior_analyst": whale_behavior_analyst,
                "liquidity_order_flow": liquidity_order_flow,
            }
        )
    return _TIER0_NODE_FNS


def build_workflow(*, tier0_nodes: list[str] | None = None) -> StateGraph:
    """Perception desks come from deploy JSON ``agents.*.enabled`` (registry order)."""
    from config.deploy_loader import resolve_tier0_graph_nodes

    perception = _tier0_node_fns()
    nodes = list(tier0_nodes) if tier0_nodes is not None else resolve_tier0_graph_nodes()
    unknown = [n for n in nodes if n not in perception]
    if unknown:
        raise ValueError(f"unknown tier0 nodes: {unknown}")
    if not nodes:
        nodes = list(perception)

    workflow: StateGraph = StateGraph(HedgeFundState)
    workflow.add_node(
        "policy_orchestrator", _instrument_node("policy_orchestrator", policy_orchestrator)
    )
    workflow.add_node("desk_market_scan", _instrument_node("market_scan", market_scan))
    for node_id in nodes:
        workflow.add_node(node_id, _instrument_node(node_id, perception[node_id]))
    workflow.add_node("desk_risk", _instrument_node("risk", risk))
    workflow.add_node("desk_debate", _instrument_node("desk_debate", desk_debate))
    workflow.add_node(
        "signal_arbitrator", _instrument_node("signal_arbitrator", weighted_arbitrator_node)
    )
    workflow.add_node(
        "portfolio_proposal",
        _instrument_node("portfolio_proposal", portfolio_proposal),
    )
    workflow.add_node("desk_risk_guard", _instrument_node("risk_guard", risk_guard))
    workflow.add_node(
        "portfolio_execute",
        _instrument_node("portfolio_execute", portfolio_execute),
    )
    workflow.add_node("audit", _instrument_node("audit", audit))

    workflow.set_entry_point("policy_orchestrator")
    workflow.add_edge("policy_orchestrator", "desk_market_scan")
    for node_id in nodes:
        workflow.add_edge("desk_market_scan", node_id)
        workflow.add_edge(node_id, "desk_risk")
    workflow.add_edge("desk_risk", "desk_debate")
    workflow.add_edge("desk_debate", "signal_arbitrator")
    workflow.add_edge("signal_arbitrator", "portfolio_proposal")
    workflow.add_edge("portfolio_proposal", "desk_risk_guard")
    path_map = route_after_risk_guard_mapping()
    workflow.add_conditional_edges("desk_risk_guard", route_after_risk_guard, path_map)
    workflow.add_edge("portfolio_execute", "audit")
    workflow.add_edge("audit", END)

    return workflow


def _resolve_profile(profile_id: str) -> tuple[dict[str, float], str]:
    """Load a profile from registry or parse inline JSON."""
    from agents.profile_registry import get_profile_weights

    # Try registry first
    weights = get_profile_weights(profile_id)
    if weights:
        return weights, profile_id

    # Try inline JSON (for testing / ad-hoc)
    try:
        parsed = json.loads(profile_id)
        if isinstance(parsed, dict):
            return {k: float(v) for k, v in parsed.items()}, "inline"
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    logger.warning("Profile %s not found; using default weights", profile_id)
    return {}, ""


def main():
    parser = argparse.ArgumentParser(description="AI Market Maker")
    _def_ticker = load_app_settings().market.default_ticker
    parser.add_argument(
        "--ticker",
        type=str,
        default=_def_ticker,
        help="Primary trading pair (default: config/app.default.json market.default_ticker).",
    )
    parser.add_argument(
        "--mode",
        type=str,
        choices=[m.value for m in RunMode],
        default=None,
        help=(
            "Execution mode (overrides MODE env). Default: paper. "
            "Live requires AI_MARKET_MAKER_ALLOW_LIVE=1."
        ),
    )
    parser.add_argument(
        "--profile-id",
        type=str,
        default="",
        help=(
            "Profile ID or inline JSON for personalised agent weights. "
            "Loads from .profiles/<profile_id>.json. "
            "Also accepts inline JSON: '{\"2.1\": 0.35}'."
        ),
    )
    parser.add_argument(
        "--deploy",
        action="store_true",
        default=False,
        help=(
            "Load active deploy config from config/deploy.active.json. "
            "Uses agents.*.weight from the deployed configuration "
            "as profile weights. Overrides --profile-id."
        ),
    )
    args = parser.parse_args()

    run_mode = load_run_mode(override=args.mode)
    logger.info("Run mode: %s", run_mode.value)

    if run_mode is not RunMode.BACKTEST:
        if not args.ticker or not validate_ticker(args.ticker):
            logger.error("Invalid ticker: %s", args.ticker)
            raise ValueError(
                f"Invalid ticker: {args.ticker}. Use a valid Binance Testnet pair (e.g., BTC/USDT)."
            )

    # Resolve profile weights (v4.1 personalisation)
    # Priority: --deploy > --profile-id > default
    profile_weights: dict[str, float] = {}
    profile_id = ""
    if args.deploy:
        from config.deploy_loader import (
            get_arbitrator_mode,
            get_deploy_profile_id,
            get_effective_weights,
        )

        deploy_weights = get_effective_weights()
        if deploy_weights:
            profile_weights = deploy_weights
            profile_id = get_deploy_profile_id() or ""
            logger.info(
                "Using deploy config weights (%d agents, mode=%s)",
                len(profile_weights),
                get_arbitrator_mode() or "weighted_convergence",
            )
    elif args.profile_id:
        profile_weights, profile_id = _resolve_profile(args.profile_id)
        if profile_weights:
            logger.info("Using profile %s: %s", profile_id, profile_weights)

    state = initial_hedge_fund_state(
        run_mode=run_mode.value,
        ticker=args.ticker,
        profile_weights=profile_weights if profile_weights else None,
    )
    if profile_id:
        state["profile_id"] = profile_id

    # Inject arbitrator_mode from deploy config (if loaded)
    if args.deploy:
        from config.deploy_loader import (
            get_arbitrator_llm,
            get_arbitrator_mode,
        )

        deploy_arb_mode = get_arbitrator_mode()
        if deploy_arb_mode:
            state["arbitrator_mode"] = deploy_arb_mode
        state["arbitrator_llm"] = get_arbitrator_llm()
    logger.debug("Initial state: %s", state)

    run_id = f"run-{args.ticker.replace('/', '-')}-{int(time.time())}"
    # Print the run id early so operators can deterministically fetch the right payload,
    # even if another background process is also producing runs.
    logger.info("Run id: %s", run_id)
    publisher = LogPublisher(run_id=run_id)
    set_log_publisher(publisher)
    runs_dir = Path(".runs")
    runs_dir.mkdir(parents=True, exist_ok=True)
    # Paper runs only; backtests use latest_backtest.txt
    (runs_dir / "latest_run.txt").write_text(run_id)
    if run_mode.value == "paper":
        (runs_dir / "latest_paper.txt").write_text(run_id)
        status_path = runs_dir / "paper_engine.status.json"
        try:
            st: dict = {}
            if status_path.is_file():
                import json as _json

                raw = _json.loads(status_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    st = raw
            st["paper_run_id"] = run_id
            st["updated_at"] = int(time.time())
            status_path.write_text(_json.dumps(st, indent=2), encoding="utf-8")
        except Exception:
            pass
    flow_log_path = runs_dir / f"{run_id}.events.jsonl"
    if flow_log_path.exists():
        flow_log_path.unlink()
    flow_repo = FlowEventRepo(run_id=run_id, log_path=flow_log_path)
    set_flow_repo(flow_repo)

    app = build_workflow().compile()
    try:
        result = app.invoke(state)
        logger.info("Run completed: %s", _final_state_summary(result))
        logger.debug("Final state (full): %s", pformat(result, compact=True))
    except Exception as e:
        logger.error("Workflow error: %s", e)
        raise
    finally:
        set_flow_repo(None)
        try:
            append_run_index(
                run_id=run_id,
                state=result if isinstance(result, dict) else state,
                events_path=flow_log_path,
            )
        except Exception:
            pass
        try:
            if isinstance(result, dict):
                append_local_scan_result(run_id=run_id, state=result)
        except Exception:
            pass
        try:
            enforce_runs_retention(runs_dir=Path(".runs"), keep_run_id=run_id)
            enforce_backtests_retention(runs_dir=Path(".runs"))
        except Exception:
            # Never fail a run due to retention housekeeping.
            pass


if __name__ == "__main__":
    require_llm_key()
    main()
