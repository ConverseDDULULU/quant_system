import os
import sys
import json
import time
import requests
import numpy as np
import pandas as pd
from datetime import datetime
from dotenv import load_dotenv
import warnings
import pytz
import bear_mode
import pending_orders
import sector_guard
import soxl_live
import value_hold
import value_trend_guard as trend_guard
import daily_review
import strategy_params
import trading_safety
from market_calendar import market_phase, next_market_open, now_ny, seconds_until_next_open, session_bounds
from overnight_hold import select_overnight_holds
from trade_logger import finalize_daily_summary, record_trade
from trading_safety import (
    arm_take_profit,
    clear_position_exit_state,
    get_exit_rule,
    get_circuit_breaker_status,
    get_known_exchange_code,
    get_rotating_us_candidates,
    finish_ticker_buy,
    has_ticker_activity_today,
    is_momentum_continuing,
    is_aggressive_entry_mode,
    is_take_profit_armed,
    market_trend_allows_entries,
    max_position_qty,
    position_budget_usd,
    kiwoom_minute_rows_to_frame,
    account_equity_usd,
    record_ticker_sell,
    record_stop_loss,
    reserve_ticker_buy,
)

# 당일 세션 데이터 추적용 전역 변수
INITIAL_BALANCE = None  # 장 시작 시 최초 1회 기록
DAILY_COMPLETED_TRADES = []  # 오늘 청산된 종목 누적 리스트
TODAY_BOUGHT = []  # 오늘 매수 주문이 접수된 종목 (업종 중복 검사용)
LAST_SCAN_AT = None  # 마지막 후보 스캔 시각 (time.monotonic)
SELL_REJECT_LOGGED = set()  # 매도 거절 로그를 이미 남긴 종목 (30초마다 반복 출력 방지)
CURRENT_TRADING_DATE = None  # 뉴욕 기준 거래일 (바뀌면 당일 상태 초기화)
SUMMARY_SENT_DATE = None  # 일일 결산을 이미 보낸 거래일
HOLD_NOTICE_DATE = None  # 오버나잇 홀딩 판정 알림을 보낸 거래일

warnings.filterwarnings("ignore")
warnings.simplefilter(action="ignore", category=FutureWarning)

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

load_dotenv(os.path.join(PROJECT_ROOT, "config", ".env"), override=True)

from src.kiwoom_client import KiwoomClient

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

HOLDING_CHECK_SECONDS = 20  # 보유 종목 손절·익절·청산 점검 간격 (20초 아래로 내리지 않는다, 사용자 결정 2026-11-11)
SCAN_INTERVAL_SECONDS = 55  # 후보 스캔·신규 매수 최소 간격 (점검 3번에 1번, 약 60초마다)
BUY_EXCHANGES = {"ND", "NY"}  # 신규 매수 허용 거래소 (NASDAQ, NYSE)
AGGRESSIVE_RSI_MAX = 65.0  # 공격 모드에서도 이 값보다 RSI가 높으면(과열) 매수하지 않음

# 익절·손절·수량 등 매매 조건 (data/strategy_params.json, 거래일마다 다시 읽음)
PARAMS = strategy_params.apply_to_engine()


def _log_completed_trade(ticker, buy_price, sell_price, qty, exit_reason, net_profit_pct=None):
    """매도 주문 접수 시 매매 기록 (마감 구간 재시도로 같은 청산이 중복 기록되지 않게)

    net_profit_pct: 키움 잔고 수익률(pl_rt). 매수·매도 수수료가 반영된 값이라 결산은 이 값을 우선 쓴다.
    """
    for t in DAILY_COMPLETED_TRADES:
        if t["ticker"] == ticker and t["qty"] == qty and t["exit_reason"] == exit_reason:
            return
    if buy_price <= 0 or sell_price <= 0:
        print(f"⚠️ [매매 기록 건너뜀] {ticker}: 매입가/현재가 정보 없음")
        return
    profit_pct = (sell_price - buy_price) / buy_price * 100
    if net_profit_pct is not None:
        profit_pct = net_profit_pct
    DAILY_COMPLETED_TRADES.append(
        {
            "ticker": ticker,
            "qty": qty,
            "exit_reason": exit_reason,
            "profit_pct": profit_pct,
            "profit_usd": buy_price * qty * profit_pct / 100,
        }
    )
    try:
        # 체결가가 아니라 주문 시점 현재가 기준 추정치
        extra = {"net_profit_pct": net_profit_pct} if net_profit_pct is not None else None
        record_trade(ticker, buy_price, sell_price, qty, exit_reason, extra)
    except Exception as e:
        print(f"⚠️ 매매 기록 저장 실패: {e}")


def send_discord_message(content: str) -> bool:
    """디스코드 실시간 체결 및 알림 전송. 결과를 로그에 남기고, 실패하면 한 번 더 보낸다 (2026-12-02)

    - 성공: "📨 [디스코드 전송 완료]" + 첫 줄 앞부분
    - 실패: HTTP 코드나 오류 종류만 남김 (오류 문구에 웹훅 주소가 섞일 수 있어 그대로 찍지 않음)
    - 다시 보내기: 전송 한도 초과(429)·디스코드 서버 오류(5xx)·연결 오류일 때만 1번
    """
    lines = content.strip().splitlines()
    title = lines[0].replace("*", "")[:60] if lines else ""
    if not DISCORD_WEBHOOK_URL:
        print(f"⚠️ [디스코드 전송 안 함] 웹훅 주소 없음 | {title}")
        return False
    headers = {"Content-Type": "application/json"}
    for attempt in (1, 2):
        wait = 2.0
        try:
            res = requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, headers=headers, timeout=5)
        except Exception as e:
            res = None
            print(f"⚠️ [디스코드 전송 실패 {attempt}/2] {type(e).__name__} | {title}")
        if res is not None:
            if 200 <= res.status_code < 300:
                again = " (두 번째에 성공)" if attempt == 2 else ""
                print(f"📨 [디스코드 전송 완료{again}] {title}")
                return True
            print(f"⚠️ [디스코드 전송 실패 {attempt}/2] HTTP {res.status_code} | {title}")
            if res.status_code == 429:
                try:
                    wait = float(res.json().get("retry_after", wait))
                except (ValueError, TypeError, AttributeError):
                    pass
            elif res.status_code < 500:
                return False  # 내용·주소 문제라 다시 보내도 똑같음
        if attempt == 1:
            time.sleep(min(max(wait, 0.5), 5.0))
    return False


def format_us_price(price: float) -> float:
    """미국 주식 호가 단위(Tick Size) 보정: $1 이상 소수점 2자리, $1 미만 4자리"""
    if price >= 1.0:
        return float(f"{price:.2f}")
    if price > 0:
        return float(f"{price:.4f}")
    return 0.0


def get_pre_breakout_stocks(
    client: KiwoomClient, max_price: float = 100.0, limit: int = 15
):
    """키움 미국 거래량 상위 TR에서 가격 조건을 만족하는 후보를 순환 반환한다."""
    return get_rotating_us_candidates(client, max_price=max_price, limit=limit)


def get_bottom_reversal_signal(client: KiwoomClient, ticker: str, exchange: str):
    """
    반등 직전 저점 타점 포착 엔진:
    음봉 투매 후 첫 양봉 + RSI 36~54 바닥 탈출 + 20이평선 밀착 + OBV 유입 + 스토캐스틱 골든크로스
    """
    try:
        rows = client.get_us_stock_minute_chart(
            ticker, exchange=exchange, interval="1", max_pages=2
        )
        df = kiwoom_minute_rows_to_frame(rows)
        if df.empty or len(df) < 25:
            rows = client.get_us_stock_minute_chart(
                ticker, exchange=exchange, interval="5", max_pages=1
            )
            df = kiwoom_minute_rows_to_frame(rows)
            if df.empty or len(df) < 25:
                return None

        df = df.iloc[:-1]
        if len(df) < 25:
            return None

        closes = df["Close"]
        opens = df["Open"]
        volumes = df["Volume"]
        highs = df["High"]
        lows = df["Low"]

        cur_price = float(closes.iloc[-1])
        cur_open = float(opens.iloc[-1])
        prev_close = float(closes.iloc[-2])

        # 1. 이동평균선 & 이격도 (20EMA 대비 98.5% ~ 101.5% 밀착 구간)
        ma5 = float(closes.rolling(window=5).mean().iloc[-1])
        ema20 = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
        disparity_20 = (cur_price / (ema20 + 1e-9)) * 100
        is_tight_ma = 98.5 <= disparity_20 <= 101.5

        # 2. 캔들 반등 패턴 (직전봉 음봉/조정 -> 현재봉 양봉으로 돌려세움)
        is_reversal_candle = (cur_price > cur_open) and (cur_price >= prev_close)

        # 3. RSI 침체 탈출 구간 (36.0 ~ 54.0)
        delta = closes.diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
        rs = gain / (loss + 1e-9)
        rsi = float(100 - (100 / (1 + rs)).iloc[-1])
        is_rsi_bottom = 36.0 <= rsi <= 54.0

        # 4. 완료된 반등 봉 거래량이 직전 20봉 평균의 3~5배인지 확인
        cur_vol = float(volumes.iloc[-1])
        avg_vol = float(volumes.iloc[-21:-1].mean())
        vol_surge = round(cur_vol / avg_vol, 2) if avg_vol > 0 else 1.0
        is_volume_burst = 3.0 <= vol_surge <= 5.0

        # 5. VWAP 지지 여부
        typical_price = (highs + lows + closes) / 3
        vwap = float((typical_price * volumes).sum() / (volumes.sum() + 1e-9))
        vwap_supported = cur_price >= (vwap * 0.995)

        # 6. OBV 자금 유입 확인
        obv = (np.sign(delta) * volumes).fillna(0).cumsum()
        obv_ma = float(obv.rolling(window=5).mean().iloc[-1])
        is_obv_up = bool(obv.iloc[-1] > obv_ma)
        is_cur_green = cur_price >= cur_open
        momentum_continues = is_momentum_continuing(
            price=cur_price,
            vwap=vwap,
            short_ma=ma5,
            long_ma=ema20,
            obv=float(obv.iloc[-1]),
            obv_ma=obv_ma,
            candle_green=is_cur_green,
        )

        # 7. 스토캐스틱 슬로우 (%K, %D 계산)
        lowest_low = lows.rolling(window=14).min()
        highest_high = highs.rolling(window=14).max()
        fast_k = ((closes - lowest_low) / (highest_high - lowest_low + 1e-9)) * 100
        slow_k = fast_k.rolling(window=3).mean()
        slow_d = slow_k.rolling(window=3).mean()

        cur_slow_k = float(slow_k.iloc[-1])
        cur_slow_d = float(slow_d.iloc[-1])
        is_stoch_golden = (cur_slow_k > cur_slow_d) and (20.0 <= cur_slow_k <= 65.0)

        # 시그널 판정 (entry_branch: BUY가 어느 분기에서 났는지, 장마감 분석에서 분기별 성과 비교용)
        # 기본 조건은 아래 7개 모두 충족 (항상 참이던 볼린저 하단 지지 조건은 2026-11-07 제거, 동작 변화 없음)
        signal = "HOLD"
        entry_branch = None
        relaxed_passed = None
        if (
            is_reversal_candle
            and is_rsi_bottom
            and is_tight_ma
            and is_volume_burst
            and vwap_supported
            and is_obv_up
            and is_stoch_golden
        ):
            signal = "BUY"
            entry_branch = "strict"
        elif cur_price < (ema20 * 0.98):
            signal = "SELL"
        elif is_aggressive_entry_mode():
            # 공격 모드: 양봉 반등·VWAP 지지·OBV 유입·RSI 과열 아님은 필수, 나머지는 넓힌 범위로 4개 중 3개
            # (10/30 OIS RSI 68, JKS RSI 79가 RSI만 빠진 채 3/4로 매수돼 곧바로 손절 → 과열 추격 차단)
            relaxed_checks = [
                30.0 <= rsi <= 60.0,
                97.5 <= disparity_20 <= 102.5,
                vol_surge >= 2.0,
                (cur_slow_k > cur_slow_d) and (20.0 <= cur_slow_k <= 80.0),
            ]
            relaxed_passed = sum(relaxed_checks)
            if (
                is_reversal_candle
                and vwap_supported
                and is_obv_up
                and rsi <= AGGRESSIVE_RSI_MAX
                and vol_surge >= 2.0  # 11/2 UPWK 0.4배·11/3 IREN 1.0배 손절 → 공격 모드 승리 4건은 모두 거래량 2배 이상, 2배 미만 차단
                and relaxed_passed >= 3
            ):
                signal = "BUY"
                entry_branch = "aggressive"

        return {
            "signal": signal,
            "entry_branch": entry_branch,
            "relaxed_passed": relaxed_passed,
            "cur_price": cur_price,
            "rsi": rsi,
            "vol_surge": vol_surge,
            "disparity": disparity_20,
            "is_candle_up": is_reversal_candle,
            "is_cur_green": is_cur_green,
            "momentum_continues": momentum_continues,
            "slow_k": cur_slow_k,
            "slow_d": cur_slow_d,
            "obv_bullish": is_obv_up,
        }
    except Exception:
        return None
    
def get_exchange_code(client: KiwoomClient, ticker: str) -> str:
    """티커 심볼에 따라 키움 거래소 구분 코드(ND/NY/NA) 반환"""
    known_exchange = get_known_exchange_code(ticker)
    if known_exchange:
        return known_exchange

    try:
        exchange = client.get_us_exchange_code(ticker)
        if exchange in {"ND", "NY", "NA"}:
            return exchange
    except Exception:
        pass
    return "UNKNOWN"


def _submit_sell(client, ticker, qty, price, exchange, label) -> dict:
    """매도 주문. 거절·오류는 예외 없이 응답으로 돌려주고, 거절 로그는 접수될 때까지 종목당 한 번만 남긴다

    대기 매도 차단 시간이 지나 다시 낸 주문은 수량이 묶여 있으면 키움이 거절한다. 매매 기록과 손절 횟수는
    호출한 쪽에서 return_code 0일 때만 남긴다.
    """
    try:
        res = client.order_us_stock(
            ticker=ticker, order_type="SELL", qty=qty, price=price, exchange=exchange
        ) or {}
    except Exception as e:
        res = {"return_code": -1, "return_msg": f"{type(e).__name__}: {e}"}
    code, msg = res.get("return_code", -1), res.get("return_msg", "응답 없음")
    if str(code) == "0":
        SELL_REJECT_LOGGED.discard(ticker)
        print(f"   ➔ {label} 응답 {ticker} ({exchange}): [{code}] {msg}")
    elif ticker not in SELL_REJECT_LOGGED:
        SELL_REJECT_LOGGED.add(ticker)
        print(f"   ⚠️ [매도 거절] {label} {ticker} ({exchange}): [{code}] {msg} (다음 점검에 다시 판단, 이 로그는 한 번만)")
    return res


def _check_pending_orders(client, closing: bool, dry_run: bool) -> tuple[list, bool, set]:
    """(대기 주문, 조회 성공 여부, 대기 매도 종목)

    여기서 어떤 오류가 나도 예외를 밖으로 내지 않는다. 대기 주문 처리 때문에 손절·익절·청산이 멈추면 안 되고,
    실패하면 ok=False로 그 사이클의 신규 매수만 쉰다.
    """
    if dry_run:
        return [], True, set()
    pending, ok = [], False
    try:
        session = session_bounds(now_ny().date())
        pending, ok = pending_orders.fetch(
            client, session[0].astimezone(pending_orders.KST) if session else None
        )
        exchange_of = lambda t: get_exchange_code(client, t)
        if closing:
            # 청산 뒤에 매수가 체결돼 의도치 않게 밤을 넘기지 않도록 대기 매수를 먼저 모두 취소
            pending_orders.cancel_all_buys(client, pending, exchange_of, "장마감 청산 전")
        pending_orders.cancel_expired(
            client,
            pending,
            float("inf") if closing else PARAMS["pending_buy_timeout_sec"],
            PARAMS["stale_sell_reprice_sec"],
            exchange_of,
        )
    except Exception as e:
        print(f"⚠️ [대기 주문 처리 오류] {type(e).__name__}: {e} (손절·익절은 계속, 신규 매수만 쉼)")
        ok = False
        pending = pending or pending_orders.known_orders()
    try:
        return pending, ok, pending_orders.sell_tickers(pending)
    except Exception as e:
        print(f"⚠️ [대기 주문 처리 오류] {type(e).__name__}: {e} (손절·익절은 계속, 신규 매수만 쉼)")
        return [], False, set()


def run_trading_cycle(client: KiwoomClient, dry_run: bool = False):
    """자동매매 1회 점검 사이클 (+3.5% 익절 / +7.0% 강제 익절 / -1.8% 손절)"""
    global INITIAL_BALANCE, DAILY_COMPLETED_TRADES, CURRENT_TRADING_DATE, SUMMARY_SENT_DATE, PARAMS, TODAY_BOUGHT, LAST_SCAN_AT
    trading_date = now_ny().date().isoformat()
    if CURRENT_TRADING_DATE != trading_date:
        # 24시간 상시 가동 시 전날 시작 잔고·청산 내역이 이월되지 않도록 초기화
        CURRENT_TRADING_DATE = trading_date
        INITIAL_BALANCE = None
        DAILY_COMPLETED_TRADES = []
        TODAY_BOUGHT = []
        # 전날 장 마감 후 자동 조정된 매매 조건 반영
        PARAMS = strategy_params.apply_to_engine()
        print(f"⚙️ [매매 조건] {PARAMS}")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("\n" + "=" * 65)
    print(
        f"⏰ [바닥 반등 선취매 가동] {now_str} (모드: {'가상' if dry_run else '실거래'})"
    )
    print("=" * 65)

    # 0단계: 장마감 10분 전 감지 시 일괄 청산 후 신규 진입 차단
    # 대기 주문을 잔고보다 먼저 읽는다. 그 사이 체결돼도 양쪽에 보일 뿐이라 안전하다
    # (잔고를 먼저 읽으면 양쪽 다 놓쳐 한도를 넘겨 사거나 이미 팔린 종목을 다시 팔 수 있다)
    closing = is_market_closing_time()
    pending, pending_ok, pending_sells = _check_pending_orders(client, closing, dry_run)

    balance_res = client.get_balance()
    holdings = balance_res.get("result_list", [])

    if closing:
        # 우량·가치 보유(VALUE_HOLD=on)는 장마감에 정리하지 않는다 (사용자 결정 2026-11-19)
        closing_positions = [h for h in holdings if not value_hold.manages(h.get("stk_cd") or h.get("symbol") or "")]
        if closing_positions:
            liquidate_all_positions(client, closing_positions, pending_sells)
            print(
                "💤 장마감 청산 주문 처리를 마쳤습니다. 실제 체결은 계좌 잔고에서 확인하세요."
            )
        else:
            print("💤 장마감 직전입니다. 포지션이 없으므로 대기합니다.")

        # 마감 구간 동안 매 사이클 청산은 재시도하되, 결산은 하루 한 번만 보낸다
        if SUMMARY_SENT_DATE == trading_date:
            return
        try:
            # 청산 후 USD 현금과 잔여 보유주식 평가액을 합산
            final_deposit = client.get_deposit()
            final_holdings = client.get_balance().get("result_list", [])
            final_balance = account_equity_usd(
                client, final_deposit.get("usd_deposit", 0.0), final_holdings
            )
            if INITIAL_BALANCE is None:
                risk_state = get_circuit_breaker_status(final_balance)
                INITIAL_BALANCE = risk_state["starting_balance"] or final_balance

            # 일일 결산 리포트 생성, CSV 저장 및 디스코드 전송
            finalize_daily_summary(
                start_balance=INITIAL_BALANCE or final_balance,
                end_balance=final_balance,
                completed_trades=DAILY_COMPLETED_TRADES,
                discord_sender=send_discord_message,  # 스케줄러의 디스코드 전송 함수명
                kiwoom_client=client,  # 키움 당일 실현손익(ust21630)의 실제 수수료로 기록 갱신
            )
            SUMMARY_SENT_DATE = trading_date
        except Exception as e:
            print(f"⚠️ 일일 결산 생성 중 오류: {e}")
        return


    deposit_info = client.get_deposit()
    usd_available = deposit_info.get("usd_deposit", 0.0)
    print(f"💰 현재 키움 계좌 주문가능 외화: ${usd_available:,.2f}")
    
   
    if INITIAL_BALANCE is None:
        current_equity = account_equity_usd(client, usd_available, holdings)
        risk_state = get_circuit_breaker_status(current_equity)
        INITIAL_BALANCE = risk_state["starting_balance"] or current_equity
    # 1단계: 보유 종목 동적 익절/손절 감시
    held_tickers = []
    soxl_committed = 0.0  # SOXL·SOXS에 들어가 있는 돈 (예약 계산용: 보유 매입 금액 + 대기 매수)
    value_positions = {}  # 추세 스위치용: 우량·가치 종목 → (수량, 현재가, 매입가, 수익률)
    park_position = None  # 추세 스위치 국채 ETF (수량, 현재가, 매입가, 수익률)

    if holdings:
        print(f"📋 [보유 계좌 잔고 감시 ({len(holdings)}개 종목 추적 중)]")
        for item in holdings:
            ticker = item.get("stk_cd", "")
            qty = int(float(item.get("poss_qty", 0)))
            if qty <= 0:
                continue

            held_tickers.append(ticker)
            buy_price = float(item.get("frgn_stk_book_uv", 0.0))
            if ticker in soxl_live.TICKERS:
                soxl_committed += buy_price * qty
            now_price = float(item.get("now_pric", 0.0))
            profit_rate = float(item.get("pl_rt", 0.0))

            print(
                f"   📊 [{ticker:4s}] 보유: {qty}주 | 매입단가: ${buy_price:.2f} | 현재가: ${now_price:.2f} | 수익률: {profit_rate:+.2f}%"
            )

            if trend_guard.is_park(ticker):
                park_position = (qty, now_price, buy_price, profit_rate)
            elif value_hold.manages(ticker):
                value_positions[ticker] = (qty, now_price, buy_price, profit_rate)

            if ticker in pending_sells:
                print(f"   ⏳ [매도 대기 중] {ticker}: 체결을 기다리며 매도 주문을 다시 내지 않음")
                continue

            if trend_guard.is_park(ticker):
                # 추세 스위치의 국채 ETF: 손절·익절·장마감 정리·알림 없음 (스위치가 사고판다)
                print(f"   🏛️ [국채 보관] {ticker}: 추세 스위치가 관리 | 분기: {value_hold.BRANCH}")
                continue

            if value_hold.manages(ticker):
                # 우량·가치 보유: 익절·손절 없이 들고 간다. 크게 빠지거나 기준에서 빠지면 알림만 (사용자 결정 2026-11-19)
                try:
                    for message in value_hold.holding_alerts(ticker, profit_rate, value_hold.in_screen(ticker)):
                        send_discord_message(message)
                except Exception as e:
                    print(f"⚠️ [우량·가치 보유] {ticker} 알림 처리 오류: {type(e).__name__}: {e}")
                print(f"   🏦 [우량·가치 보유] {ticker}: 자동 매도 없음 | 분기: {value_hold.BRANCH}")
                continue

            is_sell_triggered = False
            sell_reason = ""

            position_key = f"scheduler:{ticker}:{buy_price:.4f}:{qty}"
            is_soxl = soxl_live.manages(ticker)
            stop_basis = soxl_live.STOP_LOSS_PCT if is_soxl else trading_safety.STOP_LOSS_PCT
            if is_soxl:
                # SOXL·SOXS 단타: 수익률 -2.5% 손절, +5% 바로 익절 (익절 대기·모멘텀 판단 없음)
                exit_rule = soxl_live.exit_rule(profit_rate)
            else:
                take_profit_armed = (
                    not dry_run and is_take_profit_armed(position_key)
                )
                if profit_rate >= trading_safety.TAKE_PROFIT_PCT:
                    take_profit_armed = True
                    if not dry_run:
                        arm_take_profit(position_key)

                momentum_continues = False
                if take_profit_armed and profit_rate < trading_safety.MAX_TAKE_PROFIT_PCT:
                    exchange_code = get_exchange_code(client, ticker)
                    analysis = get_bottom_reversal_signal(client, ticker, exchange_code)
                    momentum_continues = bool(
                        analysis and analysis.get("momentum_continues", False)
                    )

                exit_rule = get_exit_rule(
                    profit_rate,
                    momentum_continues=momentum_continues,
                    take_profit_armed=take_profit_armed,
                )
            if exit_rule == "MAX_TAKE_PROFIT":
                is_sell_triggered = True
                sell_reason = f"🚀 **[최대 상한 익절]** {ticker} {qty}주 (+{profit_rate:.2f}%, 단가: ${now_price:.2f})"
            elif exit_rule == "TAKE_PROFIT":
                is_sell_triggered = True
                sell_reason = f"🎉 **[익절]** {ticker} {qty}주 (+{profit_rate:.2f}%, 단가: ${now_price:.2f})"
            elif exit_rule == "STOP_LOSS":
                is_sell_triggered = True
                sell_reason = f"🚨 **[손절]** {ticker} {qty}주 ({profit_rate:.2f}%, 단가: ${now_price:.2f})"

            if is_sell_triggered:
                if is_soxl:
                    sell_reason += f" | 분기: {soxl_live.BRANCH}"
                print(f"   ➔ {sell_reason}")

                if not dry_run:
                    # 익절 대기 상태가 아닌 손절에서는 위에서 거래소 코드를 조회하지 않으므로 여기서 확정
                    exchange_code = get_exchange_code(client, ticker)
                    sell_target_price = format_us_price(now_price * 0.99)
                    res = _submit_sell(client, ticker, qty, sell_target_price, exchange_code, "키움 실계좌 매도 접수")
                    return_code = res.get("return_code", -1)

                    if str(return_code) == "0":
                        clear_position_exit_state(position_key)
                        record_ticker_sell(ticker)
                        exit_name = {"STOP_LOSS": "손절", "TAKE_PROFIT": "익절", "MAX_TAKE_PROFIT": "최대익절"}[exit_rule]
                        _log_completed_trade(
                            ticker,
                            buy_price,
                            now_price,
                            qty,
                            soxl_live.label(exit_name) if is_soxl else exit_name,
                            net_profit_pct=profit_rate,
                        )
                        if exit_rule == "STOP_LOSS":
                            # 점검 간격별 비교용: 손절 기준을 얼마나 넘어서 팔았는지
                            print(
                                f"   📐 [손절 초과폭] {ticker} 수익률 {profit_rate:+.2f}% / 기준 {stop_basis:+.2f}% / "
                                f"초과 {stop_basis - profit_rate:.2f}%p / 점검 {HOLDING_CHECK_SECONDS}초"
                            )
                            breaker = record_stop_loss(
                                position_key=f"scheduler:{ticker}:{buy_price:.4f}:{qty}",
                                estimated_loss=max(0.0, (buy_price - now_price) * qty),
                                starting_balance=INITIAL_BALANCE or usd_available,
                            )
                            if breaker["newly_blocked"]:
                                send_discord_message(
                                    f"🛑 [일일 서킷브레이커 발동] 신규 매수 중단: {breaker['reason']}"
                                )
                        send_discord_message(
                            f"✅ **[매도 주문 접수 성공]** {sell_reason}"
                        )
                    time.sleep(2)
    else:
        print("ℹ️ 현재 키움 계좌에 보유 중인 주식이 없습니다.")
        
        

    # 2단계: 급등 전 바닥 선취매 스캔 (보유 점검은 30초마다, 스캔·신규 매수는 약 60초마다)
    if LAST_SCAN_AT is not None and time.monotonic() - LAST_SCAN_AT < SCAN_INTERVAL_SECONDS:
        return
    LAST_SCAN_AT = time.monotonic()
    if value_hold.is_enabled():
        value_hold.refresh_screen_async()  # 하루 한 번 우량·가치 고르기 (뒤에서 돌아 보유 점검을 막지 않음)

    # 추세 스위치(VALUE_TREND_GUARD=on): 판정과 파는 쪽은 서킷브레이커와 무관하게 (사는 쪽은 아래에서 서킷브레이커를 지킴)
    trend = None
    if trend_guard.is_enabled() and pending_ok:
        trend = _trend_guard_sells(client, value_positions, park_position, pending, pending_sells, dry_run)

    breaker = get_circuit_breaker_status(usd_available)
    if breaker["newly_blocked"]:
        send_discord_message(
            f"🛑 [일일 서킷브레이커 발동] 신규 매수 중단: {breaker['reason']}"
        )
    if breaker["blocked"]:
        print(f"🛑 [일일 서킷브레이커] 신규 매수 차단: {breaker['reason']}")
        return

    if not pending_ok:
        print("⏸️ [대기 주문 확인 불가] 이번 사이클 신규 매수를 쉽니다.")
        return

    # 대기 매수도 보유로 계산: 보유 한도, 인버스 한 종목, 업종 중복, 쓸 수 있는 현금에 반영
    pending_buys = pending_orders.buy_tickers(pending)
    if pending_buys:
        reserved = pending_orders.reserved_cash(pending)
        # 키움 주문가능금액(외화)에는 대기 매수 금액이 이미 빠져 있어 다시 빼지 않는다
        # (11/09 WULF: 주문 전 $109.63 → 주문 뒤 $48.18, 대기 $61.15를 또 빼서 $0이 됐음)
        print(
            f"⏳ [대기 매수] {', '.join(pending_buys)} (대기 ${reserved:.2f}, "
            f"주문가능 ${usd_available:.2f}는 키움이 이미 차감한 값)"
        )
        held_tickers.extend(t for t in pending_buys if t not in held_tickers)
        soxl_committed += pending_orders.reserved_cash([o for o in pending if o.get("ticker") in soxl_live.TICKERS])

    # 개장 직후 N분은 변동성·호가 차이가 크고 거래량 배수가 부풀어 신규 매수(인버스 포함)를 하지 않는다.
    # 손절·익절·청산은 위 1단계에서 이미 처리돼 영향 없음
    minutes_open = minutes_since_open()
    if minutes_open is not None and minutes_open < PARAMS["open_entry_delay_min"]:
        print(f"⏳ [개장 직후] 신규 매수 대기: 개장 {minutes_open:.0f}분 경과 < {PARAMS['open_entry_delay_min']}분")
        return

    MAX_HOLDINGS = PARAMS["max_holdings"]

    # SOXL·SOXS 단타 (SOXL_LIVE=on일 때만). 하락장·장세 필터보다 먼저 본다 (SOXS가 하락 쪽 진입)
    soxl_bought = _try_soxl_entry(client, held_tickers, usd_available, dry_run)
    if soxl_bought:
        held_tickers.append(soxl_bought[0])
        usd_available -= soxl_bought[1]
        soxl_committed += soxl_bought[1]

    # 일반 매매는 SOXL 예약을 뺀 돈으로만 (SOXL_LIVE=off면 예약 0이라 예전과 같음)
    #  · 기준 금액: 당일 시작 평가액 - 예약 → 한 종목 예산은 그 1/2
    #  · 쓸 수 있는 현금: 주문가능 외화 - (예약 중 SOXL·SOXS에 아직 안 들어간 나머지)
    soxl_reserve = soxl_live.reserve_usd()
    regular_equity = max(0.0, (INITIAL_BALANCE or usd_available) - soxl_reserve)
    regular_cash = max(0.0, usd_available - soxl_live.cash_hold(soxl_committed))
    # SOXL·SOXS는 전용 칸, 추세 스위치 국채 ETF는 현금 보관이라 세지 않음
    regular_held = [t for t in held_tickers if not soxl_live.manages(t) and not trend_guard.is_park(t)]
    if soxl_reserve:
        print(
            f"💵 [SOXL 예약 ${soxl_reserve:.0f}] 일반 매매 기준 금액 ${regular_equity:.2f}, 쓸 수 있는 현금 ${regular_cash:.2f} "
            f"(SOXL·SOXS에 들어간 돈 ${soxl_committed:.2f})"
        )

    if value_hold.is_enabled():
        # 급등주 단타·하락장 인버스·QQQ 장세 필터 대신 우량·가치 보유 매수만 (사용자 결정 2026-11-19)
        if trend_guard.is_enabled():
            _trend_guard_buys(client, trend, held_tickers, regular_held, regular_equity, regular_cash, MAX_HOLDINGS, pending, dry_run)
            return
        _try_value_entry(client, held_tickers, regular_held, regular_equity, regular_cash, MAX_HOLDINGS, dry_run)
        return

    # 하락장 대응: 하락 추세 + 악재 확인 시 일반 매수 대신 1배 인버스 ETF 진입 (bear_mode.py)
    if bear_mode.is_enabled():
        is_bear, bear_reason = bear_mode.detect_bear_market(client)
        if is_bear:
            print(f"🐻 [하락장 감지] {bear_reason}")
            try_inverse_entry(client, held_tickers, regular_held, regular_equity, regular_cash, MAX_HOLDINGS, bear_reason, dry_run)
            return

    market_ok, market_reason = market_trend_allows_entries(client)
    if not market_ok:
        print(f"📉 [시장 장세 필터] 신규 매수 차단: {market_reason}")
        return

    if len(regular_held) >= MAX_HOLDINGS:
        print(
            f"\n🔒 [보유 슬롯 만석] 현재 {len(regular_held)}/{MAX_HOLDINGS} 종목 보유 중으로 신규 매수를 대기합니다."
        )
        return

    # [안전장치 2] 1종목 몰빵 방지: 진입 단가 $50 이하, 한 종목 매수 금액은 당일 시작 평가액의 1/2 이하
    position_budget = position_budget_usd(regular_equity, regular_cash)
    max_entry_price = min(position_budget, 50.0)

    target_stocks = get_pre_breakout_stocks(
        client, max_price=max_entry_price, limit=12
    )
    print(
        f"\n🎯 [키움 수급 후보군 ({len(target_stocks)}개, 상한선: ${max_entry_price:.2f})]: "
        f"{', '.join(item['ticker'] for item in target_stocks)}"
    )

    signals_summary = []

    for candidate in target_stocks:
        ticker = candidate["ticker"]
        exchange_code = candidate["exchange"]
        if ticker in held_tickers:
            continue
        if soxl_live.manages(ticker):
            continue  # SOXL·SOXS는 단타 전용 규칙(_try_soxl_entry)으로만 산다
        if has_ticker_activity_today(ticker):
            print(f"⏸️ [당일 재진입 차단] {ticker}: 오늘 이미 주문했습니다.")
            continue

        analysis = get_bottom_reversal_signal(client, ticker, exchange_code)
        if not analysis:
            continue

        sig = analysis["signal"]
        price = analysis["cur_price"]
        rsi_val = analysis["rsi"]
        vol_surge = analysis["vol_surge"]
        disparity = analysis["disparity"]
        k_val = analysis.get("slow_k", 0.0)
        d_val = analysis.get("slow_d", 0.0)
        obv_txt = "유입" if analysis.get("obv_bullish") else "이탈"
        branch = analysis.get("entry_branch") or "-"
        relaxed = analysis.get("relaxed_passed")
        relaxed_txt = f" | 완화 {relaxed}/4" if relaxed is not None else ""
        gain_txt = _day_gain_text(candidate, price)

        print(
            f"📊 [{ticker:4s}] 현재가: ${price:6.2f} | 거래량: {vol_surge:4.1f}배 | 이격도: {disparity:5.1f}% | RSI: {rsi_val:4.1f} | Stoch: {k_val:.1f}/{d_val:.1f} | OBV: {obv_txt} | 판정: {sig} | 분기: {branch}{relaxed_txt}"
        )

        if sig == "BUY":
            # 매수 허용 거래소: NASDAQ·NYSE 주식 (AMEX(NA)는 SOXL만). kiwoom_client.order_us_stock과 같은 기준
            is_soxl_amex = ticker == "SOXL" and exchange_code == "NA"
            if exchange_code not in BUY_EXCHANGES and not is_soxl_amex:
                print(
                    f"   ⏭️ [거래소 제한] {ticker} 매수 차단 (거래소: {exchange_code})"
                )
                continue

            if not dry_run:
                buy_target_price = format_us_price(price)
                try:
                    numeric_price = float(buy_target_price)
                except (TypeError, ValueError):
                    numeric_price = 0.0

                if numeric_price <= 0:
                    print(
                        f"❌ [주문 차단] {ticker} 매수 단가 오류! (값: {buy_target_price}). 0원 주문을 방지하기 위해 주문을 스킵합니다."
                    )
                    continue

                buy_qty = max_position_qty(
                    numeric_price,
                    regular_equity,
                    regular_cash,
                    PARAMS["max_buy_qty"],
                )
                if buy_qty <= 0:
                    print(
                        f"   ⚠️ [주문 스킵] {ticker} 단가(${numeric_price:.2f})가 한 종목 예산"
                        f"(${position_budget_usd(regular_equity, regular_cash):.2f})보다 큽니다."
                    )
                    continue
                if buy_qty * numeric_price < PARAMS["min_order_usd"]:
                    # 소액 주문은 이익 금액이 작아도 보유 슬롯을 하나 차지하고 수수료를 낸다
                    print(
                        f"   ⚠️ [주문 스킵] {ticker} {buy_qty}주 ${buy_qty * numeric_price:.2f} < 최소 주문 ${PARAMS['min_order_usd']}"
                    )
                    continue

                # 같은 업종(예: 금광주 여러 개)에 계좌가 몰리지 않게 보유·오늘 매수 종목과 업종 중복 검사
                same = sector_guard.find_same_industry(ticker, set(held_tickers) | set(TODAY_BOUGHT))
                if same:
                    print(f"   🧭 [업종 중복] {ticker} 매수 안 함: {same[0]}와 같은 업종({same[1]})")
                    continue

                if not reserve_ticker_buy(ticker):
                    print(f"   ⏸️ [당일 재진입 차단] {ticker}: 다른 엔진에서 이미 주문했습니다.")
                    continue

                res = client.order_us_stock(
                    ticker=ticker,
                    order_type="BUY",
                    qty=buy_qty,
                    price=numeric_price,
                    exchange=exchange_code,
                )
                return_code = res.get("return_code", -1)
                return_msg = res.get("return_msg", "응답 없음")
                print(
                    f"  ➔ 키움 실계좌 매수 접수 응답 ({exchange_code}): [{return_code}] {return_msg} | 분기: {branch} | {gain_txt}"
                )
                if str(return_code) == "0":
                    finish_ticker_buy(ticker, accepted=True)
                    TODAY_BOUGHT.append(ticker)
                    usd_available -= numeric_price * buy_qty
                    regular_cash -= numeric_price * buy_qty
                    branch_label = {"strict": "기본 조건", "aggressive": "공격 모드 완화"}.get(branch, branch)
                    send_discord_message(
                        f"✅ **[매수 주문 접수 성공]** {ticker} {buy_qty}주\n"
                        f"- 주문단가: ${numeric_price:.2f}\n"
                        f"- 진입 분기: {branch_label} ({branch})\n"
                        f"- {gain_txt}\n"
                        f"- 진입 지표: RSI {rsi_val:.1f} | 거래량 {vol_surge:.1f}배 | 20이평 밀착 ({disparity:.1f}%) | Stoch({k_val:.1f}>{d_val:.1f}) | OBV {obv_txt}"
                    )
                else:
                    finish_ticker_buy(ticker, accepted=False)
                time.sleep(2)


def _day_gain_text(candidate: dict, signal_price: float) -> str:
    """매수 로그용 당일 상승률: 순위 조회 시점 값(후보 필터 기준)과 신호 시점 현재가로 환산한 값"""
    try:
        rank_pct = float(candidate.get("change_pct"))
    except (TypeError, ValueError):
        return "당일 상승률: 알 수 없음"
    text = f"당일 상승률 {rank_pct:+.2f}% (순위 조회 시점)"
    try:
        rank_price = float(candidate.get("price") or 0)
        if rank_price > 0 and signal_price > 0 and rank_pct > -100:
            prev_close = rank_price / (1 + rank_pct / 100)
            text += f" / 신호 시점 약 {(signal_price / prev_close - 1) * 100:+.2f}%"
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return text


def minutes_since_open() -> float | None:
    """오늘 정규장 개장 후 지난 분. 휴장일이면 None"""
    now = now_ny()
    bounds = session_bounds(now.date())
    if not bounds:
        return None
    return (now - bounds[0]).total_seconds() / 60


def _try_soxl_entry(client, held_tickers, usd_available, dry_run) -> tuple[str, float] | None:
    """SOXL·SOXS 단타 진입 (soxl_live). 주문이 접수되면 (종목, 주문 금액), 아니면 None

    어떤 오류가 나도 예외를 밖으로 내지 않는다 (일반 매수 탐색은 계속).
    """
    if not soxl_live.is_enabled():
        return None
    try:
        halted = soxl_live.halted_today()
        if halted:
            return None  # 오늘 키움이 매수를 거부해 SOXL·SOXS 진입을 멈춤 (거부 때 한 번 로그·알림)
        if any(t in held_tickers for t in soxl_live.TICKERS):
            return None  # 한 번에 하나만 (대기 매수 포함)
        done_today = [t for t in soxl_live.TICKERS if has_ticker_activity_today(t)]
        if len(done_today) >= soxl_live.MAX_ENTRIES_PER_DAY:
            return None
        signal = soxl_live.check_signal()
        if not signal:
            return None
        ticker = signal["ticker"]
        print(f"📈 [SOXL 단타 신호] {ticker}: {signal['reason']} | 분기: {soxl_live.BRANCH}")
        # 전용 칸: 일반 종목이 보유 칸을 다 채워도 들어간다 (사용자 결정 2026-11-16)
        if ticker in done_today:
            print(f"   ⏸️ [SOXL 단타] 오늘 이미 {ticker}를 주문해 다시 사지 않음 (종목별 하루 1번)")
            return None
        price = soxl_live.quote_price(client, ticker)
        if price <= 0:
            print(f"   ⚠️ [SOXL 단타] {ticker} 현재가를 확인하지 못해 진입 안 함")
            return None
        limit_price = format_us_price(price * soxl_live.BUY_LIMIT_PREMIUM)
        cost = limit_price * soxl_live.QTY
        reserve = soxl_live.reserve_usd()
        if cost > reserve:
            print(f"   ⏸️ [SOXL 단타] {ticker} {soxl_live.QTY}주 ${cost:.2f} > SOXL 예약 ${reserve:.2f}, 진입 안 함")
            return None
        if cost > usd_available:
            print(f"   ⏸️ [SOXL 단타] 주문가능 외화 ${usd_available:.2f} < ${cost:.2f}, 진입 안 함")
            return None
        if dry_run:
            print(f"   🧪 [SOXL 단타] (가상) {ticker} {soxl_live.QTY}주 @ ${limit_price:.2f}")
            return None
        if not reserve_ticker_buy(ticker):
            print(f"   ⏸️ [당일 재진입 차단] {ticker}: 이미 주문했습니다.")
            return None
        res = client.order_us_stock(
            ticker=ticker, order_type="BUY", qty=soxl_live.QTY, price=limit_price, exchange=soxl_live.EXCHANGE
        ) or {}
        return_code = res.get("return_code", -1)
        print(
            f"  ➔ 키움 실계좌 매수 접수 응답 ({soxl_live.EXCHANGE}): [{return_code}] {res.get('return_msg', '응답 없음')} "
            f"| 분기: {soxl_live.BRANCH}"
        )
        if str(return_code) != "0":
            finish_ticker_buy(ticker, accepted=False)
            reason = f"[{return_code}] {res.get('return_msg', '응답 없음')}"
            soxl_live.halt_today(reason)
            print(f"   ⏸️ [SOXL 단타] 키움 매수 거부 → 오늘 SOXL·SOXS 진입 멈춤: {reason}")
            send_discord_message(f"⏸️ **[SOXL 단타 오늘 멈춤]** {ticker} 매수 거부: {reason}\n- 내일 장에 다시 시도해요")
            return None
        finish_ticker_buy(ticker, accepted=True)
        TODAY_BOUGHT.append(ticker)
        send_discord_message(
            f"📈 **[SOXL 단타 매수 접수]** {ticker} {soxl_live.QTY}주 @ ${limit_price:.2f}\n"
            f"- 진입 분기: SOXL·SOXS 단타 ({soxl_live.BRANCH})\n"
            f"- 신호: {signal['reason']}\n"
            f"- 손절 수익률 {soxl_live.STOP_LOSS_PCT}% / 익절 +{soxl_live.TAKE_PROFIT_PCT}% / 마감 10분 전 정리"
        )
        return ticker, cost
    except Exception as e:
        print(f"⚠️ [SOXL 단타] 진입 처리 오류: {type(e).__name__}: {e} (일반 매수는 계속)")
        return None


VALUE_QUOTES_PER_SCAN = 6  # 한 스캔에서 키움 현재가를 볼 우량·가치 후보 수 (점수 높은 순)


GUARD_SELL_LOGGED: set = set()  # (뉴욕 날짜, 종목): 다시 낸 매도는 기록·알림을 또 남기지 않음


def _trend_guard_sells(client, value_positions, park_position, pending, pending_sells, dry_run) -> dict | None:
    """추세 스위치 판정(하루 한 번) + 파는 쪽: 꺼짐이면 우량·가치 모두, 켜짐인데 칸이 비면 국채 ETF.
    안 팔리면 대기 매도가 stale_sell_reprice_sec 뒤 취소되고 다음 스캔에 남은 수량으로 다시 낸다 (부분 체결·거부도 같음).
    손절이 아니라 손절 횟수·서킷브레이커 손실 기록에는 넣지 않는다"""
    now = now_ny()
    try:
        t = trend_guard.evaluate(now)
    except Exception as e:
        print(f"⚠️ [추세 스위치] 판정 오류: {type(e).__name__}: {e} (이번 스캔은 건너뜀)")
        return None
    if t.get("changed") and not t.get("announced"):
        if send_discord_message(trend_guard.change_message(t)):
            trend_guard.mark_announced()
    if not trend_guard.in_order_window(now):
        return t
    park_qty = park_position[0] if park_position else 0
    p = trend_guard.plan(t["risk_on"], list(value_positions), park_qty, PARAMS["max_holdings"], pending_orders.buy_tickers(pending))
    targets = [(tk, value_positions[tk]) for tk in p["sell"]]
    if p["sell_park"]:
        targets.append((trend_guard.PARK_TICKER, park_position))
    today = now.date().isoformat()
    for ticker, (qty, now_price, buy_price, profit_rate) in targets:
        if ticker in pending_sells or qty <= 0 or now_price <= 0:
            continue
        price = format_us_price(now_price * trend_guard.SELL_DISCOUNT)
        is_park = ticker == trend_guard.PARK_TICKER
        why = "칸이 비어 국채를 팔고 우량·가치 살 돈 마련" if is_park else "시장 추세 꺼짐, 우량·가치 모두 정리"
        print(f"🏛️ [추세 스위치 매도] {ticker} {qty}주 @ ${price:.2f} ({profit_rate:+.2f}%) | {why} | 분기: {value_hold.BRANCH}")
        if dry_run:
            continue
        res = _submit_sell(client, ticker, qty, price, get_exchange_code(client, ticker), "추세 스위치 매도 접수")
        if str(res.get("return_code", -1)) != "0":
            continue
        record_ticker_sell(ticker)
        if (today, ticker) in GUARD_SELL_LOGGED:
            continue  # 다시 낸 주문(안 팔린 나머지)
        GUARD_SELL_LOGGED.add((today, ticker))
        _log_completed_trade(ticker, buy_price, now_price, qty, "국채 정리(value)" if is_park else "추세 정리(value)",
                             net_profit_pct=profit_rate)
        if is_park:
            send_discord_message(f"🏛️ **[국채 ETF 매도 접수]** {ticker} {qty}주 @ ${price:.2f}\n- 빈 칸에 우량·가치 종목을 다시 사려고 국채를 팔아요")
        else:
            send_discord_message(
                f"📉 **[추세 정리 매도 접수]** {ticker} {qty}주 @ ${price:.2f} (매입가 대비 {profit_rate:+.2f}%)\n"
                f"- 미국 시장이 200일 평균보다 2% 넘게 내려가 우량·가치 종목을 모두 팔아요. 다 팔리면 단기 국채로 옮겨요"
            )
    return {**t, "plan": p}


def _trend_guard_buys(client, trend, held_tickers, regular_held, equity, cash, max_holdings, pending, dry_run) -> None:
    """추세 스위치가 켜져 있을 때 사는 쪽 (서킷브레이커 통과 뒤): 켜짐이면 우량·가치(한 종목 = 계좌 1/4),
    칸이 다 찼거나 꺼짐이면 남는 현금을 국채 ETF로"""
    if not trend or "plan" not in trend:
        return  # 판정 전이거나 주문 시간 밖
    p = trend["plan"]
    if p["buy_value"]:
        _try_value_entry(client, held_tickers, regular_held, equity, cash, max_holdings, dry_run,
                         slot_fraction=trend_guard.SLOT_FRACTION)
    elif p["park"]:
        _try_park_buy(client, held_tickers, cash, dry_run)


def _try_park_buy(client, held_tickers, cash, dry_run) -> None:
    ticker = trend_guard.PARK_TICKER
    if ticker in TODAY_BOUGHT or has_ticker_activity_today(ticker):
        return  # 하루 한 번 (오늘 판 국채를 다시 사지 않음)
    exchange = get_exchange_code(client, ticker)
    if exchange not in BUY_EXCHANGES:
        print(f"⏳ [국채 보관] {ticker} 키움 거래소 확인 전 ({exchange})")
        return
    try:
        data = client.get_us_stock_quote(ticker, exchange) or {}
        price = abs(float(str(data.get("cur_prc", "0")).replace(",", "").replace("+", "") or 0))
    except (TypeError, ValueError, AttributeError):
        price = 0.0
    if price <= 0:
        return
    limit_price = format_us_price(price * trend_guard.PARK_BUY_PREMIUM)
    qty = int(cash / limit_price)
    if qty <= 0 or qty * limit_price < PARAMS["min_order_usd"]:
        print(f"🏛️ [국채 보관] 남는 현금 ${cash:.2f}로 {ticker}(${limit_price:.2f}) 살 수 없음, 현금으로 둠")
        return
    print(f"🏛️ [국채 보관 매수 후보] {ticker} {qty}주 @ ${limit_price:.2f} (남는 현금 ${cash:.2f}) | 분기: {value_hold.BRANCH}")
    if dry_run or not reserve_ticker_buy(ticker):
        return
    res = client.order_us_stock(ticker=ticker, order_type="BUY", qty=qty, price=limit_price, exchange=exchange) or {}
    return_code = res.get("return_code", -1)
    print(f"  ➔ 키움 실계좌 매수 접수 응답 ({exchange}): [{return_code}] {res.get('return_msg', '응답 없음')} | 분기: {value_hold.BRANCH}")
    if str(return_code) != "0":
        finish_ticker_buy(ticker, accepted=False)
        return
    finish_ticker_buy(ticker, accepted=True)
    TODAY_BOUGHT.append(ticker)
    send_discord_message(
        f"🏛️ **[국채 보관 매수 접수]** {ticker} {qty}주 @ ${limit_price:.2f}\n"
        f"- 쓰지 않는 현금을 단기 미국 국채 ETF에 둬요 (가격이 거의 안 움직여요). 필요할 때 팔아 우량·가치 종목을 사요"
    )


def _try_value_entry(client, held_tickers, regular_held, equity, cash, max_holdings, dry_run, slot_fraction=None) -> str | None:
    """우량·가치 보유 매수: 하루 1종목, 점수 높은 순으로 20일 평균 이하로 눌린 종목. 산 종목을 돌려준다.
    slot_fraction: 추세 스위치가 켜져 있으면 한 종목 예산 = 계좌 × 이 비율 (없으면 예전 그대로)"""
    now = now_ny()
    if not value_hold.in_entry_window(now):
        return None
    state = value_hold.load_state()
    if len(value_hold.buys_today(state, now)) >= value_hold.MAX_BUYS_PER_DAY:
        return None
    if len(regular_held) >= max_holdings:
        print(f"🔒 [우량·가치] 보유 칸 만석 ({len(regular_held)}/{max_holdings}), 신규 매수 안 함")
        return None
    screen = value_hold.load_screen()
    if screen.get("date") != now.date().isoformat():
        print("⏳ [우량·가치] 오늘 고르기 결과를 기다리는 중")
        return None
    budget = position_budget_usd(equity, cash)
    if slot_fraction:
        budget = min(budget, equity * slot_fraction)
    quoted = 0
    for cand in screen.get("candidates", []):
        ticker = cand["ticker"]
        if ticker in held_tickers or ticker in TODAY_BOUGHT or has_ticker_activity_today(ticker):
            continue
        if not cand.get("sma") or cand.get("price", 0) > budget:
            continue  # 1주도 못 사는 비싼 종목 (고르기 때 가격 기준)
        if quoted >= VALUE_QUOTES_PER_SCAN:
            break
        same = sector_guard.find_same_industry(ticker, set(regular_held) | set(TODAY_BOUGHT))
        if same:
            continue
        exchange = get_exchange_code(client, ticker)
        if exchange not in BUY_EXCHANGES:
            continue
        quoted += 1
        try:
            data = client.get_us_stock_quote(ticker, exchange) or {}
            price = abs(float(str(data.get("cur_prc", "0")).replace(",", "").replace("+", "") or 0))
        except (TypeError, ValueError, AttributeError):
            price = 0.0
        if price <= 0:
            continue
        if price > cand["sma"]:
            continue  # 20일 평균보다 비싸면 눌릴 때까지 기다림
        limit_price = format_us_price(price * value_hold.BUY_LIMIT_PREMIUM)
        qty = max_position_qty(limit_price, equity, cash, PARAMS["max_buy_qty"])
        if slot_fraction:
            qty = min(qty, int(budget / limit_price))
        if qty <= 0 or qty * limit_price < PARAMS["min_order_usd"]:
            continue
        reason = (
            f"우량·가치 점수 {cand.get('rank', '?')}위 | PER {cand['trailing_pe']} (선행 {cand['forward_pe']}) | ROE {cand['roe'] * 100:.0f}% | "
            f"영업이익률 {cand['operating_margin'] * 100:.0f}% | 부채비율 {cand['debt_to_equity']:.0f}% | "
            f"현재가 ${price:.2f} ≤ 20일 평균 ${cand['sma']:.2f}"
        )
        print(f"🏦 [우량·가치 매수 후보] {ticker} {qty}주 @ ${limit_price:.2f} | {reason} | 분기: {value_hold.BRANCH}")
        if dry_run:
            return None
        if not reserve_ticker_buy(ticker):
            continue
        res = client.order_us_stock(ticker=ticker, order_type="BUY", qty=qty, price=limit_price, exchange=exchange) or {}
        return_code = res.get("return_code", -1)
        print(f"  ➔ 키움 실계좌 매수 접수 응답 ({exchange}): [{return_code}] {res.get('return_msg', '응답 없음')} | 분기: {value_hold.BRANCH}")
        if str(return_code) != "0":
            finish_ticker_buy(ticker, accepted=False)
            return None  # 거부면 이번 스캔은 그만 (다음 스캔에 다른 종목)
        finish_ticker_buy(ticker, accepted=True)
        TODAY_BOUGHT.append(ticker)
        value_hold.record_buy(ticker, qty, limit_price, now)
        send_discord_message(
            f"🏦 **[우량·가치 매수 접수]** {ticker} {qty}주 @ ${limit_price:.2f} ({cand.get('name', '')})\n"
            f"- 진입 분기: 우량·가치 보유 ({value_hold.BRANCH})\n"
            f"- 근거: {reason}\n"
            f"- 익절·손절 없이 들고 가요. -10%·-20%·-30%와 기준에서 빠질 때 알려 드려요"
        )
        return ticker
    return None


def try_inverse_entry(client, held_tickers, regular_held, equity, usd_available, max_holdings, bear_reason, dry_run):
    """하락장에서 1배 인버스 ETF를 한 종목만 매수 (악재 확인·상승 탄력·종목당 예산 적용)"""
    inverse_tickers = {t for t, _ in bear_mode.INVERSE_ETFS}
    if inverse_tickers & set(held_tickers):
        print("   🐻 [하락장 대응] 이미 인버스 ETF 보유 중, 추가 매수 안 함")
        return
    if len(regular_held) >= max_holdings:
        print(f"   🐻 [하락장 대응] 보유 슬롯 만석 ({len(regular_held)}/{max_holdings})")
        return

    news_bad, news_reason = bear_mode.confirm_bad_news()
    if not news_bad:
        print(f"   🐻 [하락장 대응] 악재 미확인으로 진입 보류: {news_reason}")
        return

    pick = bear_mode.pick_inverse_etf(
        client, exclude={t for t in inverse_tickers if has_ticker_activity_today(t)}
    )
    if not pick:
        return
    ticker, exchange_code = pick["ticker"], pick["exchange"]
    numeric_price = format_us_price(pick["price"])
    budget = position_budget_usd(equity, usd_available)
    buy_qty = max_position_qty(numeric_price, equity, usd_available, PARAMS["max_buy_qty"])
    print(f"   🐻 [하락장 대응] {ticker} ${numeric_price:.2f} x {buy_qty}주 (한 종목 예산 ${budget:.2f}) | 분기: inverse")
    if buy_qty * numeric_price < PARAMS["min_order_usd"]:
        print(f"   🐻 [하락장 대응] 주문 금액 ${buy_qty * numeric_price:.2f} < 최소 주문 ${PARAMS['min_order_usd']}, 진입 안 함")
        return
    if dry_run or buy_qty <= 0:
        return
    if not reserve_ticker_buy(ticker):
        print(f"   ⏸️ [당일 재진입 차단] {ticker}: 이미 주문했습니다.")
        return

    res = client.order_us_stock(
        ticker=ticker, order_type="BUY", qty=buy_qty, price=numeric_price, exchange=exchange_code
    )
    return_code = res.get("return_code", -1)
    print(
        f"  ➔ 키움 실계좌 매수 접수 응답 ({exchange_code}): [{return_code}] {res.get('return_msg', '응답 없음')} | 분기: inverse"
    )
    if str(return_code) == "0":
        finish_ticker_buy(ticker, accepted=True)
        TODAY_BOUGHT.append(ticker)
        send_discord_message(
            f"🐻 **[하락장 인버스 매수 접수]** {ticker} {buy_qty}주 @ ${numeric_price:.2f}\n"
            f"- 진입 분기: 하락장 1배 인버스 (inverse)\n"
            f"- 하락장 근거: {bear_reason}\n"
            f"- 악재 확인: {news_reason}\n"
            f"- 손절·익절은 일반 매수와 같은 기준으로 관리돼요"
        )
    else:
        finish_ticker_buy(ticker, accepted=False)


def is_market_closing_time() -> bool:
    """미국 정규장 마감 10분 전인지 확인 (평일 15:50~16:00, 조기폐장일 12:50~13:00)"""
    try:
        return market_phase() == "closing"
    except Exception as e:
        print(f"⚠️ 시간 계산 오류: {e}")
        return False


def _momentum_continues(client, ticker: str) -> bool:
    exchange_code = get_exchange_code(client, ticker)
    analysis = get_bottom_reversal_signal(client, ticker, exchange_code)
    return bool(analysis and analysis.get("momentum_continues", False))


def liquidate_all_positions(client, held_positions: list, pending_sells: set = frozenset()):
    """장마감 전 보유 종목 일괄 청산 (스마트 홀딩 조건 충족 종목은 오버나잇 유지, 대기 매도가 있으면 다시 내지 않음)"""
    global HOLD_NOTICE_DATE
    if not held_positions:
        return

    print("\n⏰ ========================================================")
    print("🚨 [장마감 10분 전] 스마트 홀딩 판정 후 나머지 종목을 일괄 청산합니다.")
    print("============================================================")

    positions = []
    for item in held_positions:
        ticker = item.get("stk_cd") or item.get("symbol")
        try:
            profit_rate = float(str(item.get("pl_rt", "0")).replace(",", "").strip() or "0")
        except (TypeError, ValueError):
            profit_rate = 0.0
        if ticker and not soxl_live.manages(ticker):  # SOXL·SOXS 단타는 오버나잇 홀딩 없이 정리
            positions.append({"ticker": ticker, "profit_rate": profit_rate})

    try:
        hold_decisions = select_overnight_holds(
            positions, momentum_fn=lambda t: _momentum_continues(client, t)
        )
    except Exception as e:
        # 판정 오류 시 기존처럼 전량 청산
        print(f"⚠️ 스마트 홀딩 판정 오류, 전량 청산합니다: {e}")
        hold_decisions = {}

    trading_date = now_ny().date().isoformat()
    if hold_decisions and HOLD_NOTICE_DATE != trading_date:
        lines = [
            f"• **{t}** {d['profit_rate']:+.2f}% | {d['reason']} | 뉴스: {d['news']}"
            + (f" ({d['news_reason']})" if d["news_reason"] else "")
            + f" | 연속 {d['consecutive_days'] + 1}일째"
            for t, d in hold_decisions.items()
        ]
        send_discord_message("🌙 **[오버나잇 홀딩]** 마감 청산 제외 종목\n" + "\n".join(lines))
        HOLD_NOTICE_DATE = trading_date

    accepted_orders = 0
    skipped_orders = 0

    for item in held_positions:
        ticker = item.get("stk_cd") or item.get("symbol")
        if ticker in hold_decisions:
            print(f"  🌙 [오버나잇 홀딩] {ticker}: {hold_decisions[ticker]['reason']}")
            continue
        if ticker in pending_sells:
            print(f"  ⏳ [매도 대기 중] {ticker}: 체결을 기다리며 청산 주문을 다시 내지 않음")
            continue
        qty = 0
        for key in ("poss_qty", "rmnd_qty", "qty"):
            try:
                qty = int(float(str(item.get(key, "0")).replace(",", "").strip() or "0"))
            except (TypeError, ValueError):
                continue
            if qty > 0:
                break

        curr_price = 0.0
        for key in ("now_pric", "cur_prc", "now_price", "cur_price"):
            try:
                curr_price = float(str(item.get(key, "0")).replace(",", "").strip() or "0")
            except (TypeError, ValueError):
                continue
            if curr_price > 0:
                break

        if qty <= 0:
            skipped_orders += 1
            print(f"⚠️ [마감 청산 건너뜀] {ticker}: 보유 수량 필드를 확인할 수 없습니다.")
            continue
        if curr_price <= 0:
            skipped_orders += 1
            print(f"⚠️ [마감 청산 건너뜀] {ticker}: 현재가 필드를 확인할 수 없습니다.")
            continue

        exchange_code = get_exchange_code(client, ticker)
        # 즉시 체결을 위해 현재가보다 살짝 아래(-1%)로 던져 잔량 없이 털어냄
        sell_target_price = format_us_price(curr_price * 0.99)

        print(f"  ➔ [마감 일괄 청산] {ticker} {qty}주 매도 발송 중...")
        res = _submit_sell(client, ticker, qty, sell_target_price, exchange_code, "마감 청산")
        code = res.get("return_code", -1)
        if str(code) == "0":
            accepted_orders += 1
            record_ticker_sell(ticker)
            try:
                buy_price = float(str(item.get("frgn_stk_book_uv", "0")).replace(",", "").strip() or "0")
            except (TypeError, ValueError):
                buy_price = 0.0
            try:
                net_pct = float(str(item.get("pl_rt", "")).replace(",", "").strip())
            except (TypeError, ValueError):
                net_pct = None
            # 현재가가 아니라 실제로 낸 주문가로 기록 (실제 체결가는 장마감 결산 때 키움 실현손익 ust21630으로 덮어씀)
            close_reason = soxl_live.label("장마감청산") if soxl_live.manages(ticker) else "장마감청산"
            _log_completed_trade(ticker, buy_price, float(sell_target_price), qty, close_reason, net_profit_pct=net_pct)
        else:
            skipped_orders += 1
        time.sleep(1)

    print(
        f"📋 [마감 청산 결과] 주문 접수 {accepted_orders}건, 실패/건너뜀 {skipped_orders}건 "
        "(실제 체결은 계좌 잔고에서 확인 필요)"
    )

def main():
    print("🚀 [Quant Sentinel] 바닥 반등 선취매 자동매매 상시 스케줄러 가동")
    client = KiwoomClient()
    dry_run = False  # 실거래 집행 모드

    was_open = None

    while True:
        is_open = market_phase() != "closed"

        if not is_open:
            next_open = next_market_open()
            if was_open is not False:
                kst_open = next_open.astimezone(pytz.timezone("Asia/Seoul"))
                message = (
                    f"💤 [장 종료/휴장] 다음 정규장 개장: 뉴욕 {next_open:%m-%d %H:%M} "
                    f"(한국 {kst_open:%m-%d %H:%M}). 그때까지 매매를 쉽니다."
                )
                print(message)
                if was_open:
                    send_discord_message(message)
            was_open = False
            # 장 마감 후 하루 1회: 매매 분석 → 조건 조정 → 증시 보고서 (재시작해도 중복 실행 안 함)
            try:
                daily_review.run_if_due(discord_sender=send_discord_message)
            except Exception as e:
                print(f"⚠️ 일일 분석 실행 오류: {e}")
            # 개장 직후에 깨어나도록 최대 5분 단위로 나눠 대기
            time.sleep(min(300, max(1, seconds_until_next_open())))
            continue

        if not was_open:
            send_discord_message(
                f"🔔 [정규장 개장] 자동매매 가동 시작 (모드: {'가상' if dry_run else '실거래'})"
            )
        was_open = True

        try:
            run_trading_cycle(client, dry_run=dry_run)
        except Exception as e:
            print(f"❌ 사이클 실행 중 에러 발생: {e}")

        print(f"⏳ 다음 점검 사이클까지 {HOLDING_CHECK_SECONDS}초 대기 중... (종료: Ctrl + C)")
        time.sleep(HOLDING_CHECK_SECONDS)


if __name__ == "__main__":
    main()