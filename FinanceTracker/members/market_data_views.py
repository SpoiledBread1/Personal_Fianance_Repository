from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .brokerage import positions_for
from .market_data import MarketDataError, load_market_content, search_instruments
from .models import Holding, WatchlistEntry


def _money(value):
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if value is not None else None


@login_required
@never_cache
@require_GET
def market_data(request):
    holdings = list(Holding.objects.filter(user=request.user))
    summary_only = request.GET.get("summary") == "1"
    watchlist = [] if summary_only else list(WatchlistEntry.objects.filter(user=request.user))
    positions = list(positions_for(request.user))
    owned = list(dict.fromkeys(
        [entry.symbol for entry in holdings] + [entry.quote_symbol for entry in positions if entry.quote_symbol]
    ))
    linked_usd_symbols = {entry.symbol for entry in positions if entry.currency == "USD" and entry.symbol}
    symbols = list(dict.fromkeys(owned + [entry.symbol for entry in watchlist]))
    configured = bool(getattr(settings, "FINNHUB_API_KEY", ""))
    if configured:
        quotes, headlines, errors = load_market_content(symbols, [] if summary_only else owned)
    else:
        quotes, headlines, errors = {}, [], ["Automatic prices and news are not available yet."]

    rows, market_total, day_total, cost_basis_total, sessions = [], Decimal("0"), Decimal("0"), Decimal("0"), set()
    complete, fresh, basis_complete = True, True, True
    included_count = 0
    for entry, linked in [(item, False) for item in holdings] + [(item, True) for item in positions]:
        currency = entry.currency if linked else "USD"
        excluded = ("Outside USD total" if currency != "USD" else
                    "Also linked; excluded from total" if not linked and entry.symbol in linked_usd_symbols else "")
        quote = quotes.get(entry.quote_symbol if linked else entry.symbol)
        value = day_change = None
        reported = linked and not quote and entry.reported_value is not None
        if quote:
            value = Decimal(quote["price"]) * entry.shares
            day_change = Decimal(quote["change"]) * entry.shares
        elif reported:
            value = entry.reported_value
        basis = entry.cost_basis
        # A zero bank cost basis may mean unavailable, and manual zero means unset.
        basis = basis if basis is not None and basis > 0 else None
        if not excluded:
            included_count += 1
            if value is None:
                complete = False
            else:
                market_total += value
            if quote:
                day_total += day_change
                sessions.add(parse_datetime(quote["quote_at"]).astimezone(ZoneInfo("America/New_York")).date())
            fresh = fresh and bool(quote and not quote["stale"])
            if basis is None:
                basis_complete = False
            else:
                cost_basis_total += basis
        rows.append({
            "id": entry.pk, "symbol": entry.symbol, "name": entry.name, "source": "brokerage" if linked else "manual",
            "account_name": entry.account_name if linked else "", "currency": currency,
            "shares": str(entry.shares), "quote": quote, "market_value": _money(value),
            "cost_basis": _money(basis), "unrealized_gain": _money(value - basis) if value is not None and basis is not None else None,
            "day_change": _money(day_change),
            "edit_url": None if linked else reverse("finance:holding-edit", args=[entry.pk]),
            "reported": reported, "reported_date": entry.reported_date.isoformat() if reported and entry.reported_date else None,
            "excluded": excluded,
        })
    session_consistent = len(sessions) <= 1
    if not session_consistent:
        errors.append("Quotes cover different trading sessions; combined day change is unavailable.")
    if not complete:
        errors.append("The USD portfolio total is unavailable until every included position has a quote or a reported value.")
    previous_value = market_total - day_total
    display_day = complete and fresh and session_consistent and (included_count or not rows)
    summary = {
        "count": len(rows), "market_value": _money(market_total) if complete and (included_count or not rows) else None,
        "day_change": _money(day_total) if display_day else None,
        "day_change_percent": _money(day_total / previous_value * 100) if display_day and previous_value > 0 else None,
        "cost_basis": _money(cost_basis_total) if basis_complete and included_count else None,
        "unrealized_gain": _money(market_total - cost_basis_total)
        if complete and basis_complete and included_count else None,
        "stale": not fresh, "complete": complete,
    }
    if summary_only:
        return JsonResponse({"summary": summary})
    return JsonResponse({
        "holdings": rows,
        "watchlist": [{"id": e.pk, "symbol": e.symbol, "name": e.name, "quote": quotes.get(e.symbol)} for e in watchlist],
        "owned_symbols": owned,
        "headlines": headlines, "errors": list(dict.fromkeys(errors)), "configured": configured,
        "checked_at": timezone.now().isoformat(), "refresh_seconds": 60 if errors else 300,
        "summary": summary,
    })



@login_required
@never_cache
@require_GET
def instrument_search(request):
    query = request.GET.get("q", "").strip()[:60]
    try:
        results = search_instruments(query)
    except MarketDataError as error:
        return JsonResponse({"results": [], "error": str(error)}, status=503)
    return JsonResponse({"results": results})
