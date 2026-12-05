"""우량·가치 보유의 시장 추세 스위치 (D안, 사용자 결정 2026-12-05 "D 만들어 줘")

S&P500(SPY)이 200일 평균보다 2% 넘게 내려가면(전날 종가 기준) 우량·가치 종목을 모두 팔고 단기 국채 ETF로 옮긴다.
200일 평균 위로 돌아오면 다시 원래 규칙(20일 평균 이하일 때 하루 1종목)대로 산다.
칸이 다 찼을 때 남는 현금도 단기 국채 ETF에 둔다.

· 판정은 뉴욕 날짜마다 한 번, 전날까지 완성된 일봉으로 (장중에 왔다 갔다 하지 않게).
  2% 아래로 꺼지고 200일 평균 위로 켜지는 되돌림 조건은 2번 시험(vh_sim, 2026-12-05)과 같게, 최근 2년 일봉을 처음부터 다시 따라가 정한다.
· 국채 ETF(PARK_TICKER)는 손절·익절·장마감 정리·보유 칸·SOXL 예약에 들어가지 않는다.
· 이 매도는 손절이 아니라 손절 횟수·서킷브레이커 손실 기록에 넣지 않는다 (서킷브레이커 자체는 그대로).
· 스위치: config/.env의 VALUE_TREND_GUARD=on/off (기본 off, VALUE_HOLD=on일 때만 동작). 꺼져 있으면 예전과 똑같다.
"""

import json
import os
from datetime import timedelta

import yfinance as yf

import value_hold
from market_calendar import session_bounds, now_ny

# SGOV(0~3개월 미국 국채, 보수 연 0.09%로 이런 ETF 중 낮은 편, 1주 약 $100으로 가격이 거의 안 움직임).
# BIL(1~3개월, 보수 0.1356%)도 비슷하지만 보수가 더 높다. 10년 시험의 BIL·SGOV 최대 하락은 -0.3%
PARK_TICKER = "SGOV"
INDEX_TICKER = "SPY"
SMA_DAYS = 200
OFF_BELOW = 0.98  # 200일 평균의 98% 아래로 가면 꺼짐
SLOT_FRACTION = 0.25  # 켜져 있을 때 우량·가치 한 종목 예산 = 계좌의 1/4 (시험과 같게, 나머지 몫은 국채)
SELL_DISCOUNT = 0.995  # 모두 팔 때 지정가 = 현재가 -0.5% (바로 체결되게)
PARK_BUY_PREMIUM = 1.002
ORDER_START_AFTER_OPEN_MIN = 15  # 개장 15분 뒤부터
ORDER_END_BEFORE_CLOSE_MIN = 15  # 마감 15분 전까지만 주문

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STATE_PATH = os.path.join(PROJECT_ROOT, "data", "value_hold", "trend.json")


def is_enabled() -> bool:
    return value_hold.is_enabled() and os.getenv("VALUE_TREND_GUARD", "off").strip().lower() == "on"


def is_park(ticker: str) -> bool:
    """국채 ETF인지 (스위치가 켜져 있을 때만 따로 다룬다)"""
    return is_enabled() and str(ticker).upper().strip() == PARK_TICKER


def _load(path=None) -> dict:
    try:
        with open(path or STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def _save(state: dict, path=None) -> None:
    path = path or STATE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def replay(closes: list[float]) -> tuple[bool, float | None]:
    """일봉 종가를 처음부터 따라가며 켜짐/꺼짐을 정한다 (시험과 같은 되돌림). (켜짐 여부, 마지막 200일 평균)"""
    state, sma = True, None
    for i in range(len(closes)):
        if i + 1 < SMA_DAYS:
            continue
        sma = sum(closes[i + 1 - SMA_DAYS:i + 1]) / SMA_DAYS
        p = closes[i]
        if state and p < sma * OFF_BELOW:
            state = False
        elif not state and p > sma:
            state = True
    return state, sma


def _daily_closes(now) -> list[float]:
    """오늘(뉴욕) 전까지 완성된 SPY 일봉 종가"""
    h = yf.Ticker(INDEX_TICKER).history(period="2y", interval="1d", auto_adjust=True)
    return [float(c) for d, c in zip(h.index, h["Close"]) if d.date() < now.date()]


def evaluate(now=None, closes_fn=_daily_closes, path=None) -> dict:
    """오늘 판정 (하루 한 번만 계산하고 파일에 남긴다). 자료를 못 받으면 마지막 판정을 그대로 쓴다(처음이면 켜짐).
    돌려주는 값: {"date", "risk_on", "spy", "sma200", "changed"(오늘 바뀌었나), "previous"}"""
    now = now or now_ny()
    today = now.date().isoformat()
    state = _load(path)
    if state.get("date") == today:
        return state
    previous = state.get("risk_on")
    try:
        closes = closes_fn(now)
        if len(closes) < SMA_DAYS + 1:
            raise ValueError(f"일봉 {len(closes)}개뿐")
        risk_on, sma = replay(closes)
    except Exception as e:
        print(f"⚠️ [추세 스위치] SPY 일봉 조회 실패: {type(e).__name__}: {e} → 마지막 판정 유지")
        return {**state, "risk_on": True if previous is None else previous, "changed": False, "stale": True}
    result = {
        "date": today,
        "risk_on": risk_on,
        "spy": round(closes[-1], 2),
        "sma200": round(sma, 2),
        "previous": previous,
        "changed": previous is not None and previous != risk_on,
        "judged_at": now.isoformat(),
    }
    _save(result, path)
    print(f"📏 [추세 스위치] {describe(result)}")
    return result


def mark_announced(path=None) -> None:
    """바뀐 날 알림은 한 번만"""
    state = _load(path)
    if state:
        state["announced"] = True
        _save(state, path)


def describe(t: dict) -> str:
    if t.get("sma200") is None:
        return "판정 자료 없음 (켜짐으로 봄)"
    gap = (t["spy"] / t["sma200"] - 1) * 100
    word = "켜짐(주식 보유)" if t["risk_on"] else "꺼짐(주식 정리, 국채)"
    return f"{word} | SPY 전날 종가 ${t['spy']:.2f}, 200일 평균 ${t['sma200']:.2f} ({gap:+.1f}%)"


def change_message(t: dict) -> str:
    if t["risk_on"]:
        return (f"📈 **[추세 스위치 켜짐]** 미국 시장(S&P500)이 200일 평균 위로 돌아왔어요\n"
                f"- {describe(t)}\n"
                f"- 국채 ETF({PARK_TICKER})를 팔고, 우량·가치 종목을 원래 규칙대로(20일 평균 이하일 때 하루 1종목) 다시 사요")
    return (f"📉 **[추세 스위치 꺼짐]** 미국 시장(S&P500)이 200일 평균보다 2% 넘게 내려갔어요\n"
            f"- {describe(t)}\n"
            f"- 우량·가치 종목을 모두 팔고, 그 돈은 단기 국채 ETF({PARK_TICKER})로 옮겨요. 시장이 200일 평균 위로 돌아오면 다시 사요")


def in_order_window(now) -> bool:
    bounds = session_bounds(now.date())
    if not bounds:
        return False
    open_dt, close_dt = bounds
    return open_dt + timedelta(minutes=ORDER_START_AFTER_OPEN_MIN) <= now <= close_dt - timedelta(minutes=ORDER_END_BEFORE_CLOSE_MIN)


def plan(risk_on: bool, value_held: list[str], park_qty: int, max_holdings: int, pending_buys: list[str]) -> dict:
    """이번 스캔에 할 일 (주문 없이 판단만, 시험하기 쉽게)
    · 꺼짐: 우량·가치 종목 모두 팔기. 다 팔리고 나면 남는 현금을 국채로
    · 켜짐: 칸이 비었는데 국채를 들고 있으면 국채를 팔아 살 돈 마련. 칸이 다 찼으면 남는 현금을 국채로"""
    busy = bool(pending_buys)
    if not risk_on:
        return {"sell": list(value_held), "sell_park": False, "park": not value_held and not busy, "buy_value": False}
    full = len(value_held) + len([t for t in pending_buys if t != PARK_TICKER]) >= max_holdings
    return {"sell": [], "sell_park": (not full) and park_qty > 0, "park": full and not busy, "buy_value": not full}
