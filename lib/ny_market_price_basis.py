"""Strict parsing of exchange close and corporate-action evidence."""
from __future__ import annotations

import hashlib
import math
import re
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from urllib.parse import urlsplit

from bs4 import BeautifulSoup


def close_matches(left: float, right: float) -> bool:
    # Float transport noise only; never the old two-cent penny-stock tolerance.
    return math.isclose(left, right, rel_tol=1e-6, abs_tol=1e-7)


def round_market_display(value: float, decimal_places: int) -> float:
    """Round a quoted market value the way decimal price displays do."""
    quantum = Decimal(1).scaleb(-decimal_places)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def official_regular_close(info: dict, symbol: str, session: date) -> tuple[float, str]:
    if info.get("symbol") != symbol or info.get("assetClass") != "STOCKS":
        raise ValueError("official close symbol/asset mapping mismatch")
    matches = []
    for field in ("primaryData", "secondaryData"):
        item = info.get(field) or {}
        stamp = str(item.get("lastTradeTimestamp") or "")
        match = re.fullmatch(r"Closed at (\w{3} \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M) ET", stamp)
        if not match:
            continue
        observed = datetime.strptime(match[1], "%b %d, %Y %I:%M %p")
        if observed.date() == session:
            value = float(str(item["lastSalePrice"]).replace("$", "").replace(",", ""))
            if not math.isfinite(value) or value <= 0:
                raise ValueError("invalid official close")
            matches.append((value, stamp))
    if len(matches) != 1:
        raise ValueError("dated official regular close is missing or ambiguous")
    return matches[0]


def validate_notice_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "www.nasdaqtrader.com"
            or parsed.path != "/TraderNews.aspx" or parsed.username or parsed.password
            or parsed.port not in (None, 443)):
        raise ValueError("split notice must be an official Nasdaq Trader notice")


def parse_exchange_split_notice(raw: bytes, url: str, symbol: str) -> dict:
    validate_notice_url(url)
    text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    # Limit parsing to the symbol's announcement, not site navigation or other notices.
    pattern = (r"\(" + re.escape(symbol) + r"\) will effect .*?\((\d+(?:\.\d+)?)\s*(?:-\s*for\s*-|[-:])\s*(\d+(?:\.\d+)?)\) (reverse |forward )?(?:stock )?split.*?"
               r"will become effective on (\w+, \w+ \d{1,2}, \d{4})\.")
    found = re.findall(pattern, text, re.I)
    if not found:
        # ADS ratio changes can be announced as a reverse split without the
        # words "reverse split" preceding the effective-date sentence.  The
        # numeric split must agree with both old and new ADS share ratios.
        ads = re.findall(
            r"\(" + re.escape(symbol) + r"\) will effect (.*?) "
            r"The ADS ratio change will become effective on ((?:\w+, )?\w+ \d{1,2}, \d{4})\.",
            text, re.I,
        )
        if len(ads) == 1:
            description, effective = ads[0]
            split = re.findall(r"\((\d+)\s*-\s*(\d+)\)", description)
            ratios = re.findall(r"\((\d+)\s*:\s*(\d+)\)", description)
            if (len(split) == 1 and len(ratios) == 2
                    and "american depositary share" in description.lower()
                    and "ratio change" in description.lower()):
                new, old = map(int, split[0])
                old_ads, old_ordinary = map(int, ratios[0])
                new_ads, new_ordinary = map(int, ratios[1])
                if (new > 0 and old > new and old_ads > 0 and new_ads > 0
                        and Fraction(new_ordinary, new_ads) / Fraction(old_ordinary, old_ads)
                        == Fraction(old, new)):
                    found = [(str(new), str(old), "reverse ", effective)]
    if len(found) != 1:
        raise ValueError("split notice symbol, ratio or effective session is ambiguous")
    announced_new, announced_old, direction, effective = found[0]
    new_decimal, old_decimal = Decimal(announced_new), Decimal(announced_old)
    if new_decimal <= 0 or old_decimal <= 0 or new_decimal == old_decimal:
        raise ValueError("invalid split ratio")
    if direction.strip().lower() == "reverse" and new_decimal >= old_decimal:
        raise ValueError("reverse split ratio conflicts with notice")
    if direction.strip().lower() == "forward" and new_decimal <= old_decimal:
        raise ValueError("forward split ratio conflicts with notice")
    # Keep share counts integral while preserving the exact announced ratio.
    ratio = Fraction(new_decimal) / Fraction(old_decimal)
    return {
        "symbol": symbol, "new_shares": ratio.numerator, "old_shares": ratio.denominator,
        "announced_new_shares": announced_new, "announced_old_shares": announced_old,
        "action_type": "reverse_split" if new_decimal < old_decimal else "forward_split",
        "effective_session_date": datetime.strptime(
            effective, "%A, %B %d, %Y" if effective.count(",") == 2 else "%B %d, %Y",
        ).date().isoformat(),
        "source_identifier": url, "raw_response_sha256": hashlib.sha256(raw).hexdigest(),
    }


def validate_vendor_actions(events: dict, notice: dict) -> None:
    """A supplied notice must never hide a different or additional vendor event."""
    if not events:
        return
    if set(events) != {"splits"} or not isinstance(events["splits"], dict) or len(events["splits"]) != 1:
        raise ValueError("additional corporate actions require separate verification")
    event = next(iter(events["splits"].values()))
    try:
        ratio = float(event["numerator"]) / float(event["denominator"])
        from zoneinfo import ZoneInfo
        from datetime import timezone
        effective = datetime.fromtimestamp(int(event["date"]), timezone.utc).astimezone(ZoneInfo("America/New_York")).date()
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError("vendor split event is incomplete") from exc
    official_ratio = Fraction(notice["new_shares"], notice["old_shares"])
    exact = close_matches(ratio, float(official_ratio))
    rounded = False
    # Yahoo can encode a fractional split as a three-decimal ratio such as
    # 357:1000 for the official 1:2.8. Accept only the precision explicitly
    # encoded in the event, with at least three decimal places and a matching
    # splitRatio string; the official notice remains the calculation basis.
    if not exact and "." in str(notice.get("announced_old_shares", "")) + str(notice.get("announced_new_shares", "")):
        numerator, denominator = event.get("numerator"), event.get("denominator")
        reported = str(event.get("splitRatio") or "")
        try:
            vendor_new = int(numerator)
            vendor_old = int(denominator)
        except (TypeError, ValueError):
            vendor_new = vendor_old = 0
        if (vendor_old >= 1000 and str(vendor_old) == "1" + "0" * (len(str(vendor_old)) - 1)
                and reported == f"{vendor_new}:{vendor_old}"
                and float(vendor_new) == numerator and float(vendor_old) == denominator):
            quantum = Decimal(1) / Decimal(vendor_old)
            displayed = (Decimal(official_ratio.numerator) / Decimal(official_ratio.denominator)).quantize(
                quantum, rounding=ROUND_HALF_UP,
            )
            rounded = Decimal(vendor_new) / Decimal(vendor_old) == displayed
    if (not (exact or rounded)) or effective.isoformat() != notice["effective_session_date"]:
        raise ValueError("vendor split event conflicts with official notice")


def previous_on_target_basis(previous: float, previous_session: date, target_session: date, action: dict) -> float:
    effective = date.fromisoformat(action["effective_session_date"])
    if previous_session < effective <= target_session:
        return previous * action["old_shares"] / action["new_shares"]
    return previous


def classify_official_discrepancy(*, official: dict, history_previous: float,
                                  history_target: float, minute: dict | None,
                                  action: dict) -> tuple[str | None, dict]:
    """Only classify after dated official and independently captured boundary evidence agree."""
    if not official.get("target_close_verified") or not minute or minute.get("price_field") != "boundary_open":
        return None, {}
    previous, target = official["previous_close"], official["target_close"]
    if not close_matches(minute["previous_close"], official.get("previous_close_raw", previous)) or not close_matches(minute["target_close"], target):
        return None, {}
    notice = action.get("official_action")
    if notice:
        factor = notice["old_shares"] / notice["new_shares"]
        effective = date.fromisoformat(notice["effective_session_date"])
        target_session = date.fromisoformat(official["target_session_date"])
        if target_session < effective and close_matches(history_previous / factor, previous) and close_matches(history_target, target):
            return "corporate_action_timing_mismatch", {
                "history_previous_raw": history_previous, "history_previous_normalized": history_previous / factor,
                "normalization_divisor": factor, "effective_session_date": effective.isoformat(),
                "comparison_basis": "pre_action_regular_close",
            }
    previous_last_trade = minute.get("previous_last_regular_bar_close")
    target_last_trade = minute.get("target_last_regular_bar_close")
    basis_unchanged = action.get("status") == "checked_none" or (
        notice and date.fromisoformat(official["target_session_date"]) < date.fromisoformat(notice["effective_session_date"]))
    rounding_decimal_places = next(
        (
            digits
            for digits in range(2, 5)
            if close_matches(history_previous, round_market_display(previous, digits))
        ),
        None,
    )
    target_rounding_decimal_places = next(
        (
            digits
            for digits in range(2, 5)
            if close_matches(history_target, round_market_display(target, digits))
        ),
        None,
    )
    if (basis_unchanged
            and rounding_decimal_places is not None
            and target_rounding_decimal_places is not None
            and not close_matches(history_previous, previous)
            and not close_matches(history_target, target)):
        return "provider_rounding", {
            "affected_session": "previous_and_target",
            "vendor_daily_previous_close": history_previous,
            "official_previous_close": previous,
            "official_previous_close_rounded": round_market_display(previous, rounding_decimal_places),
            "previous_rounding_decimal_places": rounding_decimal_places,
            "vendor_daily_target_close": history_target,
            "official_target_close": target,
            "official_target_close_rounded": round_market_display(target, target_rounding_decimal_places),
            "target_rounding_decimal_places": target_rounding_decimal_places,
            "boundary_open_previous_close": minute["previous_close"],
            "boundary_open_target_close": minute["target_close"],
            "comparison_basis": "regular_close",
        }
    if (basis_unchanged and close_matches(history_target, target)
            and abs(history_previous - previous) > max(1e-6, abs(previous) * 1e-6)
            and rounding_decimal_places is not None):
        rounded_previous = round_market_display(previous, rounding_decimal_places)
        return "provider_rounding", {
            "affected_session": "previous",
            "vendor_daily_previous_close": history_previous,
            "official_previous_close": previous,
            "official_previous_close_rounded": rounded_previous,
            "rounding_decimal_places": rounding_decimal_places,
            "boundary_open_previous_close": minute["previous_close"],
            "comparison_basis": "regular_close",
        }
    if (basis_unchanged and previous_last_trade is not None and close_matches(history_previous, previous_last_trade)
            and close_matches(history_target, target) and not close_matches(history_previous, previous)):
        return "provider_error", {
            "diagnosis": "vendor_daily_matches_last_minute_trade_not_exchange_close",
            "affected_session": "previous",
            "last_regular_minute_close": previous_last_trade, "official_previous_close": previous,
        }
    if (basis_unchanged and target_last_trade is not None and close_matches(history_previous, previous)
            and close_matches(history_target, target_last_trade) and not close_matches(history_target, target)):
        return "provider_error", {
            "diagnosis": "vendor_daily_matches_last_minute_trade_not_exchange_close",
            "affected_session": "target",
            "last_regular_minute_close": target_last_trade, "official_target_close": target,
        }
    if basis_unchanged and close_matches(history_previous, previous) and not close_matches(history_target, target):
        return "provider_error", {
            "diagnosis": "vendor_daily_target_differs_from_exchange_close",
            "affected_session": "target",
            "vendor_daily_target_close": history_target,
            "last_regular_minute_close": target_last_trade,
            "official_target_close": target,
            "boundary_open_close": minute["target_close"],
        }
    return None, {}
