"""AssetFeed rows for the historical provider (mocked API, invented numbers)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from agents.retail_hype_tracker import RetailHypeTrackerAgent
from nexus_data.historical import assetfeed
from nexus_data.historical.provider import HistoricalNexusProvider

# Seven UTC days, Wednesday to Tuesday, ending two days before the run.
LAST = date(2030, 1, 8)
DAYS = [(LAST - timedelta(days=6 - i)).isoformat() for i in range(7)]


def _client(mentions: list[int], index: list[int | None], seen: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        values = mentions if request.url.params["kind"] == "mentions" else index
        series = [{"date": d, "value": v} for d, v in zip(DAYS, values, strict=True)]
        return httpx.Response(200, json={"success": True, "data": {"series": series}})

    return httpx.Client(
        transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer test-key"}
    )


def _store(root: Path, mentions: list[int], index: list[int | None]) -> None:
    with _client(mentions, index) as client:
        fetched = assetfeed.fetch_coins({"BTC": "bitcoin"}, days=7, client=client)
    assetfeed.write_rows(fetched, root=root)


def _bundle(root: Path, day: str) -> dict:
    ts = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000
    return HistoricalNexusProvider(root=root).get_bundle(as_of_ms=int(ts), universe=["BTC/USDT"])


def _analyze(root: Path, day: str) -> dict:
    return RetailHypeTrackerAgent().analyze(
        ticker="BTC/USDT", market_data={}, nexus_context=_bundle(root, day)
    )


def test_requests_seven_days_of_mentions_and_index() -> None:
    seen: list[httpx.Request] = []
    with _client([100] * 7, [50] * 7, seen) as client:
        assetfeed.fetch_coins({"BTC": "bitcoin"}, days=assetfeed.DEFAULT_DAYS, client=client)
    assert [dict(r.url.params) for r in seen] == [
        {"class": "crypto", "identifier": "bitcoin", "kind": kind, "days": "7"}
        for kind in ("mentions", "index")
    ]
    assert seen[0].url.path == "/api/v2/get_chart_data"


def test_day_is_used_only_from_the_next_bar(tmp_path: Path) -> None:
    _store(tmp_path, [100] * 7, [40] * 7)
    assert _analyze(tmp_path, DAYS[0])["status"] == "skipped"
    after_last = (LAST + timedelta(days=1)).isoformat()
    result = _analyze(tmp_path, after_last)
    assert result["status"] == "success"
    assert result["inputs"]["mention_count"] == 100
    assert result["inputs"]["bullish_ratio"] == 0.4
    assert "kol_heatmap" not in _bundle(tmp_path, "2030-02-01")["endpoints"]


def test_null_index_day_is_left_out_but_zero_is_kept(tmp_path: Path) -> None:
    _store(tmp_path, [100] * 7, [40, 40, 40, None, 40, 0, None])
    assert assetfeed.load_heatmap_rows(DAYS[4], root=tmp_path) == []
    assert assetfeed.load_heatmap_rows(DAYS[6], root=tmp_path)[0]["bullish_ratio"] == 0.0
    after_last = (LAST + timedelta(days=1)).isoformat()
    assert _analyze(tmp_path, after_last)["status"] == "skipped"


def _z_scores(root: Path) -> dict[str, float]:
    """Observed weekday name -> mention z-score, for days that have one."""
    out = {}
    for d in DAYS:
        available = (date.fromisoformat(d) + timedelta(days=1)).isoformat()
        for cell in assetfeed.load_heatmap_rows(available, root=root):
            if "mention_z_score" in cell:
                out[date.fromisoformat(d).strftime("%a")] = cell["mention_z_score"]
    return out


def test_quiet_weekend_neither_scores_nor_inflates_weekdays(tmp_path: Path) -> None:
    # Wed, Thu, Fri, Sat, Sun, Mon, Tue
    _store(tmp_path, [1000, 1000, 1000, 200, 200, 1000, 1000], [50] * 7)
    assert _z_scores(tmp_path) == {"Tue": 0.0}


def test_weekday_spike_is_scored_and_capped(tmp_path: Path) -> None:
    _store(tmp_path, [1000, 1000, 1000, 900, 900, 1000, 1200], [50] * 7)
    assert _z_scores(tmp_path) == {"Tue": 2.0}
    _store(tmp_path, [1000, 1000, 1000, 900, 900, 1000, 9000], [50] * 7)
    assert _z_scores(tmp_path) == {"Tue": 3.0}


def test_later_runs_merge_with_stored_rows(tmp_path: Path) -> None:
    _store(tmp_path, [100] * 7, [50] * 7)
    assetfeed.write_rows({"2030-01-09": {"BTC": {"mention_count": 5}}}, root=tmp_path)
    lines = assetfeed.rows_path(tmp_path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8


def test_main_writes_nothing_without_key_or_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(assetfeed, "data_root", lambda: tmp_path)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    assert assetfeed.main([]) == 1

    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    real_client = httpx.Client
    deny = httpx.MockTransport(lambda request: httpx.Response(401, json={"success": False}))
    monkeypatch.setattr(assetfeed.httpx, "Client", lambda **kw: real_client(transport=deny, **kw))
    assert assetfeed.main(["--coin", "BTC"]) == 1
    assert not assetfeed.rows_path(tmp_path).exists()


@pytest.mark.parametrize(
    "status,words",
    [
        (401, "refused the API key"),
        (403, "--days 7"),
        (429, "request limit reached"),
    ],
)
def test_refusals_are_explained(status: int, words: str) -> None:
    deny = httpx.MockTransport(lambda r: httpx.Response(status, json={"success": False}))
    with httpx.Client(transport=deny) as client, pytest.raises(RuntimeError, match=words):
        assetfeed.fetch_coins({"BTC": "bitcoin"}, days=7, client=client)
