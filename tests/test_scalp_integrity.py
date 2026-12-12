import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

import scalp_account_manager as ledger
import scalp_daily_review as review
import scalp_decision_engine as engine
import scalp_push
import scalp_trade_db as db


DAY = "2026-10-20"
CODE = "600371"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(engine.requests, "get", Mock(side_effect=AssertionError("unexpected network")))


@pytest.mark.parametrize("quote", [
    None, {"f2": "-"}, {"f2": 0, "price": 12.97}, {"price": float("nan")},
    {"f2": -1}, {"f2": 12.97, "stale": True}, {"price": 12.97, "quote_date": "2026-10-19"},
    {"f2": 12.97, "f124": 1700000000},
])
def test_missing_quotes_cannot_trade(quote, capsys):
    account = ledger.new_account()
    pos = {"code": CODE, "shares": 100, "buy_date": "2026-10-19", "buy_price": 15,
           "current_price": 12.97, "cost_amount": 1505, "pre_market_stop": True}
    account["positions"].append(pos)
    quotes = {} if quote is None else {CODE: quote}
    actions = ledger.check_and_execute_sells(account, quotes, set(), "instant", DAY)
    ledger.update_account_realtime_valuation(account, quotes, set(), DAY)
    assert actions[0]["reason"] == "MISSING_PRICE" and not actions[0]["is_executed"]
    assert account["positions"] == [pos] and pos["current_price"] == 12.97
    assert pos["pre_market_stop"] and pos["price_status"] == "MISSING_PRICE"
    assert not account["closed_trades"] and account["cash"] == ledger.INITIAL_CAPITAL

    empty = ledger.new_account()
    stock = {"code": CODE, "push_price": 12.97, "open_price": 13}
    capsys.readouterr()
    assert not ledger.execute_stage_buys(empty, [stock], today_str=DAY, live_price_map=quotes)
    assert "MISSING_PRICE" in capsys.readouterr().out
    assert not empty["positions"] and empty["cash"] == ledger.INITIAL_CAPITAL


@pytest.mark.parametrize("valid", [True, False])
def test_review_omits_missing_closes_even_for_limit_up(monkeypatch, valid):
    stocks = [{"code": CODE, "push_price": 10, "is_zt": True},
              {"code": "000001", "push_price": 10}, {"code": "000002", "push_price": 10}]
    quotes = [{"f12": "000001", "f2": "-"}]
    if valid:
        quotes.append({"f12": "000002", "f2": 10.2, "f15": 10.4})
    monkeypatch.setattr(review, "load_market_pages", lambda: quotes)
    monkeypatch.setattr(review, "load_limit_pools", lambda: [{"c": CODE}])
    monkeypatch.setattr(review, "load_today_push_records", lambda *a, **kw: {"confirm": {"stocks": stocks}})
    result = review.evaluate_daily_scalp(DAY, dry_run=True)
    metrics = result["metrics"]
    assert metrics["total_picks"] == metrics["win_count"] == int(valid)
    assert metrics["zt_count"] == 0
    if valid:
        assert metrics["avg_intraday_profit"] == "+2.00%"
        assert metrics["avg_max_profit"] == "+4.00%"
    else:
        assert metrics["win_rate"] == metrics["avg_intraday_profit"] == "缺价"
    assert metrics["missing_count"] == 3 - int(valid)
    assert sum(st["count"] for st in result["strategy_stats"].values()) == int(valid)
    missing = result["stages"]["confirm"]["stocks"][0]
    assert missing["missing_price"] and missing["close_price"] is None
    assert missing["intraday_profit"] is None and not missing["is_closed_zt"]
    card = json.dumps(review.build_daily_review_card(result), ensure_ascii=False)
    assert CODE in card and "缺价" in card and "+3.50%" not in card


def test_minimum_and_lot_with_fees(monkeypatch, capsys):
    account = ledger.new_account()
    account["cash"] = 3000
    stocks = [{"code": CODE, "price": 30}, {"code": "000001", "price": 21}]
    monkeypatch.setattr(ledger, "MIN_ORDER_AMOUNT", 3100)
    assert not ledger.execute_stage_buys(account, stocks)
    assert "MIN_ORDER_AMOUNT" in capsys.readouterr().out
    monkeypatch.setattr(ledger, "MIN_ORDER_AMOUNT", 2000)
    buys = ledger.execute_stage_buys(account, stocks)
    assert "LOT_UNAFFORDABLE" in capsys.readouterr().out
    assert len(buys) == 1 and buys[0]["code"] == "000001" and buys[0]["shares"] == 100
    assert account["cash"] == round(900 - ledger.calc_buy_fee(2100), 2)


def test_corrupt_ledger_aborts_and_keeps_original(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    monkeypatch.setattr(ledger, "ACCOUNT_FILE", path)
    path.write_bytes(b'{"cash":')
    with pytest.raises(json.JSONDecodeError):
        ledger.load_account()
    assert path.read_bytes() == b'{"cash":'
    assert next(tmp_path.glob("account.json.corrupt.*")).read_bytes() == path.read_bytes()


def test_atomic_failure_then_db_failure(tmp_path, monkeypatch, caplog):
    path = tmp_path / "account.json"
    monkeypatch.setattr(ledger, "ACCOUNT_FILE", path)
    path.write_text('{"cash": 1, "positions": []}')
    sync = Mock(side_effect=RuntimeError("private error detail"))
    monkeypatch.setattr(db, "sync_active_positions", sync)
    with monkeypatch.context() as patch:
        patch.setattr(ledger.os, "replace", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            ledger.save_account(ledger.new_account())
    assert ledger.load_account()["cash"] == 1 and list(tmp_path.iterdir()) == [path]
    sync.assert_not_called()
    ledger.save_account(ledger.new_account())
    assert ledger.load_account()["cash"] == ledger.INITIAL_CAPITAL
    assert "SQLite" in caplog.text and "private error detail" not in caplog.text


def test_paginate_by_total_and_discard_failed_host(monkeypatch):
    monkeypatch.setattr(engine, "EM_HOSTS", ["first", "second"])
    calls = []

    def get(url, params, **kwargs):
        host = url.split("/")[0]
        page = int(params["pn"])
        calls.append((host, page))
        if host == "first" and page == 2:
            raise engine.requests.Timeout()
        codes = ["bad"] if host == "first" else {1: ["a", "b"], 2: ["b", "c"], 3: ["d"]}[page]
        response = Mock()
        response.json.return_value = {"data": {"diff": [{"f12": c} for c in codes], "total": 5}}
        return response

    monkeypatch.setattr(engine.requests, "get", get)
    assert [r["f12"] for r in engine.load_market_pages()] == ["a", "b", "c", "d"]
    assert calls == [("first", 1), ("first", 2), ("second", 1), ("second", 2), ("second", 3)]
    monkeypatch.setattr(engine, "EM_HOSTS", ["first"])
    assert engine.load_market_pages() == []


def test_dry_run_preserves_existing_ledger(monkeypatch, tmp_path):
    path = tmp_path / "account.json"
    path.write_text("untouched")
    monkeypatch.setattr(ledger, "ACCOUNT_FILE", path)
    monkeypatch.setattr(scalp_push, "analyze_scalp_market_v2", lambda **kw: {"stocks": []})
    assert scalp_push.run_scalp_push(force=True, dry_run=True)
    assert path.read_text() == "untouched"


def test_quote_age_and_close_time(monkeypatch):
    china = timezone(timedelta(hours=8))
    now = datetime(2026, 10, 20, 9, 40, tzinfo=china)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(engine, "datetime", clock)
    quote = {"f2": 10, "f124": now.timestamp()}
    assert engine.quote_price(quote, DAY) == 10
    assert not engine.quote_price(quote, DAY, closing=True)
    clock.now.return_value = now + timedelta(minutes=6)
    assert not engine.quote_price(quote, DAY)
    quote["f124"] = now.replace(hour=15, minute=0).timestamp()
    assert engine.quote_price(quote, DAY, closing=True) == 10


def test_push_does_not_replace_missing_raw_quote_with_analysis(monkeypatch):
    account = ledger.new_account()
    account["positions"] = [{"code": CODE, "shares": 100, "current_price": 12.97,
                             "buy_price": 15, "buy_date": "2020-01-01", "cost_amount": 1505}]
    candidates = [{"code": "000001", "name": "测试", "price": 10, "score": 90,
                   "grade": "A", "amount": 100000, "sector": "其他", "change": 1.0}]
    result = {"raw_price_map": {}, "stocks": [{"code": CODE, "price": 12.97}] + candidates}
    monkeypatch.setattr(scalp_push, "analyze_scalp_market_v2", lambda **kw: result)
    monkeypatch.setattr(scalp_push, "get_stage_pushed_stocks", lambda *a, **kw: candidates)
    monkeypatch.setattr(scalp_push, "load_account", lambda: account)
    monkeypatch.setattr(scalp_push, "_send_stage_push", lambda *a: True)
    assert scalp_push.run_scalp_push(stage="instant", force=True)
    saved = ledger.load_account()
    assert saved["cash"] == ledger.INITIAL_CAPITAL and not saved["closed_trades"]
    assert [pos["code"] for pos in saved["positions"]] == [CODE]
    assert saved["positions"][0]["price_status"] == "MISSING_PRICE"
