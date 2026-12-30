from __future__ import annotations

import hashlib
import json
import io
from pathlib import Path
from datetime import date, datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from lib.ny_market_market_data import (
    audit_unranked_movers_against_regular_closes,
    CapturedEndOfDayQuoteProvider,
    DailyBar,
    DailySeries,
    LiveDiscrepancyArbitrator,
    MarketDataError,
    NasdaqOfficialCloseProvider,
    NasdaqScreenerProvider,
    NasdaqYahooRegularUniverseProvider,
    StockAnalysisGainersProvider,
    StockAnalysisHistoricalCloseProvider,
    YahooChartProvider,
    build_canonical_market_data_packet,
    build_index_sector_snapshot,
    default_transport,
    eligible_screener_row,
    fetch_all_or_fallback,
    parse_market_numeric_token,
    provider_family,
    rank_top20,
    reject_stale_undated_screener,
    resolve_discrepancy,
    resolve_latest_completed_sessions,
    screener_candidate_symbols,
    verify_corporate_action_evidence,
)


STAMP_AUG_28 = 1787923800
STAMP_AUG_31 = 1788183000
STAMP_SEP_1 = 1788269400
NOW = datetime(2026, 9, 2, 0, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).parents[1]


def test_nasdaq_screener_403_uses_dated_official_symbol_directories():
    nasdaq = "\n".join([
        "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares",
        *(f"SYM{i:03d}|Issuer {i} Common Stock|S|N|N|100|N|N" for i in range(100)),
        "ETF1|Example ETF|S|N|N|100|Y|N",
        "GVH|Globavend Holdings Limited - Ord Shares|S|N|N|100|N|N",
        "NBTX|Nanobiotix S.A. - ADSs|Q|N|N|100|N|N",
        "SIFY|Sify Technologies Limited - American Depository Shares|S|N|N|100|N|N",
        "File Creation Time: 1110202618:01|||||||",
    ]).encode()
    other = "\n".join([
        "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol",
        "CLASS.A|Class Issuer Class A Common Stock|N|CLASS.A|N|100|N|CLASS.A",
        *(f"EXT{i:03d}|External Issuer {i} Common Stock|N|EXT{i:03d}|N|100|N|EXT{i:03d}"
          for i in range(100)),
        "File Creation Time: 1110202618:01||||||",
    ]).encode()
    def transport(url, _headers):
        if "/screener/stocks?" in url:
            raise HTTPError(url, 403, "Forbidden", None, None)
        return nasdaq if url.endswith("nasdaqlisted.txt") else other

    listing = NasdaqScreenerProvider(transport=transport, now=lambda: NOW).fetch()
    assert listing["provider"] == "nasdaqtrader_symbol_directory"
    assert len(listing["rows"]) == 204
    assert {row["symbol"] for row in listing["rows"]} >= {"SYM000", "CLASS.A", "GVH", "NBTX", "SIFY"}
    assert len(listing["directory_files"]) == 2
    assert all(source["file_creation_date"] == "2026-11-10" for source in listing["directory_files"])
    assert all(len(source["raw_response_sha256"]) == 64 for source in listing["directory_files"])

    class SavedListing:
        def fetch(self):
            return listing

    universe = NasdaqYahooRegularUniverseProvider(listing_provider=SavedListing(), transport=transport)
    with pytest.raises(MarketDataError, match="directory date differs from target session"):
        universe.fetch(date(2026, 11, 9))


def test_regular_universe_keeps_documented_daily_display_rounding_in_discovery():
    previous = int(datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc).timestamp())
    target = int(datetime(2026, 11, 10, 14, 30, tzinfo=timezone.utc).timestamp())
    closed = int(datetime(2026, 11, 10, 21, 0, tzinfo=timezone.utc).timestamp())
    def row(symbol, meta_price):
        return {"symbol": symbol, "response": [{
            "meta": {"regularMarketTime": closed, "regularMarketPrice": meta_price,
                     "regularMarketChangePercent": 65.24, "priceHint": 4},
            "timestamp": [previous, target],
            "indicators": {"quote": [{"close": [0.246, 0.407], "volume": [1000, 2000]}]},
        }]}
    payload = {"spark": {"result": [row("MI", 0.4065), row("BAD", 0.44)]}}
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda *_: json.dumps(payload).encode(), now=lambda: NOW,
    )
    parsed, evidence = provider._spark_batch(["MI", "BAD"], date(2026, 11, 10))
    assert [item["symbol"] for item in parsed] == ["MI"]
    assert parsed[0]["close"] == 0.4065
    assert evidence["display_rounding_reconciliations"] == [{
        "symbol": "MI", "dated_daily_close": 0.407, "regular_market_price": 0.4065,
        "daily_display_decimal_places": 3, "price_hint": 4,
        "disposition": "discovery_only_dated_daily_display_rounding",
    }]


def test_regular_universe_uses_dated_bars_after_live_meta_moves_to_next_session():
    previous = int(datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc).timestamp())
    target = int(datetime(2026, 11, 10, 14, 30, tzinfo=timezone.utc).timestamp())
    next_session = int(datetime(2026, 11, 11, 14, 30, tzinfo=timezone.utc).timestamp())
    payload = {"spark": {"result": [{"symbol": "TTEC", "response": [{
        "meta": {"regularMarketTime": next_session, "regularMarketPrice": 2.39,
                 "regularMarketChangePercent": -0.42, "priceHint": 2},
        "timestamp": [previous, target, next_session],
        "indicators": {"quote": [{"close": [1.395, 2.4, 2.39],
                                  "volume": [1000, 2000, 100]}]},
    }]}]}}
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda *_: json.dumps(payload).encode(), now=lambda: NOW)
    parsed, evidence = provider._spark_batch(["TTEC"], date(2026, 11, 10))
    assert len(parsed) == 1
    assert parsed[0]["close"] == 2.4
    assert parsed[0]["change_pct"] == pytest.approx((2.4 / 1.395 - 1) * 100)
    assert parsed[0]["previous_session_date"] == "2026-11-09"
    assert evidence["dated_historical_discovery"][0]["current_meta_session_date"] == "2026-11-11"

    payload["spark"]["result"][0]["response"][0]["timestamp"] = [previous, next_session]
    payload["spark"]["result"][0]["response"][0]["indicators"]["quote"][0]["close"] = [1.395, 2.39]
    payload["spark"]["result"][0]["response"][0]["indicators"]["quote"][0]["volume"] = [1000, 100]
    assert provider._spark_batch(["TTEC"], date(2026, 11, 10))[0] == []


def test_undated_nasdaq_screener_rejects_prior_session_bulk_prices():
    previous, target = date(2026, 10, 22), date(2026, 10, 23)
    symbols = [f"SYM{i:02d}" for i in range(25)]
    rows = [{"symbol": symbol, "lastsale": "$10.00"} for symbol in symbols]
    series = {
        symbol: DailySeries(symbol, "yahoo", "fixture", "2026-10-24T00:00:00Z", "0" * 64,
                            (DailyBar(previous, 10.0), DailyBar(target, 9.0)))
        for symbol in symbols
    }
    with pytest.raises(MarketDataError, match="Nasdaq screener is stale"):
        reject_stale_undated_screener(
            {"provider": "nasdaq_stock_screener", "rows": rows}, series, target, symbols,
        )
    rows[0]["lastsale"] = "$9.00"
    for row in rows[1:]:
        row["lastsale"] = "$9.00"
    reject_stale_undated_screener(
        {"provider": "nasdaq_stock_screener", "rows": rows}, series, target, symbols,
    )


def test_moving_movers_cannot_hide_regular_session_top20_candidate():
    previous, target = date(2026, 11, 3), date(2026, 11, 4)
    symbols = [f"SYM{i:02d}" for i in range(50)]
    historical = {
        symbol: DailySeries(symbol, "yahoo_chart_query1", f"https://example.test/{symbol}",
                            "2026-11-05T00:00:00Z", "a" * 64,
                            (DailyBar(previous, 10.0, volume=1000),
                             DailyBar(target, 12.0 if i == 25 else 10.0, volume=1000)))
        for i, symbol in enumerate(symbols)
    }
    ranked = [{"ticker": symbol, "change_pct": 15.0} for symbol in symbols[:20]]
    with pytest.raises(MarketDataError, match="SYM25 20.000%"):
        audit_unranked_movers_against_regular_closes(
            {"provider": StockAnalysisGainersProvider.name}, historical, ranked,
            target, [], [], symbols,
        )
    historical["SYM25"] = DailySeries(
        "SYM25", "yahoo_chart_query1", "https://example.test/SYM25",
        "2026-11-05T00:00:00Z", "b" * 64,
        (DailyBar(previous, 10.0, volume=1000), DailyBar(target, 11.0, volume=1000)),
    )
    audit = audit_unranked_movers_against_regular_closes(
        {"provider": StockAnalysisGainersProvider.name}, historical, ranked,
        target, [], [], symbols,
    )
    assert len(audit) == 30
    assert next(item for item in audit if item["symbol"] == "SYM25")["regular_change_pct"] == pytest.approx(10.0)


def test_full_listing_regular_universe_uses_dated_quotes_and_official_top_candidates():
    symbols = [f"SYM{i:03d}" for i in range(100)]
    target = date(2026, 11, 4)
    previous_stamp = int(datetime(2026, 11, 3, 14, 30, tzinfo=timezone.utc).timestamp())
    target_stamp = int(datetime(2026, 11, 4, 14, 30, tzinfo=timezone.utc).timestamp())
    closing_stamp = int(datetime(2026, 11, 4, 21, 0, tzinfo=timezone.utc).timestamp())

    class Listing:
        def fetch(self):
            return {"source_identifier": "https://api.nasdaq.com/listing", "raw_response_sha256": "a" * 64,
                    "rows": [{"symbol": symbol, "name": f"{symbol} Common Stock", "marketCap": "1000000"}
                             for symbol in symbols]}

    def transport(url, _headers):
        if "/spark?" in url:
            batch = parse_qs(urlparse(url).query)["symbols"][0].split(",")
            return json.dumps({"spark": {"result": [{
                "symbol": symbol, "response": [{
                    "meta": {"regularMarketPrice": 10.0, "regularMarketChangePercent": 50 - int(symbol[3:]) / 10,
                             "regularMarketTime": closing_stamp},
                    "timestamp": [previous_stamp, target_stamp],
                    "indicators": {"quote": [{"close": [8.0, 10.0], "volume": [1000, 2000]}]},
                }]} for symbol in batch]}}).encode()
        if "/historical?" in url:
            return json.dumps({"status": {"rCode": 200}, "data": {
                "tradesTable": {"rows": [{"date": "11/03/2026", "close": "$8.10"}]}}}).encode()
        symbol = urlparse(url).path.split("/")[3]
        official_pct = 49.5 if symbol == "SYM000" else 50 - int(symbol[3:]) / 10
        return json.dumps({"status": {"rCode": 200}, "data": {
            "symbol": symbol, "exchange": "NASDAQ-CM", "secondaryData": {
                "lastTradeTimestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                "lastSalePrice": "$10.00", "percentageChange": f"+{official_pct:.2f}%",
            }}}).encode()

    provider = NasdaqYahooRegularUniverseProvider(listing_provider=Listing(), transport=transport,
                                                  now=lambda: NOW, max_workers=2)
    result = provider.fetch(target, expected_previous_session_date=date(2026, 11, 3))
    assert len(result["rows"]) == 100
    assert result["universe_evidence"]["eligible_count"] == 100
    assert len(result["universe_evidence"]["top_candidate_official_audit"]) == 50
    assert result["rows"][0]["pctchange"] == pytest.approx((10 / 8.1 - 1) * 100)
    assert result["rows"][0]["discovery_change_pct"] == pytest.approx(50.0)
    assert result["rows"][0]["quote_source_identifier"].endswith("/info?assetclass=stocks")
    assert result["universe_evidence"]["top_candidate_official_audit"][0]["official_previous_close"] == 8.1
    with pytest.raises(MarketDataError, match="official previous session"):
        provider.fetch(target, expected_previous_session_date=date(2026, 11, 2))


def test_regular_universe_recovers_split_day_with_missing_yahoo_previous():
    target = date(2026, 11, 5)
    stamp = int(datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc).timestamp())
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-784"
    yahoo_daily = json.dumps({"chart": {"result": [{
        "meta": {"symbol": "EZGO", "dataGranularity": "1d", "exchangeTimezoneName": "America/New_York"},
        "timestamp": [stamp], "indicators": {"quote": [{"close": [1.7101], "volume": [138517]}]},
    }], "error": None}}).encode()
    action = json.dumps({"chart": {"result": [{"events": {"splits": {
        str(int(datetime(2026, 11, 5, 14, 30, tzinfo=timezone.utc).timestamp())): {
            "date": int(datetime(2026, 11, 5, 14, 30, tzinfo=timezone.utc).timestamp()),
            "numerator": 1.0, "denominator": 3.0,
        },
    }}}]}}).encode()
    official_history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "EZGO", "tradesTable": {"rows": [
            {"date": "11/05/2026", "close": "$1.7101"},
            {"date": "11/04/2026", "close": "$1.7565"},
        ]},
    }}).encode()
    official_info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "EZGO", "exchange": "NASDAQ-CM", "primaryData": {
            "lastTradeTimestamp": "Nov 5, 2026", "lastSalePrice": "$1.7101",
        },
    }}).encode()
    independent = ("<html><body>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 5, 2026</td><td>1.71</td><td>-2.65%</td></tr>"
                   "<tr><td>Nov 4, 2026</td><td>1.76</td><td>+1.00%</td></tr>"
                   "</table></body></html>").encode()
    notice = ("(EZGO) will effect a one-for-three (1-3) reverse stock split. "
              "The reverse stock split will become effective on Thursday, November 5, 2026.").encode()

    def transport(url, _headers):
        if "stockanalysis.com" in url:
            return independent
        if "/historical?" in url:
            return official_history
        if "/info?" in url:
            return official_info
        if "div%2Csplits" in url:
            return action
        if "/v8/finance/chart/" in url:
            return yahoo_daily
        raise AssertionError(url)

    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport, corporate_action_notices={"EZGO": notice_url},
        notice_transport=lambda *_: notice,
    )
    recovered, evidence = provider._verify_missing("EZGO", "EZGO Technologies Ordinary Shares", target)
    assert recovered["close"] == 1.7101
    assert recovered["change_pct"] == pytest.approx((1.7101 / 1.7565 - 1) * 100)
    assert evidence["disposition"] == "official_split_normalized_pair_recovers_missing_yahoo_previous"
    assert evidence["official_previous_price_basis"] == "already_split_normalized"
    assert evidence["applied_split_factor"] == 1.0
    assert evidence["official_action"]["effective_session_date"] == target.isoformat()

    without_notice = NasdaqYahooRegularUniverseProvider(transport=transport)
    with pytest.raises(MarketDataError, match="official split notice"):
        without_notice._verify_missing("EZGO", "EZGO Technologies Ordinary Shares", target)

    wrong_independent = independent.replace(b"1.76", b"1.20")
    def conflicting_transport(url, headers):
        return wrong_independent if "stockanalysis.com" in url else transport(url, headers)
    conflict = NasdaqYahooRegularUniverseProvider(
        transport=conflicting_transport, corporate_action_notices={"EZGO": notice_url},
        notice_transport=lambda *_: notice,
    )
    with pytest.raises(MarketDataError, match="independent split pair disagrees"):
        conflict._verify_missing("EZGO", "EZGO Technologies Ordinary Shares", target)


def test_regular_universe_unchanged_label_cannot_hide_dated_traded_move():
    previous_day, target_day = date(2026, 12, 15), date(2026, 12, 16)
    stamps = [int(datetime(2026, 12, day, 14, 30, tzinfo=timezone.utc).timestamp())
              for day in (15, 16)]
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "CANG", "companyName": "Cango Inc. Class A Ordinary Shares", "exchange": "NYSE",
        "secondaryData": {"lastSalePrice": "$1.43", "percentageChange": "",
                          "deltaIndicator": "unch",
                          "lastTradeTimestamp": "Closed at Dec 16, 2026 4:00 PM ET"},
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "CANG", "tradesTable": {"rows": [
            {"date": "12/16/2026", "close": "$1.43", "volume": "7,764,882"},
            {"date": "12/15/2026", "close": "$1.05", "volume": "191,802"},
        ]},
    }}).encode()
    chart = json.dumps({"chart": {"result": [{
        "meta": {"symbol": "CANG", "dataGranularity": "1d",
                 "exchangeTimezoneName": "America/New_York"},
        "timestamp": stamps, "indicators": {"quote": [{
            "close": [1.05, 1.43], "volume": [191800, 7695900],
        }]},
    }], "error": None}}).encode()

    def transport(url, _headers):
        return info if "/info?" in url else history if "/historical?" in url else chart

    provider = NasdaqYahooRegularUniverseProvider(transport=transport)
    quote, evidence = provider._verify_missing("CANG", "Cango Inc. Class A Ordinary Shares", target_day)
    assert quote["close"] == 1.43
    assert quote["change_pct"] == pytest.approx((1.43 / 1.05 - 1) * 100)
    assert evidence["disposition"] == "unchanged_label_overridden_by_dated_traded_pair"
    assert evidence["previous_session_date"] == previous_day.isoformat()
    assert evidence["official_history_raw_response_sha256"] == hashlib.sha256(history).hexdigest()
    zero_history = history.replace(b'"close": "$1.43", "volume": "7,764,882"',
                                   b'"close": "$1.05", "volume": "N/A"')
    zero_quote, zero_evidence = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: zero_history if "/historical?" in url
        else transport(url, headers),
    )._verify_missing("CANG", "Cango Inc. Class A Ordinary Shares", target_day)
    assert zero_quote["change_pct"] == 0.0
    assert zero_quote["volume"] is None
    assert zero_evidence["disposition"] == "unchanged_label_dated_zero_change_not_no_trade"
    with pytest.raises(MarketDataError, match="unchanged label dated pair disagrees"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: chart.replace(b"1.43", b"1.42")
            if "/v8/finance/chart/" in url else transport(url, headers),
        )._verify_missing("CANG", "Cango Inc. Class A Ordinary Shares", target_day)


def test_regular_universe_empty_official_history_needs_independent_traded_pair():
    previous_day, target_day = date(2026, 12, 28), date(2026, 12, 29)
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "MOG.B", "companyName": "Moog Inc. Class B Common Stock", "exchange": "NYSE",
        "secondaryData": {"lastSalePrice": "$344.18", "percentageChange": "",
                          "deltaIndicator": "unch",
                          "lastTradeTimestamp": "Closed at Dec 29, 2026 4:00 PM ET"},
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": None, "totalRecords": 0, "tradesTable": None,
    }}).encode()
    stamps = [int(datetime(2026, 12, day, 21, tzinfo=timezone.utc).timestamp())
              for day in (28, 29)]
    chart = json.dumps({"chart": {"result": [{
        "meta": {"symbol": "MOG-B", "dataGranularity": "1d",
                 "exchangeTimezoneName": "America/New_York", "longName": "Moog Inc.",
                 "shortName": "Moog Inc.", "fullExchangeName": "NYSE",
                 "instrumentType": "EQUITY", "currency": "USD"},
        "timestamp": stamps, "indicators": {"quote": [{
            "close": [344.17999, None], "volume": [200, None],
        }]},
    }], "error": None}}).encode()
    independent = b'''<html><head><title>Moog Inc. (MOG.B) Stock Price History</title></head><body>
    Past prices are adjusted for stock splits.
    <table><tr><th>Date</th><th>High</th><th>Low</th><th>Close</th><th>Change</th><th>Volume</th></tr>
    <tr><td>Dec 29, 2026</td><td>346.49</td><td>340.33</td><td>344.18</td><td>-</td><td>88</td></tr>
    <tr><td>Dec 28, 2026</td><td>344.18</td><td>344.18</td><td>344.18</td><td>1.64%</td><td>222</td></tr>
    </table></body></html>'''

    def transport(url, _headers):
        if "/info?" in url:
            return info
        if "/historical?" in url:
            return history
        if "stockanalysis.com" in url:
            return independent
        if "/chart/MOG.B?" in url:
            raise HTTPError(url, 404, "missing", {}, None)
        if "/chart/MOG-B?" in url:
            return chart
        raise AssertionError(url)

    provider = NasdaqYahooRegularUniverseProvider(transport=transport)
    quote, evidence = provider._verify_missing("MOG.B", "Moog Inc. Class B Common Stock", target_day)
    assert quote["change_pct"] == 0.0 and quote["volume"] == 88
    assert evidence["disposition"] == "empty_official_history_independent_traded_pair"
    assert evidence["previous_session_date"] == previous_day.isoformat()
    assert evidence["official_history_raw_response_sha256"] == hashlib.sha256(history).hexdigest()
    assert evidence["vendor_symbol_mapping_evidence"]["provider_symbol"] == "MOG-B"
    changed = independent.replace(
        b"<td>344.18</td><td>1.64%", b"<td>340.00</td><td>1.64%",
    )
    with pytest.raises(MarketDataError, match="independent traded pair disagrees"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: changed if "stockanalysis.com" in url else transport(url, headers),
        )._verify_missing("MOG.B", "Moog Inc. Class B Common Stock", target_day)
    for bad_page in (
        independent.replace(b"(MOG.B) Stock", b"(MOG.A) Stock"),
        independent.replace(b"<td>88</td>", b"<td>0</td>"),
    ):
        with pytest.raises(MarketDataError):
            NasdaqYahooRegularUniverseProvider(
                transport=lambda url, headers: bad_page if "stockanalysis.com" in url else transport(url, headers),
            )._verify_missing("MOG.B", "Moog Inc. Class B Common Stock", target_day)
    with pytest.raises(MarketDataError, match="corporate-action arbitration"):
        NasdaqYahooRegularUniverseProvider(
            transport=transport, corporate_action_notices={"MOG.B": "https://www.nasdaqtrader.com/notice"},
        )._verify_missing("MOG.B", "Moog Inc. Class B Common Stock", target_day)


def test_regular_universe_recovers_missing_prior_without_applying_future_split():
    target = date(2026, 11, 25)
    stamp = int(datetime(2026, 11, 25, 21, tzinfo=timezone.utc).timestamp())
    yahoo = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "INEO", "dataGranularity": "1d", "exchangeTimezoneName": "America/New_York",
    }, "timestamp": [stamp], "indicators": {"quote": [{
        "close": [0.4899], "volume": [136336],
    }]}}], "error": None}}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "INEO", "companyName": "INNEOVA Holdings Limited Class A Ordinary Shares",
        "exchange": "NASDAQ-CM", "secondaryData": None,
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "INEO", "tradesTable": {"rows": [
            {"date": "11/25/2026", "close": "$0.4899", "volume": "136,690"},
            {"date": "11/24/2026", "close": "$0.425", "volume": "133,482"},
        ]},
    }}).encode()
    page_url = "https://chartexchange.com/symbol/nasdaq-ineo/historical/"
    independent = f'''<html><head><title>INEO Historical Prices - INNEOVA Holdings | ChartExchange</title>
<link rel="canonical" href="{page_url}"/></head><body><table>
<tr><td>Date ( EST )</td><td>Open</td><td>High</td><td>Low</td><td>Close</td><td>Change</td></tr>
<tr><td>2026-11-25</td><td>0.4522</td><td>0.4900</td><td>0.4200</td><td>0.4899</td><td>+15.271%</td></tr>
<tr><td>2026-11-24</td><td>0.4117</td><td>0.4975</td><td>0.4001</td><td>0.4250</td><td>-15.991%</td></tr>
</table></body></html>'''.encode()
    future_stamp = int(datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc).timestamp())
    actions = json.dumps({"chart": {"result": [{"meta": {"symbol": "INEO"},
        "events": {"splits": {str(future_stamp): {"date": future_stamp,
                                            "numerator": 1, "denominator": 5}}}}]}}).encode()

    def transport(url, _headers):
        return (info if "/info?" in url else history if "/historical?" in url
                else independent if "chartexchange.com" in url
                else actions if "events=div" in url else yahoo)

    quote, evidence = NasdaqYahooRegularUniverseProvider(transport=transport)._verify_missing(
        "INEO", "INNEOVA Holdings Limited Class A Ordinary Shares", target)
    assert quote["close"] == 0.4899
    assert quote["change_pct"] == pytest.approx((0.4899 / 0.425 - 1) * 100)
    assert evidence["disposition"] == "same_class_dated_pair_recovers_missing_yahoo_previous"
    assert evidence["ignored_future_vendor_split_dates"] == ["2026-11-27"]
    assert evidence["independent_raw_response_sha256"] == hashlib.sha256(independent).hexdigest()

    target_stamp = int(datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc).timestamp())
    current_action = actions.replace(str(future_stamp).encode(), str(target_stamp).encode())
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: current_action if "events=div" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="official split notice"):
        provider._verify_missing("INEO", "INNEOVA Holdings Limited Class A Ordinary Shares", target)

    wrong = independent.replace(b"0.4899", b"0.5000").replace(b"+15.271%", b"+17.647%")
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: wrong if "chartexchange.com" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="independent dated pair disagrees"):
        provider._verify_missing("INEO", "INNEOVA Holdings Limited Class A Ordinary Shares", target)

    class CorroboratingHistory:
        def fetch_pair(self, symbol, previous_day, target_day):
            assert (symbol, previous_day, target_day) == ("INEO", date(2026, 11, 24), target)
            return {"provider_family": "s_p_global", "price_basis": "regular_close_normalized_for_split",
                    "previous_session_date": previous_day.isoformat(), "target_session_date": target_day.isoformat(),
                    "previous_split_normalized_close": 0.4250, "target_regular_close": 0.4899,
                    "previous_display_decimal_places": 4, "target_display_decimal_places": 4,
                    "source_identifier": "https://stockanalysis.com/stocks/ineo/history/",
                    "raw_response_sha256": "a" * 64}

    info_with_target_quote = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "INEO", "companyName": "INNEOVA Holdings Limited Class A Ordinary Shares",
        "exchange": "NASDAQ-CM", "secondaryData": None,
        "primaryData": {"lastTradeTimestamp": "Nov 25, 2026", "lastSalePrice": "$0.4899"},
    }}).encode()
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: wrong if "chartexchange.com" in url
        else info_with_target_quote if "/info?" in url else transport(url, headers),
        split_history_provider=CorroboratingHistory(),
    )
    recovered, evidence = provider._verify_missing(
        "INEO", "INNEOVA Holdings Limited Class A Ordinary Shares", target)
    assert recovered["close"] == 0.4899
    assert evidence["disposition"] == "same_class_dated_pair_with_conflicting_quote_reconciled"
    assert evidence["conflicting_independent_eod"]["target_close"] == 0.5


def test_regular_universe_future_split_does_not_turn_preclose_quote_into_close():
    target = date(2026, 12, 1)
    stamp = int(datetime(2026, 12, 1, 21, 0, 1, tzinfo=timezone.utc).timestamp())
    future = int(datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc).timestamp())
    name = "60 Degrees Pharmaceuticals, Inc. Common Stock"
    yahoo = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "SXTP", "dataGranularity": "1d",
        "exchangeTimezoneName": "America/New_York",
    }, "timestamp": [stamp], "indicators": {"quote": [{
        "close": [0.361], "volume": [870230],
    }]}}], "error": None}}).encode()
    actions = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "SXTP", "chartPreviousClose": 0.3181,
        "regularMarketPrice": 0.361, "regularMarketTime": stamp,
        "exchangeTimezoneName": "America/New_York",
    }, "events": {"splits": {str(future): {
        "date": future, "numerator": 1, "denominator": 7,
    }}}}], "error": None}}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "SXTP", "companyName": name, "exchange": "NASDAQ-CM",
        "primaryData": {"lastTradeTimestamp": "Dec 1, 2026",
                        "lastSalePrice": "$0.361"}, "secondaryData": None,
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "SXTP", "tradesTable": {"rows": [
            {"date": "12/01/2026", "close": "$0.361", "volume": "870,230"},
            {"date": "11/30/2026", "close": "$0.3181", "volume": "206,364"},
        ]},
    }}).encode()
    page_url = "https://chartexchange.com/symbol/nasdaq-sxtp/historical/"
    page = f'''<html><head><title>SXTP Historical Prices | ChartExchange</title>
<link rel="canonical" href="{page_url}"/></head><body><table>
<tr><td>Date ( EST )</td><td>Open</td><td>High</td><td>Low</td><td>Close</td><td>Change</td></tr>
<tr><td>2026-12-01</td><td>0.2950</td><td>0.3825</td><td>0.2603</td><td>0.3700</td><td>+16.316%</td></tr>
<tr><td>2026-11-30</td><td>0.3310</td><td>0.3439</td><td>0.3100</td><td>0.3181</td><td>-7.259%</td></tr>
</table><script>regDate\\":\\"2026-12-01 15:59:50\\" xxx initialPrice\\":0.37</script></body></html>'''.encode()
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-886"
    notice = (b"<html><body>60 Degrees Pharmaceuticals, Inc. (SXTP) will effect "
              b"a one-for-seven (1-7) reverse split of its Common Stock. "
              b"The reverse stock split will become effective on Wednesday, "
              b"December 2, 2026.</body></html>")

    class AdjustedHistory:
        def fetch_pair(self, symbol, previous_day, target_day):
            assert (symbol, previous_day, target_day) == (
                "SXTP", date(2026, 11, 30), target
            )
            return {"provider_family": "s_p_global",
                    "price_basis": "regular_close_normalized_for_split",
                    "previous_session_date": previous_day.isoformat(),
                    "target_session_date": target.isoformat(),
                    "previous_split_normalized_close": 2.23,
                    "target_regular_close": 0.36,
                    "previous_display_decimal_places": 2,
                    "target_display_decimal_places": 2}

    def transport(url, _headers):
        return (info if "/info?" in url else history if "/historical?" in url
                else page if "chartexchange.com" in url
                else actions if "events=div" in url else yahoo)

    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport, corporate_action_notices={"SXTP": notice_url},
        notice_transport=lambda *_: notice,
        split_history_provider=AdjustedHistory(),
    )
    recovered, evidence = provider._verify_missing("SXTP", name, target)
    assert recovered["close"] == 0.361
    assert recovered["change_pct"] == pytest.approx((0.361 / 0.3181 - 1) * 100)
    assert evidence["future_official_action"]["effective_session_date"] == "2026-12-02"
    assert evidence["conflicting_independent_eod"]["target_close"] == 0.37
    assert evidence["conflicting_alternate_history"]["previous_split_normalized_close"] == 2.23
    assert evidence["independent_source_identifier"].startswith(
        "https://query1.finance.yahoo.com/"
    )

    wrong_ratio = actions.replace(b'"denominator": 7', b'"denominator": 8')
    wrong_vendor = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: wrong_ratio if "events=div" in url
        else transport(url, headers),
        corporate_action_notices={"SXTP": notice_url},
        notice_transport=lambda *_: notice,
        split_history_provider=AdjustedHistory(),
    )
    with pytest.raises(MarketDataError, match="future split notice/vendor conflict"):
        wrong_vendor._verify_missing("SXTP", name, target)

    without_notice = NasdaqYahooRegularUniverseProvider(
        transport=transport, split_history_provider=AdjustedHistory(),
    )
    with pytest.raises(MarketDataError, match="independent dated pair disagrees"):
        without_notice._verify_missing("SXTP", name, target)
    late_page = page.replace(b"15:59:50", b"16:00:00")
    late_quote = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: late_page if "chartexchange.com" in url
        else transport(url, headers),
        corporate_action_notices={"SXTP": notice_url},
        notice_transport=lambda *_: notice,
        split_history_provider=AdjustedHistory(),
    )
    with pytest.raises(MarketDataError, match="independent dated pair disagrees"):
        late_quote._verify_missing("SXTP", name, target)


def test_regular_universe_recovers_missing_vendor_prior_after_prior_day_split():
    target = date(2026, 11, 23)
    stamp = int(datetime(2026, 11, 23, 21, tzinfo=timezone.utc).timestamp())
    yahoo = json.dumps({"chart": {"result": [{
        "meta": {"symbol": "CZZL", "longName": "Cizzle Brands Corporation",
                 "dataGranularity": "1d", "exchangeTimezoneName": "America/New_York"},
        "timestamp": [stamp], "indicators": {"quote": [{"close": [3.11], "volume": [48025]}]},
    }], "error": None}}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "CZZL", "tradesTable": {"rows": [
            {"date": "11/23/2026", "close": "$3.11", "volume": "48,025"},
            {"date": "11/20/2026", "close": "$4.07", "volume": "122,153"},
        ]},
    }}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "CZZL", "companyName": "Cizzle Brands Corporation Common Stock",
        "exchange": "NASDAQ-CM", "notifications": [],
    }}).encode()
    split_stamp = int(datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc).timestamp())
    action = json.dumps({"chart": {"result": [{
        "meta": {"symbol": "CZZL"}, "events": {"splits": {str(split_stamp): {
            "date": split_stamp, "numerator": 1, "denominator": 25,
        }}},
    }]}}).encode()
    independent = ("<html><body>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 23, 2026</td><td>3.11</td><td>-23.59%</td></tr>"
                   "<tr><td>Nov 20, 2026</td><td>4.07</td><td>-23.35%</td></tr>"
                   "</table></body></html>").encode()
    sec = (b"Cizzle Brands Corporation common shares under symbol CZZL will begin trading "
           b"on the Nasdaq Capital Market on November 20, 2026. The one post-consolidation "
           b"share for twenty-five pre-consolidation shares takes effect on November 20, 2026.")
    listing = {"event_type": "new_listing", "effective_session_date": "2026-11-20",
               "exchange": "Nasdaq Capital Market",
               "source_url": "https://www.sec.gov/Archives/edgar/data/2105038/000110465926130439/ex99-1.htm"}

    def transport(url, _headers):
        return (independent if "stockanalysis.com" in url else history if "/historical?" in url
                else info if "/info?" in url else action if "div%2Csplits" in url else yahoo)

    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport, notice_transport=lambda *_: sec,
        corporate_action_evidence={"CZZL": listing},
    )
    recovered, evidence = provider._verify_missing(
        "CZZL", "Cizzle Brands Corporation Common Stock", target)
    assert recovered["close"] == 3.11
    assert recovered["change_pct"] == pytest.approx((3.11 / 4.07 - 1) * 100)
    assert evidence["disposition"] == "dated_official_independent_pair_recovers_missing_vendor_previous"
    assert evidence["previous_session_date"] == "2026-11-20"
    assert evidence["official_previous_close"] == 4.07
    assert evidence["comparison_basis"] == "same_symbol_dated_regular_closes_after_verified_listing"
    assert evidence["official_history_raw_response_sha256"] == hashlib.sha256(history).hexdigest()
    assert evidence["listing_raw_response_sha256"] == hashlib.sha256(sec).hexdigest()

    with pytest.raises(MarketDataError, match="official split notice"):
        NasdaqYahooRegularUniverseProvider(transport=transport)._verify_missing(
            "CZZL", "Cizzle Brands Corporation Common Stock", target)

    bad_prior = independent.replace(b"4.07", b"4.20")
    with pytest.raises(MarketDataError, match="independent missing-vendor pair disagrees"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: bad_prior if "stockanalysis.com" in url
            else transport(url, headers), notice_transport=lambda *_: sec,
            corporate_action_evidence={"CZZL": listing},
        )._verify_missing("CZZL", "Cizzle Brands Corporation Common Stock", target)
    target_split = action.replace(str(split_stamp).encode(), str(stamp).encode())
    with pytest.raises(MarketDataError, match="official split notice"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: target_split if "div%2Csplits" in url
            else transport(url, headers), notice_transport=lambda *_: sec,
            corporate_action_evidence={"CZZL": listing},
        )._verify_missing("CZZL", "Cizzle Brands Corporation Common Stock", target)


def test_missing_vendor_prior_after_previous_session_split_keeps_new_share_basis():
    target = date(2026, 11, 24)
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-849"
    notice = (b"Parabolic Technologies, Inc. (PARA) will effect a one-for-one hundred "
              b"(1-100) reverse stock split of its Class A Common Stock. The reverse "
              b"stock split will become effective on Monday, November 23, 2026.")
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "PARA", "tradesTable": {"rows": [
            {"date": "11/24/2026", "close": "$3.04", "volume": "489,297"},
            {"date": "11/23/2026", "close": "$2.72", "volume": "8,310"},
        ]},
    }}).encode()
    event_stamp = int(datetime(2026, 11, 23, 14, 30, tzinfo=timezone.utc).timestamp())
    vendor = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "PARA", "chartPreviousClose": 2.72, "regularMarketPrice": 3.04,
        "regularMarketTime": int(datetime(2026, 11, 24, 21, tzinfo=timezone.utc).timestamp()),
        "exchangeTimezoneName": "America/New_York",
    }, "events": {"splits": {"x": {"date": event_stamp,
                                      "numerator": 1, "denominator": 100}}}}]}}).encode()
    independent = ("<html>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 24, 2026</td><td>3.04</td><td>11.76%</td></tr>"
                   "<tr><td>Nov 23, 2026</td><td>2.72</td><td>-1.00%</td></tr>"
                   "</table></html>").encode()
    def transport(url, _headers):
        if "stockanalysis.com" in url: return independent
        if "/historical?" in url: return history
        if "finance/chart/" in url: return vendor
        raise AssertionError(url)
    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport,
        corporate_action_notices={"PARA": notice_url},
        notice_transport=lambda *_: notice,
    )
    recovered, evidence = provider._recover_split_missing_previous(
        "PARA", target, DailyBar(target, 3.04, 489297))
    assert recovered["change_pct"] == pytest.approx((3.04 / 2.72 - 1) * 100)
    assert evidence["disposition"] == "post_action_dated_pair_recovers_missing_yahoo_previous"
    assert evidence["official_previous_price_basis"] == "already_split_normalized"
    assert evidence["applied_split_factor"] == 1
    assert evidence["comparison_basis"] == "both_regular_sessions_after_verified_split"
    no_event_payload = json.loads(vendor)
    no_event_payload["chart"]["result"][0]["events"] = {}
    empty_action = json.dumps(no_event_payload).encode()
    with pytest.raises(MarketDataError, match="post-action dated return or volume missing"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: empty_action if "finance/chart/" in url
            else transport(url, headers),
            corporate_action_notices={"PARA": notice_url}, notice_transport=lambda *_: notice,
        )._recover_split_missing_previous("PARA", target, DailyBar(target, 3.04, 489297))
    with pytest.raises(MarketDataError, match="post-action independent return disagrees"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: independent.replace(b"11.76%", b"25.00%")
            if "stockanalysis.com" in url else transport(url, headers),
            corporate_action_notices={"PARA": notice_url}, notice_transport=lambda *_: notice,
        )._recover_split_missing_previous("PARA", target, DailyBar(target, 3.04, 489297))
    with pytest.raises(MarketDataError, match="vendor split conflicts with notice"):
        NasdaqYahooRegularUniverseProvider(
            transport=transport,
            corporate_action_notices={"PARA": notice_url},
            notice_transport=lambda *_: notice.replace(b"November 23", b"November 20"),
        )._recover_split_missing_previous("PARA", target, DailyBar(target, 3.04, 489297))


def test_regular_universe_audits_first_trading_session_without_inventing_prior_close():
    target = date(2026, 11, 10)
    stamp = int(datetime(2026, 11, 10, 21, 0, tzinfo=timezone.utc).timestamp())
    yahoo = json.dumps({"chart": {"result": [{
        "meta": {"symbol": "SCQC", "dataGranularity": "1d", "exchangeTimezoneName": "America/New_York"},
        "timestamp": [stamp], "indicators": {"quote": [{"close": [9.86], "volume": [369009]}]},
    }], "error": None}}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "SCQC", "exchange": "NASDAQ-GM", "primaryData": {
            "lastTradeTimestamp": "Nov 11, 2026 9:31 AM ET", "lastSalePrice": "$9.87",
        },
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "SCQC", "tradesTable": {"rows": [{"date": "11/10/2026", "close": "$9.86"}]},
    }}).encode()
    def transport(url, _headers):
        return history if "/historical?" in url else info if "/info?" in url else yahoo
    result, evidence = NasdaqYahooRegularUniverseProvider(transport=transport)._verify_missing(
        "SCQC", "SPACCircle Acquisition Corp. Class A Ordinary Shares", target)
    assert result is None
    assert evidence["disposition"] == "first_trading_session_no_comparable_prior"
    assert evidence["prior_session_rows"] == 0
    assert evidence["official_target_close"] == 9.86
    assert evidence["chart_raw_response_sha256"] == hashlib.sha256(yahoo).hexdigest()
    assert evidence["official_history_raw_response_sha256"] == hashlib.sha256(history).hexdigest()

    conflicting = history.replace(b"$9.86", b"$9.40")
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: conflicting if "/historical?" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="first-session closes disagree"):
        provider._verify_missing("SCQC", "SPACCircle Acquisition Corp. Class A Ordinary Shares", target)


def test_regular_universe_vendor_error_requires_explicit_dated_no_trade_row():
    target = date(2026, 11, 13)
    prior_stamp = int(datetime(2026, 11, 12, 21, 0, tzinfo=timezone.utc).timestamp())
    target_stamp = int(datetime(2026, 11, 13, 21, 0, tzinfo=timezone.utc).timestamp())
    info = b'{"data":null,"status":{"rCode":200,"bCodeMessage":[{"code":3004,"errorMessage":"Error while calling vendor"}]}}'
    chart = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "EMIS", "longName": "Emmis Acquisition Corp.",
        "exchangeTimezoneName": "America/New_York", "dataGranularity": "1d",
    }, "timestamp": [prior_stamp, target_stamp], "indicators": {"quote": [{
        "close": [10.33, None], "volume": [186, None],
    }]}}], "error": None}}).encode()
    history = json.dumps({"data": {"symbol": "EMIS", "tradesTable": {"rows": [
        {"date": "11/13/2026", "close": "$10.33", "volume": "0"},
        {"date": "11/12/2026", "close": "$10.33", "volume": "186"},
    ]}}, "status": {"rCode": 200}}).encode()

    def transport(url, _headers):
        return info if "/info?" in url else history if "/historical?" in url else chart

    result, evidence = NasdaqYahooRegularUniverseProvider(transport=transport)._verify_missing(
        "EMIS", "Emmis Acquisition Corp.", target)
    assert result is None
    assert evidence["disposition"] == "vendor_error_official_dated_no_trade"
    assert evidence["official_no_trade_target_session_date"] == target.isoformat()
    assert evidence["official_no_trade_raw_response_sha256"] == hashlib.sha256(history).hexdigest()
    assert evidence["chart_raw_response_sha256"] == hashlib.sha256(chart).hexdigest()

    missing_target = history.replace(b'"11/13/2026"', b'"11/11/2026"')
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: missing_target if "/historical?" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="dated no-trade row missing"):
        provider._verify_missing("EMIS", "Emmis Acquisition Corp.", target)

    unknown_target = history.replace(b'"volume": "0"', b'"volume": "N/A"')
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: unknown_target if "/historical?" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="no-trade evidence conflicts"):
        provider._verify_missing("EMIS", "Emmis Acquisition Corp.", target)

    traded_target = history.replace(b'"volume": "0"', b'"volume": "18"')
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: traded_target if "/historical?" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="no-trade evidence conflicts"):
        provider._verify_missing("EMIS", "Emmis Acquisition Corp.", target)


def test_missing_target_bar_needs_dated_no_trade_and_rejects_date_only_quote_conflict():
    target = date(2026, 11, 25)
    prior_stamp = int(datetime(2026, 11, 24, 14, 30, tzinfo=timezone.utc).timestamp())
    target_stamp = int(datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc).timestamp())
    chart = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "EQS", "exchangeTimezoneName": "America/New_York", "dataGranularity": "1d",
    }, "timestamp": [prior_stamp, target_stamp], "indicators": {"quote": [{
        "close": [0.54, None], "volume": [5474, None],
    }]}}], "error": None}}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "EQS", "exchange": "NYSE", "primaryData": {
            "lastTradeTimestamp": "Nov 25, 2026", "lastSalePrice": "$0.69",
        },
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "EQS", "tradesTable": {"rows": [
            {"date": "11/25/2026", "close": "$0.54", "volume": "N/A"},
            {"date": "11/24/2026", "close": "$0.54", "volume": "5,474"},
        ]},
    }}).encode()

    def transport(url, _headers):
        return info if "/info?" in url else history if "/historical?" in url else chart

    with pytest.raises(MarketDataError, match="missing target no-trade evidence conflicts"):
        NasdaqYahooRegularUniverseProvider(transport=transport)._verify_missing(
            "EQS", "Equus Total Return, Inc.", target)

    matching_info = info.replace(b"$0.69", b"$0.54")
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: matching_info if "/info?" in url else transport(url, headers))
    with pytest.raises(MarketDataError, match="missing target no-trade evidence conflicts"):
        provider._verify_missing("EQS", "Equus Total Return, Inc.", target)

    zero_history = history.replace(b'"volume": "N/A"', b'"volume": "0"')
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: zero_history if "/historical?" in url
        else matching_info if "/info?" in url else chart)
    result, evidence = provider._verify_missing("EQS", "Equus Total Return, Inc.", target)
    assert result is None
    assert evidence["disposition"] == "missing_target_official_dated_no_trade"
    assert evidence["official_no_trade_raw_response_sha256"] == hashlib.sha256(zero_history).hexdigest()

    absent_history = zero_history.replace(b'"11/25/2026"', b'"11/23/2026"')
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda url, headers: absent_history if "/historical?" in url
        else matching_info if "/info?" in url else chart)
    with pytest.raises(MarketDataError, match="dated no-trade row missing"):
        provider._verify_missing("EQS", "Equus Total Return, Inc.", target)


def test_missing_vendor_close_on_traded_day_requires_official_and_independent_dated_pair():
    target = date(2026, 11, 30)
    previous = date(2026, 11, 27)
    stamps = [int(datetime(day.year, day.month, day.day, 14, 30,
                           tzinfo=timezone.utc).timestamp()) for day in (previous, target)]
    chart = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "ADEA", "exchangeTimezoneName": "America/New_York", "dataGranularity": "1d",
    }, "timestamp": stamps, "indicators": {"quote": [{
        "close": [14.99, None], "volume": [972192, 1774607],
    }]}}], "error": None}}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "ADEA", "exchange": "NASDAQ-GS", "primaryData": {
            "lastTradeTimestamp": "Nov 30, 2026", "lastSalePrice": "$15.90",
        },
    }}).encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "ADEA", "tradesTable": {"rows": [
            {"date": "11/30/2026", "close": "$15.90", "volume": "1,776,129"},
            {"date": "11/27/2026", "close": "$14.99", "volume": "972,205"},
        ]},
    }}).encode()

    class Independent:
        def __init__(self, target_close=15.90):
            self.target_close = target_close

        def fetch_pair(self, symbol, previous_session, target_session):
            assert (symbol, previous_session, target_session) == ("ADEA", previous, target)
            return {"provider_family": "s_p_global", "price_basis": "regular_close_normalized_for_split",
                    "previous_session_date": previous.isoformat(),
                    "target_session_date": target.isoformat(),
                    "previous_split_normalized_close": 14.99, "target_regular_close": self.target_close,
                    "previous_display_decimal_places": 2, "target_display_decimal_places": 2,
                    "source_identifier": "https://stockanalysis.com/stocks/adea/history/",
                    "raw_response_sha256": "a" * 64}

    def transport(url, _headers):
        return info if "/info?" in url else history if "/historical?" in url else chart

    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport, split_history_provider=Independent())
    result, evidence = provider._verify_missing("ADEA", "Adeia Inc. Common Stock", target)
    assert result["close"] == 15.90
    assert result["change_pct"] == pytest.approx((15.90 / 14.99 - 1) * 100)
    assert evidence["disposition"] == "missing_vendor_close_official_traded_pair_independently_verified"
    assert evidence["official_history_raw_response_sha256"] == hashlib.sha256(history).hexdigest()

    with pytest.raises(MarketDataError, match="traded pair conflicts"):
        NasdaqYahooRegularUniverseProvider(
            transport=transport, split_history_provider=Independent(15.91),
        )._verify_missing("ADEA", "Adeia Inc. Common Stock", target)
    with pytest.raises(MarketDataError, match="split basis needs arbitration"):
        NasdaqYahooRegularUniverseProvider(
            transport=transport, split_history_provider=Independent(),
            corporate_action_notices={"ADEA": "https://www.nasdaqtrader.com/TraderNews.aspx?id=notice"},
        )._verify_missing("ADEA", "Adeia Inc. Common Stock", target)


def test_regular_universe_same_security_ticker_change_uses_official_and_predecessor_pair():
    target = date(2026, 11, 13)
    previous = date(2026, 11, 12)
    stamp = lambda day: int(datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc).timestamp())
    info = b'{"status":{"rCode":200},"data":{"symbol":"NEW","exchange":"NASDAQ-CM"}}'
    history = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "NEW", "tradesTable": {"rows": [
            {"date": "11/13/2026", "close": "$9.13", "volume": "54351"},
            {"date": "11/12/2026", "close": "$9.00", "volume": "106376"},
        ]}}}).encode()
    def chart(symbol, day, close):
        return json.dumps({"chart": {"result": [{"meta": {
            "symbol": symbol, "longName": "Issuer Ltd",
            "exchangeTimezoneName": "America/New_York", "dataGranularity": "1d",
        }, "timestamp": [stamp(day)], "indicators": {"quote": [{
            "close": [close], "volume": [54351],
        }]}}], "error": None}}).encode()
    new_chart = chart("NEW", target, 9.13)
    old_chart = chart("OLD", previous, 9.00)
    sec = (b"Issuer Ltd Class A ordinary shares on Nasdaq Capital Market: "
           b"Change in Trading Symbol from OLD to NEW at open on November 13, 2026. "
           b"The CUSIP number and rights of shareholders remain unchanged.")
    action = {"event_type": "ticker_change", "prior_ticker": "OLD",
              "effective_session_date": target.isoformat(), "exchange": "Nasdaq Capital Market",
              "source_url": "https://www.sec.gov/Archives/edgar/data/123/456/change.htm"}
    def transport(url, _headers):
        return (info if "/info?" in url else history if "/historical?" in url
                else new_chart if "/finance/chart/NEW?" in url else old_chart)
    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport, notice_transport=lambda *_: sec,
        corporate_action_evidence={"NEW": action})
    result, evidence = provider._verify_missing("NEW", "Issuer Ltd Class A Ordinary Shares", target)
    assert result["close"] == 9.13
    assert result["change_pct"] == pytest.approx((9.13 / 9.00 - 1) * 100)
    assert evidence["disposition"] == "same_security_ticker_change_dated_pair"
    assert evidence["previous_symbol"] == "OLD"
    assert evidence["corporate_action_raw_response_sha256"] == hashlib.sha256(sec).hexdigest()
    assert evidence["predecessor_raw_response_sha256"] == hashlib.sha256(old_chart).hexdigest()
    assert evidence["comparison_basis"] == "same_class_same_cusip_regular_closes_no_split"

    with pytest.raises(MarketDataError, match="same-security ticker change"):
        NasdaqYahooRegularUniverseProvider(
            transport=transport, notice_transport=lambda *_: sec.replace(b"remain unchanged", b"will change"),
            corporate_action_evidence={"NEW": action},
        )._verify_missing("NEW", "Issuer Ltd Class A Ordinary Shares", target)
    with pytest.raises(MarketDataError, match="predecessor or target close disagrees"):
        NasdaqYahooRegularUniverseProvider(
            transport=lambda url, headers: old_chart.replace(b"9.0", b"8.5")
            if "/finance/chart/OLD?" in url else transport(url, headers),
            notice_transport=lambda *_: sec, corporate_action_evidence={"NEW": action},
        )._verify_missing("NEW", "Issuer Ltd Class A Ordinary Shares", target)


def test_dated_exchange_history_replaces_conflicting_info_quote_only_with_support():
    target = date(2026, 11, 5)
    candidate = {
        "symbol": "LABT", "_close": 0.60,
        "_change_pct": (0.60 / 0.1914 - 1) * 100,
        "quote_source_identifier": "https://api.nasdaq.com/api/quote/LABT/info?assetclass=stocks",
        "volume": 700_000_000,
    }
    official = {
        "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
        "target_close_verified": True, "target_close_source": "nasdaq_historical",
        "target_timestamp": "Nasdaq historical close 11/05/2026",
        "target_session_date": target.isoformat(), "previous_session_date": "2026-11-04",
        "previous_close": 0.1914, "target_close": 0.5406,
        "source_identifiers": ["https://api.nasdaq.com/dated-history"],
        "raw_response_sha256": ["a" * 64],
    }
    action = {"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
              "status": "checked_none", "source_identifier": "https://query1.finance.yahoo.com/action",
              "raw_response_sha256": "b" * 64}
    independent = [{
        "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
        "session": "regular_close", "target_session_date": target.isoformat(),
        "previous_close": 0.1914, "target_close": 0.55,
        "last_regular_quote_timestamp": "2026-11-05 15:58:42",
        "last_regular_quote_price": 0.55, "display_decimal_places": 4,
        "source_identifier": "https://chartexchange.com/symbol/nasdaq-labt/historical/",
        "raw_response_sha256": "c" * 64,
    }]
    args = dict(candidate=candidate, historical_provider="yahoo_chart_query1",
                historical_previous_close=0.19, historical_target_close=0.5406,
                historical_change_pct=(0.5406 / 0.19 - 1) * 100,
                official=official, corporate_action=action, minute_close=None,
                independent_sources=independent, tolerance_pct=0.2,
                resolved_at="2026-11-06T03:00:00+00:00")
    result = resolve_discrepancy(**args)
    assert result["discrepancy_reason"] == "dated_exchange_history_over_conflicting_info_quote"
    assert result["canonical_previous_close"] == 0.1914
    assert result["canonical_target_close"] == 0.5406
    assert result["basis_evidence"]["conflicting_info_quote_close"] == 0.60
    assert result["basis_evidence"]["independent_previous_close_support"][0]["last_regular_quote_timestamp"] == "2026-11-05 15:58:42"
    yahoo_candidate = {
        **candidate, "_close": 0.54,
        "_change_pct": (0.54 / 0.1914 - 1) * 100,
        "quote_source_identifier": "https://query1.finance.yahoo.com/v8/finance/chart/LABT?interval=1d",
    }
    rounded = resolve_discrepancy(**{
        **args, "candidate": yahoo_candidate, "historical_target_close": 0.54,
        "historical_change_pct": (0.54 / 0.19 - 1) * 100,
    })
    assert rounded["discrepancy_reason"] == "dated_exchange_history_over_vendor_previous_rounding"
    assert rounded["canonical_previous_close"] == 0.1914
    assert rounded["canonical_target_close"] == 0.5406
    assert rounded["basis_evidence"]["vendor_target_rounding_places"] == 2
    other_official = {**official, "previous_close": 0.4835, "target_close": 0.621}
    other_previous = {**independent[0], "previous_close": 0.4835,
                      "target_close": 0.60, "last_regular_quote_price": 0.60,
                      "last_regular_quote_timestamp": "2026-11-05 15:58:38"}
    other_candidate = {**yahoo_candidate, "symbol": "INTZ", "_close": 0.62,
                       "_change_pct": (0.62 / 0.4835 - 1) * 100,
                       "quote_source_identifier": "https://query1.finance.yahoo.com/v8/finance/chart/INTZ?interval=1d"}
    other_args = {**args, "candidate": other_candidate,
                  "official": other_official,
                  "historical_previous_close": 0.48,
                  "historical_target_close": 0.62,
                  "historical_change_pct": (0.62 / 0.48 - 1) * 100,
                  "independent_sources": [other_previous]}
    other_result = resolve_discrepancy(**other_args)
    assert other_result["canonical_target_close"] == 0.621
    assert any(item.get("support_role") == "independent_precise_previous_preclose_quote"
               for item in other_result["basis_evidence"]["independent_previous_close_support"])
    with pytest.raises(MarketDataError, match="no independent supporting source"):
        resolve_discrepancy(**{**other_args, "independent_sources": [
            {**other_previous, "last_regular_quote_timestamp": "2026-11-05 16:01:00"},
        ]})
    with pytest.raises(MarketDataError, match="official market source does not support Screener"):
        resolve_discrepancy(**{**args, "historical_target_close": 0.57})
    with pytest.raises(MarketDataError, match="official market source does not support Screener"):
        resolve_discrepancy(**{**args, "independent_sources": [
            {**independent[0], "previous_close": 0.18},
        ]})


def test_official_dated_close_uses_independent_reported_return_over_conflicting_eod():
    target = date(2026, 11, 10)
    official = {
        "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
        "target_close_verified": True, "target_close_source": "nasdaq_historical",
        "target_timestamp": "Nasdaq historical close 11/10/2026",
        "target_session_date": target.isoformat(), "previous_session_date": "2026-11-09",
        "previous_close": 0.2875, "target_close": 0.372,
        "source_identifiers": ["https://api.nasdaq.com/dated-history"],
        "raw_response_sha256": ["a" * 64],
    }
    action = {"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
              "status": "checked_none", "source_identifier": "https://query1.finance.yahoo.com/action",
              "raw_response_sha256": "b" * 64}
    chart = {"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
             "session": "regular_close", "target_session_date": target.isoformat(),
             "previous_close": 0.2875, "target_close": 0.38,
             "reported_pct_raw": "+32.174%", "display_decimal_places": 4,
             "source_identifier": "https://chartexchange.com/symbol/nasdaq-evgn/historical/",
             "raw_response_sha256": "c" * 64}
    sp = {"provider": "stockanalysis_historical_s_p_global", "provider_family": "s_p_global",
          "session": "regular_close", "target_session_date": target.isoformat(),
          "previous_close": 0.29, "target_close": 0.37,
          "raw_value": "0.37", "parsed_value": 0.37,
          "reported_change_raw": "29.39%", "display_decimal_places": 2,
          "price_basis": "regular_close_normalized_for_split",
          "source_identifier": "https://stockanalysis.com/stocks/evgn/history/",
          "raw_response_sha256": "d" * 64}
    args = dict(candidate={"symbol": "EVGN", "_close": 0.37,
                           "_change_pct": (0.37 / 0.29 - 1) * 100,
                           "quote_source_identifier": "https://query1.finance.yahoo.com/v8/finance/chart/EVGN?interval=1d"},
                historical_provider="yahoo_chart_query1", historical_previous_close=0.29,
                historical_target_close=0.37, historical_change_pct=(0.37 / 0.29 - 1) * 100,
                official=official, corporate_action=action,
                minute_close={"provider": "yahoo_minute", "provider_family": "yahoo",
                              "previous_close": 0.28, "target_close": 0.37,
                              "source_identifier": "https://query1.finance.yahoo.com/minute",
                              "raw_response_sha256": "e" * 64},
                independent_sources=[chart, sp], tolerance_pct=0.2,
                resolved_at="2026-11-11T15:00:00+00:00")
    resolved = resolve_discrepancy(**args)
    assert resolved["discrepancy_reason"] == "dated_exchange_history_over_vendor_previous_rounding"
    assert resolved["canonical_previous_close"] == 0.2875
    assert resolved["canonical_target_close"] == 0.372
    assert resolved["basis_evidence"]["conflicting_independent_eod"][0]["provider_family"] == "chartexchange"
    assert any(s["role"] == "independent_reported_change_and_rounded_pair"
               for s in resolved["supporting_sources"])
    with pytest.raises(MarketDataError, match="official market source does not support Screener"):
        resolve_discrepancy(**{**args, "independent_sources": [chart,
                             {**sp, "reported_change_raw": "32.17%"}]})


def yahoo_bytes(symbol="^SOX", timestamps=None, closes=None, adjusted=None):
    timestamps = timestamps or [STAMP_AUG_31, STAMP_SEP_1]
    closes = closes or [100.0, 110.0]
    indicators = {"quote": [{"close": closes}]}
    if adjusted is not None:
        indicators["adjclose"] = [{"adjclose": adjusted}]
    return json.dumps({
        "chart": {"result": [{
            "meta": {"symbol": symbol, "dataGranularity": "1d", "exchangeTimezoneName": "America/New_York"},
            "timestamp": timestamps, "indicators": indicators,
        }], "error": None}
    }).encode()


def series(symbol, closes=(100.0, 110.0), days=(date(2026, 8, 31), date(2026, 9, 1)), provider="fixture"):
    return DailySeries(
        symbol=symbol, provider=provider, source_identifier=f"https://example.test/{symbol}",
        retrieved_at="2026-09-02T00:00:00+00:00", raw_response_sha256="a" * 64,
        bars=tuple(DailyBar(day, close) for day, close in zip(days, closes)),
    )


def screener(rows):
    return {
        "provider": "nasdaq_stock_screener", "source_identifier": "https://example.test/screener",
        "retrieved_at": "2026-09-02T00:00:00+00:00", "raw_response_sha256": "b" * 64,
        "rows": rows,
    }


def row(symbol, pct, close=11.0, name=None, cap=100_000_000, volume=100_000):
    previous = close / (1 + pct / 100)
    return {
        "symbol": symbol, "name": name or f"{symbol} Common Stock", "pctchange": str(pct),
        "lastsale": f"${close}", "netchange": str(close - previous), "volume": str(volume),
        "marketCap": str(cap),
    }


def test_yahoo_parses_unadjusted_regular_close_and_provenance():
    provider = YahooChartProvider(
        transport=lambda *_: yahoo_bytes(adjusted=[1.0, 2.0]), now=lambda: NOW,
    )
    result = provider.fetch("^SOX", date(2026, 8, 31), date(2026, 9, 1))
    assert [bar.session_date for bar in result.bars] == [date(2026, 8, 31), date(2026, 9, 1)]
    assert [bar.regular_close for bar in result.bars] == [100.0, 110.0]
    assert result.provider == "yahoo_chart_query1"
    assert len(result.raw_response_sha256) == 64
    parsed = urlparse(result.source_identifier)
    assert unquote(parsed.path).endswith("/^SOX")
    assert parse_qs(parsed.query)["interval"] == ["1d"]
    assert parse_qs(parsed.query)["includeAdjustedClose"] == ["false"]


def test_yahoo_preserves_zero_volume_for_no_trade_detection():
    payload = json.loads(yahoo_bytes())
    payload["chart"]["result"][0]["indicators"]["quote"][0]["volume"] = [123, 0]
    provider = YahooChartProvider(
        transport=lambda *_: json.dumps(payload).encode(), now=lambda: NOW,
    )
    result = provider.fetch("^SOX", date(2026, 8, 31), date(2026, 9, 1))
    assert [bar.volume for bar in result.bars] == [123.0, 0.0]


def test_captured_class_share_alias_requires_matching_issuer_identity():
    raw = (ROOT / "tests/fixtures/ny_market_gtn_a_yahoo_20261029.json").read_bytes()
    requests = []

    def transport(url, _headers):
        requests.append(url)
        if "/GTN.A?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        return raw

    provider = YahooChartProvider(transport=transport, expected_names={"GTN.A": "Gray Media, Inc."})
    result = provider.fetch("GTN.A", date(2026, 10, 19), date(2026, 10, 29))
    assert [bar.session_date for bar in result.bars][-1] == date(2026, 10, 29)
    assert ["/GTN.A?" in url for url in requests] == [True, False]
    assert "/GTN-A?" in result.source_identifier
    assert result.symbol == "GTN.A"
    assert result.symbol_mapping_evidence == {
        "canonical_symbol": "GTN.A", "provider_symbol": "GTN-A",
        "screener_company_name": "Gray Media, Inc.",
        "provider_company_name": "Gray Media, Inc.",
        "provider_instrument_type": "EQUITY", "provider_currency": "USD",
        "source_identifier": result.source_identifier,
        "raw_response_sha256": hashlib.sha256(raw).hexdigest(),
        "rule": "single_class_suffix_dot_to_hyphen_after_404",
    }


def test_captured_ads_class_alias_matches_issuer_short_name_and_security_descriptor():
    raw = (ROOT / "tests/fixtures/ny_market_cig_c_yahoo_20261106.json").read_bytes()
    def transport(url, _headers):
        if "/CIG.C?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        assert "/CIG-C?" in url
        return raw
    provider = YahooChartProvider(
        transport=transport,
        expected_names={"CIG.C": "Comp En De Mn Cemig ADS American Depositary Receipts"},
    )
    result = provider.fetch("CIG.C", date(2026, 10, 27), date(2026, 11, 6))
    mapping = result.symbol_mapping_evidence
    assert result.symbol == "CIG.C" and result.bars[-1].session_date == date(2026, 11, 6)
    assert mapping["provider_symbol"] == "CIG-C"
    assert mapping["provider_company_name"] == "Comp En De Mn Cemig"
    assert mapping["name_match_rule"] == "issuer_short_name_with_ads_security_descriptor"
    assert mapping["screener_security_descriptor"] == "ADS American Depositary Receipts"
    assert mapping["provider_exchange"] == "NYSE"
    assert mapping["raw_response_sha256"] == hashlib.sha256(raw).hexdigest()

    provider.expected_names["CIG.C"] = "Different Company ADS American Depositary Receipts"
    with pytest.raises(MarketDataError, match="alias identity mismatch"):
        provider.fetch("CIG.C", date(2026, 10, 27), date(2026, 11, 6))
    provider.expected_names["CIG.C"] = "Comp En De Mn Cemig ADS American Depositary Receipts"
    wrong_symbol = json.loads(raw)
    wrong_symbol["chart"]["result"][0]["meta"]["symbol"] = "CIG-A"
    def wrong_transport(url, headers):
        return json.dumps(wrong_symbol).encode() if "/CIG-C?" in url else transport(url, headers)
    provider.transport = wrong_transport
    with pytest.raises(MarketDataError, match="response symbol mismatch"):
        provider.fetch("CIG.C", date(2026, 10, 27), date(2026, 11, 6))


def test_captured_class_suffix_alias_requires_matching_class_and_issuer():
    raw = (ROOT / "tests/fixtures/ny_market_gef_b_yahoo_20261106.json").read_bytes()
    def transport(url, _headers):
        if "/GEF.B?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        assert "/GEF-B?" in url
        return raw
    provider = YahooChartProvider(
        transport=transport,
        expected_names={"GEF.B": "Greif Inc. Corporation Class B Common Stock"},
    )
    mapped = provider.fetch("GEF.B", date(2026, 10, 27), date(2026, 11, 6))
    assert mapped.symbol_mapping_evidence["provider_company_name"] == "Greif, Inc. Corporation"
    assert mapped.symbol_mapping_evidence["name_match_rule"] == "issuer_short_name_with_class_security_descriptor"
    assert mapped.symbol_mapping_evidence["screener_security_descriptor"] == "Class B Common Stock"
    provider.expected_names["GEF.B"] = "Greif Inc. Corporation Class A Common Stock"
    with pytest.raises(MarketDataError, match="alias identity mismatch"):
        provider.fetch("GEF.B", date(2026, 10, 27), date(2026, 11, 6))
    provider.expected_names["GEF.B"] = "Other Company Corporation Class B Common Stock"
    with pytest.raises(MarketDataError, match="alias identity mismatch"):
        provider.fetch("GEF.B", date(2026, 10, 27), date(2026, 11, 6))


def test_short_issuer_name_keeps_class_letter_guard():
    raw = (ROOT / "tests/fixtures/ny_market_mog_b_yahoo_20261106.json").read_bytes()
    def transport(url, _headers):
        if "/MOG.B?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        assert "/MOG-B?" in url
        return raw
    provider = YahooChartProvider(
        transport=transport, expected_names={"MOG.B": "Moog Inc. Class B Common Stock"},
    )
    mapped = provider.fetch("MOG.B", date(2026, 10, 27), date(2026, 11, 6))
    assert mapped.symbol_mapping_evidence["provider_company_name"] == "Moog Inc."
    assert mapped.symbol_mapping_evidence["name_match_rule"] == "issuer_short_name_with_class_security_descriptor"
    provider.expected_names["MOG.B"] = "Moog Inc. Class A Common Stock"
    with pytest.raises(MarketDataError, match="alias identity mismatch"):
        provider.fetch("MOG.B", date(2026, 10, 27), date(2026, 11, 6))


def test_captured_class_alias_matches_common_stock_issuer_long_name():
    raw = (ROOT / "tests/fixtures/ny_market_mkc_v_yahoo_20261106.json").read_bytes()
    def transport(url, _headers):
        if "/MKC.V?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        assert "/MKC-V?" in url
        return raw
    provider = YahooChartProvider(
        transport=transport,
        expected_names={"MKC.V": "McCormick & Company Incorporated Common Stock"},
    )
    mapped = provider.fetch("MKC.V", date(2026, 10, 27), date(2026, 11, 6))
    assert mapped.symbol_mapping_evidence["provider_symbol"] == "MKC-V"
    assert mapped.symbol_mapping_evidence["provider_company_name"] == "McCormick & Company, Incorporated"
    assert mapped.symbol_mapping_evidence["name_match_rule"] == "issuer_name_with_common_stock_descriptor"
    provider.expected_names["MKC.V"] = "Different Company Incorporated Common Stock"
    with pytest.raises(MarketDataError, match="alias identity mismatch"):
        provider.fetch("MKC.V", date(2026, 10, 27), date(2026, 11, 6))


@pytest.mark.parametrize("symbol,name,fixture,rule", [
    ("UHAL.B", "U-Haul Holding Company Series N Non-Voting Common Stock ",
     "ny_market_uhal_b_yahoo_20261106.json", "issuer_name_with_voting_security_descriptor"),
    ("LEN.B", "Lennar Corporation Class B",
     "ny_market_len_b_yahoo_20261106.json", "issuer_short_name_with_class_security_descriptor"),
])
def test_other_captured_class_security_descriptors_keep_symbol_and_issuer_guard(symbol, name, fixture, rule):
    raw = (ROOT / "tests/fixtures" / fixture).read_bytes()
    alias = symbol.replace(".", "-")
    def transport(url, _headers):
        if f"/{symbol}?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        assert f"/{alias}?" in url
        return raw
    provider = YahooChartProvider(transport=transport, expected_names={symbol: name})
    mapped = provider.fetch(symbol, date(2026, 10, 27), date(2026, 11, 6))
    assert mapped.symbol_mapping_evidence["provider_symbol"] == alias
    assert mapped.symbol_mapping_evidence["name_match_rule"] == rule
    provider.expected_names[symbol] = "Different Company Class B"
    with pytest.raises(MarketDataError, match="alias identity mismatch"):
        provider.fetch(symbol, date(2026, 10, 27), date(2026, 11, 6))


@pytest.mark.parametrize("expected_name", ["Different Company, Inc.", ""])
def test_class_share_alias_rejects_unverified_issuer_identity(expected_name):
    raw = (ROOT / "tests/fixtures/ny_market_gtn_a_yahoo_20261029.json").read_bytes()

    def transport(url, _headers):
        if "/GTN.A?" in url:
            raise HTTPError(url, 404, "Not Found", None, None)
        return raw

    provider = YahooChartProvider(transport=transport, expected_names={"GTN.A": expected_name})
    with pytest.raises((MarketDataError, HTTPError)):
        provider.fetch("GTN.A", date(2026, 10, 19), date(2026, 10, 29))


def captured_refr_state(pct: str) -> bytes:
    return f"""0 AXWebArea REFR Stock Price | Research Frontiers Inc. Stock Quote (U.S.: Nasdaq) | MarketWatch
1 text AFTER HOURS Last Updated: Sep 18, 2026 at 6:05 p.m. EDT
2 table
  3 row
    4 cell
      5 text CLOSE
    6 cell
      7 text CHG
    8 cell
      9 text CHG %
  10 row
    11 cell
      12 text $0.6513
    13 cell
      14 text 0.2648
    15 cell
      16 text {pct}%
17 text Historical and current end-of-day data provided by
18 link Description: FACTSET
""".encode()


def test_captured_eod_quote_accepts_display_rounding_interval(monkeypatch):
    monkeypatch.setattr(Path, "read_bytes", lambda _path: captured_refr_state("68.49"))
    provider = CapturedEndOfDayQuoteProvider({
        "REFR": {"path": "marketwatch_refr.ax.txt", "source_url": "https://www.marketwatch.com/investing/stock/refr"},
    })
    result = provider.fetch("REFR", date(2026, 9, 18))
    assert result["target_close"] == pytest.approx(0.6513)
    assert result["previous_close"] == pytest.approx(0.3865)


def test_captured_historical_quote_uses_dated_close_and_rejects_wrong_session(monkeypatch):
    raw = b'''<html><head><title>SOAR Historical Prices | ChartExchange</title>
<link rel="canonical" href="https://chartexchange.com/symbol/nyseamerican-soar/historical/"/></head>
<body><table><tr><td>Date<br>( EDT )</td><td>Open</td><td>High</td><td>Low</td>
<td>Close</td><td>Change</td></tr>
<tr><td>2026-09-29</td><td>0.31</td><td>0.43</td><td>0.29</td><td>0.390000</td><td>+22.334%</td></tr>
<tr><td>2026-09-28</td><td>0.37</td><td>0.46</td><td>0.31</td><td>0.318800</td><td>+77.604%</td></tr>
<tr><td>2026-09-25</td><td>0.18</td><td>0.18</td><td>0.17</td><td>0.179500</td><td>-2.233%</td></tr>
</table></body></html>'''
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw)
    provider = CapturedEndOfDayQuoteProvider({
        "SOAR": {"path": "captured.html", "source_url": "https://chartexchange.com/symbol/nyseamerican-soar/historical/"},
    })
    result = provider.fetch("SOAR", date(2026, 9, 28))
    assert result["target_close"] == pytest.approx(0.3188)
    assert result["previous_close"] == pytest.approx(0.1795)
    assert result["primary_exchange"] == "NYSEAMERICAN"
    with pytest.raises(MarketDataError, match="target/previous session missing"):
        provider.fetch("SOAR", date(2026, 9, 25))


def test_split_adjusted_official_pair_over_vendor_daily_requires_dated_event(monkeypatch):
    url = "https://chartexchange.com/symbol/nasdaq-srtm/historical/"
    raw = f'''<html><head><title>SRTM Historical Prices - Stratum Holdings | ChartExchange</title>
<link rel="canonical" href="{url}"/></head><body><table>
<tr><td>Date ( EST )</td><td>Open</td><td>High</td><td>Low</td><td>Close</td><td>Change</td><td>Volume</td><td>Change Since</td><td>Events</td></tr>
<tr><td>2026-11-23</td><td>0.8957</td><td>1.0900</td><td>0.7451</td><td>1.0300</td><td>+36.732%</td><td>636,557</td><td>0.000%</td><td>1 -for- 9 split</td></tr>
<tr><td>2026-11-20</td><td>1.3203</td><td>1.6443</td><td>0.6426</td><td>0.7533</td><td>-14.592%</td><td>7,270,534</td><td>+36.732%</td><td></td></tr>
</table></body></html>'''.encode()
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw)
    captured = CapturedEndOfDayQuoteProvider({"SRTM": {"path": "captured.html", "source_url": url}})
    independent = captured.fetch("SRTM", date(2026, 11, 23))
    assert independent["split_event"] == {
        "effective_session_date": "2026-11-23", "new_shares": 1,
        "old_shares": 9, "raw_text": "1 -for- 9 split",
    }
    official = {
        "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
        "previous_session_date": "2026-11-20", "target_session_date": "2026-11-23",
        "previous_close": 0.7533, "previous_close_raw": 0.7533,
        "previous_price_basis": "already_split_normalized",
        "previous_close_on_target_basis": True, "applied_split_factor": 1.0,
        "target_close": 1.03, "target_close_verified": True,
        "target_close_source": "nasdaq_historical",
        "source_identifiers": ["https://api.nasdaq.com/api/quote/SRTM/historical"],
        "raw_response_sha256": ["a" * 64], "primary_exchange": "NASDAQ-CM",
        "independent_adjusted_history_basis": {
            "price_basis": "regular_close_normalized_for_split",
            "previous_session_date": "2026-11-20", "target_session_date": "2026-11-23",
            "previous_split_normalized_close": 0.75, "target_regular_close": 1.03,
            "previous_display_decimal_places": 2, "target_display_decimal_places": 2,
            "reported_change_raw": "36.73%",
        },
    }
    notice = {"effective_session_date": "2026-11-23", "new_shares": 1, "old_shares": 9}
    action = {"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
              "status": "corporate_action_adjusted", "official_action": notice,
              "source_identifier": "https://query1.finance.yahoo.com/v8/finance/chart/SRTM",
              "raw_response_sha256": "b" * 64}
    candidate = {"symbol": "SRTM", "_close": 1.03,
                 "_change_pct": (1.03 / 0.756 - 1) * 100, "volume": 636557}
    def resolve(source, adjusted=official["independent_adjusted_history_basis"]):
        return resolve_discrepancy(
            candidate=candidate, historical_provider="yahoo_chart_query1",
            historical_previous_close=0.756, historical_target_close=1.03,
            historical_change_pct=candidate["_change_pct"],
            official={**official, "independent_adjusted_history_basis": adjusted},
            corporate_action=action, minute_close=None,
            independent_sources=[source], tolerance_pct=0.25,
            resolved_at="2026-11-24T13:00:00+00:00",
        )
    result = resolve(independent)
    assert result["discrepancy_reason"] == "official_split_normalized_dated_eod_over_vendor_daily"
    assert result["canonical_previous_close"] == 0.7533
    assert result["canonical_target_close"] == 1.03
    assert result["basis_evidence"]["applied_split_factor"] == 1.0
    with pytest.raises(MarketDataError, match="provider discrepancy reason is unresolved"):
        resolve({**independent, "split_event": {**independent["split_event"], "old_shares": 8}})
    with pytest.raises(MarketDataError, match="provider discrepancy reason is unresolved"):
        resolve(independent, {**official["independent_adjusted_history_basis"], "reported_change_raw": "30.00%"})


def test_split_adjusted_pair_accepts_verified_vendor_event_and_independent_dated_return():
    notice = {"effective_session_date": "2026-11-24", "new_shares": 1, "old_shares": 25,
              "source_identifier": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-854",
              "raw_response_sha256": "d" * 64}
    adjusted = {"price_basis": "regular_close_normalized_for_split",
                "previous_session_date": "2026-11-23", "target_session_date": "2026-11-24",
                "previous_split_normalized_close": 6.12, "target_regular_close": 12.80,
                "previous_display_decimal_places": 2, "target_display_decimal_places": 2,
                "reported_change_raw": "109.24%"}
    official = {"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                "previous_session_date": "2026-11-23", "target_session_date": "2026-11-24",
                "previous_close": 6.1175, "previous_close_raw": 6.1175,
                "previous_price_basis": "already_split_normalized",
                "previous_close_on_target_basis": True, "applied_split_factor": 1.0,
                "target_close": 12.8, "target_close_verified": True,
                "target_close_source": "nasdaq_historical",
                "source_identifiers": ["https://api.nasdaq.com/api/quote/JAGX/historical"],
                "raw_response_sha256": ["a" * 64], "primary_exchange": "NASDAQ-CM",
                "independent_adjusted_history_basis": adjusted}
    action = {"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
              "status": "corporate_action_adjusted", "official_action": notice,
              "events": {"splits": {"x": {"date": 1795530600,
                                          "numerator": 1, "denominator": 25}}},
              "meta_symbol": "JAGX", "regular_market_time": 1795554000,
              "regular_market_price": 12.8,
              "source_identifier": "https://query1.finance.yahoo.com/v8/finance/chart/JAGX",
              "raw_response_sha256": "b" * 64}
    independent = {"provider": "stockanalysis_historical_s_p_global",
                   "provider_family": "s_p_global", "session": "regular_close",
                   "target_session_date": "2026-11-24", "previous_close": 6.12,
                   "target_close": 12.8, "reported_change_raw": "109.24%",
                   "source_identifier": "https://stockanalysis.com/stocks/jagx/history/",
                   "raw_response_sha256": "c" * 64}
    def resolve(action_value=action, adjusted_value=adjusted):
        return resolve_discrepancy(
            candidate={"symbol": "JAGX", "_close": 12.8, "_change_pct": 108.98,
                       "volume": "12,213,400"},
            historical_provider="yahoo_chart_query1", historical_previous_close=6.125,
            historical_target_close=12.8,
            historical_change_pct=(12.8 / 6.125 - 1) * 100,
            official={**official, "independent_adjusted_history_basis": adjusted_value},
            corporate_action=action_value, minute_close=None,
            independent_sources=[independent], tolerance_pct=0.20,
            resolved_at="2026-11-25T03:45:00+00:00",
        )
    result = resolve()
    assert result["discrepancy_reason"] == "official_split_normalized_dated_eod_over_vendor_daily"
    assert result["canonical_previous_close"] == 6.1175
    assert result["canonical_target_close"] == 12.8
    assert result["basis_evidence"]["applied_split_factor"] == 1
    assert result["basis_evidence"]["vendor_split_event_verified"] is True
    from lib.ny_market_research import _validate_discrepancy
    assert _validate_discrepancy(result, "JAGX") == result
    with pytest.raises(MarketDataError, match="provider discrepancy reason is unresolved"):
        resolve({**action, "events": {"splits": {"x": {"date": 1795530600,
                                                     "numerator": 1, "denominator": 20}}}})
    with pytest.raises(MarketDataError, match="provider discrepancy reason is unresolved"):
        resolve(adjusted_value={**adjusted, "reported_change_raw": "100.00%"})


def test_complex_action_notice_becomes_bounded_market_data_failure(monkeypatch):
    def ambiguous(*_args, **_kwargs):
        raise ValueError("split notice symbol, ratio or effective session is ambiguous")
    monkeypatch.setattr(NasdaqOfficialCloseProvider, "fetch", ambiguous)
    provider = NasdaqYahooRegularUniverseProvider(
        corporate_action_notices={"AVZO": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-839"})
    with pytest.raises(MarketDataError, match="AVZO: official action cannot be normalized as split-only"):
        provider._official_previous("AVZO", date(2026, 11, 23), 1.0)


def test_missing_capture_fetches_dated_primary_exchange_eod_and_keeps_guardrails():
    url = "https://chartexchange.com/symbol/nyseamerican-paai/historical/"
    raw = f'''<html><head><title>PAAI Historical Prices - Paradium.AI | ChartExchange</title>
<link rel="canonical" href="{url}"/></head><body><table>
<tr><td>Date ( EST )</td><td>Open</td><td>High</td><td>Low</td><td>Close</td><td>Change</td></tr>
<tr><td>2026-11-23</td><td>0.47</td><td>0.91</td><td>0.47</td><td>0.7200</td><td>+98.347%</td></tr>
<tr><td>2026-11-20</td><td>0.44</td><td>0.54</td><td>0.33</td><td>0.3630</td><td>-21.087%</td></tr>
</table></body></html>'''.encode()
    calls = []

    def transport(source_url, _headers):
        calls.append(source_url)
        return raw

    provider = CapturedEndOfDayQuoteProvider({}, live_transport=transport)
    result = provider.fetch("PAAI", date(2026, 11, 23), primary_exchange="AMEX")
    assert calls == [url]
    assert result["target_close"] == 0.72
    assert result["previous_close"] == 0.363
    assert result["target_session_date"] == "2026-11-23"
    assert result["raw_response_sha256"] == hashlib.sha256(raw).hexdigest()
    assert provider.fetch("PAAI", date(2026, 11, 23), primary_exchange="AMEX") == result
    assert calls == [url]
    with pytest.raises(MarketDataError, match="snapshot unavailable"):
        provider.fetch("PAAI", date(2026, 11, 23), primary_exchange="UNKNOWN")
    assert calls == [url]
    with pytest.raises(MarketDataError, match="target/previous session missing"):
        provider.fetch("PAAI", date(2026, 11, 24), primary_exchange="AMEX")


def test_live_independent_eod_does_not_retry_same_denied_endpoint():
    calls = []

    def denied(url, _headers):
        calls.append(url)
        raise HTTPError(url, 403, "Forbidden", None, None)

    provider = CapturedEndOfDayQuoteProvider({}, live_transport=denied)
    for _ in range(2):
        with pytest.raises(HTTPError) as exc:
            provider.fetch("PAAI", date(2026, 11, 23), primary_exchange="AMEX")
        assert exc.value.code == 403
    assert len(calls) == 1


def test_captured_historical_quote_accepts_issuer_title_with_exact_symbol_and_canonical(monkeypatch):
    raw = b'''<html><head><title>OMH Historical Prices - Ohmyhome | ChartExchange</title>
<link rel="canonical" href="https://chartexchange.com/symbol/nasdaq-omh/historical/"/></head>
<body><table><tr><td>Date ( EST )</td><td>Open</td><td>High</td><td>Low</td>
<td>Close</td><td>Change</td></tr>
<tr><td>2026-11-04</td><td>3.25</td><td>18.12</td><td>3.20</td><td>15.5300</td><td>+431.849%</td></tr>
<tr><td>2026-11-03</td><td>2.89</td><td>3.00</td><td>2.89</td><td>2.9200</td><td>0.000%</td></tr>
</table></body></html>'''
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw)
    url = "https://chartexchange.com/symbol/nasdaq-omh/historical/"
    provider = CapturedEndOfDayQuoteProvider({"OMH": {"path": "captured.html", "source_url": url}})
    result = provider.fetch("OMH", date(2026, 11, 4))
    assert (result["previous_close"], result["target_close"]) == (2.92, 15.53)
    assert result["primary_exchange"] == "NASDAQ"
    metadata = rb'regDate\":\"2026-11-04 15:59:03\",\"priceChannel\":\"reg\",\"priceKey\":\"reg\",\"initialPrice\":15.53'
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw.replace(b"</body>", b"<script>" + metadata + b"</script></body>"))
    timed = provider.fetch("OMH", date(2026, 11, 4))
    assert timed["last_regular_quote_timestamp"] == "2026-11-04 15:59:03"
    assert timed["last_regular_quote_price"] == 15.53
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw.replace(b"nasdaq-omh", b"nasdaq-other"))
    with pytest.raises(MarketDataError, match="page identity mismatch"):
        provider.fetch("OMH", date(2026, 11, 4))


def test_captured_stockanalysis_web_table_preserves_rounded_pair_and_reported_return(monkeypatch):
    url = "https://stockanalysis.com/stocks/lfmd/history/"
    capture = f"""LifeMD (LFMD) Stock Price History 1996-2026 ({url})
Crawled: today; Content type: text/html; Source: open({{"ref_id":"{url}"}})
L67: LifeMD, Inc. (LFMD)
L68: NASDAQ: LFMD · Real-Time Price · USD
L97: Date  | Open  | High  | Low  | Close  | Adj. Close  | Change  | Volume
L99: Nov 13, 2026  | 1.87  | 2.34  | 1.85  | 2.20  | 2.20  | 32.63%  | 6,151,676
L100: Nov 12, 2026  | 1.74  | 1.79  | 1.60  | 1.66  | 1.66  | -7.02%  | 2,084,235
L155: Data Source: S&P Global Market Intelligence Last updated: Nov 13, 2026
L157: Historical price data is provided by S&P Global Market Intelligence; past prices are adjusted for stock splits.
""".encode()
    monkeypatch.setattr(Path, "read_bytes", lambda _path: capture)
    provider = CapturedEndOfDayQuoteProvider({"LFMD": {"path": "capture.raw", "source_url": url}})
    result = provider.fetch("LFMD", date(2026, 11, 13))
    assert (result["previous_close"], result["target_close"], result["reported_change_raw"]) == (
        1.66, 2.20, "32.63%",
    )
    assert result["price_basis"] == "regular_close_normalized_for_split"
    with pytest.raises(MarketDataError, match="target/previous session missing"):
        provider.fetch("LFMD", date(2026, 11, 12))
    monkeypatch.setattr(Path, "read_bytes", lambda _path: capture.replace(b"L99: Nov 13", b"L99: Nov 14"))
    with pytest.raises(MarketDataError, match="target/previous session missing"):
        provider.fetch("LFMD", date(2026, 11, 13))
    monkeypatch.setattr(Path, "read_bytes", lambda _path: capture.replace(b"32.63%", b"unknown"))
    with pytest.raises(MarketDataError, match="dated price or return format invalid"):
        provider.fetch("LFMD", date(2026, 11, 13))
    with pytest.raises(MarketDataError, match="URL/symbol mismatch"):
        CapturedEndOfDayQuoteProvider({"LFMD": {"path": "capture.raw", "source_url": url.replace("lfmd", "other")}}).fetch(
            "LFMD", date(2026, 11, 13),
        )


def test_movers_quote_conflict_uses_verified_regular_close_without_widening_tolerance():
    # The dated movers quote and a second publisher show $15.53, while the
    # exchange's 4 PM close and the vendor daily bar both show $15.55.
    args = dict(
        candidate={"_close": 15.53, "_change_pct": (15.53 / 2.92 - 1) * 100,
                   "netchange": None, "volume": 91_220_247},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=2.92, historical_target_close=15.55,
        historical_change_pct=(15.55 / 2.92 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-04", "previous_session_date": "2026-11-03",
                  "previous_close": 2.92, "target_close": 15.55,
                  "source_identifiers": ["https://api.nasdaq.com/omh"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None,
        independent_sources=[{"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
                              "session": "regular_close", "target_session_date": "2026-11-04",
                              "previous_close": 2.92, "target_close": 15.53,
                              "source_identifier": "https://chartexchange.com/symbol/nasdaq-omh/historical/",
                              "raw_response_sha256": "c" * 64}],
        tolerance_pct=0.20, resolved_at="2026-11-04T23:30:00+00:00",
    )
    resolved = resolve_discrepancy(**args)
    assert resolved["discrepancy_reason"] == "movers_quote_differs_from_verified_regular_close"
    assert resolved["basis_evidence"]["movers_quote_close"] == 15.53
    assert resolved["official_target_close"] == 15.55
    later_quote = {**args["candidate"], "_close": 15.25,
                   "_change_pct": (15.25 / 2.92 - 1) * 100}
    later = resolve_discrepancy(**{**args, "candidate": later_quote})
    assert later["discrepancy_reason"] == resolved["discrepancy_reason"]
    assert later["basis_evidence"]["movers_quote_close"] == 15.25
    for changed in (
        {"historical_target_close": 15.53},
        {"historical_previous_close": 2.91},
        {"official": {**args["official"], "target_timestamp": "Nov 4, 2026 4:59 PM ET"}},
        {"corporate_action": {**args["corporate_action"], "status": "corporate_action_found"}},
        {"independent_sources": []},
        {"independent_sources": [{**args["independent_sources"][0], "target_close": 15.40}]},
    ):
        with pytest.raises(MarketDataError):
            resolve_discrepancy(**{**args, **changed})


def test_verified_movers_conflict_corrects_ranked_close_and_percentage_together():
    source = screener([row("OMH", (15.53 / 2.92 - 1) * 100, close=15.53)]
                      + [row(f"T{i:02}", 100 - i, close=10) for i in range(19)])
    history = {"OMH": series("OMH", (2.92, 15.55), provider="yahoo_chart_query1")}
    history.update({f"T{i:02}": series(f"T{i:02}", (10 / (2 - i / 100), 10),
                                        provider="yahoo_chart_query1") for i in range(19)})

    class VerifiedConflict:
        def resolve(self, **_kwargs):
            return {"discrepancy_status": "resolved",
                    "discrepancy_reason": "movers_quote_differs_from_verified_regular_close",
                    "official_previous_close": 2.92, "official_target_close": 15.55,
                    "historical_change_pct": (15.55 / 2.92 - 1) * 100,
                    "basis_evidence": {"comparison_basis": "dated_regular_close_with_conflicting_movers_quote"}}

    ranked = rank_top20(source, target_session_date=date(2026, 9, 1),
                        historical_series=history, discrepancy_arbitrator=VerifiedConflict())
    assert ranked[0]["ticker"] == "OMH"
    assert ranked[0]["close"] == 15.55
    assert ranked[0]["change_pct"] == pytest.approx((15.55 / 2.92 - 1) * 100)


def test_movers_conflict_accepts_only_independently_verified_previous_display_rounding():
    args = dict(
        candidate={"_close": 1.135, "_change_pct": (1.135 / 0.7139 - 1) * 100,
                   "netchange": None, "volume": 163_095_356},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.71, historical_target_close=1.11,
        historical_change_pct=(1.11 / 0.71 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-04", "previous_session_date": "2026-11-03",
                  "previous_close": 0.7139, "target_close": 1.11,
                  "source_identifiers": ["https://api.nasdaq.com/cris"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None,
        independent_sources=[{"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
                              "session": "regular_close", "target_session_date": "2026-11-04",
                              "previous_close": 0.7139, "target_close": 1.13,
                              "source_identifier": "https://chartexchange.com/symbol/nasdaq-cris/historical/",
                              "raw_response_sha256": "c" * 64}],
        tolerance_pct=0.20, resolved_at="2026-11-05T00:00:00+00:00",
    )
    resolved = resolve_discrepancy(**args)
    assert resolved["discrepancy_reason"] == "movers_quote_differs_from_verified_regular_close"
    assert resolved["basis_evidence"]["vendor_daily_previous_rounding_places"] == 2
    assert resolved["official_target_close"] == 1.11
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**{**args, "historical_previous_close": 0.72})
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**{**args, "independent_sources": [
            {**args["independent_sources"][0], "previous_close": 0.71}]})


def test_exchange_regular_quote_uses_independently_verified_precise_previous():
    args = dict(
        candidate={"_close": 1.11, "_change_pct": (1.11 / 0.7139 - 1) * 100,
                   "netchange": None, "volume": 163_095_356},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.71, historical_target_close=1.11,
        historical_change_pct=(1.11 / 0.71 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-04", "previous_session_date": "2026-11-03",
                  "previous_close": 0.7139, "target_close": 1.11,
                  "source_identifiers": ["https://api.nasdaq.com/cris"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None,
        independent_sources=[{"provider": "public_com_previous_close", "provider_family": "public_com",
                              "previous_close": 0.7139, "target_close": None,
                              "source_identifier": "https://public.com/stocks/cris/pre-market",
                              "raw_response_sha256": "c" * 64}],
        tolerance_pct=0.20, resolved_at="2026-11-05T00:00:00+00:00",
    )
    resolved = resolve_discrepancy(**args)
    assert resolved["discrepancy_reason"] == "official_regular_pair_over_vendor_previous_rounding"
    assert resolved["official_previous_close"] == 0.7139
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**{**args, "independent_sources": []})
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**{**args, "corporate_action": {**args["corporate_action"],
                                                   "status": "corporate_action_found"}})


def test_preclose_independent_quote_is_timed_before_official_four_pm_close():
    quote = {"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
             "session": "regular_close", "target_session_date": "2026-11-04",
             "previous_close": 10.77, "target_close": 15.47,
             "last_regular_quote_timestamp": "2026-11-04 15:59:02",
             "last_regular_quote_price": 15.47,
             "primary_exchange": "NASDAQ",
             "source_identifier": "https://chartexchange.com/symbol/nasdaq-lyel/historical/",
             "raw_response_sha256": "c" * 64}
    args = dict(
        candidate={"_close": 15.47, "_change_pct": (15.47 / 10.77 - 1) * 100,
                   "netchange": None, "volume": 1_000_000},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=10.77, historical_target_close=15.43,
        historical_change_pct=(15.43 / 10.77 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-04", "previous_session_date": "2026-11-03",
                  "previous_close": 10.77, "target_close": 15.43,
                  "source_identifiers": ["https://api.nasdaq.com/lyel"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None, independent_sources=[quote],
        tolerance_pct=0.20, resolved_at="2026-11-05T00:00:00+00:00",
    )
    result = resolve_discrepancy(**args)
    assert result["discrepancy_reason"] == "movers_quote_differs_from_verified_regular_close"
    assert result["basis_evidence"]["independent_preclose_quotes"][0]["last_regular_quote_price"] == 15.47
    assert any(source["role"] == "independent_preclose_quote" for source in result["supporting_sources"])
    earlier = resolve_discrepancy(**{**args, "independent_sources": [
        {**quote, "last_regular_quote_timestamp": "2026-11-04 15:58:58"}]})
    assert earlier["discrepancy_reason"] == result["discrepancy_reason"]
    for changed in (
        {"last_regular_quote_timestamp": "2026-11-04 09:29:59"},
        {"last_regular_quote_timestamp": "2026-11-04 16:00:00"},
        {"last_regular_quote_timestamp": "2026-11-03 15:59:02"},
        {"last_regular_quote_price": 15.45},
        {"previous_close": 10.70},
    ):
        with pytest.raises(MarketDataError):
            resolve_discrepancy(**{**args, "independent_sources": [{**quote, **changed}]})


def test_nls_previous_conflict_requires_exact_independent_dated_pair():
    # ATPC 2026-11-04: Nasdaq historical, Yahoo and a dated independent
    # publisher agree on 1.30 -> 1.49, while Nasdaq NLS says 1.24 prior.
    independent = {"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
                   "session": "regular_close", "target_session_date": "2026-11-04",
                   "previous_close": 1.30, "target_close": 1.49,
                   "source_identifier": "https://chartexchange.com/symbol/nasdaq-atpc/historical/",
                   "raw_response_sha256": "c" * 64}
    args = dict(
        candidate={"_close": 1.62, "_change_pct": (1.62 / 1.30 - 1) * 100,
                   "netchange": None, "volume": 130_534},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=1.30, historical_target_close=1.49,
        historical_change_pct=(1.49 / 1.30 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-04", "previous_session_date": "2026-11-03",
                  "previous_close": 1.30, "target_close": 1.49,
                  "nls_previous_close": 1.24, "nls_previous_mismatch": True,
                  "source_identifiers": ["https://api.nasdaq.com/atpc"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None, independent_sources=[independent],
        tolerance_pct=0.20, resolved_at="2026-11-05T00:00:00+00:00",
    )
    result = resolve_discrepancy(**args)
    assert result["discrepancy_reason"] == "movers_quote_differs_from_verified_regular_close"
    assert result["basis_evidence"]["nls_previous_close"] == 1.24
    with pytest.raises(MarketDataError, match="historical/NLS previous close mismatch"):
        resolve_discrepancy(**{**args, "independent_sources": [{**independent, "target_close": 1.48}]})


def test_verified_nls_conflict_below_top20_floor_excludes_moving_quote_candidate():
    class Official:
        def fetch(self, *_):
            return {"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                    "previous_session_date": "2026-08-31", "target_session_date": "2026-09-01",
                    "previous_close": 1.30, "target_close": 1.49,
                    "nls_previous_close": 1.24, "nls_previous_mismatch": True,
                    "source_identifiers": ["https://nasdaq.test/history"],
                    "raw_response_sha256": ["a" * 64]}

    class Actions:
        def fetch(self, *_):
            return {"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                    "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                    "raw_response_sha256": "b" * 64}

    class Independent:
        name = "captured_end_of_day_quote"

        def fetch(self, *_):
            return {"provider": self.name, "provider_family": "chartexchange",
                    "session": "regular_close", "target_session_date": "2026-09-01",
                    "previous_close": 1.30, "target_close": 1.49,
                    "source_identifier": "https://chartexchange.test/atpc",
                    "raw_response_sha256": "c" * 64}

    history = series("ATPC", (1.30, 1.49), provider="yahoo_chart_query1")
    previous, target = history.bars
    arbitrator = LiveDiscrepancyArbitrator(
        official_provider=Official(), action_provider=Actions(), independent_providers=[Independent()])
    result = arbitrator.resolve(ticker="ATPC",
        candidate={"symbol": "ATPC", "_close": 1.62, "_change_pct": (1.62 / 1.30 - 1) * 100},
        historical_series=history, previous=previous, target=target,
        target_session_date=date(2026, 9, 1), expected_previous_session_date=date(2026, 8, 31),
        source_top20_floor_pct=22.88, tolerance_pct=0.20)
    assert result["ranking_disposition"] == "exclude_below_top20_floor"
    assert result["canonical_change_pct"] == pytest.approx((1.49 / 1.30 - 1) * 100)
    assert result["supporting_sources"][-1]["role"] == "independent_dated_regular_close_pair"


def test_non_nasdaq_primary_exchange_eod_resolves_nasdaq_last_sale_difference():
    resolved = resolve_discrepancy(
        candidate={
            "symbol": "GENR", "_close": 0.511, "_change_pct": 50.029,
            "netchange": "0.1704", "volume": "193313853",
        },
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.3406,
        historical_target_close=0.511,
        historical_change_pct=50.029,
        official={
            "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
            "target_close_verified": True, "target_timestamp": "Closed at Sep 23, 2026 4:00 PM ET",
            "target_close_source": "nasdaq_info", "target_session_date": "2026-09-23",
            "previous_close": 0.3406, "target_close": 0.4943,
            "source_identifiers": ["https://nasdaq.test/history"], "raw_response_sha256": ["a" * 64],
        },
        corporate_action={
            "provider": "yahoo_corporate_actions", "provider_family": "yahoo", "status": "checked_none",
            "source_identifier": "https://yahoo.test/actions", "raw_response_sha256": "b" * 64,
        },
        minute_close={
            "provider": "yahoo_minute_close", "provider_family": "yahoo", "price_field": "boundary_open",
            "previous_close": 0.3406, "target_close": 0.511,
            "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "c" * 64,
        },
        independent_sources=[{
            "provider": "captured_end_of_day_quote", "provider_family": "factset",
            "session": "regular_close", "target_session_date": "2026-09-23",
            "previous_close": 0.34, "target_close": 0.51,
            "primary_exchange": "NYSE American", "raw_value": "0.51",
            "source_identifier": "https://www.marketwatch.com/investing/stock/genr",
            "raw_response_sha256": "d" * 64,
        }],
        tolerance_pct=0.2,
        resolved_at="2026-09-23T22:00:00+00:00",
    )
    assert resolved["discrepancy_reason"] == "non_nasdaq_primary_exchange_eod"
    assert resolved["basis_evidence"]["primary_exchange"] == "NYSE American"
    assert resolved["basis_evidence"]["nasdaq_info_close"] == pytest.approx(0.4943)
    assert "canonical_target_close" not in resolved  # two-decimal publisher display


def test_non_nasdaq_exact_primary_pair_supersedes_moving_quote():
    resolved = resolve_discrepancy(
        candidate={"_close": 1.86, "_change_pct": (1.86 / 1.11 - 1) * 100,
                   "netchange": None, "volume": 21_900_043},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=1.11, historical_target_close=1.85,
        historical_change_pct=(1.85 / 1.11 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 4, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-04", "previous_session_date": "2026-11-03",
                  "previous_close": 1.11, "target_close": 1.85,
                  "source_identifiers": ["https://nasdaq.test/cmtg"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None,
        independent_sources=[{"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
                              "session": "regular_close", "target_session_date": "2026-11-04",
                              "previous_close": 1.11, "target_close": 1.85,
                              "primary_exchange": "NYSE", "display_decimal_places": 4,
                              "source_identifier": "https://chartexchange.com/symbol/nyse-cmtg/historical/",
                              "raw_response_sha256": "c" * 64}],
        tolerance_pct=0.20, resolved_at="2026-11-05T00:00:00+00:00",
    )
    assert resolved["discrepancy_reason"] == "non_nasdaq_primary_exchange_eod"
    assert resolved["canonical_previous_close"] == 1.11
    assert resolved["canonical_target_close"] == 1.85


def test_corrected_primary_exchange_quote_reorders_top20_with_audited_displacement():
    previous_day, target_day = date(2026, 11, 16), date(2026, 11, 17)
    source_moves = [(f"T{pct}", float(pct)) for pct in range(40, 21, -1)]
    source_moves += [("MCRP", 30.0), ("PMEC", 20.8)]
    rows = [row(symbol, pct, close=1.0 + pct / 100.0) for symbol, pct in source_moves]
    history = {
        symbol: series(symbol, (1.0, 1.205 if symbol == "MCRP" else 1.0 + pct / 100.0),
                       days=(previous_day, target_day))
        for symbol, pct in source_moves
    }

    class VerifiedPrimaryPair:
        def resolve(self, **kwargs):
            assert kwargs["ticker"] == "MCRP"
            return {
                "discrepancy_status": "resolved",
                "discrepancy_reason": "non_nasdaq_primary_exchange_eod",
                "official_previous_close": 1.0, "official_target_close": 1.30,
                "canonical_previous_close": 1.0, "canonical_target_close": 1.205,
                "corporate_action_status": "checked_none",
                "supporting_sources": [{"provider": "captured_end_of_day_quote",
                                        "raw_response_sha256": "c" * 64}],
                "basis_evidence": {"comparison_basis": "primary_exchange_regular_close"},
            }

    excluded = []
    ranked = rank_top20(screener(rows), target_session_date=target_day,
                        historical_series=history, discrepancy_arbitrator=VerifiedPrimaryPair(),
                        excluded_action_candidates=excluded)
    assert len(ranked) == 20
    assert "MCRP" not in [item["ticker"] for item in ranked]
    assert "PMEC" in [item["ticker"] for item in ranked]
    assert excluded[0]["ticker"] == "MCRP"
    assert excluded[0]["reason"] == "verified_regular_close_below_final_top20_floor"
    assert excluded[0]["verified_change_pct"] == pytest.approx(20.5)
    assert excluded[0]["final_top20_floor_pct"] == pytest.approx(20.8)


def test_captured_eod_quote_rejects_change_outside_display_rounding_interval(monkeypatch):
    monkeypatch.setattr(Path, "read_bytes", lambda _path: captured_refr_state("68.60"))
    provider = CapturedEndOfDayQuoteProvider({
        "REFR": {"path": "marketwatch_refr.ax.txt", "source_url": "https://www.marketwatch.com/investing/stock/refr"},
    })
    with pytest.raises(MarketDataError, match="EOD quote arithmetic mismatch"):
        provider.fetch("REFR", date(2026, 9, 18))


def test_captured_eod_quote_accepts_negative_change(monkeypatch):
    state = """0 AXWebArea BENF Stock Price | Beneficient Stock Quote (U.S.: Nasdaq) | MarketWatch
1 text AFTER HOURS Last Updated: Sep 24, 2026
2 table
  3 row
    4 cell
      5 text CLOSE
    6 cell
      7 text CHG
    8 cell
      9 text CHG %
  10 row
    11 cell
      12 text $1.4500
    13 cell
      14 text -1.4500
    15 cell
      16 text -50.00%
17 text Historical and current end-of-day data provided by
18 link Description: FACTSET
""".encode()
    monkeypatch.setattr(Path, "read_bytes", lambda _path: state)
    provider = CapturedEndOfDayQuoteProvider({
        "BENF": {"path": "marketwatch_benf.ax.txt", "source_url": "https://www.marketwatch.com/investing/stock/benf"},
    })
    result = provider.fetch("BENF", date(2026, 9, 24))
    assert result["target_close"] == pytest.approx(1.45)
    assert result["previous_close"] == pytest.approx(2.90)


def test_captured_eod_display_rounding_supports_official_close_arbitration():
    resolved = resolve_discrepancy(
        candidate={
            "symbol": "REFR", "_close": 0.6513, "_change_pct": 68.469,
            "netchange": "0.2647", "volume": "91327476",
        },
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.38999998569488525,
        historical_target_close=0.6513000130653381,
        historical_change_pct=67.00000947561054,
        official={
            "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
            "target_close_verified": True, "target_timestamp": "Closed at Sep 18, 2026 4:00 PM ET",
            "target_close_source": "nasdaq_info", "target_session_date": "2026-09-18",
            "previous_close": 0.3866, "target_close": 0.6513,
            "source_identifiers": ["https://nasdaq.test/history"], "raw_response_sha256": ["a" * 64],
        },
        corporate_action={
            "provider": "yahoo_corporate_actions", "provider_family": "yahoo", "status": "checked_none",
            "source_identifier": "https://yahoo.test/actions", "raw_response_sha256": "b" * 64,
        },
        minute_close={
            "provider": "yahoo_minute_close", "provider_family": "yahoo", "price_field": "boundary_open",
            "previous_close": 0.3802, "target_close": 0.6501,
            "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "c" * 64,
        },
        independent_sources=[{
            "provider": "captured_end_of_day_quote", "provider_family": "factset",
            "session": "regular_close", "target_session_date": "2026-09-18",
            "previous_close": 0.3865, "target_close": 0.6513,
            "raw_value": "0.6513", "reported_change_raw": "0.2648",
            "display_decimal_places": 4, "source_identifier": "https://www.marketwatch.com/investing/stock/refr",
            "raw_response_sha256": "d" * 64,
        }],
        tolerance_pct=0.2,
        resolved_at="2026-09-18T22:00:00+00:00",
    )
    assert resolved["discrepancy_reason"] == "official_closed_eod_with_secondary_boundary_difference"
    assert resolved["official_target_close"] == pytest.approx(0.6513)


def test_captured_eod_display_rounding_accepts_dated_nasdaq_historical_close():
    resolved = resolve_discrepancy(
        candidate={
            "symbol": "REFR", "_close": 0.6513, "_change_pct": 68.469,
            "netchange": "0.2647", "volume": "91327476",
        },
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.38999998569488525,
        historical_target_close=0.6499999761581421,
        historical_change_pct=66.66666666666667,
        official={
            "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
            "target_close_verified": True,
            "target_timestamp": "Nasdaq historical close 09/18/2026",
            "target_close_source": "nasdaq_historical", "target_session_date": "2026-09-18",
            "previous_close": 0.3866, "target_close": 0.6513,
            "source_identifiers": ["https://nasdaq.test/history"], "raw_response_sha256": ["a" * 64],
        },
        corporate_action={
            "provider": "yahoo_corporate_actions", "provider_family": "yahoo", "status": "checked_none",
            "source_identifier": "https://yahoo.test/actions", "raw_response_sha256": "b" * 64,
        },
        minute_close={
            "provider": "yahoo_minute_close", "provider_family": "yahoo", "price_field": "boundary_open",
            "previous_close": 0.3802, "target_close": 0.6501,
            "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "c" * 64,
        },
        independent_sources=[{
            "provider": "captured_end_of_day_quote", "provider_family": "factset",
            "session": "regular_close", "target_session_date": "2026-09-18",
            "previous_close": 0.3865, "target_close": 0.6513,
            "raw_value": "0.6513", "reported_change_raw": "0.2648",
            "display_decimal_places": 4, "source_identifier": "https://www.marketwatch.com/investing/stock/refr",
            "raw_response_sha256": "d" * 64,
        }],
        tolerance_pct=0.2,
        resolved_at="2026-09-19T22:00:00+00:00",
    )
    assert resolved["discrepancy_reason"] == "official_closed_eod_with_secondary_boundary_difference"
    assert resolved["official_target_close"] == pytest.approx(0.6513)


def test_dated_eod_resolves_previous_boundary_open_mismatch_without_using_minute_as_close():
    kwargs = dict(
        candidate={
            "symbol": "SHFS", "_close": 0.3429, "_change_pct": 122.37,
            "netchange": "0.1887", "volume": "956552100",
        },
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.15399999916553497,
        historical_target_close=0.34299999475479126,
        historical_change_pct=122.72727272727273,
        official={
            "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
            "target_close_verified": True,
            "target_timestamp": "Nasdaq historical close 10/22/2026",
            "target_close_source": "nasdaq_historical", "target_session_date": "2026-10-22",
            "previous_session_date": "2026-10-21",
            "previous_close": 0.1542, "target_close": 0.3429,
            "source_identifiers": ["https://nasdaq.test/history"],
            "raw_response_sha256": ["a" * 64],
        },
        corporate_action={
            "provider": "yahoo_corporate_actions", "provider_family": "yahoo", "status": "checked_none",
            "source_identifier": "https://yahoo.test/actions", "raw_response_sha256": "b" * 64,
        },
        minute_close={
            "provider": "yahoo_minute_close", "provider_family": "yahoo", "price_field": "boundary_open",
            "previous_close": 0.1516, "target_close": 0.3429,
            "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "c" * 64,
        },
        tolerance_pct=0.2,
        resolved_at="2026-10-24T11:17:40+00:00",
    )
    independent = {
        "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
        "session": "regular_close", "target_session_date": "2026-10-22",
        "previous_close": 0.1542, "target_close": 0.3429,
        "raw_value": "0.3429", "reported_change_raw": "122.37%",
        "display_decimal_places": 4,
        "source_identifier": "https://chartexchange.test/shfs/historical",
        "raw_response_sha256": "d" * 64,
    }
    resolved = resolve_discrepancy(**kwargs, independent_sources=[independent])
    assert resolved["discrepancy_reason"] == "official_closed_eod_with_secondary_boundary_difference"
    assert resolved["official_previous_close"] == pytest.approx(0.1542)
    assert resolved["basis_evidence"]["secondary_boundary_mismatch_sessions"] == ["previous"]
    assert resolved["basis_evidence"]["comparison_basis"] == "dated_regular_close_not_secondary_boundary_open"
    with pytest.raises(MarketDataError, match="no independent supporting source"):
        resolve_discrepancy(**kwargs, independent_sources=[])


@pytest.mark.parametrize("independent_target,passes", [(0.93, True), (0.91, False)])
def test_dated_independent_eod_resolves_boundary_difference_and_audits_outlier(independent_target, passes):
    prior, target = date(2026, 10, 2), date(2026, 10, 5)

    class Official:
        def fetch(self, symbol, day, _last):
            assert (symbol, day) == ("SCKT", target)
            return {
                "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                "target_close_verified": True, "target_timestamp": "Nasdaq historical close 10/05/2026",
                "target_close_source": "nasdaq_historical", "target_session_date": target.isoformat(),
                "previous_session_date": prior.isoformat(), "previous_close": 0.7073, "target_close": 0.9309,
                "notifications": [], "source_identifiers": ["https://nasdaq.test/history"],
                "raw_response_sha256": ["a" * 64],
            }

    class Actions:
        def fetch(self, *_):
            return {"provider": "yahoo_corporate_actions", "provider_family": "yahoo", "status": "checked_none",
                    "source_identifier": "https://yahoo.test/actions", "raw_response_sha256": "b" * 64}

    class Minute:
        def fetch(self, *_):
            return {"provider": "yahoo_minute_close", "provider_family": "yahoo", "price_field": "boundary_open",
                    "previous_close": 0.7073, "target_close": 0.921,
                    "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "c" * 64}

    class ConflictingQuote:
        name = "captured_end_of_day_quote"
        def fetch(self, *_):
            return {"provider": self.name, "provider_family": "chartexchange", "session": "regular_close",
                    "target_session_date": target.isoformat(), "previous_close": 0.7073, "target_close": 0.91,
                    "raw_value": "0.91", "reported_change_raw": "28.66%", "display_decimal_places": 2,
                    "source_identifier": "https://chartexchange.test/sckt", "raw_response_sha256": "d" * 64}

    class DatedHistory:
        name = "stockanalysis_historical_s_p_global"
        def fetch_pair(self, symbol, previous, day):
            assert (symbol, previous, day) == ("SCKT", prior, target)
            return {"provider": self.name, "provider_family": "s_p_global",
                    "previous_session_date": prior.isoformat(), "target_session_date": target.isoformat(),
                    "previous_split_normalized_close": 0.71, "target_regular_close": independent_target,
                    "previous_raw_close": "0.71", "target_raw_close": str(independent_target),
                    "previous_display_decimal_places": 2, "target_display_decimal_places": 2,
                    "reported_change_raw": "31.61%", "price_basis": "regular_close_normalized_for_split",
                    "source_identifier": "https://stockanalysis.test/sckt/history", "raw_response_sha256": "e" * 64}

    arbitrator = LiveDiscrepancyArbitrator(
        official_provider=Official(), action_provider=Actions(), minute_provider=Minute(),
        independent_providers=[ConflictingQuote()], split_history_provider=DatedHistory(), now=lambda: NOW,
    )
    kwargs = dict(
        ticker="SCKT", candidate={"_close": 0.9309, "_change_pct": 31.61},
        historical_series=series("SCKT", (0.71, 0.93), (prior, target), "yahoo_chart_query1"),
        previous=DailyBar(prior, 0.71), target=DailyBar(target, 0.93),
        target_session_date=target, tolerance_pct=0.2,
        expected_previous_session_date=prior, source_top20_floor_pct=25.81,
    )
    if not passes:
        with pytest.raises(MarketDataError, match="Top20 SCKT arbitration failed"):
            arbitrator.resolve(**kwargs)
        return
    resolved = arbitrator.resolve(**kwargs)
    assert resolved["discrepancy_reason"] == "official_closed_eod_with_secondary_boundary_difference"
    assert resolved["official_target_close"] == 0.9309
    assert resolved["basis_evidence"]["conflicting_independent_eod"][0]["target_close"] == 0.91
    assert any(source["provider_family"] == "s_p_global" for source in resolved["supporting_sources"])


def test_stockanalysis_dated_history_preserves_close_display_precision():
    html = b"""<html><body>Past prices are adjusted for stock splits.
    <table><tr><th>Date</th><th>Close</th><th>Change</th></tr>
    <tr><td>Oct 5, 2026</td><td>$0.93</td><td>31.61%</td></tr>
    <tr><td>Oct 2, 2026</td><td>$0.71</td><td>2.00%</td></tr></table></body></html>"""
    pair = StockAnalysisHistoricalCloseProvider(transport=lambda *_: html).fetch_pair(
        "SCKT", date(2026, 10, 2), date(2026, 10, 5),
    )
    assert pair["previous_split_normalized_close"] == 0.71
    assert pair["target_regular_close"] == 0.93
    assert pair["target_raw_close"] == "$0.93"
    assert pair["previous_display_decimal_places"] == pair["target_display_decimal_places"] == 2
    assert pair["reported_change_raw"] == "31.61%"
    sparse = html.replace(b"<th>Change</th>", b"<th>Change</th><th>Volume</th>")
    sparse = sparse.replace(b"<td>31.61%</td>", b"<td>31.61%</td><td>-</td>")
    sparse_pair = StockAnalysisHistoricalCloseProvider(transport=lambda *_: sparse).fetch_pair(
        "SCKT", date(2026, 10, 2), date(2026, 10, 5),
    )
    assert sparse_pair["target_volume"] is None


def test_nasdaq_official_close_uses_dated_historical_row_when_info_date_is_stale():
    def transport(url, _headers):
        if "/historical?" in url:
            return json.dumps({
                "status": {"rCode": 200},
                "data": {"tradesTable": {"rows": [
                    {"date": "09/04/2026", "close": "$1.04", "volume": "747,778"},
                    {"date": "09/03/2026", "close": "$0.8866", "volume": "404,574"},
                ]}},
            }).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$0.8866"},
            ]}}}).encode()
        return json.dumps({"data": {
            "symbol": "PAAI", "assetClass": "STOCKS", "notifications": [],
            "primaryData": {"lastSalePrice": "$1.02", "lastTradeTimestamp": "Sep 3, 2026"},
            "secondaryData": None,
        }}).encode()

    result = NasdaqOfficialCloseProvider(transport=transport, now=lambda: NOW).fetch(
        "PAAI", date(2026, 9, 4), 1.04,
    )
    assert result["previous_session_date"] == "2026-09-03"
    assert result["previous_close"] == pytest.approx(0.8866)
    assert result["target_close"] == pytest.approx(1.04)
    assert result["target_close_source"] == "nasdaq_historical"
    assert result["target_timestamp"] == "Nasdaq historical close 09/04/2026"


def test_nasdaq_official_close_does_not_compare_live_nls_with_backfill_session():
    calls = []
    def transport(url, _headers):
        calls.append(url)
        if "/historical?" in url:
            return json.dumps({
                "status": {"rCode": 200},
                "data": {"tradesTable": {"rows": [
                    {"date": "09/29/2026", "close": "$0.40", "volume": "1000"},
                    {"date": "09/28/2026", "close": "$0.32", "volume": "1000"},
                    {"date": "09/25/2026", "close": "$0.18", "volume": "1000"},
                ]}},
            }).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$0.32"},
            ]}}}).encode()
        return json.dumps({"data": {
            "symbol": "SOAR", "assetClass": "STOCKS", "notifications": [],
            "primaryData": None,
            "secondaryData": {"lastSalePrice": "$0.40", "lastTradeTimestamp": "Closed at Sep 29, 2026 4:00 PM ET"},
        }}).encode()

    provider = NasdaqOfficialCloseProvider(
        transport=transport, now=lambda: datetime(2026, 9, 29, 22, tzinfo=timezone.utc),
    )
    backfill = provider.fetch("SOAR", date(2026, 9, 28), 0.32)
    assert backfill["previous_close"] == pytest.approx(0.18)
    assert backfill["target_close"] == pytest.approx(0.32)
    assert not any("/realtime-trades?" in url for url in calls)
    assert len(backfill["source_identifiers"]) == len(backfill["raw_response_sha256"]) == 2

    def conflicting_transport(url, headers):
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$0.18"},
            ]}}}).encode()
        return transport(url, headers)

    current_provider = NasdaqOfficialCloseProvider(
        transport=conflicting_transport,
        now=lambda: datetime(2026, 9, 29, 22, tzinfo=timezone.utc),
    )
    current = current_provider.fetch("SOAR", date(2026, 9, 29), 0.40)
    assert current["nls_previous_mismatch"] is True
    assert current["previous_close"] == pytest.approx(0.32)
    assert current["nls_previous_close"] == pytest.approx(0.18)


def test_nasdaq_official_close_rejects_info_historical_target_mismatch():
    def transport(url, _headers):
        if "/historical?" in url:
            return json.dumps({
                "status": {"rCode": 200},
                "data": {"tradesTable": {"rows": [
                    {"date": "09/04/2026", "close": "$1.04", "volume": "747,778"},
                    {"date": "09/03/2026", "close": "$0.8866", "volume": "404,574"},
                ]}},
            }).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$0.8866"},
            ]}}}).encode()
        return json.dumps({"data": {
            "symbol": "PAAI", "assetClass": "STOCKS", "notifications": [],
            "primaryData": None,
            "secondaryData": {
                "lastSalePrice": "$1.02",
                "lastTradeTimestamp": "Closed at Sep 4, 2026 4:00 PM ET",
            },
        }}).encode()

    with pytest.raises(MarketDataError, match="info/historical target close mismatch"):
        NasdaqOfficialCloseProvider(transport=transport).fetch("PAAI", date(2026, 9, 4), 1.04)


@pytest.mark.parametrize("vendor_pair", [(0.2463, 0.4065), (0.246, 0.407)])
def test_non_nasdaq_info_history_conflict_needs_independent_primary_eod(vendor_pair):
    target_date = date(2026, 11, 10)

    def transport(url, _headers):
        if "/historical?" in url:
            return json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
                {"date": "11/10/2026", "close": "$0.4065", "volume": "411,696,900"},
                {"date": "11/09/2026", "close": "$0.2463", "volume": "410,281"},
            ]}}}).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$0.2463"},
            ]}}}).encode()
        return json.dumps({"data": {
            "symbol": "MI", "exchange": "AMEX", "assetClass": "STOCKS", "notifications": [],
            "secondaryData": {"lastSalePrice": "$0.4051",
                              "lastTradeTimestamp": "Closed at Nov 10, 2026 4:00 PM ET"},
        }}).encode()

    official = NasdaqOfficialCloseProvider(transport=transport).fetch("MI", target_date, 0.4051)
    assert official["target_close"] == pytest.approx(0.4051)
    assert official["info_historical_conflict"] == {
        "primary_exchange": "AMEX", "nasdaq_info_close": 0.4051,
        "nasdaq_historical_close": 0.4065,
        "resolution_required": "independent_primary_exchange_eod",
    }
    kwargs = dict(
        candidate={"symbol": "MI", "_close": 0.4051,
                   "_change_pct": (0.4051 / 0.2463 - 1) * 100,
                   "netchange": None, "volume": "411696893"},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=vendor_pair[0], historical_target_close=vendor_pair[1],
        historical_change_pct=(vendor_pair[1] / vendor_pair[0] - 1) * 100,
        official=official,
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "a" * 64},
        minute_close=None, tolerance_pct=0.2,
        resolved_at="2026-11-11T13:00:00+00:00",
    )
    with pytest.raises(MarketDataError, match="lacks exact independent primary EOD pair"):
        resolve_discrepancy(**kwargs, independent_sources=[])
    resolved = resolve_discrepancy(**kwargs, independent_sources=[{
        "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
        "session": "regular_close", "target_session_date": "2026-11-10",
        "previous_close": 0.2463, "target_close": 0.4065,
        "primary_exchange": "NYSEAMERICAN", "display_decimal_places": 4,
        "source_identifier": "https://chartexchange.com/symbol/nyseamerican-mi/historical/",
        "raw_response_sha256": "b" * 64,
    }])
    assert resolved["discrepancy_reason"] == "non_nasdaq_primary_exchange_eod"
    assert resolved["canonical_previous_close"] == pytest.approx(0.2463)
    assert resolved["canonical_target_close"] == pytest.approx(0.4065)
    if vendor_pair[0] == 0.246:
        assert resolved["basis_evidence"]["vendor_daily_display_rounding_places"] == 3


def test_non_nasdaq_large_info_history_conflict_uses_exact_primary_pair():
    target_date = date(2026, 11, 17)

    def transport(url, _headers):
        if "/historical?" in url:
            return json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
                {"date": "11/17/2026", "close": "$2.12", "volume": "7,826,811"},
                {"date": "11/16/2026", "close": "$1.28", "volume": "725"},
            ]}}}).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$1.28"},
            ]}}}).encode()
        return json.dumps({"data": {
            "symbol": "MPU", "exchange": "AMEX", "assetClass": "STOCKS", "notifications": [],
            "secondaryData": {"lastSalePrice": "$1.90", "netChange": "+0.62",
                              "percentageChange": "+48.44%",
                              "lastTradeTimestamp": "Closed at Nov 17, 2026 4:00 PM ET"},
        }}).encode()

    official = NasdaqOfficialCloseProvider(transport=transport).fetch("MPU", target_date, 1.90)
    assert official["info_historical_conflict"]["nasdaq_historical_close"] == 2.12
    kwargs = dict(
        candidate={"symbol": "MPU", "_close": 1.90,
                   "_change_pct": (1.90 / 1.28 - 1) * 100,
                   "netchange": 0.62},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=1.28, historical_target_close=2.12,
        historical_change_pct=(2.12 / 1.28 - 1) * 100,
        official=official,
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "a" * 64},
        minute_close=None, tolerance_pct=0.2,
        resolved_at="2026-11-18T03:10:00+00:00",
    )
    with pytest.raises(MarketDataError, match="lacks exact independent primary EOD pair"):
        resolve_discrepancy(**kwargs, independent_sources=[])
    primary_pair = {
        "provider": "captured_end_of_day_quote", "provider_family": "stockanalysis_quote",
        "session": "regular_close", "target_session_date": "2026-11-17",
        "previous_close": 1.28, "target_close": 2.12,
        "primary_exchange": "NYSEAMERICAN", "display_decimal_places": 3,
        "source_identifier": "https://stockanalysis.com/stocks/mpu/",
        "raw_response_sha256": "b" * 64,
    }
    resolved = resolve_discrepancy(**kwargs, independent_sources=[primary_pair])
    assert resolved["discrepancy_reason"] == "non_nasdaq_primary_exchange_eod"
    assert resolved["canonical_previous_close"] == pytest.approx(1.28)
    assert resolved["canonical_target_close"] == pytest.approx(2.12)
    assert resolved["basis_evidence"]["nasdaq_info_close"] == pytest.approx(1.90)
    rolled_official = {**official, "nls_previous_mismatch": True, "nls_previous_close": 2.12}
    rolled = resolve_discrepancy(
        **{**kwargs, "official": rolled_official}, independent_sources=[primary_pair],
    )
    assert rolled["canonical_target_close"] == pytest.approx(2.12)
    assert rolled["basis_evidence"]["nls_target_rollover"] is True
    with pytest.raises(MarketDataError, match="official historical/NLS previous close mismatch"):
        resolve_discrepancy(
            **{**kwargs, "official": {**rolled_official, "nls_previous_close": 2.00}},
            independent_sources=[primary_pair],
        )
    with pytest.raises(MarketDataError, match="lacks exact independent primary EOD pair"):
        resolve_discrepancy(**kwargs, independent_sources=[{**primary_pair, "target_close": 2.11}])


def test_nasdaq_info_history_mutation_requires_independent_dated_eod():
    target_date = date(2026, 11, 10)

    def transport(url, _headers):
        if "/historical?" in url:
            return json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
                {"date": "11/10/2026", "close": "$2.40", "volume": "22,277,850"},
                {"date": "11/09/2026", "close": "$1.395", "volume": "253,393"},
            ]}}}).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data": {"topTable": {"rows": [
                {"previousClose": "$2.40"},
            ]}}}).encode()
        return json.dumps({"data": {
            "symbol": "TTEC", "exchange": "NASDAQ-GS", "assetClass": "STOCKS", "notifications": [],
            "secondaryData": {"lastSalePrice": "$2.39",
                              "lastTradeTimestamp": "Closed at Nov 10, 2026 4:00 PM ET"},
        }}).encode()

    official = NasdaqOfficialCloseProvider(transport=transport).fetch("TTEC", target_date, 2.40)
    assert official["target_close"] == pytest.approx(2.40)
    assert official["target_close_source"] == "nasdaq_historical"
    assert official["info_historical_conflict"]["nasdaq_info_close"] == pytest.approx(2.39)
    kwargs = dict(
        candidate={"symbol": "TTEC", "_close": 2.40,
                   "_change_pct": (2.40 / 1.395 - 1) * 100,
                   "netchange": None, "volume": "22277850"},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=1.40, historical_target_close=2.40,
        historical_change_pct=(2.40 / 1.40 - 1) * 100,
        official=official,
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "a" * 64},
        minute_close=None, tolerance_pct=0.2,
        resolved_at="2026-11-11T13:00:00+00:00",
    )
    with pytest.raises(MarketDataError, match="lacks independent dated EOD pair"):
        resolve_discrepancy(**kwargs, independent_sources=[])
    resolved = resolve_discrepancy(**kwargs, independent_sources=[{
        "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
        "session": "regular_close", "target_session_date": "2026-11-10",
        "previous_close": 1.395, "target_close": 2.40,
        "primary_exchange": "NASDAQ", "display_decimal_places": 4,
        "source_identifier": "https://chartexchange.com/symbol/nasdaq-ttec/historical/",
        "raw_response_sha256": "b" * 64,
    }])
    assert resolved["discrepancy_reason"] == "dated_exchange_history_over_conflicting_info_quote"
    assert resolved["canonical_previous_close"] == pytest.approx(1.395)
    assert resolved["canonical_target_close"] == pytest.approx(2.40)
    assert resolved["basis_evidence"]["vendor_daily_display_rounding_places"] == 2

    # The live NLS previousClose may roll to the dated target close after 4 PM.
    # It must not veto an independently confirmed historical pair, but an
    # unrelated NLS value still blocks arbitration.
    rollover_official = {**official, "nls_previous_mismatch": True, "nls_previous_close": 2.40}
    rollover = resolve_discrepancy(**{**kwargs, "official": rollover_official}, independent_sources=[{
        "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
        "session": "regular_close", "target_session_date": "2026-11-10",
        "previous_close": 1.395, "target_close": 2.40,
        "primary_exchange": "NASDAQ", "display_decimal_places": 4,
        "source_identifier": "https://chartexchange.com/symbol/nasdaq-ttec/historical/",
        "raw_response_sha256": "b" * 64,
    }])
    assert rollover["discrepancy_reason"] == "dated_exchange_history_over_conflicting_info_quote"
    assert rollover["basis_evidence"]["nls_target_rollover"] is True
    with pytest.raises(MarketDataError, match="official historical/NLS previous close mismatch"):
        resolve_discrepancy(
            **{**kwargs, "official": {**rollover_official, "nls_previous_close": 2.30}},
            independent_sources=[{
                "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
                "session": "regular_close", "target_session_date": "2026-11-10",
                "previous_close": 1.395, "target_close": 2.40,
                "primary_exchange": "NASDAQ", "display_decimal_places": 4,
                "source_identifier": "https://chartexchange.com/symbol/nasdaq-ttec/historical/",
                "raw_response_sha256": "b" * 64,
            }],
        )


def test_next_day_movers_quote_overrides_secondary_boundary_only_with_dated_eod():
    kwargs = dict(
        candidate={"symbol": "INLF", "_close": 0.7989, "_change_pct": 46.59,
                   "netchange": None, "volume": "170140900"},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.302, historical_target_close=0.545,
        historical_change_pct=(0.545 / 0.302 - 1) * 100,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_info",
                  "target_timestamp": "Closed at Nov 10, 2026 4:00 PM ET",
                  "target_session_date": "2026-11-10", "previous_session_date": "2026-11-09",
                  "previous_close": 0.302, "target_close": 0.545,
                  "nls_previous_mismatch": False,
                  "source_identifiers": ["https://nasdaq.test/info"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close={"provider": "yahoo_minute_close", "provider_family": "yahoo",
                      "price_field": "boundary_open", "previous_close": 0.2968,
                      "target_close": 0.545, "source_identifier": "https://yahoo.test/minute",
                      "raw_response_sha256": "c" * 64},
        tolerance_pct=0.2, resolved_at="2026-11-11T14:00:00+00:00",
    )
    independent = {"provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
                   "session": "regular_close", "target_session_date": "2026-11-10",
                   "previous_close": 0.302, "target_close": 0.545,
                   "raw_value": "0.5450", "reported_change_raw": "0.2430",
                   "primary_exchange": "NASDAQ", "display_decimal_places": 4,
                   "source_identifier": "https://chartexchange.com/symbol/nasdaq-inlf/historical/",
                   "raw_response_sha256": "d" * 64}
    with pytest.raises(MarketDataError, match="unresolved Top20 discrepancy"):
        resolve_discrepancy(**kwargs, independent_sources=[])
    resolved = resolve_discrepancy(**kwargs, independent_sources=[independent])
    assert resolved["discrepancy_reason"] == "movers_quote_differs_from_verified_regular_close"
    assert resolved["basis_evidence"]["previous_discrepancy_classification"] == "official_closed_eod_with_secondary_boundary_difference"
    assert resolved["official_target_close"] == pytest.approx(0.545)


def test_non_nasdaq_info_close_boundary_conflict_uses_exact_primary_eod():
    official = {"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                "target_close_verified": True, "target_close_source": "nasdaq_info",
                "target_timestamp": "Closed at Nov 10, 2026 4:00 PM ET",
                "target_session_date": "2026-11-10", "previous_session_date": "2026-11-09",
                "previous_close": 4.29, "target_close": 6.57,
                "info_historical_conflict": {"primary_exchange": "NYSE", "nasdaq_info_close": 6.57,
                                             "nasdaq_historical_close": 6.59,
                                             "resolution_required": "independent_primary_exchange_eod"},
                "source_identifiers": ["https://nasdaq.test/zip"],
                "raw_response_sha256": ["a" * 64]}
    kwargs = dict(
        candidate={"symbol": "ZIP", "_close": 6.57, "_change_pct": 53.15,
                   "netchange": None, "volume": "6185432"},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=4.29, historical_target_close=6.59,
        historical_change_pct=(6.59 / 4.29 - 1) * 100,
        official=official,
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close={"provider": "yahoo_minute_close", "provider_family": "yahoo",
                      "price_field": "boundary_open", "previous_close": 4.29,
                      "target_close": 6.59, "source_identifier": "https://yahoo.test/minute",
                      "raw_response_sha256": "c" * 64},
        tolerance_pct=0.2, resolved_at="2026-11-11T14:00:00+00:00",
    )
    with pytest.raises(MarketDataError, match="lacks exact independent primary EOD pair"):
        resolve_discrepancy(**kwargs, independent_sources=[])
    resolved = resolve_discrepancy(**kwargs, independent_sources=[{
        "provider": "captured_end_of_day_quote", "provider_family": "chartexchange",
        "session": "regular_close", "target_session_date": "2026-11-10",
        "previous_close": 4.29, "target_close": 6.59,
        "primary_exchange": "NYSE", "display_decimal_places": 4,
        "source_identifier": "https://chartexchange.com/symbol/nyse-zip/historical/",
        "raw_response_sha256": "d" * 64,
    }])
    assert resolved["discrepancy_reason"] == "non_nasdaq_primary_exchange_eod"
    assert resolved["canonical_target_close"] == pytest.approx(6.59)
    assert resolved["basis_evidence"]["nasdaq_info_close"] == pytest.approx(6.57)
    assert resolved["basis_evidence"]["nasdaq_historical_close"] == pytest.approx(6.59)


@pytest.mark.parametrize(("raw", "expected"), [
    ("$15.10.", 15.10),
    ("$15.10", 15.10),
    ("$1,234.56.", 1234.56),
    ("  $15.10  ", 15.10),
    ("15.10", 15.10),
    ("15.10;", 15.10),
])
def test_generic_market_numeric_parser_accepts_one_unambiguous_token(raw, expected):
    assert parse_market_numeric_token(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", [
    "15.10 - 15.20", "$15.10 / $16.00", "N/A", "", "15..10", "$15.10.20",
])
def test_generic_market_numeric_parser_rejects_ambiguous_or_malformed_values(raw):
    with pytest.raises(MarketDataError, match="single market numeric token"):
        parse_market_numeric_token(raw)


def test_latest_sessions_follow_daily_bar_existence_across_weekend_and_holiday():
    holiday = series(
        "^SOX", closes=(90, 95, 100),
        days=(date(2026, 7, 2), date(2026, 7, 6), date(2026, 7, 7)),
    )
    assert resolve_latest_completed_sessions(holiday, date(2026, 7, 7)) == (date(2026, 7, 2), date(2026, 7, 6))
    weekend = series("^SOX", days=(date(2026, 8, 27), date(2026, 8, 28)))
    assert resolve_latest_completed_sessions(weekend, date(2026, 8, 31)) == (date(2026, 8, 27), date(2026, 8, 28))


def test_missing_target_session_fails_closed():
    def transport(url, _headers):
        symbol = unquote(urlparse(url).path.rsplit("/", 1)[-1])
        return yahoo_bytes(symbol=symbol, timestamps=[STAMP_AUG_31], closes=[100.0])

    provider = YahooChartProvider(transport=transport)
    with pytest.raises(MarketDataError, match="target session"):
        build_index_sector_snapshot([provider], date(2026, 9, 1))


def test_index_sector_uses_fresh_provider_before_widening_past_missing_weekday():
    class DatedProvider:
        def __init__(self, name, previous_day):
            self.name, self.previous_day, self.calls = name, previous_day, []

        def fetch(self, symbol, start_date, end_date):
            self.calls.append((symbol, start_date))
            days = (self.previous_day, end_date)
            included = tuple(day for day in days if start_date <= day <= end_date)
            return series(symbol, closes=tuple(100.0 for _ in included),
                          days=included, provider=self.name)

    stale = DatedProvider("query1", date(2026, 12, 21))
    fresh = DatedProvider("query2", date(2026, 12, 22))
    snapshot = build_index_sector_snapshot((provider for provider in (stale, fresh)),
                                           date(2026, 12, 23))
    assert snapshot["source"]["name"] == "query2"
    assert {row["previous_session_date"] for row in
            snapshot["indexes"] + snapshot["sectors"]} == {"2026-12-22"}
    assert all(start == date(2026, 12, 22) for _, start in stale.calls + fresh.calls)


def test_index_sector_expands_after_weekend_or_holiday_gap():
    class HolidayProvider:
        name = "query1"

        def fetch(self, symbol, start_date, end_date):
            days = tuple(day for day in (date(2026, 7, 2), end_date)
                         if start_date <= day <= end_date)
            return series(symbol, closes=tuple(100.0 for _ in days), days=days,
                          provider=self.name)

    snapshot = build_index_sector_snapshot([HolidayProvider()], date(2026, 7, 6))
    assert {row["previous_session_date"] for row in
            snapshot["indexes"] + snapshot["sectors"]} == {"2026-07-02"}


class FakeProvider:
    def __init__(self, name, fail=()):
        self.name, self.fail, self.calls = name, set(fail), []

    def fetch(self, symbol, start_date, end_date):
        self.calls.append(symbol)
        if symbol in self.fail:
            raise MarketDataError("fixture failure")
        return series(symbol, provider=self.name)


def test_batch_fallback_restarts_complete_group_and_never_mixes():
    primary = FakeProvider("primary", fail={"B"})
    fallback = FakeProvider("fallback")
    result = fetch_all_or_fallback([primary, fallback], ["A", "B", "C"], date(2026, 8, 31), date(2026, 9, 1))
    assert result.provider == "fallback"
    assert set(primary.calls) == {"A", "B", "C"}
    assert fallback.calls == ["A", "B", "C"]
    assert {item.provider for item in result.series.values()} == {"fallback"}
    assert [attempt.status for attempt in result.attempts] == ["failed", "success"]


def test_sector_group_is_all_or_nothing():
    primary = FakeProvider("primary", fail={"XLY"})
    fallback = FakeProvider("fallback", fail={"XLK"})
    with pytest.raises(MarketDataError, match="canonical index/sector group failed"):
        build_index_sector_snapshot([primary, fallback], date(2026, 9, 1))


@pytest.mark.parametrize("name", [
    "Example ETF", "Example Warrants", "Example Rights", "Example Units",
    "Example Preferred Stock", "Example Fund",
])
def test_instrument_filter_excludes_non_common_equity(name):
    assert not eligible_screener_row(row("BAD", 10, name=name))


@pytest.mark.parametrize("name", [
    "Example Common Stock", "Example Ordinary Shares", "Example American Depositary Shares", "Example ADR",
])
def test_instrument_filter_allows_common_ordinary_and_ads(name):
    assert eligible_screener_row(row("OK", 10, name=name))


def test_instrument_filter_does_not_exclude_community_name():
    assert eligible_screener_row(row(
        "CMCT", 25.0, name="Creative Media & Community Trust Corporation Common Shares",
    ))


def test_stockanalysis_scans_beyond_first_twenty_before_filtering():
    entries = []
    for index in range(21):
        symbol = "UNT" if index == 0 else "CMCT" if index == 1 else f"T{index:02}"
        name = (
            "Acme Acquisition Corp Units" if index == 0 else
            "Creative Media & Community Trust Corporation Common Shares" if index == 1 else
            f"Example {index} Common Stock"
        )
        entries.append(
            f'{{no:{index + 1},s:"{symbol}",n:"{name}",change:{100 - index},'
            'priceDate:"2026-09-30",price:1.0,volume:100,marketCap:1000}'
        )
    provider = StockAnalysisGainersProvider(
        transport=lambda *_: "".join(entries).encode(), now=lambda: NOW,
    )
    snapshot = provider.fetch(date(2026, 9, 30))
    assert len(snapshot["rows"]) == 21
    assert screener_candidate_symbols(snapshot) == ["CMCT", *[f"T{index:02}" for index in range(2, 21)]]


def test_stockanalysis_uses_fifty_ranked_candidates_for_replacement_audit():
    api_rows = [
        {"no": index, "s": f"T{index:02}", "n": f"Company {index}",
         "change": 101 - index, "price": 10.0, "volume": 1000, "marketCap": 1000000,
         "priceDate": "2026-10-05"}
        for index in range(1, 51)
    ]
    raw = json.dumps({"status": 200, "data": {"data": api_rows, "resultsCount": 200}}).encode()
    provider = StockAnalysisGainersProvider(transport=lambda *_: raw, now=lambda: NOW)
    snapshot = provider.fetch(date(2026, 10, 5))
    assert len(snapshot["rows"]) == 50
    assert snapshot["rows"][20]["symbol"] == "T21"
    assert snapshot["source_identifier"].startswith(StockAnalysisGainersProvider.API_URL)


def test_stockanalysis_excludes_individual_stale_rows_without_discarding_current_session():
    api_rows = [
        {"no": index, "s": f"T{index:02}", "n": f"Company {index}",
         "change": 101 - index, "price": 10.0, "volume": 1000, "marketCap": 1000000,
         "priceDate": "2026-10-22" if index == 2 else "2026-10-23"}
        for index in range(1, 51)
    ]
    raw = json.dumps({"status": 200, "data": {"data": api_rows, "resultsCount": 200}}).encode()
    provider = StockAnalysisGainersProvider(transport=lambda *_: raw, now=lambda: NOW)
    snapshot = provider.fetch(date(2026, 10, 23))
    assert len(snapshot["rows"]) == 49
    assert snapshot["excluded_stale_rows"] == [{"symbol": "T02", "price_date": "2026-10-22"}]
    assert "T02" not in screener_candidate_symbols(snapshot)


def test_stockanalysis_rejects_table_without_twenty_current_session_rows():
    api_rows = [
        {"no": index, "s": f"T{index:02}", "n": f"Company {index}",
         "change": 101 - index, "price": 10.0, "volume": 1000, "marketCap": 1000000,
         "priceDate": "2026-10-22"}
        for index in range(1, 51)
    ]
    raw = json.dumps({"status": 200, "data": {"data": api_rows, "resultsCount": 200}}).encode()
    provider = StockAnalysisGainersProvider(transport=lambda *_: raw, now=lambda: NOW)
    with pytest.raises(MarketDataError, match="only 0 rows"):
        provider.fetch(date(2026, 10, 23))


def test_unverified_reverse_split_artifact_stops_ranking():
    rows = [row("SPLT", 100, close=10)] + [row(f"T{i:02}", 50 - i, close=11) for i in range(21)]
    history = {"SPLT": series("SPLT", (10, 10))}
    history.update({f"T{i:02}": series(f"T{i:02}", (11 / (1 + (50 - i) / 100), 11)) for i in range(21)})
    with pytest.raises(MarketDataError, match="Top20 SPLT screener/history mismatch"):
        rank_top20(screener(rows), target_session_date=date(2026, 9, 1), historical_series=history)


def test_stale_or_non_regular_screener_close_fails_closed():
    rows = [row(f"T{i:02}", 30 - i, close=11) for i in range(20)]
    history = {
        f"T{i:02}": series(
            f"T{i:02}",
            ((12 if i == 0 else 11) / (1 + (30 - i) / 100), 12 if i == 0 else 11),
        )
        for i in range(20)
    }
    with pytest.raises(MarketDataError, match="stale or non-regular"):
        rank_top20(screener(rows), target_session_date=date(2026, 9, 1), historical_series=history)


def test_dual_class_issuer_total_market_cap_covers_rdib_fixture():
    rows = [row("RDIB", 17.219, close=13)] + [row(f"T{i:02}", 16 - i / 10, close=10) for i in range(19)]
    components = {
        "RDIB": [
            {"class": "Class A", "price": 2.0, "shares_outstanding": 30_000_000},
            {"class": "Class B", "price": 13.0, "shares_outstanding": 1_000_000},
        ]
    }
    ranked = rank_top20(screener(rows), target_session_date=date(2026, 9, 1), issuer_components=components)
    rdib = ranked[0]
    assert rdib["market_cap"] == pytest.approx(73_000_000)
    assert rdib["market_cap_method"] == "issuer_total_dual_class"
    assert len(rdib["share_class_components"]) == 2


def test_ads_issuer_total_market_cap_uses_underlying_share_price():
    rows = [row("GENR", 17.219, close=9)] + [row(f"T{i:02}", 16 - i / 10, close=10) for i in range(19)]
    rows[0]["name"] = "Generic Holdings American Depositary Shares"
    components = {"GENR": [{"class": "Ordinary shares represented by ADS",
                             "price": 9 / 3, "shares_outstanding": 6_000_000,
                             "quoted_security_ratio": 3}]}
    ranked = rank_top20(screener(rows), target_session_date=date(2026, 9, 1), issuer_components=components)
    assert ranked[0]["market_cap"] == pytest.approx(18_000_000)
    assert ranked[0]["market_cap_method"] == "issuer_total_ads"


def test_screener_history_mismatch_fails_closed_when_not_split_pattern():
    rows = [row(f"T{i:02}", 20 - i / 10, close=11) for i in range(20)]
    history = {f"T{i:02}": series(f"T{i:02}", (10, 11)) for i in range(20)}
    with pytest.raises(MarketDataError, match="screener/history mismatch"):
        rank_top20(screener(rows), target_session_date=date(2026, 9, 1), historical_series=history)


class GenericFixtureArbitrator:
    def __init__(self, *, independent=True, action_status="checked_none", official_previous=15.10):
        self.independent = independent
        self.action_status = action_status
        self.official_previous = official_previous

    def resolve(self, *, candidate, historical_series, previous, target, tolerance_pct, **_kwargs):
        independent = [{
            "provider": "independent_fixture", "provider_family": "independent_fixture",
            "previous_close": self.official_previous, "target_close": float(candidate["_close"]),
            "raw_value": "$15.10.", "parsed_value": 15.10,
            "source_identifier": "https://independent.test/history", "raw_response_sha256": "d" * 64,
        }] if self.independent else []
        return resolve_discrepancy(
            candidate=candidate, historical_provider=historical_series.provider,
            historical_previous_close=previous.regular_close, historical_target_close=target.regular_close,
            historical_change_pct=(target.regular_close / previous.regular_close - 1) * 100,
            official={
                "provider": "nasdaq_official_fixture", "provider_family": "nasdaq",
                "previous_close": self.official_previous, "target_close": float(candidate["_close"]),
                "source_identifiers": ["https://nasdaq.test/history"],
                "raw_response_sha256": ["e" * 64],
            },
            corporate_action={
                "provider": "action_fixture", "provider_family": "yahoo", "status": self.action_status,
                "source_identifier": "https://yahoo.test/events", "raw_response_sha256": "f" * 64,
            },
            minute_close={
                "provider": "minute_fixture", "provider_family": "yahoo",
                "previous_close": self.official_previous, "target_close": float(candidate["_close"]),
                "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "1" * 64,
            },
            independent_sources=independent, tolerance_pct=tolerance_pct,
            resolved_at="2026-09-02T00:00:00+00:00",
        )


class MissingHistoryFixtureArbitrator(GenericFixtureArbitrator):
    def resolve_missing_previous(self, *, candidate, historical_series, target, **_kwargs):
        official_previous = float(candidate["_close"]) / (1.0 + float(candidate["_change_pct"]) / 100.0)
        return {
            "discrepancy_status": "resolved",
            "discrepancy_reason": "future_corporate_action_vendor_history_omission",
            "compared_providers": ["nasdaq", "yahoo", "independent_fixture"],
            "official_previous_close": official_previous,
            "official_target_close": float(candidate["_close"]),
            "supporting_sources": [{
                "provider": "fixture", "role": "official_market_source",
                "raw_response_sha256": "a" * 64,
            }],
            "resolved_at": "2026-09-11T00:00:00+00:00",
            "corporate_action_status": "official_future_action_verified",
            "liquidity_flag": "normal_liquidity",
            "screener_change_pct": float(candidate["_change_pct"]),
            "screener_last_sale": float(candidate["_close"]),
            "screener_net_change": None,
            "screener_implied_previous_close": official_previous,
            "historical_previous_close": None,
            "historical_target_close": target.regular_close,
            "historical_change_pct": float(candidate["_change_pct"]),
        }

def test_missing_vendor_previous_bar_requires_and_uses_verified_fallback():
    rows = [row("MISS", 20.0, close=12.0)] + [row(f"T{i:02}", 19 - i / 10, close=10) for i in range(19)]
    history = {
        "MISS": DailySeries(
            symbol="MISS", provider="yahoo_chart_query1",
            source_identifier="https://query1.finance.yahoo.com/chart/MISS",
            retrieved_at="2026-09-11T00:00:00+00:00", raw_response_sha256="c" * 64,
            bars=(DailyBar(date(2026, 9, 1), 12.0),),
        ),
    }
    history.update({
        f"T{i:02}": series(f"T{i:02}", (10 / (1 + (19 - i / 10) / 100), 10))
        for i in range(19)
    })
    ranked = rank_top20(
        screener(rows), target_session_date=date(2026, 9, 1), historical_series=history,
        discrepancy_arbitrator=MissingHistoryFixtureArbitrator(),
    )
    assert ranked[0]["ticker"] == "MISS"
    assert ranked[0]["discrepancy_reason"] == "future_corporate_action_vendor_history_omission"
    assert ranked[0]["historical_previous_close"] is None
    assert ranked[0]["historical_change_pct"] == pytest.approx(20.0)


def test_generic_stale_daily_bar_discrepancy_is_resolved_without_ticker_special_case():
    rows = [row("GENR", 17.219, close=17.70, volume=123_972)]
    rows += [row(f"T{i:02}", 16 - i / 10, close=10) for i in range(19)]
    history = {"GENR": series("GENR", (15.305, 17.70), provider="yahoo_chart_query1")}
    history.update({
        f"T{i:02}": series(f"T{i:02}", (10 / (1 + (16 - i / 10) / 100), 10), provider="yahoo_chart_query1")
        for i in range(19)
    })
    ranked = rank_top20(
        screener(rows), target_session_date=date(2026, 9, 1), historical_series=history,
        discrepancy_arbitrator=GenericFixtureArbitrator(),
    )
    item = ranked[0]
    assert item["ticker"] == "GENR"
    assert item["change_pct"] == pytest.approx(17.219)
    assert item["discrepancy_status"] == "resolved"
    assert item["discrepancy_reason"] == "stale_daily_bar"
    assert item["corporate_action_status"] == "checked_none"
    assert item["liquidity_flag"] == "low_liquidity"
    assert item["official_previous_close"] == pytest.approx(15.10)
    assert set(item["compared_providers"]) == {"nasdaq", "yahoo", "independent_fixture"}
    independent = next(source for source in item["supporting_sources"] if source["role"] == "independent_support")
    assert independent["raw_value"] == "$15.10."
    assert independent["parsed_value"] == pytest.approx(15.10)
    assert "discrepancy_resolved" in item["review_flags"]


def test_vendor_omitted_immediate_previous_session_uses_dated_official_pair():
    class Provider:
        def __init__(self, value):
            self.value = value

        def fetch(self, *_args):
            return self.value

    candidate = {
        **row("GAP", 83.838, close=3.64, volume=15_619_424),
        "_change_pct": 83.838,
        "_close": 3.64,
    }
    arbitrator = LiveDiscrepancyArbitrator(
        official_provider=Provider({
            "provider": "nasdaq_official_fixture", "provider_family": "nasdaq",
            "target_close_verified": True,
            "target_timestamp": "Closed at Sep 23, 2026 4:00 PM ET",
            "target_close_source": "nasdaq_info", "target_session_date": "2026-09-23",
            "previous_session_date": "2026-09-22", "previous_close": 1.98,
            "target_close": 3.64, "notifications": [],
            "source_identifiers": ["https://nasdaq.test/history"],
            "raw_response_sha256": ["a" * 64],
        }),
        action_provider=Provider({
            "provider": "action_fixture", "provider_family": "yahoo",
            "status": "checked_none", "events": {},
            "source_identifier": "https://yahoo.test/events", "raw_response_sha256": "b" * 64,
        }),
        minute_provider=Provider({
            "provider": "minute_fixture", "provider_family": "yahoo",
            "price_field": "boundary_open", "previous_close": 1.98,
            "target_close": 3.64, "previous_last_regular_bar_close": None,
            "target_last_regular_bar_close": 3.66,
            "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "c" * 64,
        }),
        independent_providers=(Provider({
            "provider": "independent_fixture", "provider_family": "independent_fixture",
            "previous_close": 1.98, "target_close": 3.64,
            "source_identifier": "https://independent.test/quote", "raw_response_sha256": "d" * 64,
        }),),
        now=lambda: NOW,
    )
    resolved = arbitrator.resolve(
        ticker="GAP", candidate=candidate,
        historical_series=series(
            "GAP", closes=(2.07, 3.64),
            days=(date(2026, 9, 21), date(2026, 9, 23)),
            provider="yahoo_chart_query1",
        ),
        previous=DailyBar(date(2026, 9, 21), 2.07),
        target=DailyBar(date(2026, 9, 23), 3.64),
        target_session_date=date(2026, 9, 23), tolerance_pct=0.20,
    )
    assert resolved["discrepancy_reason"] == "vendor_omitted_previous_session"
    assert resolved["basis_evidence"]["official_previous_session_date"] == "2026-09-22"
    assert resolved["official_previous_close"] == pytest.approx(1.98)

    # A 16:00 boundary quote may disagree with the final close. The dated
    # independent EOD pair still establishes the missing vendor session.
    arbitrator.minute_provider.value["target_close"] = 3.60
    arbitrator.independent_providers[0].value.update({
        "session": "regular_close", "target_session_date": "2026-09-23",
    })
    resolved = arbitrator.resolve(
        ticker="GAP", candidate=candidate,
        historical_series=series(
            "GAP", closes=(2.07, 3.64),
            days=(date(2026, 9, 21), date(2026, 9, 23)),
            provider="yahoo_chart_query1",
        ),
        previous=DailyBar(date(2026, 9, 21), 2.07),
        target=DailyBar(date(2026, 9, 23), 3.64),
        target_session_date=date(2026, 9, 23), tolerance_pct=0.20,
    )
    assert resolved["discrepancy_reason"] == "vendor_omitted_previous_session"
    assert resolved["basis_evidence"]["comparison_basis"] == "dated_regular_close"
    assert resolved["basis_evidence"]["independent_eod"]


def test_historical_rdib_stale_daily_incident_remains_a_permanent_regression_fixture():
    incident = json.loads((ROOT / "tests" / "fixtures" / "ny_market_rdib_stale_daily_incident.json").read_text(encoding="utf-8"))
    candidate = {
        **incident["screener"], "symbol": incident["ticker"],
        "_change_pct": float(incident["screener"]["pctchange"]),
        "_close": 17.70,
    }
    resolved = resolve_discrepancy(
        candidate=candidate,
        historical_provider=incident["historical"]["provider"],
        historical_previous_close=incident["historical"]["previous_close"],
        historical_target_close=incident["historical"]["target_close"],
        historical_change_pct=incident["historical"]["change_pct"],
        official=incident["official"], corporate_action=incident["corporate_action"],
        minute_close=incident["minute_close"], independent_sources=incident["independent"],
        tolerance_pct=0.20, resolved_at="2026-09-02T00:00:00+00:00",
    )
    assert resolved["discrepancy_status"] == "resolved"
    assert resolved["discrepancy_reason"] == "stale_daily_bar"
    assert resolved["liquidity_flag"] == "low_liquidity"
    assert resolved["official_previous_close"] == pytest.approx(15.10)
    assert candidate["_change_pct"] == pytest.approx(17.219)


def test_unresolved_discrepancy_still_fails_closed():
    rows = [row("GENR", 17.219, close=17.70)] + [row(f"T{i:02}", 16 - i / 10) for i in range(19)]
    history = {"GENR": series("GENR", (15.305, 17.70), provider="yahoo_chart_query1")}
    history.update({f"T{i:02}": series(f"T{i:02}", (11 / (1 + (16 - i / 10) / 100), 11)) for i in range(19)})
    with pytest.raises(MarketDataError, match="no independent supporting source"):
        rank_top20(
            screener(rows), target_session_date=date(2026, 9, 1), historical_series=history,
            discrepancy_arbitrator=GenericFixtureArbitrator(independent=False),
        )


def test_corporate_action_must_be_resolved_before_arbitration_passes():
    candidate = {**row("GENR", 17.219, close=17.70), "_change_pct": 17.219, "_close": 17.70}
    with pytest.raises(MarketDataError, match="corporate action is not resolved"):
        GenericFixtureArbitrator(action_status="corporate_action_found").resolve(
            ticker="GENR", candidate=candidate, historical_series=series("GENR", (15.305, 17.70)),
            previous=DailyBar(date(2026, 8, 31), 15.305), target=DailyBar(date(2026, 9, 1), 17.70),
            target_session_date=date(2026, 9, 1), tolerance_pct=0.20,
        )


def test_query1_and_query2_are_one_yahoo_family_not_independent_evidence():
    assert provider_family("yahoo_chart_query1") == provider_family("yahoo_chart_query2") == "yahoo"
    candidate = {**row("GENR", 17.219, close=17.70), "_change_pct": 17.219, "_close": 17.70}
    with pytest.raises(MarketDataError, match="no independent supporting source"):
        resolve_discrepancy(
            candidate=candidate, historical_provider="yahoo_chart_query1",
            historical_previous_close=15.305, historical_target_close=17.70,
            historical_change_pct=15.648,
            official={"provider": "nasdaq_official", "provider_family": "nasdaq", "previous_close": 15.10, "target_close": 17.70},
            corporate_action={"provider": "yahoo_events", "provider_family": "yahoo", "status": "checked_none"},
            minute_close={"provider": "yahoo_minute", "provider_family": "yahoo", "previous_close": 15.10, "target_close": 17.70},
            independent_sources=[
                {"provider": "yahoo_chart_query1", "previous_close": 15.10},
                {"provider": "yahoo_chart_query2", "previous_close": 15.10},
            ], tolerance_pct=0.20, resolved_at="2026-09-02T00:00:00+00:00",
        )


def test_canonical_packet_contains_full_provider_and_raw_hash_provenance():
    class PacketProvider:
        name = "packet_fixture"

        def fetch(self, symbol, _start_date, _end_date):
            closes = (100.0, 110.0) if symbol.startswith("^") or symbol.startswith("X") else (10.0, 11.0)
            return series(symbol, closes, provider=self.name)

    class PacketScreener:
        def fetch(self):
            return screener([row(f"T{i:02}", 10.0, close=11.0) for i in range(20)])

    packet = build_canonical_market_data_packet(
        date(2026, 9, 1), historical_providers=[PacketProvider()],
        screener_provider=PacketScreener(), discrepancy_arbitrator=GenericFixtureArbitrator(),
    )
    assert packet["market_data_contract_version"] == "ny_market_data_v1"
    assert len(packet["indexes"]) == 5
    assert len(packet["sectors"]) == 11
    assert len(packet["top_gainers_20"]) == 20
    assert packet["discrepancy_count"] == 0
    assert packet["providers"] == ["nasdaq_stock_screener", "packet_fixture"]
    assert packet["screener"]["raw_response_sha256"] == "b" * 64
    assert set(packet["raw_response_hashes"]) == {"a" * 64, "b" * 64}


def test_canonical_packet_stops_for_stale_candidate_in_acquisition_window():
    class PacketProvider:
        name = "packet_fixture"

        def fetch(self, symbol, _start_date, _end_date):
            if symbol == "STALE":
                original = series(symbol, (9.0, 10.0), provider=self.name)
                return DailySeries(
                    symbol=original.symbol,
                    provider=original.provider,
                    source_identifier=original.source_identifier,
                    retrieved_at=original.retrieved_at,
                    raw_response_sha256=original.raw_response_sha256,
                    bars=(original.bars[0],),
                )
            closes = (100.0, 110.0) if symbol.startswith("^") or symbol.startswith("X") else (10.0, 11.0)
            return series(symbol, closes, provider=self.name)

    class PacketScreener:
        def fetch(self):
            rows = [row(f"T{i:02}", 10.0, close=11.0) for i in range(20)]
            rows.append(row("STALE", 1.0, close=10.0))
            return screener(rows)

    with pytest.raises(MarketDataError, match="complete-group acquisition for target session"):
        build_canonical_market_data_packet(
            date(2026, 9, 1), historical_providers=[PacketProvider()],
            screener_provider=PacketScreener(), discrepancy_arbitrator=GenericFixtureArbitrator(),
        )


def test_top20_excludes_zero_volume_target_bar_and_records_provenance():
    rows = [row("HALT", 25.0, close=10.0)]
    rows.extend(row(f"T{i:02}", 24.0 - i / 10, close=10.0) for i in range(20))
    history = {
        item["symbol"]: series(
            item["symbol"],
            (10.0 / (1 + float(item["pctchange"]) / 100.0), 10.0),
        )
        for item in rows
    }
    halted = history["HALT"]
    history["HALT"] = DailySeries(
        symbol=halted.symbol,
        provider=halted.provider,
        source_identifier=halted.source_identifier,
        retrieved_at=halted.retrieved_at,
        raw_response_sha256=halted.raw_response_sha256,
        bars=(halted.bars[0], DailyBar(date(2026, 9, 1), 10.0, 0.0)),
    )
    excluded: list[dict] = []
    ranked = rank_top20(
        screener(rows),
        target_session_date=date(2026, 9, 1),
        historical_series=history,
        excluded_candidates=excluded,
    )
    assert "HALT" not in [item["ticker"] for item in ranked]
    assert len(ranked) == 20
    assert excluded == [{
        "ticker": "HALT",
        "reason": "zero_volume_target_bar",
        "session_date": "2026-09-01",
        "provider": "fixture",
        "source_identifier": "https://example.test/HALT",
        "raw_response_sha256": "a" * 64,
    }]


ACTION_CLOSES = json.loads((ROOT / "tests/fixtures/ny_market_202610_action_closes.json").read_text(encoding="utf-8"))


def _action_screener_and_history(symbol, action_change, target_close, previous_close, previous_day, target_day):
    rows = [row(symbol, action_change, close=target_close)]
    rows.extend(row(f"T{i:02}", 50 - i, close=11) for i in range(20))
    history = {
        item["symbol"]: series(
            item["symbol"], (11 / (1 + float(item["pctchange"]) / 100), 11),
            days=(previous_day, target_day),
        )
        for item in rows[1:]
    }
    history[symbol] = series(symbol, (previous_close, target_close), days=(previous_day, target_day))
    return screener(rows), history


def test_nstr_post_combination_same_symbol_closes_are_compared_before_exclusion():
    captured = ACTION_CLOSES["NSTR"]
    prior_day = date.fromisoformat(captured["prior_session_date"])
    target_day = date.fromisoformat(captured["target_session_date"])
    source, history = _action_screener_and_history("NSTR", 100, 4.45, 7.72, prior_day, target_day)
    history["NSTR"] = DailySeries(
        symbol="NSTR", provider="fixture", source_identifier="https://example.test/NSTR",
        retrieved_at=NOW.isoformat(), raw_response_sha256="a" * 64,
        bars=(DailyBar(target_day, captured["target_regular_close"]),),
    )
    class Official:
        def fetch(self, symbol, day, _last):
            assert (symbol, day) == ("NSTR", target_day)
            return {
                "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                "previous_session_date": prior_day.isoformat(), "target_session_date": target_day.isoformat(),
                "previous_close": 7.7199, "target_close": 4.45,
                "source_identifiers": ["https://api.nasdaq.com/api/quote/NSTR/historical"],
                "raw_response_sha256": ["d" * 64],
            }

    class IndependentHistory:
        def fetch_pair(self, symbol, previous, target):
            assert (symbol, previous, target) == ("NSTR", prior_day, target_day)
            return {
                "provider": "stockanalysis_historical_s_p_global", "provider_family": "s_p_global",
                "source_identifier": "https://stockanalysis.com/stocks/nstr/history/",
                "raw_response_sha256": "c" * 64,
                "previous_split_normalized_close": 7.72, "target_regular_close": 4.45,
            }

    arbitrator = LiveDiscrepancyArbitrator(
        corporate_action_evidence={"NSTR": {
            "event_type": "business_combination", "prior_ticker": captured["prior_symbol"],
            "effective_session_date": "2026-10-01", "exchange": "NYSE American",
            "source_url": captured["source_url"],
        }},
        notice_transport=lambda *_: b"VACI NSTR NYSE American October 1, 2026 Business Combination",
        official_provider=Official(), split_history_provider=IndependentHistory(),
    )
    excluded = []
    ranked = rank_top20(source, target_session_date=target_day, historical_series=history,
                          discrepancy_arbitrator=arbitrator, excluded_action_candidates=excluded,
                          expected_previous_session_date=prior_day)
    assert len(ranked) == 20 and "NSTR" not in [item["ticker"] for item in ranked]
    assert excluded[0]["reason"] == "post_combination_same_symbol_move_below_verified_top20_floor"
    assert excluded[0]["screener_rank"] == 1
    assert excluded[0]["verified_change_pct"] == pytest.approx((4.45 / 7.7199 - 1) * 100)


def test_prior_session_new_listing_is_excluded_only_after_dated_return_check():
    prior_day, target_day = date(2026, 11, 20), date(2026, 11, 23)
    source, history = _action_screener_and_history("CZZL", 100, 3.11, 4.07, prior_day, target_day)
    history["CZZL"] = DailySeries(
        symbol="CZZL", provider="fixture", source_identifier="https://example.test/CZZL",
        retrieved_at=NOW.isoformat(), raw_response_sha256="a" * 64,
        bars=(DailyBar(target_day, 3.11),),
    )

    class Official:
        def fetch(self, _symbol, _day, _last):
            return {"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                    "previous_session_date": prior_day.isoformat(),
                    "target_session_date": target_day.isoformat(),
                    "previous_close": 4.07, "target_close": 3.11,
                    "raw_response_sha256": ["d" * 64]}

    class Independent:
        def fetch_pair(self, _symbol, _previous, _target):
            return {"provider": "stockanalysis_historical_s_p_global",
                    "provider_family": "s_p_global",
                    "previous_split_normalized_close": 4.07,
                    "target_regular_close": 3.11, "raw_response_sha256": "c" * 64}

    action = {"event_type": "new_listing", "effective_session_date": prior_day.isoformat(),
              "exchange": "Nasdaq Capital Market", "source_url":
              "https://www.sec.gov/Archives/edgar/data/2105038/000110465926130439/ex99-1.htm"}
    arbitrator = LiveDiscrepancyArbitrator(
        corporate_action_evidence={"CZZL": action},
        notice_transport=lambda *_: b"CZZL will begin trading on Nasdaq Capital Market on November 20, 2026",
        official_provider=Official(), split_history_provider=Independent(),
    )
    excluded = []
    ranked = rank_top20(source, target_session_date=target_day, historical_series=history,
                         discrepancy_arbitrator=arbitrator, excluded_action_candidates=excluded,
                         expected_previous_session_date=prior_day)
    assert len(ranked) == 20 and "CZZL" not in [item["ticker"] for item in ranked]
    assert excluded[0]["reason"] == "post_listing_same_symbol_move_below_verified_top20_floor"
    assert excluded[0]["verified_change_pct"] == pytest.approx((3.11 / 4.07 - 1) * 100)


@pytest.mark.parametrize("predecessor_quote,expected_factor", [(0.15, 10), (1.51, 1), (1.50, 1), (1.49, None)])
def test_vjet_captured_reverse_split_is_normalized_once_and_removed_below_floor(predecessor_quote, expected_factor):
    captured = ACTION_CLOSES["VJET"]
    prior_day = date.fromisoformat(captured["prior_session_date"])
    target_day = date.fromisoformat(captured["target_session_date"])
    source, history = _action_screener_and_history(
        "VJET", captured["screener_change_pct"], captured["target_regular_close"],
        captured["prior_regular_close"], prior_day, target_day,
    )

    class PriorProvider:
        name = "yahoo_daily_close"
        def fetch(self, symbol, _start, _end):
            assert symbol == captured["prior_symbol"]
            return series(symbol, (predecessor_quote,), days=(prior_day,), provider=self.name)

    class SplitHistory:
        def fetch_pair(self, symbol, previous, target):
            assert (symbol, previous, target) == ("VJET", prior_day, target_day)
            return {
                "provider": "stockanalysis_historical_s_p_global",
                "provider_family": "s_p_global", "source_identifier": "https://stockanalysis.com/stocks/vjet/history/",
                "raw_response_sha256": "c" * 64,
                "previous_split_normalized_close": captured["independent_split_normalized_prior_close"],
                "target_regular_close": captured["target_regular_close"],
            }

    arbitrator = LiveDiscrepancyArbitrator(
        corporate_action_evidence={"VJET": {
            "event_type": "reverse_split", "prior_ticker": captured["prior_symbol"],
            "effective_session_date": "2026-10-05", "exchange": "NYSE American",
            "new_shares": 1, "old_shares": 10, "source_url": captured["source_url"],
        }},
        notice_transport=lambda *_: b"VTAK VJET NYSE American October 5, 2026 1-for-10 reverse stock split",
        predecessor_provider=PriorProvider(), split_history_provider=SplitHistory(),
    )
    excluded = []
    if expected_factor is None:
        with pytest.raises(MarketDataError, match="predecessor split basis is ambiguous or disagrees"):
            rank_top20(source, target_session_date=target_day, historical_series=history,
                       discrepancy_arbitrator=arbitrator, excluded_action_candidates=excluded,
                       expected_previous_session_date=prior_day)
        assert not excluded
        return
    ranked = rank_top20(source, target_session_date=target_day, historical_series=history,
                          discrepancy_arbitrator=arbitrator, excluded_action_candidates=excluded,
                          expected_previous_session_date=prior_day)
    assert len(ranked) == 20 and "VJET" not in [item["ticker"] for item in ranked]
    assert excluded[0]["reason"] == "screener_split_artifact_below_verified_top20_floor"
    assert excluded[0]["verified_change_pct"] == pytest.approx((1.62 / 1.51 - 1) * 100)
    assert excluded[0]["basis_evidence"]["share_basis_factor"] == 10
    assert excluded[0]["basis_evidence"]["applied_factor"] == expected_factor


@pytest.mark.parametrize("already_adjusted,expected_factor", [(False, 20.0), (True, 1.0)])
def test_same_symbol_split_history_gap_uses_dated_exchange_and_vendor_basis(already_adjusted, expected_factor):
    target = date(2026, 11, 6)
    prior = date(2026, 11, 5)
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-793"
    sec_url = "https://www.sec.gov/Archives/edgar/data/1896212/000149315226049889/form8-k.htm"
    notice = ("(CDT) will effect a one-for-twenty (1-20) reverse stock split. "
              "The reverse stock split will become effective on Friday, November 6, 2026.").encode()
    sec = b"CDT Equity Inc. Nasdaq November 6, 2026 1-for-20 reverse stock split"
    raw_previous = 0.846 if already_adjusted else 0.0423
    class Official:
        def fetch(self, symbol, day, last):
            assert (symbol, day, last) == ("CDT", target, 1.31)
            return {
                "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                "previous_session_date": prior.isoformat(), "target_session_date": target.isoformat(),
                "previous_close_raw": raw_previous, "previous_close": 0.846,
                "previous_price_basis": "already_split_normalized" if already_adjusted else "unadjusted",
                "applied_split_factor": expected_factor, "target_close": 1.31,
                "target_close_verified": True, "target_close_source": "nasdaq_info",
                "source_identifiers": ["https://api.nasdaq.com/dated-history"],
                "raw_response_sha256": ["a" * 64],
            }
    class Vendor:
        def fetch(self, symbol, day):
            assert (symbol, day) == ("CDT", target)
            return {
                "provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                "source_identifier": "https://query1.finance.yahoo.com/chart/CDT",
                "raw_response_sha256": "b" * 64,
                "events": {"splits": {"x": {
                    "date": int(datetime(2026, 11, 6, 14, 30, tzinfo=timezone.utc).timestamp()),
                    "numerator": 1.0, "denominator": 20.0,
                }}},
                "meta_symbol": "CDT", "chart_previous_close": 0.846,
                "regular_market_price": 1.31,
                "regular_market_time": int(datetime(2026, 11, 6, 21, 0, tzinfo=timezone.utc).timestamp()),
                "exchange_timezone_name": "America/New_York",
            }
    class Independent:
        def fetch_pair(self, symbol, previous_day, target_day):
            assert (symbol, previous_day, target_day) == ("CDT", prior, target)
            return {
                "provider": "stockanalysis_historical_s_p_global", "provider_family": "s_p_global",
                "source_identifier": "https://stockanalysis.com/stocks/cdt/history/",
                "raw_response_sha256": "c" * 64,
                "price_basis": "regular_close_normalized_for_split",
                "previous_session_date": prior.isoformat(), "target_session_date": target.isoformat(),
                "previous_split_normalized_close": 0.85, "previous_display_decimal_places": 2,
                "target_regular_close": 1.31, "target_display_decimal_places": 2,
            }
    action = {"CDT": {"event_type": "reverse_split", "prior_ticker": "CDT",
                       "effective_session_date": target.isoformat(), "exchange": "Nasdaq",
                       "new_shares": 1, "old_shares": 20, "source_url": sec_url}}
    def primary(url, _headers):
        return notice if url == notice_url else sec if url == sec_url else None
    arbitrator = LiveDiscrepancyArbitrator(
        official_provider=Official(), action_provider=Vendor(), notice_transport=primary,
        corporate_action_notices={"CDT": notice_url}, corporate_action_evidence=action,
        split_history_provider=Independent(),
    )
    daily = series("CDT", (1.31,), days=(target,), provider="yahoo_chart_query1")
    arguments = dict(ticker="CDT", candidate={"_close": 1.31, "_change_pct": 54.846,
                                               "netchange": "+0.464", "volume": "26786132"},
                     historical_series=daily, target=daily.bars[0], target_session_date=target,
                     tolerance_pct=0.20, expected_previous_session_date=prior,
                     source_top20_floor_pct=20.0)
    resolved = arbitrator.resolve_missing_previous(**arguments)
    assert resolved["historical_change_pct"] == pytest.approx((1.31 / 0.846 - 1) * 100)
    assert resolved["basis_evidence"]["applied_split_factor"] == expected_factor
    assert resolved["discrepancy_reason"] == "same_symbol_split_missing_vendor_previous_bar"
    assert {source["provider_family"] for source in resolved["supporting_sources"]} == {"sec", "nasdaq", "yahoo", "s_p_global"}
    assert {source["role"] for source in resolved["supporting_sources"]} >= {
        "corporate_action_check", "official_market_source", "independent_support",
    }
    from lib.ny_market_research import _validate_discrepancy
    assert _validate_discrepancy(resolved, "CDT") == resolved
    arbitrator.corporate_action_notices = {}
    with pytest.raises(MarketDataError, match="requires exchange notice"):
        arbitrator.resolve_missing_previous(**arguments)
    arbitrator.corporate_action_notices = {"CDT": notice_url}
    bad_vendor = Vendor()
    def wrong_basis(symbol, day):
        return {**Vendor().fetch(symbol, day), "chart_previous_close": 0.0423}
    bad_vendor.fetch = wrong_basis
    arbitrator.action_provider = bad_vendor
    with pytest.raises(MarketDataError, match="vendor dated split-adjusted prices disagree"):
        arbitrator.resolve_missing_previous(**arguments)

    # The vendor's chartPreviousClose may drift after the exchange rebases
    # its dated history. A separately dated, split-adjusted history must
    # corroborate the exchange pair before its stale metadata is bypassed.
    official_with_independent = Official()
    original_fetch = official_with_independent.fetch
    def corroborated_fetch(symbol, day, last):
        return {**original_fetch(symbol, day, last), "independent_adjusted_history_basis":
                Independent().fetch_pair(symbol, prior, day)}
    arbitrator.official_provider = official_with_independent
    official_with_independent.fetch = corroborated_fetch
    def drifted_previous(symbol, day):
        return {**Vendor().fetch(symbol, day), "chart_previous_close": 1.88}
    bad_vendor.fetch = drifted_previous
    if already_adjusted:
        resolved = arbitrator.resolve_missing_previous(**arguments)
        assert resolved["basis_evidence"]["vendor_chart_previous_agrees_with_exchange"] is False
        assert resolved["basis_evidence"]["independent_adjusted_history_basis"]["previous_split_normalized_close"] == 0.85
    else:
        with pytest.raises(MarketDataError, match="vendor dated split-adjusted prices disagree"):
            arbitrator.resolve_missing_previous(**arguments)
    arbitrator.action_provider = Vendor()
    class ConflictingIndependent(Independent):
        def fetch_pair(self, symbol, previous_day, target_day):
            return {**super().fetch_pair(symbol, previous_day, target_day),
                    "previous_split_normalized_close": 1.5}
    arbitrator.official_provider = Official()
    arbitrator.split_history_provider = ConflictingIndependent()
    with pytest.raises(MarketDataError, match="independent dated split-adjusted pair disagrees"):
        arbitrator.resolve_missing_previous(**arguments)


def test_regular_universe_split_candidate_uses_normalized_official_previous():
    target = date(2026, 11, 6)
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-793"
    notice = ("(CDT) will effect a one-for-twenty (1-20) reverse stock split. "
              "The reverse stock split will become effective on Friday, November 6, 2026.").encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
        {"date": "11/05/2026", "close": "$0.0423", "volume": "97,285,220"},
    ]}}}).encode()
    trades = json.dumps({"data": {"topTable": {"rows": [
        {"previousClose": "$0.846"},
    ]}}}).encode()
    info = json.dumps({"data": {
        "symbol": "CDT", "assetClass": "STOCKS", "secondaryData": {
            "lastSalePrice": "$1.31", "lastTradeTimestamp": "Closed at Nov 6, 2026 4:00 PM ET",
        },
    }}).encode()
    def transport(url, _headers):
        if "/historical?" in url:
            return history
        if "/realtime-trades?" in url:
            return trades
        if "/info?" in url:
            return info
        raise AssertionError(url)
    provider = NasdaqYahooRegularUniverseProvider(
        transport=transport, corporate_action_notices={"CDT": notice_url},
        notice_transport=lambda *_: notice,
        now=lambda: datetime(2026, 11, 6, 22, 30, tzinfo=timezone.utc),
    )
    previous_day, previous_close, evidence = provider._official_previous("CDT", target, 1.31)
    assert previous_day == date(2026, 11, 5)
    assert previous_close == pytest.approx(0.846)
    assert evidence["previous_price_basis"] == "unadjusted"
    assert evidence["applied_split_factor"] == 20
    assert (1.31 / previous_close - 1) * 100 == pytest.approx(54.8463356974)
    with pytest.raises(MarketDataError, match="official split target differs"):
        provider._official_previous("CDT", target, 1.30)


def test_new_listing_requires_primary_document_and_missing_vendor_history_without_it_stops():
    day = date(2026, 10, 5)
    prior = date(2026, 10, 2)
    source, history = _action_screener_and_history("NEWA", 90, 10, 10, prior, day)
    history["NEWA"] = DailySeries("NEWA", "fixture", "https://example.test/NEWA", NOW.isoformat(), "a" * 64,
                                   (DailyBar(day, 10),))
    with pytest.raises(MarketDataError, match="verified corporate-action evidence"):
        rank_top20(source, target_session_date=day, historical_series=history,
                   discrepancy_arbitrator=LiveDiscrepancyArbitrator(), expected_previous_session_date=prior)
    excluded = []
    arbitrator = LiveDiscrepancyArbitrator(
        corporate_action_evidence={"NEWA": {
            "event_type": "new_listing", "effective_session_date": "2026-10-05",
            "exchange": "Nasdaq", "source_url": "https://www.sec.gov/Archives/edgar/data/123/456/offer.htm",
        }}, notice_transport=lambda *_: b"NEWA Nasdaq October 5, 2026 Initial public offering",
    )
    ranked = rank_top20(source, target_session_date=day, historical_series=history,
                        discrepancy_arbitrator=arbitrator, excluded_action_candidates=excluded,
                        expected_previous_session_date=prior)
    assert len(ranked) == 20 and excluded[0]["reason"] == "new_listing_no_comparable_previous_close"


def test_new_listing_date_can_be_corroborated_by_official_nasdaq_event():
    sec = b"LYCA Nasdaq Initial public offering"
    event = b"LYCA Nasdaq Opening Bell October 23, 2026"
    def transport(url, _headers):
        return event if "/events/" in url else sec
    evidence = {
        "event_type": "new_listing", "effective_session_date": "2026-10-23",
        "exchange": "Nasdaq",
        "source_url": "https://www.sec.gov/Archives/edgar/data/1/filing.htm",
        "date_confirmation_url": "https://www.nasdaq.com/events/lyca-opening-bell",
    }
    verified = verify_corporate_action_evidence("LYCA", evidence, transport=transport)
    assert verified["date_confirmation_sha256"] == hashlib.sha256(event).hexdigest()


def test_first_trading_session_requires_exchange_date_and_no_prior_regular_row():
    sec = (b"Ace Green Holdings, Inc. AGXI securities approved for listing on the "
           b"Nasdaq Global Market commencing on or about December 2, 2026")
    notice = (b"<p>Company Name/Issue: Ace Green Holdings, Inc. Common Stock "
              b"Symbol: AGXI First Trade Date: December 2, 2026</p>")
    history = {"status": {"rCode": 200}, "data": {"symbol": "AGXI", "tradesTable": {
        "rows": [{"date": "12/02/2026", "close": "$33.45", "volume": "15,822"}],
    }}}
    entry = {"event_type": "new_listing", "effective_session_date": "2026-12-02",
             "exchange": "Nasdaq Global Market", "issuer_name": "Ace Green Holdings, Inc.",
             "source_url": "https://www.sec.gov/Archives/edgar/data/1/filing.htm",
             "date_confirmation_url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=test"}
    def source(url, _headers):
        return sec if "sec.gov" in url else notice
    provider = NasdaqYahooRegularUniverseProvider(
        transport=lambda *_: json.dumps(history).encode(), notice_transport=source,
        corporate_action_evidence={"AGXI": entry},
    )
    verified = provider._verified_first_trading_candidate("AGXI", date(2026, 12, 2), 33.45)
    assert verified["disposition"] == "first_trading_session_no_comparable_prior"
    assert verified["official_action"]["date_confirmation_sha256"] == hashlib.sha256(notice).hexdigest()
    history["data"]["tradesTable"]["rows"].append(
        {"date": "12/01/2026", "close": "$9.50", "volume": "0"})
    with pytest.raises(MarketDataError, match="first trade dated history disagrees"):
        provider._verified_first_trading_candidate("AGXI", date(2026, 12, 2), 33.45)
    with pytest.raises(MarketDataError, match="exchange first trade date disagrees"):
        verify_corporate_action_evidence(
            "AGXI", entry,
            transport=lambda url, headers: sec if "sec.gov" in url
            else notice.replace(b"December 2", b"December 3"),
        )


def test_sec_fractional_reverse_split_ratio_is_verified_exactly():
    sec = (b"DDC NYSE American Reverse Share Split effective November 30, 2026 "
           b"at a ratio of 1-for-7.99. Every 7.99 Class A ordinary shares "
           b"will be combined into one Class A ordinary share.")
    evidence = {"event_type": "reverse_split", "prior_ticker": "DDC",
                "effective_session_date": "2026-11-30", "exchange": "NYSE American",
                "new_shares": 100, "old_shares": 799,
                "source_url": "https://www.sec.gov/Archives/edgar/data/1808110/filing.htm"}
    verified = verify_corporate_action_evidence("DDC", evidence, transport=lambda *_: sec)
    assert verified["new_shares"] == 100 and verified["old_shares"] == 799
    with pytest.raises(MarketDataError, match="split ratio"):
        verify_corporate_action_evidence(
            "DDC", {**evidence, "old_shares": 798}, transport=lambda *_: sec)


def test_psky_captured_screener_artifact_is_excluded_only_with_dated_independent_closes():
    captured = ACTION_CLOSES["PSKY"]
    prior_day = date.fromisoformat(captured["prior_session_date"])
    target_day = date.fromisoformat(captured["target_session_date"])
    source, history = _action_screener_and_history(
        "PSKY", captured["screener_change_pct"], captured["target_regular_close"],
        captured["prior_regular_close"], prior_day, target_day,
    )

    class Official:
        def fetch(self, symbol, day, _last):
            assert (symbol, day) == ("PSKY", target_day)
            return {
                "provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                "previous_session_date": prior_day.isoformat(), "target_session_date": target_day.isoformat(),
                "previous_close": 9.5, "target_close": 9.775,
                "source_identifiers": ["https://api.nasdaq.com/api/quote/PSKY/historical"],
                "raw_response_sha256": ["d" * 64],
            }

    class Action:
        def fetch(self, symbol, day):
            return {"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                    "status": "checked_none", "source_identifier": "https://query1.finance.yahoo.com/psky",
                    "raw_response_sha256": "e" * 64}

    class Independent:
        name = "public_com_previous_close"
        def fetch(self, symbol, day):
            return {"provider": self.name, "provider_family": "public_com", "previous_close": 9.5,
                    "target_session_date": day.isoformat(), "source_identifier": "https://public.com/stocks/psky",
                    "raw_response_sha256": "f" * 64}

    excluded = []
    arbitrator = LiveDiscrepancyArbitrator(
        official_provider=Official(), action_provider=Action(), independent_providers=[Independent()],
    )
    ranked = rank_top20(source, target_session_date=target_day, historical_series=history,
                        discrepancy_arbitrator=arbitrator, excluded_action_candidates=excluded,
                        expected_previous_session_date=prior_day)
    assert len(ranked) == 20
    assert excluded[0]["reason"] == "screener_change_conflicts_with_verified_regular_closes"
    assert excluded[0]["verified_change_pct"] == pytest.approx((9.775 / 9.5 - 1) * 100)


def test_transient_http_retries_are_bounded(monkeypatch):
    from lib import ny_market_market_data as market_data

    calls = []
    monkeypatch.setattr(market_data.time_module, "sleep", lambda duration: None)
    def transient(_request, timeout):
        calls.append(timeout)
        if len(calls) < 3:
            raise HTTPError("https://example.test", 503, "busy", {}, None)
        return io.BytesIO(b"ok")
    monkeypatch.setattr(market_data, "urlopen", transient)
    assert default_transport("https://example.test", {}) == b"ok"
    assert len(calls) == 3
    calls.clear()
    def unavailable(_request, timeout):
        calls.append(timeout)
        raise URLError("offline")
    monkeypatch.setattr(market_data, "urlopen", unavailable)
    with pytest.raises(URLError):
        default_transport("https://example.test", {})
    assert len(calls) == 3


def test_nasdaq_api_uses_bounded_requests_client_and_preserves_http_errors(monkeypatch):
    from types import SimpleNamespace
    from lib import ny_market_market_data as market_data

    url = "https://api.nasdaq.com/api/quote/TEST/info?assetclass=stocks"
    calls = []
    monkeypatch.setattr(market_data.time_module, "sleep", lambda duration: None)
    monkeypatch.setattr(market_data, "_pace_nasdaq_api_request", lambda: None)

    def response(_url, **kwargs):
        calls.append((_url, kwargs))
        status = 503 if len(calls) < 3 else 200
        return SimpleNamespace(status_code=status, content=b'{"data":{}}', headers={})

    monkeypatch.setattr(market_data.requests, "get", response)
    assert default_transport(url, {"Accept": "application/json"}) == b'{"data":{}}'
    assert len(calls) == 3
    assert all(call[1]["allow_redirects"] is False for call in calls)
    assert all(call[1]["headers"] == {"Accept": "application/json"} for call in calls)

    calls.clear()
    monkeypatch.setattr(market_data.requests, "get", lambda _url, **kwargs:
                        (calls.append(_url) or SimpleNamespace(status_code=403, content=b"",
                                                               headers={})))
    with pytest.raises(HTTPError) as caught:
        default_transport(url, {})
    assert caught.value.code == 403
    assert calls == [url]


@pytest.mark.parametrize("historical_previous,basis,factor", [(0.3441,"unadjusted",9.0),(3.0969,"already_split_normalized",1.0)])
def test_effective_split_precedes_nls_comparison_without_double_application(historical_previous,basis,factor):
    notice_url="https://www.nasdaqtrader.com/TraderNews.aspx?id=fixture"
    notice=b"<p>Example (TEST) will effect a one-for-nine (1-9) reverse split. The reverse stock split will become effective on Tuesday, October 27, 2026.</p>"
    def transport(url,headers):
        if "/historical?" in url:
            previous_volume = "N/A" if basis == "already_split_normalized" else "100"
            return json.dumps({"status":{"rCode":200},"data":{"tradesTable":{"rows":[{"date":"10/26/2026","close":str(historical_previous),"volume":previous_volume},{"date":"10/27/2026","close":"5.41","volume":"100"}]}}}).encode()
        if "/realtime-trades?" in url:
            return json.dumps({"data":{"topTable":{"rows":[{"previousClose":"3.0969"}]}}}).encode()
        return json.dumps({"data":{"symbol":"TEST","assetClass":"STOCKS","secondaryData":{"lastSalePrice":"5.41","lastTradeTimestamp":"Closed at Oct 27, 2026 4:00 PM ET"}}}).encode()
    provider=NasdaqOfficialCloseProvider(transport=transport,now=lambda:datetime(2026,10,27,22,tzinfo=timezone.utc),corporate_action_notices={"TEST":notice_url},notice_transport=lambda *_:notice)
    result=provider.fetch("TEST",date(2026,10,27),5.41)
    assert result["previous_close"]==pytest.approx(3.0969)
    assert result["target_close"]==5.41
    assert result["previous_close_raw"]==historical_previous
    assert result["previous_price_basis"]==basis
    assert result["applied_split_factor"]==factor
    assert result["historical_volume_basis_marker"] == ("N/A" if factor == 1 else "100")
    assert (result["target_close"]/result["previous_close"]-1)*100==pytest.approx(74.6908224353)
    # Without exchange notice, a matching target price alone cannot clear the
    # conflicting share basis at final discrepancy arbitration.
    if factor==9:
        unnotified = NasdaqOfficialCloseProvider(transport=transport,now=lambda:datetime(2026,10,27,22,tzinfo=timezone.utc)).fetch("TEST",date(2026,10,27),5.41)
        assert unnotified["nls_previous_mismatch"] is True
        with pytest.raises(MarketDataError, match="official historical/NLS previous close mismatch is unresolved"):
            resolve_discrepancy(candidate={"_close":5.41,"_change_pct":74.69,"volume":1000},
                historical_provider="yahoo_chart_query1",historical_previous_close=3.0654,
                historical_target_close=5.41,historical_change_pct=76.48,
                official=unnotified,corporate_action={"provider":"yahoo_actions","status":"checked_none"},
                minute_close=None,independent_sources=[{"provider":"public_com_previous_close",
                    "provider_family":"public_com","previous_close":3.0969,"target_close":None}],
                tolerance_pct=.2,resolved_at="2026-10-27T22:00:00Z")


def test_official_split_and_independent_adjusted_history_recover_missing_vendor_event():
    day = date(2026, 11, 11)
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=eca2026-808"
    notice = ("(SLXN) will effect a one-for-twenty-four (1-24) reverse stock split. "
              "The reverse stock split will become effective on Wednesday, November 11, 2026.").encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
        {"date": "11/10/2026", "close": "$0.1089", "volume": "640,917"},
    ]}}}).encode()
    nls = json.dumps({"data": {"topTable": {"rows": [{"previousClose": "$2.64"}]}}}).encode()
    info = json.dumps({"data": {"symbol": "SLXN", "assetClass": "STOCKS",
                                "secondaryData": {"lastSalePrice": "$3.23",
                                                  "lastTradeTimestamp": "Closed at Nov 11, 2026 4:00 PM ET"}}}).encode()
    vendor = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "SLXN", "chartPreviousClose": 0.145, "regularMarketPrice": 3.23,
        "regularMarketTime": int(datetime(2026, 11, 11, 21, tzinfo=timezone.utc).timestamp()),
        "exchangeTimezoneName": "America/New_York"}, "events": None}]}}).encode()
    independent = ("<html>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 11, 2026</td><td>3.23</td><td>23.58%</td></tr>"
                   "<tr><td>Nov 10, 2026</td><td>2.61</td><td>-1.00%</td></tr>"
                   "</table></html>").encode()
    def transport(url, _headers):
        if "stockanalysis.com" in url: return independent
        if "/historical?" in url: return history
        if "/realtime-trades?" in url: return nls
        if "/info?" in url: return info
        if "finance/chart/" in url: return vendor
        raise AssertionError(url)
    provider = NasdaqOfficialCloseProvider(
        transport=transport, corporate_action_notices={"SLXN": notice_url},
        notice_transport=lambda *_: notice,
        now=lambda: datetime(2026, 11, 11, 23, tzinfo=timezone.utc))
    resolved = provider.fetch("SLXN", day, 3.23)
    assert resolved["previous_close_raw"] == 0.1089
    assert resolved["previous_close"] == pytest.approx(2.6136)
    assert resolved["applied_split_factor"] == 24
    assert resolved["previous_price_basis"] == "unadjusted"
    assert resolved["independent_split_basis"]["action_status"] == "vendor_event_missing_independent_history_used"
    assert resolved["independent_adjusted_history_basis"]["reported_change_raw"] == "23.58%"
    assert resolved["official_action"]["effective_session_date"] == day.isoformat()

    def wrong_return(url, headers):
        return independent.replace(b"23.58%", b"32.00%") if "stockanalysis.com" in url else transport(url, headers)
    provider.transport = wrong_return
    with pytest.raises(MarketDataError, match="independent split target or return disagrees"):
        provider.fetch("SLXN", day, 3.23)
    def wrong_basis(url, headers):
        return independent.replace(b"2.61", b"2.50") if "stockanalysis.com" in url else transport(url, headers)
    provider.transport = wrong_basis
    with pytest.raises(MarketDataError, match="split basis without vendor event is unconfirmed"):
        provider.fetch("SLXN", day, 3.23)


def test_split_history_republished_on_adjusted_basis_uses_display_precision_without_double_factor():
    # Saved 11/11 SLXN history changed its 11/10 close from 0.1089 to
    # 2.6134 after the 1-for-24 action, with a non-N/A volume in both copies.
    day = date(2026, 11, 11)
    notice = ("(SLXN) will effect a one-for-twenty-four (1-24) reverse stock split. "
              "The reverse stock split will become effective on Wednesday, November 11, 2026.").encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
        {"date": "11/11/2026", "close": "$3.23", "volume": "293,356"},
        {"date": "11/10/2026", "close": "$2.6134", "volume": "26,707"},
    ]}}}).encode()
    vendor = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "SLXN", "chartPreviousClose": 3.48, "regularMarketPrice": 3.23,
        "regularMarketTime": int(datetime(2026, 11, 11, 21, tzinfo=timezone.utc).timestamp()),
        "exchangeTimezoneName": "America/New_York",
    }, "events": {"splits": {"x": {
        "date": int(datetime(2026, 11, 11, 14, 30, tzinfo=timezone.utc).timestamp()),
        "numerator": 1, "denominator": 24,
    }}}}]}}).encode()
    independent = ("<html>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 11, 2026</td><td>3.23</td><td>23.58%</td></tr>"
                   "<tr><td>Nov 10, 2026</td><td>2.61</td><td>-1.00%</td></tr>"
                   "</table></html>").encode()
    def transport(url, _headers):
        if "stockanalysis.com" in url: return independent
        if "/historical?" in url: return history
        if "/realtime-trades?" in url:
            return b'{"data":{"topTable":{"rows":[{"previousClose":"$2.64"}]}}}'
        if "/info?" in url:
            return b'{"data":{"symbol":"SLXN","assetClass":"STOCKS","primaryData":{"lastSalePrice":"$3.23","lastTradeTimestamp":"Nov 11, 2026"}}}'
        if "finance/chart/" in url: return vendor
        raise AssertionError(url)
    provider = NasdaqOfficialCloseProvider(
        transport=transport, corporate_action_notices={"SLXN": "https://www.nasdaqtrader.com/TraderNews.aspx?id=eca2026-808"},
        notice_transport=lambda *_: notice,
        now=lambda: datetime(2026, 11, 12, 3, tzinfo=timezone.utc),
    )
    resolved = provider.fetch("SLXN", day, 3.23)
    assert resolved["previous_close_raw"] == resolved["previous_close"] == pytest.approx(2.6134)
    assert resolved["previous_price_basis"] == "already_split_normalized"
    assert resolved["applied_split_factor"] == 1
    assert resolved["independent_reported_return_display_interval_pct"][0] < 23.58
    assert resolved["independent_reported_return_display_interval_pct"][1] > 23.58

    def wrong_return(url, headers):
        return independent.replace(b"23.58%", b"32.00%") if "stockanalysis.com" in url else transport(url, headers)
    provider.transport = wrong_return
    with pytest.raises(MarketDataError, match="independent split target or return disagrees"):
        provider.fetch("SLXN", day, 3.23)


def test_large_regular_move_requires_independent_dated_pair_and_reported_return():
    # NXXT 11/11: Nasdaq and Yahoo agree on 0.1865 -> 1.70, while the
    # independent S&P page displays 0.19 -> 1.70 and reports +811.53%.
    official_change = (1.70 / 0.1865 - 1) * 100
    source = {
        "provider": "stockanalysis_historical_s_p_global", "provider_family": "s_p_global",
        "session": "regular_close", "target_session_date": "2026-11-11",
        "previous_close": 0.19, "target_close": 1.70,
        "display_decimal_places": 2, "reported_change_raw": "811.53%",
        "price_basis": "regular_close_normalized_for_split",
        "source_identifier": "https://stockanalysis.com/stocks/nxxt/history/",
        "raw_response_sha256": "d" * 64,
    }
    kwargs = dict(
        candidate={"symbol": "NXXT", "_close": 1.70, "_change_pct": official_change,
                   "netchange": "1.5135", "volume": "150570400"},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.1865, historical_target_close=1.70,
        historical_change_pct=official_change,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_historical",
                  "target_timestamp": "Nasdaq historical close 11/11/2026",
                  "target_session_date": "2026-11-11", "previous_session_date": "2026-11-10",
                  "previous_close": 0.1865, "target_close": 1.70,
                  "source_identifiers": ["https://api.nasdaq.com/api/quote/NXXT/historical"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None, tolerance_pct=0.2, resolved_at="2026-11-12T03:04:00+00:00",
    )
    with pytest.raises(MarketDataError, match="no independent supporting source"):
        resolve_discrepancy(**kwargs, independent_sources=[])
    result = resolve_discrepancy(**kwargs, independent_sources=[source])
    assert result["discrepancy_reason"] == "dated_official_regular_pair_independently_confirmed"
    assert result["official_previous_close"] == 0.1865
    assert result["official_target_close"] == 1.70
    for wrong in ({"reported_change_raw": "900.00%"}, {"previous_close": 0.25},
                  {"target_close": 1.79}, {"target_session_date": "2026-11-10"}):
        with pytest.raises(MarketDataError):
            resolve_discrepancy(**kwargs, independent_sources=[{**source, **wrong}])


def test_cent_rounded_discovery_keeps_precise_official_pair_with_independent_return():
    # SCKT 11/11 raw: Yahoo Spark/daily 0.25 -> 0.46, Nasdaq historical
    # 0.2511 -> 0.4643, and S&P Global reports +84.91% with cent prices.
    official_change = (0.4643 / 0.2511 - 1) * 100
    independent = {
        "provider": "stockanalysis_historical_s_p_global", "provider_family": "s_p_global",
        "session": "regular_close", "target_session_date": "2026-11-11",
        "previous_close": 0.25, "target_close": 0.46,
        "raw_value": "0.46",
        "display_decimal_places": 2, "reported_change_raw": "84.91%",
        "price_basis": "regular_close_normalized_for_split",
        "source_identifier": "https://stockanalysis.com/stocks/sckt/history/",
        "raw_response_sha256": "d" * 64,
    }
    kwargs = dict(
        candidate={"symbol": "SCKT", "_close": 0.46, "_change_pct": 84.0,
                   "netchange": None, "volume": "235151200",
                   "quote_source_identifier": "https://query1.finance.yahoo.com/v7/finance/spark?symbols=SCKT&range=5d&interval=1d"},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.25, historical_target_close=0.46,
        historical_change_pct=84.0,
        official={"provider": "nasdaq_official_historical_nls", "provider_family": "nasdaq",
                  "target_close_verified": True, "target_close_source": "nasdaq_historical",
                  "target_timestamp": "Nasdaq historical close 11/11/2026",
                  "target_session_date": "2026-11-11", "previous_session_date": "2026-11-10",
                  "previous_close": 0.2511, "target_close": 0.4643,
                  "source_identifiers": ["https://api.nasdaq.com/api/quote/SCKT/historical"],
                  "raw_response_sha256": ["a" * 64]},
        corporate_action={"provider": "yahoo_corporate_actions", "provider_family": "yahoo",
                          "status": "checked_none", "source_identifier": "https://yahoo.test/actions",
                          "raw_response_sha256": "b" * 64},
        minute_close=None, tolerance_pct=0.2, resolved_at="2026-11-12T03:04:00+00:00",
    )
    result = resolve_discrepancy(**kwargs, independent_sources=[independent])
    assert result["discrepancy_reason"] == "dated_official_regular_pair_over_rounded_discovery"
    assert result["canonical_previous_close"] == 0.2511
    assert result["canonical_target_close"] == 0.4643
    assert result["basis_evidence"]["rounded_discovery_close"] == 0.46
    boundary = {"provider": "yahoo_minute_close", "provider_family": "yahoo",
                "source_identifier": "https://yahoo.test/minute", "raw_response_sha256": "e" * 64,
                "price_field": "boundary_open", "previous_close": 0.25,
                "target_close": 0.46}
    with_boundary = resolve_discrepancy(**{**kwargs, "minute_close": boundary},
                                        independent_sources=[independent])
    assert with_boundary["discrepancy_reason"] == result["discrepancy_reason"]
    assert with_boundary["basis_evidence"]["previous_discrepancy_classification"] == (
        "official_closed_eod_with_secondary_boundary_difference")
    # The saved full-universe row mixed a cent-rounded Yahoo target with
    # Nasdaq's precise prior, yielding 83.19% before final arbitration.
    mixed_basis_candidate = {**kwargs["candidate"],
        "_change_pct": (0.46 / 0.2511 - 1) * 100,
        "quote_source_identifier": (
            "https://query1.finance.yahoo.com/v8/finance/chart/SCKT?"
            "period1=1793491200&period2=1794528000&interval=1d&events=history&includeAdjustedClose=false"),
    }
    mixed_result = resolve_discrepancy(**{**kwargs, "candidate": mixed_basis_candidate,
                                         "minute_close": boundary}, independent_sources=[independent])
    assert mixed_result["discrepancy_reason"] == "dated_exchange_history_over_vendor_previous_rounding"
    assert mixed_result["canonical_previous_close"] == 0.2511
    assert mixed_result["canonical_target_close"] == 0.4643
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**kwargs, independent_sources=[])
    public_previous_only = {
        "provider": "public_com_previous_close", "provider_family": "public_com",
        "previous_close": 0.25, "target_close": None,
        "source_identifier": "https://public.com/stocks/sckt/pre-market",
        "raw_response_sha256": "f" * 64,
    }
    with pytest.raises(MarketDataError, match="provider discrepancy reason is unresolved"):
        resolve_discrepancy(**{**kwargs, "candidate": mixed_basis_candidate,
                               "minute_close": boundary},
                            independent_sources=[public_previous_only])
    for wrong in ({"reported_change_raw": "84.00%"}, {"previous_close": 0.26},
                  {"target_close": 0.47}, {"target_session_date": "2026-11-10"}):
        with pytest.raises(MarketDataError):
            resolve_discrepancy(**kwargs, independent_sources=[{**independent, **wrong}])
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**{**kwargs, "candidate": {**kwargs["candidate"],
                              "quote_source_identifier": "https://unknown.example/spark"}},
                            independent_sources=[independent])


def test_split_history_rebases_to_adjusted_previous_without_volume_marker_or_double_factor():
    day = date(2026, 11, 6)
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-793"
    notice = ("(CDT) will effect a one-for-twenty (1-20) reverse stock split. "
              "The reverse stock split will become effective on Friday, November 6, 2026.").encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
        {"date": "11/06/2026", "close": "$1.31", "volume": "27,133,040"},
        {"date": "11/05/2026", "close": "$0.846", "volume": "500,000"},
    ]}}}).encode()
    nls = json.dumps({"data": {"topTable": {"rows": [{"previousClose": "$0.846"}]}}}).encode()
    vendor = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "CDT", "chartPreviousClose": 1.88, "regularMarketPrice": 1.31,
        "regularMarketTime": int(datetime(2026, 11, 6, 21, tzinfo=timezone.utc).timestamp()),
        "exchangeTimezoneName": "America/New_York",
    }, "events": {"splits": {"x": {
        "date": int(datetime(2026, 11, 6, 14, 30, tzinfo=timezone.utc).timestamp()),
        "numerator": 1, "denominator": 20,
    }}}}]}}).encode()
    independent = ("<html>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 6, 2026</td><td>1.31</td><td>+54.85%</td></tr>"
                   "<tr><td>Nov 5, 2026</td><td>0.85</td><td>+1.00%</td></tr>"
                   "</table></html>").encode()
    def transport(url, _headers):
        if "stockanalysis.com" in url:
            return independent
        if "/historical?" in url:
            return history
        if "/realtime-trades?" in url:
            return nls
        if "/info?" in url:
            return b'{"data":{}}'
        if "finance/chart/" in url:
            return vendor
        raise AssertionError(url)
    provider = NasdaqOfficialCloseProvider(
        transport=transport, corporate_action_notices={"CDT": notice_url},
        notice_transport=lambda *_: notice,
        now=lambda: datetime(2026, 11, 6, 23, tzinfo=timezone.utc),
    )
    result = provider.fetch("CDT", day, 1.31)
    assert result["previous_close_raw"] == result["previous_close"] == pytest.approx(0.846)
    assert result["previous_price_basis"] == "already_split_normalized"
    assert result["applied_split_factor"] == 1
    assert result["target_close_source"] == "nasdaq_historical"
    assert result["independent_adjusted_history_basis"]["previous_split_normalized_close"] == 0.85

    def conflicting(url, headers):
        return independent.replace(b"0.85", b"1.50") if "stockanalysis.com" in url else transport(url, headers)
    provider.transport = conflicting
    with pytest.raises(MarketDataError, match="independent split basis is ambiguous"):
        provider.fetch("CDT", day, 1.31)


def test_fractional_split_uses_official_ratio_and_does_not_rebase_adjusted_previous_again():
    day = date(2026, 11, 9)
    notice_url = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-800"
    notice = ("<p>SMX (Security Matters) Public Limited Company (SMX) will effect a "
              "one-for-two point eight (1-2.8) reverse split of its Ordinary Shares. "
              "The reverse stock split will become effective on Monday, November 9, 2026.</p>").encode()
    history = json.dumps({"status": {"rCode": 200}, "data": {"tradesTable": {"rows": [
        {"date": "11/09/2026", "close": "$9.35", "volume": "8,436,599"},
        {"date": "11/06/2026", "close": "$4.928", "volume": "1,223,744"},
    ]}}}).encode()
    nls = b'{"data":{"topTable":{"rows":[{"previousClose":"$4.928"}]}}}'
    vendor = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "SMX", "chartPreviousClose": 4.902, "regularMarketPrice": 9.35,
        "regularMarketTime": int(datetime(2026, 11, 9, 21, tzinfo=timezone.utc).timestamp()),
        "exchangeTimezoneName": "America/New_York",
    }, "events": {"splits": {"x": {
        "date": int(datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc).timestamp()),
        "numerator": 357.0, "denominator": 1000.0, "splitRatio": "357:1000",
    }}}}]}}).encode()
    independent = ("<html>Past prices are adjusted for stock splits"
                   "<table><tr><th>Date</th><th>Close</th><th>Change</th></tr>"
                   "<tr><td>Nov 9, 2026</td><td>9.35</td><td>+89.73%</td></tr>"
                   "<tr><td>Nov 6, 2026</td><td>4.93</td><td>+1.00%</td></tr>"
                   "</table></html>").encode()
    def transport(url, _headers):
        if "stockanalysis.com" in url:
            return independent
        if "/historical?" in url:
            return history
        if "/realtime-trades?" in url:
            return nls
        if "/info?" in url:
            return b'{"data":{}}'
        if "finance/chart/" in url:
            return vendor
        raise AssertionError(url)
    result = NasdaqOfficialCloseProvider(
        transport=transport, corporate_action_notices={"SMX": notice_url},
        notice_transport=lambda *_: notice,
        now=lambda: datetime(2026, 11, 9, 23, tzinfo=timezone.utc),
    ).fetch("SMX", day, 9.35)
    assert result["official_action"]["old_shares"] / result["official_action"]["new_shares"] == 2.8
    assert result["previous_close_raw"] == result["previous_close"] == pytest.approx(4.928)
    assert result["previous_price_basis"] == "already_split_normalized"
    assert result["applied_split_factor"] == 1
    assert (result["target_close"] / result["previous_close"] - 1) * 100 == pytest.approx(89.73214285714286)


def test_zero_volume_daily_conflicting_with_dated_quote_needs_official_no_trade_row():
    day = date(2026, 11, 9)
    stamps = [int(datetime(2026, 11, d, 14, 30, tzinfo=timezone.utc).timestamp())
              for d in (6, 9)]
    chart = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "SFWL", "exchangeTimezoneName": "America/New_York",
        "dataGranularity": "1d",
    }, "timestamp": stamps, "indicators": {"quote": [{
        "close": [3.475, 3.475], "volume": [1607, 0],
    }]}}]}}).encode()
    info = json.dumps({"status": {"rCode": 200}, "data": {
        "symbol": "SFWL", "exchange": "NASDAQ-CM", "primaryData": {
            "lastSalePrice": "$4.64", "lastTradeTimestamp": "Nov 9, 2026",
        }, "secondaryData": None,
    }}).encode()
    rows = [
        {"date": "11/09/2026", "close": "$3.475", "volume": "N/A"},
        {"date": "11/06/2026", "close": "$3.475", "volume": "1,607"},
    ]
    def history_with(values):
        return json.dumps({"status": {"rCode": 200}, "data": {
            "symbol": "SFWL", "tradesTable": {"rows": values},
        }}).encode()
    current_history = history_with(rows)
    def transport(url, _headers):
        if "/info?" in url:
            return info
        if "/historical?" in url:
            return current_history
        if "finance/chart/" in url:
            return chart
        raise AssertionError(url)
    provider = NasdaqYahooRegularUniverseProvider(transport=transport)
    quote, evidence = provider._verify_missing("SFWL", "Shengfeng Development Limited", day)
    assert quote is None
    assert evidence["disposition"] == "zero_regular_volume_confirmed_by_official_history"
    assert evidence["date_only_quote_close"] == 4.64
    assert evidence["official_no_trade_target_close"] == 3.475
    assert evidence["official_no_trade_raw_response_sha256"] == hashlib.sha256(current_history).hexdigest()
    current_history = history_with([{**rows[0], "close": "$4.64", "volume": "1,302"}, rows[1]])
    with pytest.raises(MarketDataError, match="zero-volume close conflicts with official history"):
        provider._verify_missing("SFWL", "Shengfeng Development Limited", day)


def test_zero_volume_official_history_accepts_documented_vendor_display_rounding():
    day = date(2026, 11, 9)
    chart = json.dumps({"chart": {"result": [{"meta": {
        "symbol": "RND", "exchangeTimezoneName": "America/New_York",
        "dataGranularity": "1d",
    }, "timestamp": [int(datetime(2026, 11, d, 14, 30, tzinfo=timezone.utc).timestamp())
                     for d in (6, 9)], "indicators": {"quote": [{
                         "close": [17.42, 17.42], "volume": [516, 0],
                     }]}}]}}).encode()
    info = b'{"status":{"rCode":200},"data":{"symbol":"RND","exchange":"NASDAQ-CM","primaryData":{"lastSalePrice":"$17.70","lastTradeTimestamp":"Nov 9, 2026"}}}'
    history = b'{"status":{"rCode":200},"data":{"symbol":"RND","tradesTable":{"rows":[{"date":"11/09/2026","close":"$17.415","volume":"N/A"},{"date":"11/06/2026","close":"$17.415","volume":"516"}]}}}'
    def transport(url, _headers):
        if "/info?" in url:
            return info
        if "/historical?" in url:
            return history
        if "finance/chart/" in url:
            return chart
        raise AssertionError(url)
    quote, evidence = NasdaqYahooRegularUniverseProvider(transport=transport)._verify_missing(
        "RND", "Rounding Fixture Inc", day,
    )
    assert quote is None
    assert evidence["disposition"] == "zero_regular_volume_confirmed_by_official_history"
    assert evidence["official_no_trade_vendor_display_decimal_places"] == 2
    assert evidence["official_no_trade_exchange_previous_close"] == 17.415


def test_effective_split_requires_dated_independent_pair_and_keeps_exchange_close():
    args=dict(candidate={"_close":5.41,"_change_pct":74.69,"volume":1000},historical_provider="yahoo_chart_query1",
        historical_previous_close=3.0654,historical_target_close=5.41,historical_change_pct=76.48,
        official={"provider":"nasdaq_official","previous_close":3.0969,"previous_close_raw":.3441,
        "target_close":5.41,"target_close_verified":True,"previous_close_on_target_basis":True,
        "previous_price_basis":"unadjusted","applied_split_factor":9,
        "previous_session_date":"2026-10-26","target_session_date":"2026-10-27"},
        corporate_action={"provider":"yahoo_actions","status":"corporate_action_adjusted","official_action":{
        "effective_session_date":"2026-10-27","old_shares":9,"new_shares":1}},
        minute_close={"provider":"yahoo_minute","price_field":"boundary_open","previous_close":3.0969,
        "target_close":5.37,"previous_last_regular_bar_close":3.0654},
        independent_sources=[{"provider":"stockanalysis","provider_family":"stockanalysis","session":"regular_close",
        "target_session_date":"2026-10-27","previous_close":3.10,"target_close":5.41,"display_decimal_places":2}],
        tolerance_pct=.2,resolved_at="2026-10-27T23:00:00Z")
    result=resolve_discrepancy(**args)
    assert result["discrepancy_reason"]=="official_split_normalized_eod"
    assert result["official_target_close"]==5.41
    args["independent_sources"][0]["target_close"]=5.37
    with pytest.raises(MarketDataError):resolve_discrepancy(**args)


def test_effective_split_unadjusted_vendor_previous_uses_official_share_basis():
    # Captured VCIG 2026-11-02 values: Nasdaq 10/30 raw 0.1689,
    # NLS normalized previous 3.0402, Yahoo daily 0.169 and target 8.16.
    notice = {"symbol": "VCIG", "effective_session_date": "2026-11-02",
              "old_shares": 18, "new_shares": 1}
    args = dict(
        candidate={"_close": 8.16, "_change_pct": 168.4,
                   "netchange": 5.1198, "volume": 1000000},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=0.169, historical_target_close=8.16,
        historical_change_pct=(8.16 / 0.169 - 1) * 100,
        official={"provider": "nasdaq_official", "previous_close": 3.0402,
                  "previous_close_raw": 0.1689, "previous_price_basis": "unadjusted",
                  "previous_close_on_target_basis": True, "target_close": 8.16,
                  "target_close_verified": True, "previous_session_date": "2026-10-30",
                  "target_session_date": "2026-11-02"},
        corporate_action={"provider": "yahoo_actions", "status": "corporate_action_adjusted",
                          "official_action": notice},
        minute_close=None,
        independent_sources=[{"provider": "public_com_previous_close",
                              "provider_family": "public_com", "previous_close": 3.04,
                              "target_close": None, "source_identifier": "https://public.com/stocks/vcig/pre-market",
                              "raw_response_sha256": "a" * 64}],
        tolerance_pct=0.2, resolved_at="2026-11-02T22:01:45Z",
    )
    resolved = resolve_discrepancy(**args)
    assert resolved["discrepancy_reason"] == "official_split_unadjusted_vendor_previous"
    assert resolved["official_previous_close"] == pytest.approx(3.0402)
    assert resolved["historical_previous_close"] == pytest.approx(0.169)
    assert resolved["basis_evidence"]["applied_split_factor"] == 18
    assert resolved["basis_evidence"]["vendor_daily_previous_rounding_decimal_places"] == 3
    assert (resolved["official_target_close"] / resolved["official_previous_close"] - 1) * 100 == pytest.approx(168.4033945)

    # A split notice alone, an already normalized vendor bar, or a price
    # mismatch cannot authorize a second adjustment or an invented ranking.
    for changed in (
        {"corporate_action": {"provider": "yahoo_actions", "status": "corporate_action_adjusted"}},
        {"historical_previous_close": 3.0402},
        {"historical_previous_close": 0.25},
        {"historical_target_close": 8.15},
        {"independent_sources": []},
    ):
        with pytest.raises(MarketDataError):
            resolve_discrepancy(**{**args, **changed})
    with pytest.raises(MarketDataError):
        resolve_discrepancy(**{**args, "corporate_action": {
            **args["corporate_action"], "official_action": {**notice, "effective_session_date": "2026-11-03"}}})


def test_missing_minute_observation_needs_independent_display_rounding_evidence():
    # LITB 2026-11-02 had no 16:00 minute observation. Nasdaq's dated
    # 2.185 prior close, Yahoo's 2.19 daily display, and an independent
    # 2.19 display explain the mismatch without widening a price tolerance.
    args = dict(
        candidate={"_close": 2.72, "_change_pct": 24.49,
                   "netchange": 0.535, "volume": 47069},
        historical_provider="yahoo_chart_query1",
        historical_previous_close=2.19, historical_target_close=2.72,
        historical_change_pct=(2.72 / 2.19 - 1) * 100,
        official={"provider": "nasdaq_official", "previous_close": 2.185,
                  "target_close": 2.72, "target_close_verified": True,
                  "previous_session_date": "2026-10-30", "target_session_date": "2026-11-02"},
        corporate_action={"provider": "yahoo_actions", "status": "checked_none"},
        minute_close=None,
        independent_sources=[{"provider": "public_com_previous_close",
                              "provider_family": "public_com", "previous_close": 2.19,
                              "target_close": None,
                              "source_identifier": "https://public.com/stocks/litb/pre-market",
                              "raw_response_sha256": "b" * 64}],
        tolerance_pct=0.2, resolved_at="2026-11-02T22:00:00Z",
    )
    resolved = resolve_discrepancy(**args)
    assert resolved["discrepancy_reason"] == "provider_rounding_independently_corroborated"
    assert resolved["basis_evidence"]["vendor_daily_previous_decimal_places"] == 2
    assert resolved["official_previous_close"] == 2.185
    for changed in (
        {"independent_sources": []},
        {"independent_sources": [{**args["independent_sources"][0], "previous_close": 2.3}]},
        {"historical_previous_close": 2.2},
        {"historical_target_close": 2.70},
        {"corporate_action": {"provider": "yahoo_actions", "status": "corporate_action_found"}},
    ):
        with pytest.raises(MarketDataError):
            resolve_discrepancy(**{**args, **changed})


def test_stockanalysis_quote_capture_keeps_precise_regular_close_separate_from_after_hours(tmp_path):
    url = "https://stockanalysis.com/stocks/cyab/"
    captured = "\n".join([
        f"Cyabra (CYAB) Stock Price, Chart & News ({url})",
        f'Content type: text/html; Source: open({{"ref_id":"{url}"}})',
        "L66: # Cyabra, Inc. (CYAB)",
        "L68: NASDAQ: CYAB · Real-Time Price · USD",
        "L69: ", "L70: 0.1368", "L71: ", "L72: +0.0478 (53.71%)",
        "L73: ", "L74: At close: Nov 16, 2026, 4:00 PM EST",
        "L76: 0.1400", "L78: +0.0032 (2.34%)",
        "L80: After-hours: Nov 16, 2026, 7:59 PM EST",
        "L112: Previous Close  | 0.0890",
        "L297: Data Sources: S&P Global Market Intelligence",
        "L298: Real-time prices are provided by CBOE and Nasdaq UTP",
    ])
    path = tmp_path / "captured.txt"
    path.write_text(captured, encoding="utf-8")
    provider = CapturedEndOfDayQuoteProvider({"CYAB": {"path": str(path), "source_url": url}})
    quote = provider.fetch("CYAB", date(2026, 11, 16))
    assert quote["previous_close"] == pytest.approx(0.089)
    assert quote["target_close"] == pytest.approx(0.1368)
    assert quote["reported_pct_raw"] == "53.71"
    assert quote["display_decimal_places"] == 4
    assert quote["session"] == "regular_close"
    assert quote["raw_response_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    for altered in (
        captured.replace("NASDAQ: CYAB", "NASDAQ: OTHER"),
        captured.replace("At close: Nov 16", "At close: Nov 13"),
        captured.replace("L70: 0.1368", "L70: 0.1400"),
        captured.replace("L74: At close:", "L74: After-hours:"),
    ):
        path.write_text(altered, encoding="utf-8")
        with pytest.raises(MarketDataError):
            provider.fetch("CYAB", date(2026, 11, 16))


def test_stockanalysis_quote_missing_regular_zone_needs_same_date_after_hours_zone(tmp_path):
    url = "https://stockanalysis.com/stocks/mcrp/"
    captured = "\n".join([
        f"Micropolis AI Robotics (MCRP) Stock Price, Chart & News ({url})",
        f'Content type: text/html; Source: open({{"ref_id":"{url}"}})',
        "L66: # Micropolis AI Robotics (MCRP)",
        "L68: NYSEAMERICAN: MCRP · Real-Time Price · USD",
        "L70: 0.3694", "L72: +0.0720 (24.21%)",
        "L74: At close: Nov 17, 2026, 4:00 PM",
        "L76: 0.3680", "L78: -0.0014 (-0.38%)",
        "L80: After-hours: Nov 17, 2026, 6:46 PM EST",
        "L111: Previous Close  | 0.2974",
        "L297: Data Sources: S&P Global Market Intelligence",
        "L298: Real-time prices are provided by CBOE and Nasdaq UTP",
    ])
    path = tmp_path / "mcrp.txt"
    path.write_text(captured, encoding="utf-8")
    provider = CapturedEndOfDayQuoteProvider({"MCRP": {"path": str(path), "source_url": url}})
    quote = provider.fetch("MCRP", date(2026, 11, 17))
    assert quote["previous_close"] == pytest.approx(0.2974)
    assert quote["target_close"] == pytest.approx(0.3694)
    assert quote["timestamp_basis"] == "same_date_after_hours_explicit_zone"
    for altered in (
        captured.replace("6:46 PM EST", "6:46 PM EDT"),
        captured.replace("After-hours: Nov 17", "After-hours: Nov 16"),
        captured.replace("L80: After-hours:", "L80: Unverified:"),
        captured.replace("L70: 0.3694", "L70: 0.3680"),
    ):
        path.write_text(altered, encoding="utf-8")
        with pytest.raises(MarketDataError):
            provider.fetch("MCRP", date(2026, 11, 17))


def test_stockanalysis_quote_accepts_dated_market_closed_label_only_at_4pm(tmp_path):
    url = "https://stockanalysis.com/stocks/ostx/"
    captured = "\n".join([
        f"OS Therapies (OSTX) Stock Price & Overview ({url})",
        f'Content type: text/html; Source: open({{"ref_id":"{url}"}})',
        "L71: # OS Therapies Incorporated (OSTX)",
        "L73: NYSEAMERICAN: OSTX · Real-Time Price · USD",
        "L75: 0.9199", "L77: +0.1751 (23.51%)",
        "L79: Nov 18, 2026, 4:00 PM EST - Market closed",
        "L111: Previous Close  | 0.7448",
        "L297: Data Sources: S&P Global Market Intelligence",
        "L298: Real-time prices are provided by CBOE and Nasdaq UTP",
    ])
    path = tmp_path / "ostx.txt"
    path.write_text(captured, encoding="utf-8")
    provider = CapturedEndOfDayQuoteProvider({"OSTX": {"path": str(path), "source_url": url}})
    quote = provider.fetch("OSTX", date(2026, 11, 18))
    assert (quote["previous_close"], quote["target_close"]) == pytest.approx((0.7448, 0.9199))
    assert quote["primary_exchange"] == "NYSEAMERICAN"
    assert quote["timestamp_basis"] == "regular_close_explicit_zone"
    for altered in (
        captured.replace("Nov 18, 2026", "Nov 17, 2026"),
        captured.replace("4:00 PM EST", "3:59 PM EST"),
        captured.replace("4:00 PM EST", "4:00 PM EDT"),
        captured.replace("Market closed", "After-hours"),
    ):
        path.write_text(altered, encoding="utf-8")
        with pytest.raises(MarketDataError):
            provider.fetch("OSTX", date(2026, 11, 18))
