from __future__ import annotations

from copy import deepcopy
from datetime import date
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agents.retail_hype_tracker import RetailHypeTrackerAgent
from nexus_data.adanos import (
    AdanosSentimentConfig,
    adanos_feeds_enabled,
    fetch_adanos_crypto_sentiment_bundle,
)


def test_adanos_feed_disabled_without_api_key(monkeypatch):
    monkeypatch.delenv("ADANOS_API_KEY", raising=False)
    monkeypatch.setenv("ADANOS_DISABLE", "0")

    assert adanos_feeds_enabled() is False
    assert fetch_adanos_crypto_sentiment_bundle(["BTC/USDT"]) == {
        "ok": False,
        "error": "ADANOS_API_KEY is not configured",
        "data": None,
    }


def test_adanos_feed_fetches_unique_base_assets(monkeypatch):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        symbol = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json={
                "symbol": symbol,
                "found": True,
                "mentions": 42 if symbol == "BTC" else 7,
                "sentiment_score": 0.35,
                "buzz_score": 24.5,
                "bullish_pct": 63.0,
                "bearish_pct": 12.0,
                "trend": "rising",
            },
        )

    real_client = httpx.Client
    transport = httpx.MockTransport(handler)

    def client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        return real_client(*args, transport=transport, **kwargs)

    monkeypatch.setattr("nexus_data.adanos.httpx.Client", client_factory)

    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT", "BTC/USDC", "ETH/USDT"],
        cfg=AdanosSentimentConfig(
            api_base="https://api.example.test/reddit/crypto/v1",
            api_key="sk_test",
            timeout_s=3.0,
            lookback_days=3,
            max_symbols=2,
        ),
        today=date(2026, 6, 27),
    )

    assert out["ok"] is True
    assert out["data"]["window"] == {"from": "2026-06-25", "to": "2026-06-27"}
    assert [row["symbol"] for row in out["data"]["rows"]] == ["BTC", "ETH"]
    assert out["data"]["rows"][0]["mention_count"] == 42
    assert out["data"]["rows"][0]["bullish_ratio"] == 0.63
    assert len(calls) == 2
    assert calls[0].headers["X-API-Key"] == "sk_test"
    assert calls[0].url.params["from"] == "2026-06-25"


def test_adanos_feed_treats_404_as_missing_symbol(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "not found"})

    real_client = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "nexus_data.adanos.httpx.Client",
        lambda *args, **kwargs: real_client(*args, transport=transport, **kwargs),
    )

    out = fetch_adanos_crypto_sentiment_bundle(
        ["DOGE/USDT"],
        cfg=AdanosSentimentConfig(api_key="sk_test"),
        today=date(2026, 6, 27),
    )

    assert out["ok"] is True
    assert out["data"]["rows"] == [{"symbol": "DOGE", "found": False, "supported": False}]


def test_adanos_feed_enforces_total_timeout(monkeypatch):
    release = Event()
    completed = Event()
    real_client = httpx.Client

    def handler(request):
        try:
            assert release.wait(5)
            return httpx.Response(200, json={"symbol": "BTC", "found": True, "mentions": 1})
        finally:
            completed.set()

    monkeypatch.setattr(
        "nexus_data.adanos.httpx.Client",
        lambda *args, **kwargs: real_client(
            *args, transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    try:
        out = fetch_adanos_crypto_sentiment_bundle(
            ["BTC/USDT"],
            cfg=AdanosSentimentConfig(
                api_key="sk_test",
                total_timeout_s=0.01,
                max_workers=1,
            ),
            today=date(2026, 6, 27),
        )
    finally:
        release.set()
        assert completed.wait(5)

    assert out["ok"] is False
    assert out["data"]["rows"] == []
    assert "BTC: timed out after 0.0s total budget" in out["error"]


def test_retail_hype_tracker_skips_empty_adanos_context():
    analysis = RetailHypeTrackerAgent().analyze(
        ticker="BTC/USDT",
        market_data={},
        nexus_context={
            "endpoints": {
                "adanos_crypto_sentiment": {
                    "ok": True,
                    "data": {"success": True, "rows": []},
                }
            }
        },
    )

    assert analysis["status"] == "skipped"


@pytest.fixture
def adanos_response(monkeypatch):
    calls = []
    response = {"status": 200, "json": {"symbol": "BTC", "found": True}}
    real_client = httpx.Client

    def handler(request):
        calls.append(request)
        return httpx.Response(response["status"], json=response["json"])

    monkeypatch.setattr(
        "nexus_data.adanos.httpx.Client",
        lambda *args, **kwargs: real_client(
            *args, transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    return response, calls


def test_adanos_default_uses_canonical_origin_and_explicit_dates(adanos_response):
    _, calls = adanos_response
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    assert out["ok"] is True
    assert str(calls[0].url) == (
        "https://api.adanos.com/reddit/crypto/v1/token/BTC?from=2026-11-25&to=2026-12-01"
    )
    assert out["data"]["source"] == "adanos_reddit_crypto"


@pytest.mark.parametrize("percentage,ratio", [(0, 0.0), (1, 0.01), (43, 0.43), (100, 1.0)])
def test_adanos_percentages_always_use_percentage_units(adanos_response, percentage, ratio):
    response, _ = adanos_response
    response["json"].update(bullish_pct=percentage, bearish_pct=percentage)
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    row = out["data"]["rows"][0]
    assert row["bullish_ratio"] == ratio
    assert row["bearish_ratio"] == ratio


@pytest.mark.parametrize("found", [False, True])
def test_adanos_preserves_unknown_metrics(adanos_response, found):
    response, _ = adanos_response
    response["json"].update(found=found, mentions=None, bullish_pct=None)
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    row = out["data"]["rows"][0]
    assert row["found"] is found
    for metric in (
        "mention_count",
        "unique_posts",
        "subreddit_count",
        "total_upvotes",
        "sentiment_score",
        "buzz_score",
        "bullish_ratio",
        "bearish_ratio",
    ):
        assert row[metric] is None


def test_adanos_does_not_infer_metrics_from_unrelated_aliases(adanos_response):
    response, _ = adanos_response
    response["json"].update(score=0.9, sentiment=0.9, bullish_percentage=75, mentionCount=30)
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    row = out["data"]["rows"][0]
    assert row["sentiment_score"] is None
    assert row["bullish_ratio"] is None
    assert row["mention_count"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"symbol": "BTC"},
        {"symbol": "ETH", "found": True},
        {"symbol": "BTC", "found": "false"},
        [],
    ],
)
def test_adanos_rejects_malformed_identity_without_a_fake_row(adanos_response, payload):
    response, _ = adanos_response
    response["json"] = payload
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    assert out["ok"] is False
    assert out["data"]["rows"] == []
    assert out["data"]["partial_errors"]


def test_adanos_404_distinguishes_unsupported_without_fake_zero(adanos_response):
    response, _ = adanos_response
    response["status"] = 404
    response["json"] = {"detail": {"error_code": "unsupported_symbol"}}
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    assert out["ok"] is True
    assert out["data"]["rows"] == [{"symbol": "BTC", "found": False, "supported": False}]


def test_adanos_data_is_not_a_retail_trading_signal():
    analysis = RetailHypeTrackerAgent().analyze(
        ticker="BTC/USDT",
        market_data={},
        nexus_context={
            "endpoints": {
                "adanos_crypto_sentiment": {
                    "ok": True,
                    "data": {
                        "success": True,
                        "rows": [
                            {
                                "symbol": "BTC",
                                "found": True,
                                "mention_count": 120,
                                "sentiment_score": 0.4,
                                "buzz_score": 32,
                                "bullish_ratio": 0.66,
                            }
                        ],
                    },
                }
            }
        },
    )
    assert analysis == {
        "status": "skipped",
        "fomo_level": 50,
        "divergence_warning": False,
        "sentiment_z_score": 0.0,
        "note": "No Nexus sentiment / trends / KOL heatmap in bundle.",
    }


@pytest.mark.parametrize("status", [401, 403, 429, 503, 504])
def test_adanos_http_errors_remain_fail_open(adanos_response, status):
    response, _ = adanos_response
    response["status"] = status
    out = fetch_adanos_crypto_sentiment_bundle(
        ["BTC/USDT"],
        cfg=AdanosSentimentConfig(api_key="test-placeholder"),
        today=date(2026, 12, 1),
    )
    assert out["ok"] is False
    assert out["data"]["rows"] == []
    assert str(status) in out["error"]


@pytest.fixture
def native_scan(monkeypatch):
    import main

    bundle = {
        "source": "live",
        "endpoints": {"sentiment": {"ok": True, "data": {"score": 0.2}}},
        "errors": ["existing endpoint error"],
        "per_symbol": {"by_symbol": {"BTC/USDT": {}}},
    }
    provider = SimpleNamespace(get_bundle=lambda **kwargs: deepcopy(bundle))
    monkeypatch.setattr("nexus_data.provider.resolve_nexus_provider", lambda **kwargs: provider)
    monkeypatch.setattr(main, "nexus_feeds_enabled", lambda: False)
    monkeypatch.setattr(
        main,
        "load_app_settings",
        lambda: SimpleNamespace(
            market=SimpleNamespace(
                universe_size=2,
                universe_symbols=["BTC/USDT", "ETH/USDT"],
            )
        ),
    )
    exchange = SimpleNamespace(markets={"BTC/USDT": {}, "ETH/USDT": {}}, fetch_tickers=lambda: {})
    agent = SimpleNamespace(
        exchange=exchange,
        fetch_data=lambda symbol: {"ticker": symbol, "ohlcv": []},
        scan_meme_coins=lambda: [],
    )
    monkeypatch.setattr(main, "MarketScanAgent", lambda **kwargs: agent)
    adapter = SimpleNamespace(fetch_market_depth=lambda **kwargs: {"status": "success"})
    monkeypatch.setattr(main, "get_nexus_adapter", lambda: adapter)
    monkeypatch.delenv("ADANOS_API_KEY", raising=False)
    monkeypatch.delenv("ADANOS_API_BASE", raising=False)
    monkeypatch.setenv("ADANOS_DISABLE", "0")
    return main, bundle, provider


def test_native_scan_attaches_transport_without_changing_market_or_agent_results(
    native_scan,
    adanos_response,
    monkeypatch,
):
    from llm.agent_llm_client import _build_agent_prompt, _build_market_context

    main, bundle, _ = native_scan
    response, calls = adanos_response
    response["json"].update(mentions=120, sentiment_score=0.4, buzz_score=32, bullish_pct=66)
    monkeypatch.setenv("ADANOS_SYMBOL_MAX", "1")
    state = {"ticker": "BTC/USDT", "run_mode": "paper"}
    disabled = main.market_scan(state)
    assert calls == []
    monkeypatch.setenv("ADANOS_API_KEY", "test-placeholder")
    enabled = main.market_scan(state)
    assert len(calls) == 1
    assert calls[0].url.path == "/reddit/crypto/v1/token/BTC"
    nexus = enabled["shared_memory"]["nexus"]
    assert nexus["endpoints"]["sentiment"] == bundle["endpoints"]["sentiment"]
    assert nexus["per_symbol"] == bundle["per_symbol"]
    assert nexus["errors"] == ["existing endpoint error"]
    assert nexus["endpoints"]["adanos_crypto_sentiment"]["data"]["source"] == "adanos_reddit_crypto"
    _, user = _build_agent_prompt("retail_hype_tracker", "", "", _build_market_context(enabled))
    assert (
        "Adanos Reddit crypto sentiment (inclusive UTC dates; trend is activity, not price):"
        in user
    )
    assert '"source": "adanos_reddit_crypto"' in user
    assert '"mention_count": 120' in user
    assert '"unique_posts": null' in user
    assert '"sentiment_score": 0.4' in user
    for key in enabled.keys() - {"shared_memory"}:
        assert enabled[key] == disabled[key]
    for result in (enabled, disabled):
        analysis = RetailHypeTrackerAgent().analyze(
            ticker="BTC/USDT",
            market_data=result["market_data"],
            nexus_context=result["shared_memory"]["nexus"],
        )
        assert analysis == {
            "status": "success",
            "fomo_level": 51,
            "divergence_warning": False,
            "sentiment_z_score": 0.2,
            "inputs": {
                "mention_count": 0,
                "bullish_ratio": 0,
                "price_momentum": 0,
                "mention_z_score": 0,
                "kol_heat_proxy": 0,
            },
        }


def test_native_scan_adanos_disabled_with_configured_key(native_scan, adanos_response, monkeypatch):
    main, bundle, _ = native_scan
    _, calls = adanos_response
    monkeypatch.setenv("ADANOS_API_KEY", "test-placeholder")
    monkeypatch.setenv("ADANOS_DISABLE", "1")
    out = main.market_scan({"ticker": "BTC/USDT", "run_mode": "paper"})
    assert calls == []
    assert out["shared_memory"]["nexus"] == bundle


@pytest.mark.parametrize("failure", ["http", "config", "timeout"])
def test_native_scan_preserves_nexus_on_adanos_failure(
    native_scan, adanos_response, monkeypatch, failure
):
    main, bundle, _ = native_scan
    response, _ = adanos_response
    monkeypatch.setenv("ADANOS_API_KEY", "test-placeholder")
    if failure == "config":
        monkeypatch.setenv("ADANOS_TIMEOUT_S", "invalid")
    elif failure == "timeout":

        def client_factory(**kwargs):
            raise httpx.ReadTimeout("synthetic timeout")

        monkeypatch.setattr("nexus_data.adanos.httpx.Client", client_factory)
    else:
        response["status"] = 503
    out = main.market_scan({"ticker": "BTC/USDT", "run_mode": "paper"})
    nexus = out["shared_memory"]["nexus"]
    assert nexus["endpoints"]["sentiment"] == bundle["endpoints"]["sentiment"]
    block = nexus["endpoints"]["adanos_crypto_sentiment"]
    assert block["ok"] is False
    assert block["error"]
    assert nexus["errors"][0] == "existing endpoint error"
    assert "adanos_crypto_sentiment:" in nexus["errors"][1]
    assert out["market_data"]["BTC/USDT"]["ticker"] == "BTC/USDT"


def test_native_scan_fetches_adanos_when_nexus_provider_fails(
    native_scan, adanos_response, monkeypatch
):
    main, _, provider = native_scan
    _, calls = adanos_response
    monkeypatch.setenv("ADANOS_API_KEY", "test-placeholder")
    monkeypatch.setenv("ADANOS_SYMBOL_MAX", "1")

    def failed_provider(**kwargs):
        raise RuntimeError("synthetic Nexus outage")

    provider.get_bundle = failed_provider
    out = main.market_scan({"ticker": "BTC/USDT", "run_mode": "paper"})
    assert len(calls) == 1
    assert out["shared_memory"]["nexus"]["endpoints"]["adanos_crypto_sentiment"]["ok"] is True


def test_backtest_never_fetches_live_adanos(native_scan, adanos_response, monkeypatch):
    main, _, _ = native_scan
    _, calls = adanos_response
    monkeypatch.setenv("ADANOS_API_KEY", "test-placeholder")
    seeded = {"source": "historical", "endpoints": {"sentiment": {"ok": True, "data": {}}}}
    out = main.market_scan(
        {
            "ticker": "BTC/USDT",
            "run_mode": "backtest",
            "shared_memory": {"nexus": seeded},
            "market_data": {"BTC/USDT": {"ohlcv": [[0, 1, 1, 1, 1, 1]]}},
        }
    )
    assert calls == []
    assert out["shared_memory"]["nexus"] == seeded
