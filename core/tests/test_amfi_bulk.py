"""AMFI NAVAll.txt + NAV-history-report bulk parsers."""

from datetime import date
from decimal import Decimal

import pytest
from folioman_core.price_feeds.amfi_bulk import parse_nav_history, parse_navall
from folioman_core.price_feeds.errors import NAVFetchError

# Legacy layout (no Plan/Option columns): still parsed, since columns are found by
# header name. Header, a blank line, a bare AMC section name, then data rows: one
# full row, one with a dash reinvest ISIN, one code-only, and one with a non-numeric
# NAV.
_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;"
    "Scheme Name;Net Asset Value;Date"
)
SAMPLE = "\n".join(
    [
        _HEADER,
        "",
        "Aditya Birla Sun Life Mutual Fund",
        "",
        "120503;INF209K01157;INF209K01165;Aditya Birla Banking ETF;123.4567;01-Jul-2026",
        "119551;INF209KA12Z1;-;Some Growth Plan;45.1200;01-Jul-2026",
        "100999;;;No ISIN Fund;10.0000;01-Jul-2026",
        "100000;INFXXX01234;INFYYY01234;Dud NAV Fund;N.A.;01-Jul-2026",
    ]
)


def test_keys_by_amfi_code_and_both_isins():
    m = parse_navall(SAMPLE)
    point = m["120503"]
    assert point.nav == Decimal("123.4567")
    assert point.date == date(2026, 7, 1)
    assert m["INF209K01157"] is point
    assert m["INF209K01165"] is point


def test_dash_and_blank_isins_are_not_keys():
    m = parse_navall(SAMPLE)
    assert "-" not in m
    assert "" not in m
    assert m["INF209KA12Z1"].nav == Decimal("45.1200")
    assert "100999" in m  # code-only fund still captured


def test_non_numeric_nav_row_skipped():
    m = parse_navall(SAMPLE)
    assert "100000" not in m
    assert "INFXXX01234" not in m


def test_header_line_skipped():
    assert "Scheme Code" not in parse_navall(SAMPLE)


# Legacy NAV history report: name is 2nd, ISINs 3rd/4th, extra repurchase/sale
# columns, and a row per (scheme, date). One scheme spans two dates; a dash reinvest ISIN and a
# non-numeric NAV are handled.
_HISTORY = "\n".join(
    [
        "Scheme Code;Scheme Name;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;"
        "Net Asset Value;Repurchase Price;Sale Price;Date",
        "",
        "Open Ended Schemes ( Money Market )",
        "",
        "120503;Some Fund;INF209K01157;INF209K01165;123.4567;123;124;01-Jul-2026",
        "120503;Some Fund;INF209K01157;INF209K01165;124.0000;124;125;02-Jul-2026",
        "119551;Growth Only;INF209KA12Z1;-;45.1200;45;46;01-Jul-2026",
        "100000;Dud NAV;INFXXX01234;INFYYY01234;N.A.;-;-;02-Jul-2026",
    ]
)


def test_history_accumulates_points_per_key_across_dates():
    m = parse_nav_history(_HISTORY)
    pts = m["120503"]
    assert [p.date for p in pts] == [date(2026, 7, 1), date(2026, 7, 2)]
    assert [p.nav for p in pts] == [Decimal("123.4567"), Decimal("124.0000")]
    assert m["INF209K01157"] == pts  # both ISINs map to the same series
    assert m["INF209K01165"] == pts


def test_history_dash_isin_and_non_numeric_nav_handled():
    m = parse_nav_history(_HISTORY)
    assert "-" not in m
    assert m["119551"][0].nav == Decimal("45.1200")
    assert "100000" not in m  # N.A. NAV row skipped
    assert "Scheme Code" not in m  # header skipped


# Current layouts: AMFI added Plan/Option columns, which moved the NAV and ISINs.
# CRLF line endings, a whitespace-only line and an apostrophe, as in the real files.
_NAVALL_CURRENT = "\r\n".join(
    [
        "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;"
        "Plan;Option;Net Asset Value;Date",
        " ",
        "Open Ended Schemes(Children's Fund - Childrens' Fund)",
        " ",
        "200001;INF000A01AA1;-;Example Children's Fund;Direct Plan;Growth Option;28.9693;"
        "28-Oct-2026",
        "200002;INF000A01BB2;INF000A01BB3;Example Income Fund;Regular Plan;IDCW Option;"
        "11.0200;28-Oct-2026",
        "200003;INF000A01CC4;-;Wound Up Fund;Regular Plan;Growth Option;N.A.;28-Oct-2026",
    ]
)

_HISTORY_CURRENT = "\r\n".join(
    [
        "Scheme Code;NAV Name;Plan;Option;ISIN Div Payout/ISIN Growth;"
        "ISIN Div Reinvestment;Net Asset Value;Date",
        "",
        "Open Ended Schemes ( Equity Scheme - Multi Cap Fund )",
        "",
        "200001;Example Fund-Direct Growth;Direct Plan;GROWTH;INF000A01AA1;;20.87;23-Oct-2026",
        "200001;Example Fund-Direct Growth;Direct Plan;GROWTH;INF000A01AA1;;20.95;24-Oct-2026",
        # Older dates leave Plan/Option (and sometimes the ISINs) blank.
        "200004;Old Plan Fund - Growth;;;INF000A01DD5;;44.5726;17-Mar-2017",
        "200005;Unclaimed Pool - Growth;;;;;10.0000;13-Apr-2023",
    ]
)


def test_current_navall_layout():
    m = parse_navall(_NAVALL_CURRENT)
    point = m["200001"]
    assert point.nav == Decimal("28.9693")
    assert point.date == date(2026, 10, 28)
    assert m["INF000A01AA1"] is point
    assert m["INF000A01BB3"].nav == Decimal("11.0200")
    assert "200003" not in m  # N.A. NAV
    assert not {"-", "", "Direct Plan", "Growth Option"} & m.keys()


def test_current_history_layout():
    m = parse_nav_history(_HISTORY_CURRENT)
    assert [p.nav for p in m["200001"]] == [Decimal("20.87"), Decimal("20.95")]
    assert m["INF000A01AA1"] == m["200001"]
    assert m["INF000A01DD5"][0].date == date(2017, 3, 17)
    assert m["200005"][0].nav == Decimal("10.0000")  # code-only row still captured
    assert not {"", "Direct Plan", "GROWTH"} & m.keys()


@pytest.mark.parametrize("parse", [parse_navall, parse_nav_history])
def test_unrecognised_layout_raises(parse):
    # A renamed/removed column must surface as a fetch error (logged by the
    # refresh task), not as an empty map that silently falls back per-scheme.
    with pytest.raises(NAVFetchError, match="unrecognised"):
        parse("Scheme Code;Scheme Name;NAV;Date\n120503;Some Fund;1.0;01-Jul-2026")
    with pytest.raises(NAVFetchError, match="unrecognised"):
        parse("<html><body>Service unavailable</body></html>")


def test_navall_with_no_rows_raises():
    with pytest.raises(NAVFetchError, match="no NAV rows"):
        parse_navall(_NAVALL_CURRENT.split("\r\n")[0])


def test_history_with_no_rows_is_empty():
    # A range of market holidays legitimately has no NAVs.
    assert parse_nav_history(_HISTORY_CURRENT.split("\r\n")[0]) == {}
