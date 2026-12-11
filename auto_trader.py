"""
auto_trader.py — 0단계(관찰) 전용 자동매매 "조립" 프로그램  [v5 — 진입 커밋]

역할
----
tools.py에 이미 만들어진 부품들을 **순서대로 연결만** 한다. 새 매매 로직은 없다.

    매수 파이프라인 (규칙 A / B):
        update_kill_switch_state(킬 스위치)  →  evaluate_buy_rule_A/B
        →  get_quote(가격)  →  size_buy_order(수량 환산)
        →  get_combined_auto_trade_stats_today + check_guardrails(가드레일)
        →  place_kis_order(dry_run=True, 주문서만)  →  dry-run 로그 기록

    매도 파이프라인 (규칙 SELL — 손절 -10% / 익절 +20%):
        update_kill_switch_state(킬 스위치)  →  evaluate_sell_rules
        →  get_kis_balance(보유 수량)  →  size_sell_order(전량)
        →  check_guardrails(거래일·시간·횟수 확인)
        →  place_kis_order(dry_run=True, 주문서만)  →  dry-run 로그 기록

안전장치 (코드로 강제 — 관행 아님)
----------------------------------------
1. 상수 세트는 모든 진입점의 _assert_phase_config()가 검사한다. 허용 조합은 정확히 세 가지 —
   · 0단계 세트: PHASE=0, MASTER_ENABLE=False, DRY_RUN=True,  APPROVAL_REQUIRED=True
   · 3단계 세트: PHASE=3, MASTER_ENABLE=True,  DRY_RUN=False, APPROVAL_REQUIRED=True
   · 4단계 세트: PHASE=4, MASTER_ENABLE=True,  DRY_RUN=False, APPROVAL_REQUIRED=False
   그 외 모든 조합은 즉시 예외로 중단. 세트는 .env의 STOCK_AGENT_PHASE(0/3/4)로
   고르며, 값이 없으면 3단계 세트(주문마다 y/n 승인)다 (2026-10-17 개정).
2. place_kis_order 호출은 정확히 두 곳 — 주문서 작성 _draft_order(dry_run=True 리터럴)와
   실주문 게이트 _execute_order(dry_run=DRY_RUN 전달). 이 파일 어디에도
   dry_run 인자에 False를 직접 쓴 리터럴은 없다 (grep으로 검증 가능).
3. 3단계 세트로 실행하려면 (a) .env의 PHASE3_CONFIRM이 확인 문구와 정확히 일치하고
   (b) 실행 시작 시 사람이 같은 확인 문구를 직접 타이핑해야 한다.
   불일치·비대화식(EOF)·빈 입력은 전부 즉시 종료(주문 0건).
   4단계 세트로 실행하려면 .env의 PHASE4_CONFIRM이 4단계 확인 문구와 정확히
   일치해야 한다 — 타이핑 관문은 .env 핀으로 대체(무인 실행 지원),
   경고 배너는 입력 요구 없이 로그로만 출력한다.
   0단계 세트에서는 이 검사들을 호출조차 하지 않는다.
4. 기록은 auto_trader_dryrun_log.json 에만 쓴다.
   실제 A/B 실험 장부(trade_log.json / log_trade)는 절대 건드리지 않는다.
   _assert_phase_config()가 두 경로가 같지 않은지도 검사한다.
5. 매도 기록의 rule_tag는 처음부터 정식 "SELL" 태그를 쓴다.
6. 승인 모드(작업 3-c): APPROVAL_REQUIRED = True — 주문서마다 사람이 y/n 승인.
   'y' 이외의 모든 입력(Enter·EOF 포함)은 거절 ("기본값은 거절").
   Phase 0에서는 승인해도 실주문이 나가지 않는다 (dry_run=True 고정).
   4단계 세트에서만 APPROVAL_REQUIRED = False — y/n 승인이 면제되며,
   킬 스위치·C-1 필터·자금 한도·일일 횟수 제한이 자동 안전장치로 남는다.

사용 예 (반드시 ./venv/bin/python 사용)
----------------------------------------
    # 매수 규칙 A를 국내장에서 dry-run (빠른 테스트: 유니버스 5종목만)
    ./venv/bin/python auto_trader.py --rule A --market KR --universe-limit 5

    # 매도 규칙 dry-run
    ./venv/bin/python auto_trader.py --rule SELL

    # 전부 실행 (A → B → SELL)
    ./venv/bin/python auto_trader.py --rule ALL --market KR

    # 장시간이 아닐 때 가드레일 통과 경로까지 관찰하고 싶으면 (테스트 전용 시각 주입):
    ./venv/bin/python auto_trader.py --rule A --market KR --universe-limit 5 \
        --test-now "2026-07-15T10:00"
    (--test-now 는 check_guardrails의 시각 판정에만 쓰이며 로그에 그대로 기록된다)
"""

from __future__ import annotations

import argparse
import json
import os
import math
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import tools
from tools import (
    check_guardrails,
    evaluate_buy_rule_A,
    evaluate_buy_rule_B,
    evaluate_sell_rules,
    get_auto_trade_positions,
    get_combined_auto_trade_stats_today,
    get_kis_balance,
    get_quote,
    log_trade,
    get_kis_fill_price,
    find_kis_order_after_unknown,
    place_kis_order,
    place_kis_order_us,
    update_kill_switch_state,
)

# ═══════════════════════════════════════════════
# 상수 세트 — 이 블록의 값을 바꾸는 코드를 작성하지 말 것
# 허용 조합은 정확히 세 가지 (_assert_phase_config가 강제):
#   0단계 세트: PHASE=0, MASTER_ENABLE=False, DRY_RUN=True,  APPROVAL_REQUIRED=True
#   3단계 세트: PHASE=3, MASTER_ENABLE=True,  DRY_RUN=False, APPROVAL_REQUIRED=True
#   4단계 세트: PHASE=4, MASTER_ENABLE=True,  DRY_RUN=False, APPROVAL_REQUIRED=False
#
# 2026-10-17 개정 (공개 배포 대비): 단계는 .env의 STOCK_AGENT_PHASE 한 줄로 고른다.
#   - 값이 없으면 3단계 세트 = 터미널(cmd)에서 주문마다 y/n 승인. 저장소를 받은 사람의 기본값.
#   - 0 / 3 / 4 이외의 값이면 어느 세트에도 맞지 않아 _assert_phase_config가 전체 중단.
#   - 나머지 세 값은 아래 _PHASE_SETS 표에서 세트 단위로만 정해진다 (개별 변경 경로 없음).
#   - 4단계(승인 면제·무인 실행)는 STOCK_AGENT_PHASE=4 와 PHASE4_CONFIRM 핀이 둘 다 있어야 한다.
# ═══════════════════════════════════════════════

_PHASE_SETS = {
    0: {"MASTER_ENABLE": False, "DRY_RUN": True,  "APPROVAL_REQUIRED": True},
    3: {"MASTER_ENABLE": True,  "DRY_RUN": False, "APPROVAL_REQUIRED": True},
    4: {"MASTER_ENABLE": True,  "DRY_RUN": False, "APPROVAL_REQUIRED": False},
}
_DEFAULT_PHASE = 3


def _read_phase_from_env():
    """.env의 STOCK_AGENT_PHASE를 읽는다. 없으면 3, 잘못된 값은 그대로 돌려줘 중단을 유도."""
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
    raw = os.environ.get("STOCK_AGENT_PHASE", "").strip()
    if raw == "":
        return _DEFAULT_PHASE
    if raw in ("0", "3", "4"):
        return int(raw)
    return raw   # 허용되지 않는 값 → 아래 세트 조회 실패 → _assert_phase_config가 중단


PHASE = _read_phase_from_env()
MASTER_ENABLE = _PHASE_SETS.get(PHASE, {}).get("MASTER_ENABLE")
DRY_RUN = _PHASE_SETS.get(PHASE, {}).get("DRY_RUN")
APPROVAL_REQUIRED = _PHASE_SETS.get(PHASE, {}).get("APPROVAL_REQUIRED")

_PHASE3_CONFIRM_PHRASE = "실주문 3단계를 승인합니다"   # .env PHASE3_CONFIRM · 시작 확인 입력 공용 문구
_PHASE4_CONFIRM_PHRASE = "승인 면제 4단계를 승인합니다"  # .env PHASE4_CONFIRM 전용 (4단계 세트에서만 검사)

_BASE_DIR = Path(__file__).resolve().parent
DRYRUN_LOG_PATH = str(_BASE_DIR / "auto_trader_dryrun_log.json")

# 2026-09-30 결정 3: 결과 미확인 주문 잠금 파일 — 있으면 다음 회차부터 매수 규칙 차단(매도는 계속).
# 해제는 사람이 KIS 앱 대조·장부 보정 후 이 파일을 logs/로 옮긴다 (삭제 대신 이동 — 기록 보존).
ORDER_UNKNOWN_LOCK_PATH = str(_BASE_DIR / "order_unknown_lock.json")
_UNKNOWN_ORDER_IN_PROCESS: dict | None = None   # 같은 실행 안 차단용 메모리 표시 (잠금 파일 쓰기 실패 대비)

DEFAULT_BUDGET_PER_ORDER_KRW = 500_000   # 매수 1건당 예산 (place_kis_order 상한 100만 원의 절반)
HIGH_PRICE_SINGLE_SHARE_CAP_KRW = 2_000_000  # 고가주 1주 예외 상한 (place_kis_order 상한과 동일)
DEFAULT_MAX_ORDERS_PER_RULE = 3          # 규칙 1회 실행당 주문서 작성 최대 건수

# ── 미국장 모드 (9/12 안건 ④ → 2026-11-06 결정 D1–D8로 "live" 추가) ──────────
# 허용값: "off" | "dry_run" | "live".
# "live"는 아래 세 조건이 모두 맞을 때만 실제로 켜진다(D7). 하나라도 빠지면 dry-run으로 내려가고 배너로 알린다.
#   1) 4단계 세트(PHASE=4)  2) .env US_LIVE_CONFIRM 이 _US_LIVE_CONFIRM_PHRASE 와 정확히 일치  3) US_MODE == "live"
# 1차 범위는 미국 "매수"만(D1). 미국 매도 실주문 경로는 없다(2차).
# US_MODE 값 변경은 안전장치 등급 — 단독 커밋 + 감자 명시 승인으로만.
US_MODE = "live"

_US_LIVE_CONFIRM_PHRASE = "미국 실주문 1차를 승인합니다"   # .env US_LIVE_CONFIRM 전용 (D7)
ORDER_UNKNOWN_LOCK_US_PATH = str(_BASE_DIR / "order_unknown_lock_us.json")  # D4·D5 미국 전용 잠금 (국내 무영향)
_US_UNKNOWN_IN_PROCESS: dict | None = None   # 같은 실행 안 차단용 메모리 표시
US_LIVE_MAX_BUYS_PER_DAY = 1       # D2 — 미국 전체(A·B 합산) 하루 1건 (뉴욕 현지 날짜)
US_LIVE_QTY = 1                    # D2 — 1주
US_LIMIT_MARKUP_PCT = 0.5          # D3 — 지정가 = 현재가 × (1 + 0.5%), 센트 아래 버림
US_SCREEN_MIN_SCORED = 450         # D6 — 스크리너 점수화 종목 수 하한 (미만이면 실주문 안 함)
US_FILL_CHECK_ROUNDS = 6           # D5 — 체결 확인 반복 횟수 (1회 = get_kis_fill_price_us 1번). 2026-11-10 보완 3 → 6
US_FILL_CHECK_INTERVAL_SEC = 10    # D5 — 반복 사이 대기(초). 2026-11-10 보완 5 → 10 (전량 체결 반영까지 최대 약 1분)
# 2026-11-10 보완(3): 하루 1건은 "체결"이 아니라 "전송 시도" 기준 — dry-run 기록에서 세는 결정값
_US_LIVE_ATTEMPT_DECISIONS = ("US_LIVE_ORDER", "US_LIVE_UNFILLED", "US_LIVE_UNKNOWN")


# ═══════════════════════════════════════════════
# 안전장치
# ═══════════════════════════════════════════════

def _assert_phase_config() -> None:
    """
    상수 세트 안전장치 검사. 허용 조합은 정확히 세 가지 —
    0단계 세트(PHASE=0, MASTER_ENABLE=False, DRY_RUN=True, APPROVAL_REQUIRED=True),
    3단계 세트(PHASE=3, MASTER_ENABLE=True, DRY_RUN=False, APPROVAL_REQUIRED=True),
    4단계 세트(PHASE=4, MASTER_ENABLE=True, DRY_RUN=False, APPROVAL_REQUIRED=False).
    그 외 모든 조합(어중간한 세트)은 즉시 예외로 전체 중단.
    """
    phase0_set = (PHASE == 0 and MASTER_ENABLE is False
                  and DRY_RUN is True and APPROVAL_REQUIRED is True)
    phase3_set = (PHASE == 3 and MASTER_ENABLE is True
                  and DRY_RUN is False and APPROVAL_REQUIRED is True)
    phase4_set = (PHASE == 4 and MASTER_ENABLE is True
                  and DRY_RUN is False and APPROVAL_REQUIRED is False)
    if not (phase0_set or phase3_set or phase4_set):
        raise RuntimeError(
            "[안전장치] 허용되지 않는 상수 조합입니다 — 실행을 중단합니다. "
            f"현재 값: PHASE={PHASE!r}, MASTER_ENABLE={MASTER_ENABLE!r}, "
            f"DRY_RUN={DRY_RUN!r}, APPROVAL_REQUIRED={APPROVAL_REQUIRED!r}. "
            "허용 조합은 정확히 세 가지입니다 — "
            "0단계 세트(PHASE=0, MASTER_ENABLE=False, DRY_RUN=True, APPROVAL_REQUIRED=True), "
            "3단계 세트(PHASE=3, MASTER_ENABLE=True, DRY_RUN=False, APPROVAL_REQUIRED=True), "
            "4단계 세트(PHASE=4, MASTER_ENABLE=True, DRY_RUN=False, APPROVAL_REQUIRED=False). "
            "네 값이 세트 단위로 함께 바뀌지 않으면 어떤 파이프라인도 실행되지 않습니다."
        )
    if os.path.abspath(DRYRUN_LOG_PATH) == os.path.abspath(tools.TRADE_LOG_PATH):
        raise RuntimeError(
            "[안전장치] dry-run 로그 경로가 실제 실험 장부(trade_log.json)와 같습니다. "
            "장부 오염 위험 — 실행을 중단합니다."
        )


def _is_live_mode() -> bool:
    """3단계 세트(실주문 게이트 활성) 여부. 0단계 세트에서는 항상 False."""
    return MASTER_ENABLE and not DRY_RUN


def _check_phase3_confirm() -> None:
    """
    3단계 세트 전용 검사 — .env의 PHASE3_CONFIRM이 확인 문구와 정확히 일치해야 한다.
    0단계 세트에서는 호출조차 하지 않는다 (.env에 키가 없어도 0단계는 정상 동작).
    """
    from dotenv import load_dotenv
    load_dotenv()
    value = os.environ.get("PHASE3_CONFIRM", "")
    if value != _PHASE3_CONFIRM_PHRASE:
        raise RuntimeError(
            "[안전장치] .env의 PHASE3_CONFIRM이 확인 문구와 일치하지 않습니다. "
            f'3단계 실행에는 PHASE3_CONFIRM="{_PHASE3_CONFIRM_PHRASE}" 가 필요합니다. '
            "실행을 중단합니다 (주문 0건)."
        )


def _confirm_live_start() -> None:
    """
    3단계 세트 전용 — 실행 시작 시 사람이 확인 문구를 직접 타이핑해야 진행한다.
    불일치·빈 입력·비대화식 실행(EOF)·입력 중단은 전부 즉시 종료 (주문 0건).
    """
    print("\n" + "🔴" * 30)
    print("=" * 60)
    print("  ⚠️⚠️⚠️  실 주 문   모 드  ⚠️⚠️⚠️")
    print("  3단계 세트 — 승인된 주문서는 KIS 모의계좌로 실제 전송됩니다.")
    print(f"  PHASE={PHASE} / MASTER_ENABLE={MASTER_ENABLE} / DRY_RUN={DRY_RUN}")
    print("=" * 60)
    print("🔴" * 30)
    try:
        answer = input(
            f'  계속하려면 확인 문구를 정확히 입력하세요 ("{_PHASE3_CONFIRM_PHRASE}"): '
        ).strip()
    except (EOFError, KeyboardInterrupt):
        raise SystemExit(
            "[안전장치] 확인 문구를 입력받을 수 없습니다 (비대화식 실행 또는 입력 중단). "
            "즉시 종료합니다 (주문 0건)."
        )
    if answer != _PHASE3_CONFIRM_PHRASE:
        raise SystemExit(
            "[안전장치] 확인 문구가 일치하지 않습니다. 즉시 종료합니다 (주문 0건)."
        )
    print(f"  확인 문구 일치 — {PHASE}단계 실주문 모드로 진행합니다.\n")


def _check_phase4_confirm() -> None:
    """
    4단계 세트 전용 검사 — .env의 PHASE4_CONFIRM이 4단계 확인 문구와 정확히 일치해야 한다.
    0단계·3단계 세트에서는 호출조차 하지 않는다 (.env에 키가 없어도 정상 동작).
    """
    from dotenv import load_dotenv
    load_dotenv()
    value = os.environ.get("PHASE4_CONFIRM", "")
    if value != _PHASE4_CONFIRM_PHRASE:
        raise RuntimeError(
            "[안전장치] .env의 PHASE4_CONFIRM이 확인 문구와 일치하지 않습니다. "
            f'4단계 실행에는 PHASE4_CONFIRM="{_PHASE4_CONFIRM_PHRASE}" 가 필요합니다. '
            "실행을 중단합니다 (주문 0건)."
        )


def _announce_phase4_start() -> None:
    """
    4단계 세트 전용 — 타이핑 관문을 대체하는 경고 배너 (입력을 요구하지 않는다).
    무인 실행(launchd) 지원용 — 사람의 확인은 .env에 PHASE4_CONFIRM 핀을 넣는
    일회성 행위로 갈음하며, 이 배너는 실행 로그에 남는다.
    """
    print("\n" + "🔴" * 30)
    print("=" * 60)
    print("  ⚠️⚠️⚠️  실 주 문 · 승 인 면 제   모 드  ⚠️⚠️⚠️")
    print("  4단계 세트 — 주문서는 y/n 승인 없이 KIS 모의계좌로 실제 전송됩니다.")
    print("  남은 자동 안전장치: 킬 스위치 / C-1 필터 / 자금 한도 / 일일 횟수 제한")
    print(f"  PHASE={PHASE} / MASTER_ENABLE={MASTER_ENABLE} / DRY_RUN={DRY_RUN}")
    print("=" * 60)
    print("🔴" * 30 + "\n")


def _now_kst() -> datetime:
    """KST 현재 시각 (tz 포함)."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Seoul"))


class _TimestampedStream:
    """stdout/stderr 래퍼 — 각 줄 첫머리에 [HH:MM:SS] KST 접두 (미확정 후보 ①, 8/25 설계).

    - 빈 줄·구분선(=, -, ═, ─, 🔴 등만으로 된 줄)에는 접두를 붙이지 않는다.
    - 매 write 마다 flush 해서 launchd 로그 리다이렉션에서도 시각이 왜곡되지 않게 한다.
    - 출력 문자열만 바꾸며 매매 로직·JSON 기록에는 관여하지 않는다.
    """

    _SEP_CHARS = "=-─═━╌┄🔴"

    def __init__(self, stream):
        self._stream = stream
        self._at_line_start = True

    @classmethod
    def _is_separator(cls, piece: str) -> bool:
        body = piece.strip()
        return bool(body) and all(ch in cls._SEP_CHARS for ch in body)

    def write(self, text: str) -> int:
        if not text:
            return 0
        out = []
        for piece in text.splitlines(keepends=True):
            if self._at_line_start and piece.strip() and not self._is_separator(piece):
                out.append(f"[{_now_kst().strftime('%H:%M:%S')}] ")
            out.append(piece)
            self._at_line_start = piece.endswith("\n")
        self._stream.write("".join(out))
        self._stream.flush()
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _kill_switch_snapshot(ks: dict) -> dict:
    """킬 스위치 상태 dict에서 기록용 5키만 추출 (미확정 후보 ②, 8/25 설계)."""
    return {
        "daily_pnl_pct":        ks.get("daily_pnl_pct"),
        "cumulative_pnl_pct":   ks.get("cumulative_pnl_pct"),
        "daily_triggered":      ks.get("daily_triggered"),
        "cumulative_triggered": ks.get("cumulative_triggered"),
        "as_of":                ks.get("as_of"),
    }


def _print_kill_switch_line(rule_tag: str, ks: dict) -> None:
    """회차 시작 시 킬 스위치 판정 1줄 출력 — 주문 0건 회차에도 남는 최소 신호 (후보 ②)."""
    def _pct(v):
        return f"{v:+.2f}%" if isinstance(v, (int, float)) else "—"
    def _flag(v):
        return "O" if v else "X"
    print(f"🛡 킬스위치 [{rule_tag}] 일일 {_pct(ks.get('daily_pnl_pct'))} / "
          f"누적 {_pct(ks.get('cumulative_pnl_pct'))} "
          f"(발동: 일일 {_flag(ks.get('daily_triggered'))} / 누적 {_flag(ks.get('cumulative_triggered'))}) "
          f"as_of {ks.get('as_of')}")


def _order_brief(ticker: str, name: str, side: str, qty: int, price,
                 execution: dict | None, currency: str = "KRW") -> dict:
    """실행 요약 라인용 주문 1건 요약 (미확정 후보 ⑦). 주문번호는 execution에 있을 때만, 없으면 None."""
    sent = bool(execution and execution.get("success"))
    order_no = (execution.get("summary", {}) or {}).get("order_no") if sent else None
    unknown = bool(execution and execution.get("unknown") and not execution.get("success"))
    recovered = bool(execution and execution.get("recovered"))
    return {"ticker": ticker, "name": name, "side": side, "qty": qty,
            "price": price, "sent": sent, "order_no": order_no or None,
            "unknown": unknown, "recovered": recovered,   # 2026-09-30 결정 3 표시용
            "currency": currency}   # 2026-11-10 보완(2): 요약 줄 원화/달러 표시는 종목코드 모양이 아니라 통화로


# ═══════════════════════════════════════════════
# dry-run 전용 로그 (trade_log.json과 완전히 분리)
# ═══════════════════════════════════════════════

def _append_dryrun_log(entry: dict) -> dict:
    """
    dry-run 기록 1건을 DRYRUN_LOG_PATH에 추가한다.
    파일 구조: {"note": str, "count": int, "records": [ ... ]}
    """
    _assert_phase_config()

    data = {
        "note": (
            "auto_trader.py dry-run 전용 로그. 실제 주문·실제 거래 아님. "
            "A/B 실험 장부(trade_log.json)와 절대 섞지 말 것."
        ),
        "count": 0,
        "records": [],
    }
    try:
        if os.path.exists(DRYRUN_LOG_PATH):
            with open(DRYRUN_LOG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return {"error": f"dry-run 로그 읽기 실패: {e}"}

    data.setdefault("records", []).append(entry)
    data["count"] = len(data["records"])

    try:
        with open(DRYRUN_LOG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        return {"error": f"dry-run 로그 쓰기 실패: {e}"}

    return {"logged": True}


def _make_entry(
    run_id: str,
    rule_tag: str,
    decision: str,
    *,
    ticker: str = "",
    name: str = "",
    side: str = "",
    qty: int | None = None,
    price: float | None = None,
    order_amount_krw: int | None = None,
    sector: str | None = None,
    guardrail: dict | None = None,
    order_draft: dict | None = None,
    note: str = "",
    test_now: str | None = None,
    eval_summary: dict | None = None,
    rule_split: dict | None = None,
    approval: dict | None = None,
    execution: dict | None = None,
    book_log: dict | None = None,
    currency: str = "KRW",
    exchange: str | None = None,
    order_amount_usd: float | None = None,
) -> dict:
    """dry-run 로그 1건 양식. decision: ORDER_DRAFTED | BLOCKED | SKIPPED | ERROR | EVAL_SUMMARY | US_DRYRUN | US_DRYRUN_BLOCKED"""
    return {
        "timestamp": _now_kst().isoformat(timespec="seconds"),
        "run_id": run_id,
        "phase": PHASE,
        "dry_run": DRY_RUN,
        "rule_tag": rule_tag,          # "A" | "B" | "SELL"
        "decision": decision,
        "ticker": ticker,
        "name": name,
        "side": side,                  # "BUY" | "SELL"
        "qty": qty,
        "price": price,
        "order_amount_krw": order_amount_krw,
        "currency": currency,            # ⑦-A: 키 부재(시즌 1 레코드) = "KRW"로 해석
        "exchange": exchange,            # US 건만 값 존재 (NASD/NYSE/AMEX)
        "order_amount_usd": order_amount_usd,  # US 건 전용 — 국내 건은 None
        "sector": sector,
        "guardrail": guardrail,
        "order_draft": order_draft,
        "note": note,
        "test_now": test_now,          # --test-now 사용 시 그대로 기록 (실험 투명성)
        "eval_summary": eval_summary,  # EVAL_SUMMARY 기록 전용 — excluded/stop_loss_deferred 관찰 데이터
        "rule_split": rule_split,     # C-2: 매도 주문 1건의 A/B 규칙별 수량 분할 (기록 준비용)
        "approval": approval,          # 작업 3-c: 승인 모드 결정 기록 (required/approved/answer/decided_at)
        "execution": execution,        # 진입 커밋: 실주문 게이트 실행 결과 (0단계 세트에서는 항상 None)
        "book_log": book_log,   # 장부 기록 결과 — 실행 성공 시에만 채워짐 (0단계에서는 항상 None)
    }


# ═══════════════════════════════════════════════
# 수량 환산 헬퍼 (조립 계층 — 전략 로직 아님, 산수만)
# ═══════════════════════════════════════════════

def size_buy_order(budget_krw: int, price: float | None) -> int:
    """
    매수 수량 환산: 예산 ÷ 현재가 (내림). 규칙 후보에는 수량이 없어서 필요하다.
    가격이 없거나 0 이하이면 0을 반환한다 (호출부에서 SKIPPED 처리).
    고가주 1주 예외: 예산으로 0주여도 현재가가 HIGH_PRICE_SINGLE_SHARE_CAP_KRW
    이내면 1주를 허용한다 (2026-07-31 옵션2 승인).
    """
    if not price or price <= 0:
        return 0
    qty = int(budget_krw // price)
    if qty == 0 and price <= HIGH_PRICE_SINGLE_SHARE_CAP_KRW:
        return 1
    return qty


def size_sell_order(holding_qty: int | None) -> int:
    """
    매도 수량 환산: 보유 전량. (손절/익절 규칙은 포지션 정리이므로 전량 기준.)
    보유 수량이 없으면 0을 반환한다.
    """
    if holding_qty is None or holding_qty < 1:
        return 0
    return int(holding_qty)


def _split_sell_qty(sell_qty: int, book_a_qty: int, book_b_qty: int) -> dict:
    """
    C-2: 매도 수량을 규칙 A/B분으로 분할한다 (기록 준비용 산수 — 주문은 항상 1건).
    - 정상: sell_qty == 장부 A+B 합 → 장부 수량 그대로.
    - 불일치(sell_qty < 합): A:B 장부 비율로 비례 배분 (A는 내림, 나머지 B).
      A/B 실험 공정성을 위해 한쪽 우선 차감 대신 비례 배분을 쓴다.
    - 반환 A+B는 항상 sell_qty와 일치한다 (log_trade 2건 분할의 전제).
    """
    book_total = book_a_qty + book_b_qty
    if sell_qty <= 0 or book_total <= 0:
        return {"A": 0, "B": 0, "book_total": book_total,
                "mismatch": sell_qty != book_total}
    if sell_qty >= book_total:
        return {"A": book_a_qty, "B": book_b_qty, "book_total": book_total,
                "mismatch": sell_qty != book_total}
    a = (sell_qty * book_a_qty) // book_total
    b = sell_qty - a
    if b > book_b_qty:          # 내림 보정 안전장치 (이론상 도달 불가)
        a += b - book_b_qty
        b = book_b_qty
    return {"A": a, "B": b, "book_total": book_total, "mismatch": True}


def _draft_order(ticker: str, side: str, qty: int) -> dict:
    """
    주문서 작성 — 반드시 dry_run=True 리터럴 고정 (3단계 세트에서도 주문서는 초안이다).
    place_kis_order 호출은 이 함수(주문서)와 _execute_order(실주문 게이트) 두 곳뿐이다.
    """
    _assert_phase_config()
    return place_kis_order(ticker, side, qty, "MARKET", dry_run=True)


def _execute_order(ticker: str, side: str, qty: int) -> dict:
    """
    실주문 게이트 (진입 커밋) — 승인된 주문서를 실제 전송한다.

    - 3단계 세트에서만 도달 가능. 0단계 세트에서 호출되면 배선 버그이므로 즉시 예외.
    - dry_run 인자에 False 리터럴을 직접 쓰지 않고 반드시 dry_run=DRY_RUN 을 전달한다
      (_assert_phase_config가 상수 세트 일관성을 보장하므로, 이 함수까지 왔다면
      DRY_RUN is False 인 3단계 세트임이 이미 검증돼 있다).
    - 반환: 기록용 execution dict — 성공/실패, API 응답 요약, 시각.
      성공/실패 판정은 place_kis_order 반환 규약("error" 키 유무)을 따른다.
    """
    _assert_phase_config()
    if not _is_live_mode():
        raise RuntimeError(
            "[안전장치] _execute_order는 3단계 세트에서만 호출할 수 있습니다. "
            "0단계 세트에서 도달했다면 배선 버그입니다 — 실행을 중단합니다."
        )
    _check_phase3_confirm()   # 방어 심층화 — 주문 직전에도 .env 확인 문구 재검사

    result = place_kis_order(ticker, side, qty, "MARKET", dry_run=DRY_RUN)
    success = isinstance(result, dict) and "error" not in result
    # 2026-09-30 결정 1·2: "결과 미확인"은 실패로 단정하지 않고 체결 조회로 확인한다.
    unknown = isinstance(result, dict) and bool(result.get("unknown"))
    confirm = None
    recovered = False
    if success:
        r = result.get("result", {})
        summary = {
            "order_no":   r.get("order_no", ""),
            "order_time": r.get("order_time", ""),
            "rt_cd":      r.get("rt_cd"),
            "msg":        r.get("msg", ""),
        }
    elif unknown:
        print(f"  ⚠️ [주문 결과 미확인] {side} {ticker} {qty}주 — {result.get('error')}")
        print("     → 종목 기준 체결 조회로 확인 중 (5초 간격, 최대 90초)...")
        confirm = find_kis_order_after_unknown(ticker, side, qty, result.get("sent_at", ""))
        if confirm.get("status") == "confirmed":
            recovered = True
            success = True
            summary = {
                "order_no":       confirm.get("order_no", ""),
                "order_time":     confirm.get("order_time", ""),
                "rt_cd":          None,
                "msg":            "응답 시간 초과 → 체결 조회로 주문 확인",
                "original_error": result.get("error"),
                "sent_at":        result.get("sent_at"),
            }
            print(f"     ✅ 확인됨: 주문번호 {summary['order_no']} 주문시각 {summary['order_time']} "
                  f"(조회 {confirm.get('polls')}회) — 정상 장부 기록으로 진행")
        else:
            summary = {"error": result.get("error"), "sent_at": result.get("sent_at")}
            print(f"     ⛔ 확인 실패: {confirm.get('reason')} — 이 회차 남은 주문 중단 + 잠금 기록")
    else:
        summary = {"error": result.get("error") if isinstance(result, dict) else str(result)}
    execution = {
        "executed": True,
        "success": success,
        "unknown": unknown,        # 2026-09-30: 전송 결과가 한때 미확인이었는가
        "recovered": recovered,    # 미확인 → 체결 조회로 확인됨
        "confirm": confirm,        # find_kis_order_after_unknown 결과 (미확인일 때만)
        "summary": summary,
        "executed_at": _now_kst().isoformat(timespec="seconds"),
    }
    if unknown and not success:
        _register_unknown_order(ticker, side, qty, execution)
    return execution


def _unknown_lock_status() -> dict | None:
    """
    결과 미확인 잠금 상태 (2026-09-30 결정 3). None = 잠금 없음.
    같은 실행의 메모리 표시가 있거나 잠금 파일이 있으면 잠금이다.
    파일이 있는데 읽지 못하면 잠금으로 간주한다 (fail-safe).
    """
    if _UNKNOWN_ORDER_IN_PROCESS is not None:
        return {"source": "process", "info": _UNKNOWN_ORDER_IN_PROCESS}
    if os.path.exists(ORDER_UNKNOWN_LOCK_PATH):
        try:
            with open(ORDER_UNKNOWN_LOCK_PATH, "r", encoding="utf-8") as f:
                return {"source": "file", "info": json.load(f)}
        except Exception as e:
            return {"source": "file", "info": None,
                    "note": f"잠금 파일 읽기 실패 — 잠금으로 간주: {e}"}
    return None


def _register_unknown_order(ticker: str, side: str, qty: int, execution: dict) -> None:
    """
    결과 미확인 주문을 잠금으로 남긴다 (2026-09-30 결정 3).
    - 메모리 표시를 먼저 켠다 → 파일 쓰기가 실패해도 이번 실행의 남은 매수는 막힌다.
    - 잠금 파일에 사건을 덧붙인다 (기존 파일을 읽지 못하면 덮어쓰지 않는다 — 파일이 있으므로 잠금은 유지).
    - 쓰기 결과는 execution["lock"]에 남긴다 (dry-run 기록에 그대로 실린다).
    """
    global _UNKNOWN_ORDER_IN_PROCESS
    summary = execution.get("summary") or {}
    confirm = execution.get("confirm") or {}
    event = {
        "recorded_at":    _now_kst().isoformat(timespec="seconds"),
        "ticker":         ticker,
        "side":           side,
        "qty":            qty,
        "sent_at":        summary.get("sent_at"),
        "error":          summary.get("error"),
        "confirm_reason": confirm.get("reason"),
        "confirm_polls":  confirm.get("polls"),
    }
    _UNKNOWN_ORDER_IN_PROCESS = event
    data = {
        "note": ("결과 미확인 주문 잠금 — 이 파일이 있으면 auto_trader 매수 규칙은 실행되지 않는다(매도는 계속). "
                 "KIS 앱(잔고·체결/예약 탭)과 장부를 대조·보정한 뒤 이 파일을 logs/로 옮겨 해제한다."),
        "events": [],
    }
    if os.path.exists(ORDER_UNKNOWN_LOCK_PATH):
        try:
            with open(ORDER_UNKNOWN_LOCK_PATH, "r", encoding="utf-8") as f:
                old = json.load(f)
            if not (isinstance(old, dict) and isinstance(old.get("events"), list)):
                raise ValueError("구조 이상")
            data["events"] = old["events"]
        except Exception as e:
            execution["lock"] = {"written": False,
                                 "note": f"기존 잠금 파일 읽기 실패 — 덮어쓰지 않음(잠금은 유지): {e}"}
            print(f"     ⚠️ {execution['lock']['note']}")
            return
    data["events"].append(event)
    tmp = ORDER_UNKNOWN_LOCK_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ORDER_UNKNOWN_LOCK_PATH)
        execution["lock"] = {"written": True, "path": ORDER_UNKNOWN_LOCK_PATH,
                             "events": len(data["events"])}
    except Exception as e:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        execution["lock"] = {"written": False,
                             "note": f"잠금 파일 쓰기 실패 — 이번 실행만 메모리로 차단, 즉시 사람 확인 필요: {e}"}
        print(f"     ⛔ {execution['lock']['note']}")


# ═══════════════════════════════════════════════
# 미국 실주문 1차 (2026-11-06 결정 D1–D8) — 매수만
# ═══════════════════════════════════════════════

def _us_live_status() -> dict:
    """D7 — 미국 실주문 활성 여부. {"live": bool, "reason": str}. 조건 하나라도 빠지면 live=False."""
    if US_MODE != "live":
        return {"live": False, "reason": f"US_MODE={US_MODE!r} — 미국 주문 전송 없음"}
    problems = []
    if not (_is_live_mode() and PHASE == 4):
        problems.append(f"4단계 세트 아님(PHASE={PHASE!r})")
    from dotenv import load_dotenv
    load_dotenv(_BASE_DIR / ".env")
    if os.environ.get("US_LIVE_CONFIRM", "") != _US_LIVE_CONFIRM_PHRASE:
        problems.append(".env US_LIVE_CONFIRM 핀 없음·불일치")
    if problems:
        return {"live": False,
                "reason": "US_MODE='live'지만 " + " / ".join(problems) + " → dry-run으로 내려감"}
    return {"live": True, "reason": "US_MODE='live' + 4단계 세트 + US_LIVE_CONFIRM 핀"}


def _us_lock_status() -> dict | None:
    """D4·D5 미국 전용 잠금 상태. None = 잠금 없음. 파일을 못 읽으면 잠금으로 간주(fail-safe)."""
    if _US_UNKNOWN_IN_PROCESS is not None:
        return {"source": "process", "info": _US_UNKNOWN_IN_PROCESS}
    if os.path.exists(ORDER_UNKNOWN_LOCK_US_PATH):
        try:
            with open(ORDER_UNKNOWN_LOCK_US_PATH, "r", encoding="utf-8") as f:
                return {"source": "file", "info": json.load(f)}
        except Exception as e:
            return {"source": "file", "info": None, "note": f"미국 잠금 파일 읽기 실패 — 잠금으로 간주: {e}"}
    return None


def _register_us_lock(event: dict) -> dict:
    """
    미국 실주문 잠금 기록 (D4 결과 미확인 / D5 미체결·장부 기록 실패).
    메모리 표시를 먼저 켜고(파일 쓰기 실패 대비) 잠금 파일에 사건을 덧붙인다.
    기존 파일을 못 읽으면 덮어쓰지 않는다(파일이 있으므로 잠금은 유지).
    """
    global _US_UNKNOWN_IN_PROCESS
    event = {"recorded_at": _now_kst().isoformat(timespec="seconds"), **event}
    _US_UNKNOWN_IN_PROCESS = event
    data = {
        "note": ("미국 실주문 잠금 — 이 파일이 있으면 미국 실주문은 나가지 않는다(dry-run 기록은 계속, 국내 무영향). "
                 "KIS 앱(해외 잔고·체결/미체결)과 장부를 대조한 뒤 이 파일을 logs/로 옮겨 해제한다."),
        "events": [],
    }
    if os.path.exists(ORDER_UNKNOWN_LOCK_US_PATH):
        try:
            with open(ORDER_UNKNOWN_LOCK_US_PATH, "r", encoding="utf-8") as f:
                old = json.load(f)
            if not (isinstance(old, dict) and isinstance(old.get("events"), list)):
                raise ValueError("구조 이상")
            data["events"] = old["events"]
        except Exception as e:
            note = f"기존 미국 잠금 파일 읽기 실패 — 덮어쓰지 않음(잠금은 유지): {e}"
            print(f"     ⚠️ {note}")
            return {"written": False, "note": note}
    data["events"].append(event)
    tmp = ORDER_UNKNOWN_LOCK_US_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ORDER_UNKNOWN_LOCK_US_PATH)
        return {"written": True, "path": ORDER_UNKNOWN_LOCK_US_PATH, "events": len(data["events"])}
    except Exception as e:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        note = f"미국 잠금 파일 쓰기 실패 — 이번 실행만 메모리로 차단, 즉시 사람 확인 필요: {e}"
        print(f"     ⛔ {note}")
        return {"written": False, "note": note}


def _us_limit_price(price_usd: float) -> float:
    """D3 — 지정가 = 현재가 × (1 + US_LIMIT_MARKUP_PCT%), 센트 아래 버림 (현재가 +0.5% 이내 보장)."""
    return math.floor(round(price_usd * (100 + US_LIMIT_MARKUP_PCT), 6)) / 100


def _us_live_attempts_today(now: datetime | None = None) -> dict:
    """
    2026-11-10 보완(3) — 오늘(뉴욕 현지 날짜) dry-run 기록에 남은 미국 실주문 "전송 시도" 수 (읽기 전용).

    미국 회차는 규칙 A·B가 따로 된 실행이라, A 주문이 거절(ERROR)되면 장부·잠금에 흔적이 없다.
    그래서 장부 건수와 별도로 dry-run 기록의 시도 흔적도 센다:
      - decision이 US_LIVE_ORDER / US_LIVE_UNFILLED / US_LIVE_UNKNOWN
      - decision이 ERROR이면서 currency USD 이고 execution.executed 가 True (실주문 경로에서 난 거절)
    기록 파일이 없으면 0, 읽기·해석 실패면 {"error": ...} — 호출부는 실주문을 하지 않는다(fail-safe).
    """
    from zoneinfo import ZoneInfo
    ny = ZoneInfo("America/New_York")
    if now is None:
        now = _now_kst()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=ZoneInfo("Asia/Seoul"))
    today_ny = now.astimezone(ny).date()
    if not os.path.exists(DRYRUN_LOG_PATH):
        return {"count": 0, "today_ny": today_ny.isoformat()}
    try:
        with open(DRYRUN_LOG_PATH, "r", encoding="utf-8") as f:
            recs = json.load(f).get("records", [])
    except Exception as e:
        return {"error": f"dry-run 기록 읽기 실패: {e}"}
    n = 0
    for r in recs:
        if not isinstance(r, dict):
            continue
        dec = r.get("decision")
        is_attempt = dec in _US_LIVE_ATTEMPT_DECISIONS or (
            dec == "ERROR" and r.get("currency") == "USD"
            and bool((r.get("execution") or {}).get("executed")))
        if not is_attempt:
            continue
        try:
            ts = datetime.fromisoformat(str(r.get("timestamp")))
        except ValueError:
            return {"error": f"dry-run 기록 timestamp 해석 실패: {r.get('timestamp')!r}"}
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=ZoneInfo("Asia/Seoul"))
        if ts.astimezone(ny).date() == today_ny:
            n += 1
    return {"count": n, "today_ny": today_ny.isoformat()}


def _us_live_precheck(rule_result: dict, session_sent: int, now: datetime | None) -> str | None:
    """
    실주문 직전 검사 (D2·D4·D5·D6). 통과하면 None, 막히면 사유 문자열 → 호출부는 dry-run 기록만.
    """
    lk = _us_lock_status()
    if lk is not None:
        return (f"미국 잠금 중({'이번 실행에서 발생' if lk['source'] == 'process' else ORDER_UNKNOWN_LOCK_US_PATH})"
                + (f" / {lk['note']}" if lk.get("note") else ""))
    scored = rule_result.get("screen_scored")
    if not isinstance(scored, int):
        return "스크리너 점수화 수 확인 불가 — 하한 판정 불가(fail-safe)"
    if scored < US_SCREEN_MIN_SCORED:
        return f"스크리너 점수화 {scored}/{rule_result.get('screen_total')} < 하한 {US_SCREEN_MIN_SCORED}"
    if session_sent >= US_LIVE_MAX_BUYS_PER_DAY:
        return f"이번 실행에서 이미 미국 실주문 {session_sent}건 — 하루 {US_LIVE_MAX_BUYS_PER_DAY}건 상한"
    cnt = tools.count_us_live_buys_today(now=now)
    if "error" in cnt:
        return f"오늘 미국 매수 건수 집계 실패 — 진행 안 함(fail-safe): {cnt['error']}"
    if cnt["count"] >= US_LIVE_MAX_BUYS_PER_DAY:
        return (f"오늘(뉴욕 {cnt['today_ny']}) 미국 자동매수 {cnt['count']}건 — "
                f"하루 {US_LIVE_MAX_BUYS_PER_DAY}건 상한")
    att = _us_live_attempts_today(now)   # 2026-11-10 보완(3) — 거절도 1건으로 센다
    if "error" in att:
        return f"오늘 미국 실주문 시도 집계 실패 — 진행 안 함(fail-safe): {att['error']}"
    if att["count"] >= US_LIVE_MAX_BUYS_PER_DAY:
        return (f"오늘(뉴욕 {att['today_ny']}) 미국 실주문 시도 {att['count']}건(거절 포함) — "
                f"하루 {US_LIVE_MAX_BUYS_PER_DAY}건 상한")
    return None


def _execute_order_us(ticker: str, qty: int, limit_price: float, exchange: str) -> dict:
    """
    미국 실주문 게이트 (D7) — 매수만(D1). dry_run 인자에 False 리터럴을 쓰지 않고 dry_run=DRY_RUN을 넘긴다.
    조건이 하나라도 안 맞는데 여기까지 왔다면 배선 버그이므로 즉시 예외.
    """
    _assert_phase_config()
    st = _us_live_status()
    if not (st["live"] and _is_live_mode()):
        raise RuntimeError(
            "[안전장치] _execute_order_us는 미국 실주문 조건(D7)이 모두 맞을 때만 호출할 수 있습니다 — "
            f"배선 버그, 중단합니다. ({st['reason']})")
    _check_phase4_confirm()   # 방어 심층화 — 주문 직전에도 .env 핀 재검사

    result = place_kis_order_us(ticker, "BUY", qty, limit_price, exchange, dry_run=DRY_RUN)
    success = isinstance(result, dict) and "error" not in result
    unknown = isinstance(result, dict) and bool(result.get("unknown")) and not success
    if success:
        r = result.get("result", {})
        summary = {"order_no": r.get("order_no", ""), "order_time": r.get("order_time", ""),
                   "rt_cd": r.get("rt_cd"), "msg": r.get("msg", "")}
    else:
        summary = {"error": result.get("error") if isinstance(result, dict) else str(result),
                   "sent_at": result.get("sent_at") if isinstance(result, dict) else None}
    return {"executed": True, "success": success, "unknown": unknown, "recovered": False,
            "summary": summary, "limit_price_usd": limit_price, "currency": "USD",
            "executed_at": _now_kst().isoformat(timespec="seconds")}


def _confirm_us_fill(order_no: str, ticker: str, qty: int) -> dict:
    """D5 — 체결 확인. 체결 확인되면 {"filled": True, "fill_price": ...}, 아니면 filled=False(사유 포함)."""
    order_date = _now_kst().strftime("%Y%m%d")
    last: dict = {"filled": False, "reason": "체결 확인 시도 없음"}
    for i in range(1, US_FILL_CHECK_ROUNDS + 1):
        f = tools.get_kis_fill_price_us(order_no, ticker, qty, order_date)
        if not isinstance(f, dict) or "error" in f:
            last = {"filled": False, "round": i,
                    "reason": (f.get("error") if isinstance(f, dict) else str(f))[:300]}
        else:
            last = {**tools.parse_us_fill_row(f.get("row"), qty), "round": i, "row": f.get("row")}
            if last.get("filled"):
                return last
        if i < US_FILL_CHECK_ROUNDS:
            time.sleep(US_FILL_CHECK_INTERVAL_SEC)
    return last


def _ask_approval(
    rule_tag: str,
    ticker: str,
    name: str,
    side: str,
    qty: int,
    price: float,
    order_amount: int,
    reason: str,
    guardrail: dict,
    draft: dict,
) -> dict:
    """
    승인 모드 (작업 3-c, 설계 확정 A): 주문서 요약을 터미널에 표시하고 y/n을 받는다.

    - 'y' 이외의 모든 입력(Enter 포함)은 거절 — "기본값은 거절".
    - 터미널 없이 실행(launchd 등)되어 input()이 EOFError를 내면 거절 처리
      (기본값은 거절 원칙의 연장 — 비대화식 실행에서 자동 승인되는 경로는 없다).
    - 주문 실행 코드는 없다. 사람의 결정을 dict로 돌려주기만 한다.
    - Phase 0에서는 승인해도 실주문이 나가지 않는다 (dry_run=True 고정) —
      여기서는 y/n 흐름과 기록만 검증한다.
    """
    side_kor = "매수" if side == "BUY" else "매도"
    order = draft.get("order", {}) if isinstance(draft, dict) else {}
    est = order.get("estimated_amount_krw")
    est_display = f"{est:,}원" if isinstance(est, int) else "—"
    mode_tag = "DRY RUN" if DRY_RUN else "🔴 LIVE"

    print("\n" + "-" * 55)
    print(f"  📋 [승인 요청] 규칙 {rule_tag} — {side_kor} 주문서 ({mode_tag})")
    print("-" * 55)
    print(f"  종목      : {name} ({ticker})")
    print(f"  수량      : {qty:,}주")
    print(f"  현재가    : {price:,.0f}원")
    print(f"  주문금액  : {order_amount:,}원 (주문서 추정 {est_display})")
    print(f"  사유      : {reason or '—'}")
    print(f"  가드레일  : {'✅ 통과' if guardrail.get('passed') else '❌ 미통과'}")
    print("-" * 55)
    if DRY_RUN:
        print("  ⚠️  Phase 0 — 승인해도 실제 주문은 전송되지 않습니다 (dry-run 기록만).")
    else:
        print("  🔴 Phase 3 — 승인하면 실제 주문이 KIS 모의계좌로 전송됩니다!")

    note = ""
    try:
        answer = input("  이 주문서를 승인할까요? (y 이외의 모든 입력은 거절): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
        note = "입력 불가(비대화식 실행 또는 입력 중단) — 기본값 거절"
        print("\n  입력을 받을 수 없어 거절 처리합니다 (기본값은 거절).")

    approved = (answer == "y")
    print(f"  → 결정: {'승인' if approved else '거절'} (입력값: '{answer}')")
    return {
        "required": True,
        "approved": approved,
        "answer": answer,
        "decided_at": _now_kst().isoformat(timespec="seconds"),
        "note": note,
    }


def _parse_test_now(s: str | None) -> datetime | None:
    """--test-now "YYYY-MM-DDTHH:MM" → naive datetime (check_guardrails가 KST로 간주)."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        raise SystemExit(
            f'--test-now 형식 오류: "{s}" — "YYYY-MM-DDTHH:MM" 형식으로 입력하세요 '
            f'(예: --test-now "2026-07-15T10:00")'
        )


# ═══════════════════════════════════════════════
# 매수 파이프라인 (규칙 A / B)
# ═══════════════════════════════════════════════

def run_buy_rule(
    rule_tag: str,
    market: str = "KR",
    budget_per_order_krw: int = DEFAULT_BUDGET_PER_ORDER_KRW,
    universe_limit: int | None = None,
    max_orders: int = DEFAULT_MAX_ORDERS_PER_RULE,
    test_now: str | None = None,
) -> dict:
    """
    매수 규칙 1회 dry-run 실행. 실제 주문은 절대 나가지 않는다.

    순서: 규칙 평가 → 오늘 누적치 집계 → 후보별 (가격→수량→가드레일→주문서) → 로그.
    """
    _assert_phase_config()
    run_id = f"buy{rule_tag}-{uuid.uuid4().hex[:8]}"
    now_inject = _parse_test_now(test_now)

    rule_tag = rule_tag.upper().strip()
    if rule_tag not in ("A", "B"):
        return {"error": f"run_buy_rule은 'A' 또는 'B'만 허용합니다. 입력: '{rule_tag}'"}

    rule_fn = evaluate_buy_rule_A if rule_tag == "A" else evaluate_buy_rule_B

    # ── 0-0. 결과 미확인 잠금 검사 (2026-09-30 결정 3) — 잠금 중에는 매수 규칙을 실행하지 않는다 ──
    lock = _unknown_lock_status()
    if lock is not None:
        msg = ("결과 미확인 주문 잠금 중 → 매수 중단 "
               f"({'이번 실행에서 발생' if lock['source'] == 'process' else ORDER_UNKNOWN_LOCK_PATH}). "
               "KIS 앱 대조·장부 보정 후 잠금 파일을 logs/로 옮겨 해제")
        print(f"  ⛔ [{rule_tag}] {msg}")
        _append_dryrun_log(_make_entry(
            run_id, rule_tag, "BLOCKED", side="BUY",
            note=msg + (f" / {lock['note']}" if lock.get("note") else ""),
            test_now=test_now))
        return {"run_id": run_id, "error": msg}

    # ── 0. 킬 스위치 상태 갱신 (작업 1-b 배선 — 판단은 check_guardrails가 한다) ──
    ks = update_kill_switch_state(now=now_inject)
    if "error" in ks:
        # fail-safe: 킬 스위치 입력을 못 구하면 진행하지 않는다 (누적치 집계 실패와 동일 철학)
        entry = _make_entry(run_id, rule_tag, "ERROR",
                            note=f"킬 스위치 상태 갱신 실패 → 진행 중단: {ks['error']}",
                            test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": ks["error"]}
    _print_kill_switch_line(rule_tag, ks)  # 후보 ② 회차 시작 킬스위치 1줄

    # ── 1. 규칙 평가 (판단/제안만) ──────────────────────────────
    result = rule_fn(market=market, universe_limit=universe_limit)
    if "error" in result:
        entry = _make_entry(run_id, rule_tag, "ERROR",
                            note=f"규칙 평가 실패: {result['error']}", test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": result["error"]}

    candidates = result.get("candidates", [])
    excluded = result.get("excluded", [])
    records = 0

    # ── 1-1. 평가 요약 기록 (관찰 데이터) ───────────────
    # 후보가 0개여도 excluded는 있을 수 있으므로 후보 없음 판정보다 먼저 기록한다.
    _append_dryrun_log(_make_entry(
        run_id, rule_tag, "EVAL_SUMMARY", side="BUY",
        eval_summary={
            "kill_switch": _kill_switch_snapshot(ks),  # 후보 ②
            "candidates_count": len(candidates),
            "excluded_count": result.get("excluded_count", len(excluded)),
            "universe_cache_note": result.get("universe_cache_note"),
            "excluded": [
                {"ticker": x.get("ticker"), "name": x.get("name"),
                 "score": x.get("score"), "sector": x.get("sector"),
                 "reason": x.get("reason")}
                for x in excluded
            ],
        },
        note="규칙 평가 요약 (excluded 포함 — 관찰 데이터)",
        test_now=test_now))
    records += 1

    if not candidates:
        entry = _make_entry(run_id, rule_tag, "SKIPPED",
                            note="후보 없음 (규칙 기준 미달)", test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "rule_tag": rule_tag, "drafted": 0, "records": records + 1, "note": "후보 없음"}

    # ── 2. 오늘 누적치 집계 (가드레일 입력 — 손 계산 금지) ──────
    # 설계 결정 1·3: 하루 거래 횟수(매수만)는 A+B 합산, 금액 한도는 규칙별.
    # 합산 집계 함수 하나로 둘 다 얻는다 (합산 횟수 + per_rule 금액).
    stats = get_combined_auto_trade_stats_today()
    if "error" in stats:
        # fail-safe: 가드레일 입력을 못 구하면 진행하지 않는다.
        entry = _make_entry(run_id, rule_tag, "ERROR",
                            note=f"오늘 누적치 집계 실패 → 진행 중단: {stats['error']}",
                            test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": stats["error"]}
    rule_stats = stats["per_rule"][rule_tag]

    # 이번 실행(세션) 안에서 통과한 주문서 금액도 누적에 더한다.
    # (dry-run이라 trade_log에 없으므로 — 같은 실행 내 중복 초과를 막기 위한 산수)
    session_accum = 0
    session_by_ticker: dict[str, int] = {}
    session_by_sector: dict[str, int] = {}
    session_trades = 0

    drafted = 0
    us_drafted = 0  # 결함 ③ (2026-10-17): US dry-run 주문서 건수 — 국내 drafted와 따로 센다 (US_MODE off면 항상 0)
    approved_count = 0
    rejected_count = 0
    orders: list[dict] = []  # 후보 ⑦ 실행 요약용
    truncated: list[dict] = []  # 후보 ⑥ max_orders 절단 탈락 종목
    unknown_stop: dict | None = None  # 2026-09-30 결정 3: 결과 미확인으로 남은 후보 중단 시 기록
    us_live = (_us_live_status() if market in ("US", "ALL")
               else {"live": False, "reason": "KR 회차"})   # 2026-11-06 D7
    us_live_sent = 0   # 2026-11-06 D2 — 이번 실행의 미국 실주문 시도 수 (성공·미확인·오류 모두)

    for idx, cand in enumerate(candidates, start=1):
        if drafted + us_drafted >= max_orders:  # 결함 ③: US dry-run 주문서도 상한에 넣는다
            # 후보 ⑥: 조용히 break 하지 않고 남은 후보를 SKIPPED로 기록한다 (관찰 데이터, 주문 없음)
            n_total = len(candidates)
            for k, rest in enumerate(candidates[idx - 1:], start=idx):
                _t, _n, _sc = rest.get("ticker", ""), rest.get("name", ""), rest.get("score")
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "SKIPPED", ticker=_t, name=_n, side="BUY",
                    sector=rest.get("sector") or "기타/미분류",
                    note=f"max_orders 절단 — 순위 {k}/{n_total}, 점수 {_sc}",
                    test_now=test_now))
                records += 1
                truncated.append({"ticker": _t, "name": _n, "rank": k, "score": _sc})
            _f = truncated[0]
            print(f"  ⏭ max_orders 절단: {_f['rank']}위 {_f['ticker']} {_f['name']}(점수 {_f['score']}) "
                  f"이하 {len(truncated)}종목 주문서 미작성")
            break

        ticker = cand.get("ticker", "")
        name = cand.get("name", "")
        sector = cand.get("sector") or "기타/미분류"

        # ── 3. 시장 분기 (9/12 안건 ④: US 허용 경로 — dry-run 전용) ──
        market = cand.get("market")
        if market == "US" and US_MODE in ("dry_run", "live"):
            quote_date = None   # 개선안 ① (2026-12-07): 종목마다 먼저 비워 둔다 — 이전 종목 값이 남지 않게
            us_exchange = cand.get("exchange")
            if not us_exchange:
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "SKIPPED", ticker=ticker, name=name, side="BUY",
                    sector=sector, currency="USD",
                    note="US 후보에 exchange 정보 없음 — 추정 금지(⑦-D), 주문서 생략",
                    test_now=test_now))
                records += 1
                continue
            # 결정 ③: US dry-run도 가드레일 통과 필수 — 금액 검사 3종 면제(원화 누적과 섞지 않음),
            # 거래일·휴장일·거래시간·kill switch만 실질 검사. order_amount_krw=1은 자리값(면제로 미사용),
            # daily_trades=0은 KR 실주문 카운트와 분리하기 위함.
            gr = check_guardrails(
                ticker, 1,
                side="BUY",
                market="US",
                skip_amount_checks=True,
                daily_trades=0,
                daily_pnl_pct=ks["daily_pnl_pct"],
                cumulative_pnl_pct=ks["cumulative_pnl_pct"],
                now=now_inject,
            )
            if "error" in gr:
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "ERROR", ticker=ticker, name=name, side="BUY",
                    sector=sector, currency="USD", exchange=us_exchange,
                    note=f"US 가드레일 검사 자체 실패: {gr['error']}",
                    test_now=test_now))
                records += 1
                continue
            if not gr.get("passed"):
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "US_DRYRUN_BLOCKED", ticker=ticker, name=name, side="BUY",
                    sector=sector, currency="USD", exchange=us_exchange,
                    guardrail=gr,
                    note=f"US 가드레일 차단: {gr.get('blocked_by')} — {gr.get('reason')}",
                    test_now=test_now))
                records += 1
                continue
            quote = get_quote(ticker)
            # 개선안 ①: 지정가 기준가(get_quote close = FDR 일봉 마지막 종가)의 날짜 — 기록 전용
            try:
                quote_date = (str(quote.get("date"))
                              if quote and quote.get("date") else None)
            except Exception:
                quote_date = None
            close = None if "error" in quote else quote.get("close")
            if close is None:
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "ERROR", ticker=ticker, name=name, side="BUY",
                    sector=sector, currency="USD", exchange=us_exchange,
                    note="US 현재가 조회 실패 — 주문서 생략",
                    test_now=test_now))
                records += 1
                continue
            price_usd = float(close)  # ⚠️ close의 통화 단위(USD 여부)는 첫 dry-run 실측에서 검증 (규칙 20)
            # 결함 ② (2026-10-17): 수량 1주 고정이라 1주 가격이 매수 1회 상한을 넘으면 주문서가 항상 에러다.
            # → 후보 단계에서 SKIPPED로 거르고 다음 후보로. 상한 값(tools._KIS_ORDER_LIMIT_USD)과
            #   주문서 단계의 상한 검사는 그대로 둔다(이중 안전장치). 비교식은 주문서 단계와 같은 round(가격×1, 2).
            _limit_usd = tools._KIS_ORDER_LIMIT_USD
            if round(price_usd * 1, 2) > _limit_usd:
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "SKIPPED", ticker=ticker, name=name, side="BUY",
                    qty=1, price=price_usd, sector=sector,
                    currency="USD", exchange=us_exchange,
                    guardrail=gr,
                    note=f"1주 가격 {price_usd:,.2f} USD가 상한 {_limit_usd:,.2f} USD 초과 — 주문서 생략",
                    test_now=test_now))
                records += 1
                continue
            draft = place_kis_order_us(ticker, "BUY", 1, price_usd, us_exchange,
                                       dry_run=True)  # 수량 1주 고정(관찰 단계) — dry_run 하드코딩
            # 결함 ① (2026-10-17): 주문서가 에러면 US_DRYRUN이 아니라 ERROR로 기록한다.
            # (9/30 SNDK 사례 — 에러 주문서가 US_DRYRUN으로 남아 결정값만 세면 정상 주문서로 읽혔음)
            if not isinstance(draft, dict) or "error" in draft:
                _us_err = (draft.get("error") if isinstance(draft, dict)
                           else f"주문서 응답 형식 오류: {type(draft).__name__}")
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "ERROR", ticker=ticker, name=name, side="BUY",
                    qty=1, price=price_usd, sector=sector,
                    currency="USD", exchange=us_exchange,
                    guardrail=gr,
                    order_draft=draft,
                    note=f"US 주문서 에러 — 주문서 생략: {_us_err}",
                    test_now=test_now))
                records += 1
                continue
            # ── 2026-11-06 D1–D7: 미국 실주문 1차 — 조건이 하나라도 안 맞으면 기존 dry-run 기록 ──
            us_skip = (_us_live_precheck(result, us_live_sent, now_inject)
                       if us_live["live"] else None)
            if not us_live["live"] or us_skip:
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "US_DRYRUN", ticker=ticker, name=name, side="BUY",
                    qty=1, price=price_usd, sector=sector,
                    currency="USD", exchange=us_exchange,
                    order_amount_usd=(draft.get("order", {}).get("estimated_amount_usd")
                                      if isinstance(draft, dict) else None),
                    guardrail=gr,
                    order_draft=draft,
                    note=("US dry-run 주문서. 국내 통계 카운터 미반영(records만)."
                          + (f" 실주문 생략: {us_skip}" if us_skip else "")),
                    test_now=test_now))
                records += 1
                us_drafted += 1  # 결함 ③: 정상 US_DRYRUN 주문서만 센다 (SKIPPED·ERROR·BLOCKED 제외)
                continue

            # ── 실주문 (D2 1주 · D3 지정가 · D4 미확인 잠금 · D5 체결 확인 뒤에만 장부) ──
            limit_price = _us_limit_price(price_usd)
            try:   # 개선안 ①: 기록 전용 1줄 — 실패해도 주문 흐름 무관
                print(f"  [US] 지정가 기준가: {ticker} {price_usd:.2f} USD "
                      f"(일봉 날짜 {quote_date}) → 지정가 {limit_price:.2f}")
            except Exception:
                pass
            execution = _execute_order_us(ticker, US_LIVE_QTY, limit_price, us_exchange)
            us_live_sent += 1   # 전송 시도 자체를 센다 — 같은 실행에서 다시 보내지 않는다
            book_log = None
            lock = None
            _no = (execution.get("summary") or {}).get("order_no") or ""
            if execution.get("success"):
                fill = _confirm_us_fill(_no, ticker, US_LIVE_QTY)
                if fill.get("filled"):
                    r = log_trade(
                        rule_tag=rule_tag, ticker=ticker, side="BUY",
                        qty=US_LIVE_QTY, price=fill["fill_price"],
                        reason=(f"[auto_trader {run_id}] 규칙 {rule_tag} 미국 자동매수 "
                                f"(지정가 {limit_price:,.2f} USD — 체결가 기록, 주문시점가 {price_usd:,.2f} USD)"),
                        sector=sector, source_rule=None,
                        order_no=_no or None, price_source="fill_avg", fill_reason=None,
                        currency="USD", exchange=us_exchange,
                    )
                    book_log = {"fill": fill,
                                "entries": [{"source_rule": None, "qty": US_LIVE_QTY, "result": r}],
                                "all_logged": "error" not in r}
                    decision = "US_LIVE_ORDER"
                    if "error" in r:   # 장부 기록 실패 — 보유와 장부가 어긋나므로 잠금
                        lock = _register_us_lock({"kind": "book_log_failed", "ticker": ticker,
                                                  "order_no": _no, "error": r.get("error"),
                                                  "rule_tag": rule_tag, "exchange": us_exchange,   # 2026-11-10 보완(4a) 기록용
                                                  "fill_price_usd": fill.get("fill_price"),
                                                  "order_date": _now_kst().strftime("%Y%m%d")})
                else:
                    book_log = {"fill": fill, "entries": [], "all_logged": False}
                    decision = "US_LIVE_UNFILLED"
                    lock = _register_us_lock({"kind": "unfilled", "ticker": ticker, "qty": US_LIVE_QTY,
                                              "limit_price_usd": limit_price, "order_no": _no,
                                              "reason": fill.get("reason"),
                                              # 2026-11-10 보완(4a): tools.py us_book이 장부 1건을 다시 만들 때 쓰는 정보
                                              "rule_tag": rule_tag, "name": name, "sector": sector,
                                              "exchange": us_exchange, "price_order_time_usd": price_usd,
                                              "order_date": _now_kst().strftime("%Y%m%d"),
                                              "run_id": run_id})
            elif execution.get("unknown"):
                decision = "US_LIVE_UNKNOWN"
                lock = _register_us_lock({"kind": "unknown", "ticker": ticker, "qty": US_LIVE_QTY,
                                          "limit_price_usd": limit_price,
                                          "rule_tag": rule_tag, "name": name, "exchange": us_exchange,   # 2026-11-10 보완(4a) 기록용
                                          "order_date": _now_kst().strftime("%Y%m%d"),
                                          "sent_at": (execution.get("summary") or {}).get("sent_at"),
                                          "error": (execution.get("summary") or {}).get("error")})
            else:
                decision = "ERROR"   # 전송 전 거절·API 오류 — 주문 안 나감, 잠금 없음
            execution["lock"] = lock
            _us_entry = _make_entry(
                run_id, rule_tag, decision, ticker=ticker, name=name, side="BUY",
                qty=US_LIVE_QTY, price=price_usd, sector=sector,
                currency="USD", exchange=us_exchange,
                order_amount_usd=round(limit_price * US_LIVE_QTY, 2),
                guardrail=gr, order_draft=draft, execution=execution, book_log=book_log,
                note=(f"[US LIVE] 규칙 {rule_tag} 미국 매수 지정가 {limit_price:,.2f} USD "
                      f"(현재가 {price_usd:,.2f} +{US_LIMIT_MARKUP_PCT}% 이내) — 결과 {decision}"
                      + (" / ⛔ 미국 잠금 기록" if lock else "")
                      + (" / ⚠️ 장부 기록 실패 — 수동 확인 필요" if book_log and book_log["entries"]
                         and not book_log["all_logged"] else "")),
                test_now=test_now)
            try:   # 개선안 ①: 주문 전송 뒤 코드 — 절대 예외를 내지 않게 감쌈
                _us_entry["quote_date"] = quote_date
                _us_entry["quote_source"] = "fdr_daily_close"
            except Exception:
                pass
            _append_dryrun_log(_us_entry)
            records += 1
            us_drafted += 1
            orders.append(_order_brief(
                ticker, name, "BUY", US_LIVE_QTY,
                book_log["fill"]["fill_price"] if book_log and book_log["fill"].get("filled") else limit_price,
                execution, currency="USD"))
            if lock is not None:
                print(f"  ⛔ 미국 실주문 {decision}({ticker}) → 미국 잠금 기록, 이후 미국 실주문 중단")
            continue
        if market != "KR":
            _append_dryrun_log(_make_entry(
                run_id, rule_tag, "SKIPPED", ticker=ticker, name=name, side="BUY",
                sector=sector,
                note="비KR 종목(US_MODE off 포함) — 국내 주문서 생략",
                test_now=test_now))
            records += 1
            continue

        # ── 4. 가격 조회 → 수량 환산 ────────────────────────────
        quote = get_quote(ticker)
        if "error" in quote or quote.get("close") is None:
            _append_dryrun_log(_make_entry(
                run_id, rule_tag, "ERROR", ticker=ticker, name=name, side="BUY",
                sector=sector,
                note=f"가격 조회 실패: {quote.get('error', 'close 없음')}",
                test_now=test_now))
            records += 1
            continue

        price = float(quote["close"])
        qty = size_buy_order(budget_per_order_krw, price)
        if qty < 1:
            _append_dryrun_log(_make_entry(
                run_id, rule_tag, "SKIPPED", ticker=ticker, name=name, side="BUY",
                price=price, sector=sector,
                note=f"고가주 1주 예외 상한 {HIGH_PRICE_SINGLE_SHARE_CAP_KRW:,}원 초과 — 매수 불가 (현재가 {price:,.0f}원)",
                test_now=test_now))
            records += 1
            continue

        order_amount = int(qty * price)

        # ── 5. 가드레일 검사 (오늘 누적 + 이번 세션 누적) ───────
        # 결정 3 — 횟수는 A+B 합산, 금액 한도는 규칙별(자금 배분 계획)
        gr = check_guardrails(
            ticker, order_amount,
            side="BUY",
            sector=sector,
            accumulated_krw=rule_stats["accumulated_krw"] + session_accum,
            ticker_accumulated_krw=rule_stats["by_ticker"].get(ticker, 0)
                                   + session_by_ticker.get(ticker, 0),
            sector_accumulated_krw=rule_stats["by_sector"].get(sector, 0)
                                   + session_by_sector.get(sector, 0),
            daily_trades=stats["daily_buy_trades"] + session_trades,
            daily_pnl_pct=ks["daily_pnl_pct"],
            cumulative_pnl_pct=ks["cumulative_pnl_pct"],
            now=now_inject,
        )
        if "error" in gr:
            _append_dryrun_log(_make_entry(
                run_id, rule_tag, "ERROR", ticker=ticker, name=name, side="BUY",
                qty=qty, price=price, order_amount_krw=order_amount, sector=sector,
                note=f"가드레일 검사 자체 실패: {gr['error']}", test_now=test_now))
            records += 1
            continue

        if not gr.get("passed"):
            _append_dryrun_log(_make_entry(
                run_id, rule_tag, "BLOCKED", ticker=ticker, name=name, side="BUY",
                qty=qty, price=price, order_amount_krw=order_amount, sector=sector,
                guardrail=gr,
                note=f"가드레일 차단: {gr.get('blocked_by')} — {gr.get('reason')}",
                test_now=test_now))
            records += 1
            continue

        # ── 6. 주문서 작성 (dry_run=True 고정 — 실제 주문 아님) ──
        draft = _draft_order(ticker, "BUY", qty)
        if "error" in draft:
            _append_dryrun_log(_make_entry(
                run_id, rule_tag, "ERROR", ticker=ticker, name=name, side="BUY",
                qty=qty, price=price, order_amount_krw=order_amount, sector=sector,
                guardrail=gr, note=f"주문서 작성 실패: {draft['error']}",
                test_now=test_now))
            records += 1
            continue

        # ── 6-1. 승인 모드 (작업 3-c, 설계 확정 A) — 기본값은 거절 ──
        if APPROVAL_REQUIRED:
            approval = _ask_approval(rule_tag, ticker, name, "BUY", qty, price,
                                     order_amount, cand.get("reason", ""), gr, draft)
        else:
            approval = {"required": False, "note": "승인 면제 모드 — 승인 절차 없음"}
        approved = approval.get("approved", True)

        # ── 6-2. 실주문 게이트 (진입 커밋) — 0단계 세트에서는 절대 진입하지 않는다 ──
        execution = None
        if approved and MASTER_ENABLE and not DRY_RUN:
            execution = _execute_order(ticker, "BUY", qty)

        # 장부 기록 — 실행이 "성공"했을 때만 (주문이 안 나갔으면 장부에 적지 않는다)
        book_log = None
        if execution is not None and execution.get("success"):
            # 안건 2: 체결평균가 조회 — 실패 시 fail-open(기존 주문시점 현재가로 기록)
            fill = get_kis_fill_price(
                execution.get("summary", {}).get("order_no", ""), ticker, qty)
            prev_str = f"{price:,.0f}원" if isinstance(price, (int, float)) else "미상"
            if fill.get("success"):
                record_price = fill["fill_price"]
                price_note   = f"(시장가 — 체결평균가 기록, 주문시점가 {prev_str})"
            else:
                record_price = price
                price_note   = (f"(시장가 — 기록가는 주문시점 현재가 / "
                                f"체결가 조회 실패: {fill.get('reason')})")
            if execution.get("recovered"):   # 2026-09-30 결정 2
                price_note += " / 응답 시간 초과 → 체결 조회로 주문 확인"
            r = log_trade(
                rule_tag=rule_tag, ticker=ticker, side="BUY",
                qty=qty, price=record_price,
                reason=f"[auto_trader {run_id}] 규칙 {rule_tag} 자동매수 {price_note}",
                sector=sector, source_rule=None,
                # ③ 방안 B: 사후 보정용 필드 — 주문번호·가격 출처·조회 실패 사유
                order_no=execution.get("summary", {}).get("order_no") or None,
                price_source="fill_avg" if fill.get("success") else "order_time",
                fill_reason=None if fill.get("success") else fill.get("reason"),
            )
            book_log = {"fill": fill,
                        "entries": [{"source_rule": None, "qty": qty, "result": r}],
                        "all_logged": "error" not in r}

        _append_dryrun_log(_make_entry(
            run_id, rule_tag, "ORDER_DRAFTED", ticker=ticker, name=name, side="BUY",
            qty=qty, price=price, order_amount_krw=order_amount, sector=sector,
            guardrail=gr, order_draft=draft, approval=approval, execution=execution,
            book_log=book_log,
            note=(f"[DRY RUN] 규칙 {rule_tag} 매수 주문서 작성 — 실제 전송 안 됨. "
                  if DRY_RUN else
                  f"[LIVE] 규칙 {rule_tag} 매수 주문서 작성 — 실행 결과는 execution 필드 참조. ")
                 + f"근거: {cand.get('reason', '')}"
                 + (f" / 승인 결정: {'승인' if approved else '거절'}"
                    if approval.get("required", True) else " / 승인 면제")
                 + (" / ⚠️ 장부 기록 실패 — 수동 확인 필요" if book_log and not book_log["all_logged"] else ""),
            test_now=test_now))
        records += 1
        drafted += 1
        orders.append(_order_brief(ticker, name, "BUY", qty,
                                   book_log["fill"]["fill_price"] if book_log and book_log["fill"].get("success") else price,
                                   execution))  # 후보 ⑦

        if not approved:
            rejected_count += 1
            # 거절된 주문서는 (3단계라면) 집행되지 않으므로 세션 누적에 더하지 않는다.
            # → 다음 후보의 가드레일 판정이 3단계 실제 동작과 같아진다 (거절도 관찰 데이터).
            continue
        approved_count += 1

        # 세션 누적 갱신 (승인 통과분만)
        session_accum += order_amount
        session_by_ticker[ticker] = session_by_ticker.get(ticker, 0) + order_amount
        session_by_sector[sector] = session_by_sector.get(sector, 0) + order_amount
        session_trades += 1

        # ── 7. 결과 미확인 → 이 회차 남은 후보 중단 (2026-09-30 결정 3) ──
        if execution is not None and execution.get("unknown") and not execution.get("success"):
            n_total = len(candidates)
            rest_list = candidates[idx:]
            for k, rest in enumerate(rest_list, start=idx + 1):
                _append_dryrun_log(_make_entry(
                    run_id, rule_tag, "SKIPPED", ticker=rest.get("ticker", ""), name=rest.get("name", ""),
                    side="BUY", sector=rest.get("sector") or "기타/미분류",
                    note=f"결과 미확인 주문({ticker}) 발생 → 이 회차 남은 후보 중단 — 순위 {k}/{n_total}",
                    test_now=test_now))
                records += 1
            unknown_stop = {"ticker": ticker, "skipped": len(rest_list)}
            print(f"  ⛔ 결과 미확인({ticker}) → 규칙 {rule_tag} 남은 후보 {len(rest_list)}종목 중단")
            break

    return {"run_id": run_id, "rule_tag": rule_tag,
            "candidates": len(candidates), "records": records, "drafted": drafted,
            "us_drafted": us_drafted,  # 결함 ③
            "us_live_sent": us_live_sent,  # 2026-11-06 D2
            "approved": approved_count, "rejected": rejected_count,
            "orders": orders,  # 후보 ⑦
            "truncated": truncated,  # 후보 ⑥
            "unknown_stop": unknown_stop}  # 2026-09-30 결정 3


# ═══════════════════════════════════════════════
# 매도 파이프라인 (규칙 SELL — 손절/익절)
# ═══════════════════════════════════════════════

def run_sell_rule(test_now: str | None = None) -> dict:
    """
    매도 규칙 1회 dry-run 실행. 실제 주문은 절대 나가지 않는다.
    rule_tag는 처음부터 정식 "SELL" 태그를 쓴다 (MANUAL 임시 방편 폐기).
    """
    _assert_phase_config()
    run_id = f"sell-{uuid.uuid4().hex[:8]}"
    now_inject = _parse_test_now(test_now)

    # ── 0-0. 같은 실행의 결과 미확인 검사 (2026-09-30 결정 3 — 그 회차 남은 주문은 매수·매도 모두 중단) ──
    # 이번 실행(메모리 표시)에서 생긴 미확인만 막는다. 이전 실행이 남긴 잠금 파일은 매도를 막지 않는다.
    lock = _unknown_lock_status()
    if lock is not None and lock.get("source") == "process":
        msg = ("이번 실행에서 결과 미확인 주문 발생 → 이 회차 매도 중단 "
               "(다음 회차 매도는 계속). KIS 앱 대조·장부 보정 필요")
        print(f"  ⛔ [SELL] {msg}")
        _append_dryrun_log(_make_entry(run_id, "SELL", "BLOCKED", side="SELL", note=msg,
                                       test_now=test_now))
        return {"run_id": run_id, "error": msg}

    # ── 0. 킬 스위치 상태 갱신 (작업 1-b 배선 — 판단은 check_guardrails가 한다) ──
    ks = update_kill_switch_state(now=now_inject)
    if "error" in ks:
        # fail-safe: 킬 스위치 입력을 못 구하면 진행하지 않는다 (누적치 집계 실패와 동일 철학)
        entry = _make_entry(run_id, "SELL", "ERROR",
                            note=f"킬 스위치 상태 갱신 실패 → 진행 중단: {ks['error']}",
                            test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": ks["error"]}
    _print_kill_switch_line("SELL", ks)  # 후보 ② 회차 시작 킬스위치 1줄

    # ── 1. 매도 규칙 평가 (판단/제안만) ─────────────────────────
    result = evaluate_sell_rules()
    if "error" in result:
        entry = _make_entry(run_id, "SELL", "ERROR",
                            note=f"매도 규칙 평가 실패: {result['error']}", test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": result["error"]}

    sell_candidates = list(result.get("stop_loss", [])) + list(result.get("take_profit", []))
    summary = result.get("summary", {})
    deferred = result.get("stop_loss_deferred", [])
    hold_items = list(result.get("hold", {}).get("items", []))  # 후보 ④
    records = 0

    # ── 1-1. 평가 요약 기록 (관찰 데이터) ───────────────
    # 후보가 0개여도 stop_loss_deferred는 있을 수 있으므로 후보 없음 판정보다 먼저 기록한다.
    _append_dryrun_log(_make_entry(
        run_id, "SELL", "EVAL_SUMMARY", side="SELL",
        eval_summary={
            "kill_switch":              _kill_switch_snapshot(ks),  # 후보 ②
            "stop_loss_count":          summary.get("stop_loss_count"),
            "take_profit_count":        summary.get("take_profit_count"),
            "stop_loss_deferred_count": summary.get("stop_loss_deferred_count"),
            # 2026-12-11: 실제 손절·익절 후보 내용도 기록 (국내+미국, 관찰 데이터)
            "stop_loss": [
                {"ticker": c.get("ticker"), "name": c.get("name"), "market": c.get("market"),
                 "profit_loss_pct": c.get("profit_loss_pct"), "reason": c.get("reason"),
                 "trend_note": c.get("trend_note")}
                for c in result.get("stop_loss", [])
            ],
            "take_profit": [
                {"ticker": c.get("ticker"), "name": c.get("name"), "market": c.get("market"),
                 "profit_loss_pct": c.get("profit_loss_pct"), "reason": c.get("reason"),
                 "trend_note": c.get("trend_note")}
                for c in result.get("take_profit", [])
            ],
            "stop_loss_deferred": [
                {"ticker": d.get("ticker"), "name": d.get("name"),
                 "profit_loss_pct": d.get("profit_loss_pct"),
                 "trend_note": d.get("trend_note")}
                for d in deferred
            ],
            "hold_count": summary.get("hold_count"),  # 후보 ④
            "hold": [
                {"ticker": h.get("ticker"), "name": h.get("name"),
                 "profit_loss_pct": h.get("profit_loss_pct")}
                for h in hold_items
            ],
        },
        note="매도 규칙 평가 요약 (stop_loss·take_profit·stop_loss_deferred·hold 포함 — 관찰 데이터)",
        test_now=test_now))
    records += 1
    if hold_items:  # 후보 ④ 보유 유지 종목 1줄
        _hold_txt = ", ".join(
            f"{h.get('ticker')} {h.get('name')}({h.get('profit_loss_pct'):+.2f}%)"
            if isinstance(h.get("profit_loss_pct"), (int, float))
            else f"{h.get('ticker')} {h.get('name')}(—)"
            for h in hold_items)
        print(f"  📌 보유 유지 {len(hold_items)}종목: {_hold_txt}")

    # ── 1-2. 자동매매 장부 조회 (작업 3-b, C-1: 자동매매는 자동매매가 산 것만 판다) ──
    # fail-safe: 장부 재생 실패(로그 불일치)는 킬 스위치 실패와 동일 — 이 사이클 매도 전부 중단.
    book = get_auto_trade_positions()
    if "error" in book:
        entry = _make_entry(run_id, "SELL", "ERROR",
                            note=f"자동매매 장부 조회 실패 → 매도 전체 중단: {book['error']}",
                            test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": book["error"], "records": records}

    combined_pos = book.get("combined", {}).get("positions", {})
    rule_a_pos = book.get("by_rule", {}).get("A", {}).get("positions", {})
    rule_b_pos = book.get("by_rule", {}).get("B", {}).get("positions", {})

    if not sell_candidates:
        entry = _make_entry(run_id, "SELL", "SKIPPED",
                            note="손절/익절 후보 없음", test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "rule_tag": "SELL", "drafted": 0, "records": records + 1, "note": "후보 없음"}

    # ── 2. 보유 수량·현재가 확보 (후보에는 수량이 없다) ─────────
    balance = get_kis_balance()
    if "error" in balance:
        entry = _make_entry(run_id, "SELL", "ERROR",
                            note=f"잔고 조회 실패 → 진행 중단: {balance['error']}",
                            test_now=test_now)
        _append_dryrun_log(entry)
        return {"run_id": run_id, "error": balance["error"]}

    holdings_by_ticker = {h.get("ticker"): h for h in balance.get("holdings", [])}

    drafted = 0
    session_trades = 0
    approved_count = 0
    rejected_count = 0
    orders: list[dict] = []  # 후보 ⑦ 실행 요약용
    unknown_stop: dict | None = None  # 2026-09-30 결정 3

    for s_idx, cand in enumerate(sell_candidates, start=1):
        ticker = cand.get("ticker", "")
        name = cand.get("name", "")
        reason = cand.get("reason", "")

        # ── 3. 시장 분기 (9/12 안건 ④-D: US 매도는 보유 발생 후 활성화) ──
        market = cand.get("market")
        if market != "KR":
            if market == "US" and US_MODE in ("dry_run", "live"):   # 2026-11-10 보완(1): live에서도 같은 문구
                # 2026-12-11: 수익률·사유를 문구에 남긴다 (앱 값과 대조용 — 판단 로직 무변경)
                _pl = cand.get("profit_loss_pct")
                _pl_txt = f"{_pl:+.2f}%" if isinstance(_pl, (int, float)) else "(—)"
                _note = ("US 매도 후보 — 미국 매도 실주문은 2차 범위(2026-11-06 D1·D8), 지금은 주문서 없이 기록만"
                         f" — {_pl_txt} · {reason}")
                _cur = "USD"
            else:
                _note = f"비KR 종목(US_MODE off 포함) — 매도 주문서 생략 ({reason})"
                _cur = "KRW"
            _append_dryrun_log(_make_entry(
                run_id, "SELL", "SKIPPED", ticker=ticker, name=name, side="SELL",
                currency=_cur, exchange=cand.get("exchange"),
                note=_note, test_now=test_now))
            records += 1
            continue

        # ── 3-1. C-1 필터: 자동매매 장부에 없는 종목(수동 보유분)은 팔지 않는다 ──
        # 조용히 버리지 않고 로그에 남긴다 (관찰 데이터).
        auto_pos = combined_pos.get(ticker)
        auto_qty = int(auto_pos["qty"]) if auto_pos else 0
        if auto_qty < 1:
            _append_dryrun_log(_make_entry(
                run_id, "SELL", "SKIPPED", ticker=ticker, name=name, side="SELL",
                note=f"자동매매 장부에 없음 — 수동 보유분은 사람이 직접 관리 ({reason})",
                test_now=test_now))
            records += 1
            continue

        holding = holdings_by_ticker.get(ticker)
        account_qty = int(holding.get("qty") or 0) if holding else 0
        # C-1: 매도 수량 상한 = 자동매매 장부 수량 (계좌 전량 아님)
        qty = size_sell_order(min(account_qty, auto_qty))
        price = float(holding.get("current_price") or 0) if holding else 0.0
        if qty < 1 or price <= 0:
            _append_dryrun_log(_make_entry(
                run_id, "SELL", "ERROR", ticker=ticker, name=name, side="SELL",
                note="잔고에서 보유 수량/현재가를 찾지 못함", test_now=test_now))
            records += 1
            continue

        order_amount = int(qty * price)

        # ── 4. 가드레일 검사 ────────────────────────────────────
        # 재검토 ② — side="SELL": 금액 검사 3종 면제, 거래일·거래시간·kill switch만 적용.
        gr = check_guardrails(
            ticker, order_amount,
            side="SELL",
            sector=None,
            accumulated_krw=0,
            ticker_accumulated_krw=0,
            sector_accumulated_krw=0,
            # 설계 결정 1: 매도는 하루 5회 상한 제외 (리스크 축소 행위)
            daily_trades=0,
            # 킬 스위치는 매도에도 적용 — 재검토 ② 결정. 발동 시 보유분 정리는 사람 몫
            daily_pnl_pct=ks["daily_pnl_pct"],
            cumulative_pnl_pct=ks["cumulative_pnl_pct"],
            now=now_inject,
        )
        if "error" in gr:
            _append_dryrun_log(_make_entry(
                run_id, "SELL", "ERROR", ticker=ticker, name=name, side="SELL",
                qty=qty, price=price, order_amount_krw=order_amount,
                note=f"가드레일 검사 자체 실패: {gr['error']}", test_now=test_now))
            records += 1
            continue

        if not gr.get("passed"):
            _append_dryrun_log(_make_entry(
                run_id, "SELL", "BLOCKED", ticker=ticker, name=name, side="SELL",
                qty=qty, price=price, order_amount_krw=order_amount, guardrail=gr,
                note=f"가드레일 차단: {gr.get('blocked_by')} — {gr.get('reason')} ({reason})",
                test_now=test_now))
            records += 1
            continue

        # ── 5. 주문서 작성 (dry_run=True 고정 — 실제 주문 아님) ──
        draft = _draft_order(ticker, "SELL", qty)
        if "error" in draft:
            # 예: 전량 매도 금액이 place_kis_order 상한(100만 원)을 넘는 경우도 여기 기록된다.
            _append_dryrun_log(_make_entry(
                run_id, "SELL", "ERROR", ticker=ticker, name=name, side="SELL",
                qty=qty, price=price, order_amount_krw=order_amount, guardrail=gr,
                note=f"주문서 작성 실패: {draft['error']} ({reason})", test_now=test_now))
            records += 1
            continue

        # C-2: 주문은 1건, 기록은 A/B 분할 준비 (log_trade 배선은 진입 커밋 이후)
        split = _split_sell_qty(
            qty,
            int(rule_a_pos.get(ticker, {}).get("qty", 0)),
            int(rule_b_pos.get(ticker, {}).get("qty", 0)),
        )

        # ── 5-1. 승인 모드 (작업 3-c, 설계 확정 A) — 기본값은 거절 ──
        if APPROVAL_REQUIRED:
            approval = _ask_approval("SELL", ticker, name, "SELL", qty, price,
                                     order_amount, reason, gr, draft)
        else:
            approval = {"required": False, "note": "승인 면제 모드 — 승인 절차 없음"}
        approved = approval.get("approved", True)

        # ── 5-2. 실주문 게이트 (진입 커밋) — 0단계 세트에서는 절대 진입하지 않는다 ──
        execution = None
        if approved and MASTER_ENABLE and not DRY_RUN:
            execution = _execute_order(ticker, "SELL", qty)

        # 장부 기록 — C-2: 주문은 1건이지만 장부는 rule_split대로 A/B 각각 기록
        book_log = None
        if execution is not None and execution.get("success"):
            # 안건 2: 체결평균가 조회 — 실패 시 fail-open(기존 주문시점 현재가로 기록)
            # 조회는 주문 1건당 1회(전량 qty 기준), 결과는 A/B 분할 기록에 동일 적용.
            fill = get_kis_fill_price(
                execution.get("summary", {}).get("order_no", ""), ticker, qty)
            prev_str = f"{price:,.0f}원" if isinstance(price, (int, float)) else "미상"
            if fill.get("success"):
                record_price = fill["fill_price"]
                price_note   = f"(시장가 — 체결평균가 기록, 주문시점가 {prev_str})"
            else:
                record_price = price
                price_note   = (f"(시장가 — 기록가는 주문시점 현재가 / "
                                f"체결가 조회 실패: {fill.get('reason')})")
            if execution.get("recovered"):   # 2026-09-30 결정 2
                price_note += " / 응답 시간 초과 → 체결 조회로 주문 확인"
            entries = []
            for src in ("A", "B"):
                part_qty = int(split.get(src, 0))
                if part_qty < 1:
                    continue  # 0주 분할은 기록 생략 (log_trade가 qty<1을 거절)
                r = log_trade(
                    rule_tag="SELL", ticker=ticker, side="SELL",
                    qty=part_qty, price=record_price,
                    reason=f"[auto_trader {run_id}] 매도 규칙 자동매도 — {reason} {price_note}",
                    sector=None, source_rule=src,
                    # ③ 방안 B: 사후 보정용 필드 — A/B 분할 레코드에 같은 주문번호 기록
                    order_no=execution.get("summary", {}).get("order_no") or None,
                    price_source="fill_avg" if fill.get("success") else "order_time",
                    fill_reason=None if fill.get("success") else fill.get("reason"),
                )
                entries.append({"source_rule": src, "qty": part_qty, "result": r})
            book_log = {"fill": fill, "entries": entries,
                        "all_logged": all("error" not in e["result"] for e in entries)}

        _append_dryrun_log(_make_entry(
            run_id, "SELL", "ORDER_DRAFTED", ticker=ticker, name=name, side="SELL",
            qty=qty, price=price, order_amount_krw=order_amount,
            guardrail=gr, order_draft=draft, rule_split=split, approval=approval,
            execution=execution, book_log=book_log,
            note=(f"[DRY RUN] 매도 규칙 주문서 작성 (전량) — 실제 전송 안 됨. 근거: {reason}"
                  if DRY_RUN else
                  f"[LIVE] 매도 규칙 주문서 작성 (전량) — 실행 결과는 execution 필드 참조. 근거: {reason}")
                 + f" / C-2 분할: A={split['A']} B={split['B']}"
                 + (f" / 승인 결정: {'승인' if approved else '거절'}"
                    if approval.get("required", True) else " / 승인 면제")
                 + (" / ⚠️ 장부 기록 실패 — 수동 확인 필요" if book_log and not book_log["all_logged"] else ""),
            test_now=test_now))
        records += 1
        drafted += 1
        orders.append(_order_brief(ticker, name, "SELL", qty,
                                   book_log["fill"]["fill_price"] if book_log and book_log["fill"].get("success") else price,
                                   execution))  # 후보 ⑦
        if approved:
            approved_count += 1
            session_trades += 1
        else:
            rejected_count += 1

        # 2026-09-30 결정 3: 결과 미확인 → 이 회차 남은 매도 후보 중단 (다음 회차 매도는 계속)
        if execution is not None and execution.get("unknown") and not execution.get("success"):
            rest_list = sell_candidates[s_idx:]
            for rest in rest_list:
                _append_dryrun_log(_make_entry(
                    run_id, "SELL", "SKIPPED", ticker=rest.get("ticker", ""), name=rest.get("name", ""),
                    side="SELL",
                    note=f"결과 미확인 주문({ticker}) 발생 → 이 회차 남은 매도 후보 중단",
                    test_now=test_now))
                records += 1
            unknown_stop = {"ticker": ticker, "skipped": len(rest_list)}
            print(f"  ⛔ 결과 미확인({ticker}) → 매도 남은 후보 {len(rest_list)}종목 중단")
            break

    return {"run_id": run_id, "rule_tag": "SELL",
            "candidates": len(sell_candidates), "records": records, "drafted": drafted,
            "approved": approved_count, "rejected": rejected_count,
            "orders": orders,  # 후보 ⑦
            "unknown_stop": unknown_stop}  # 2026-09-30 결정 3


# ═══════════════════════════════════════════════
# 진입점
# ═══════════════════════════════════════════════

def main() -> None:
    sys.stdout = _TimestampedStream(sys.stdout)  # 후보 ① 라인 타임스탬프
    sys.stderr = _TimestampedStream(sys.stderr)
    _assert_phase_config()

    parser = argparse.ArgumentParser(
        description="stock-agent 0단계 자동매매 조립 프로그램 (dry-run 전용 — 실제 주문 없음)")
    parser.add_argument("--rule", default="ALL", choices=["A", "B", "SELL", "ALL"],
                        help="실행할 규칙 (기본 ALL = A → B → SELL)")
    parser.add_argument("--market", default="KR", choices=["KR", "US", "ALL"],
                        help="매수 규칙 대상 시장 (기본 KR — 주문서는 어차피 국내 전용)")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET_PER_ORDER_KRW,
                        help=f"매수 1건당 예산(원, 기본 {DEFAULT_BUDGET_PER_ORDER_KRW:,})")
    parser.add_argument("--universe-limit", type=int, default=None,
                        help="스크리닝 유니버스 종목 수 제한 (빠른 테스트용, 예: 5)")
    parser.add_argument("--max-orders", type=int, default=DEFAULT_MAX_ORDERS_PER_RULE,
                        help=f"규칙당 주문서 최대 건수 (기본 {DEFAULT_MAX_ORDERS_PER_RULE})")
    parser.add_argument("--test-now", default=None,
                        help='가드레일 시각 주입 (테스트 전용, 예: "2026-07-15T10:00" — KST로 간주, 로그에 기록됨)')
    args = parser.parse_args()

    if args.budget > tools._KIS_ORDER_LIMIT_KRW:
        print(f"⚠️  예산 {args.budget:,}원이 place_kis_order 상한"
              f"({tools._KIS_ORDER_LIMIT_KRW:,}원)을 넘습니다. 주문서 작성이 거부될 수 있습니다.")

    # ── 실주문 세트 전용 시작 검사 (0단계 세트에서는 호출조차 하지 않는다) ──
    if _is_live_mode():
        if PHASE == 4:
            _check_phase4_confirm()     # .env PHASE4_CONFIRM 핀 검사
            _announce_phase4_start()    # 경고 배너만 — 타이핑 관문 없음 (무인 실행 지원)
        else:
            _check_phase3_confirm()   # .env PHASE3_CONFIRM 확인 문구
            _confirm_live_start()     # 경고 배너 + 사람이 확인 문구 직접 타이핑

    print("=" * 60)
    if _is_live_mode() and PHASE == 4:
        print("auto_trader v5 — 🔴 4단계 승인 면제 모드 (주문서는 y/n 없이 실제 전송됩니다)")
    elif _is_live_mode():
        print(f"auto_trader v5 — 🔴 {PHASE}단계 실주문 모드 (승인된 주문서는 실제 전송됩니다)")
    else:
        print("auto_trader v5 — 0단계 DRY RUN 전용 (실제 주문 없음)")
    print(f"PHASE={PHASE} / MASTER_ENABLE={MASTER_ENABLE} / DRY_RUN={DRY_RUN}")
    if args.market in ("US", "ALL"):   # 2026-11-06 D7
        _st = _us_live_status()
        print(f"US_MODE={US_MODE} → "
              + ("🔴 미국 실주문 1차(매수만 · 하루 1건 · 1주 · 지정가 현재가+0.5% 이내)" if _st["live"]
                 else "미국 주문 전송 없음(dry-run 기록만)")
              + f" — {_st['reason']}")
    print(f"기록 파일: {DRYRUN_LOG_PATH}")
    print("=" * 60)

    summaries = []
    if args.rule in ("A", "ALL"):
        print("\n▶ 매수 규칙 A (점수 집중) dry-run 시작...")
        summaries.append(run_buy_rule("A", args.market, args.budget,
                                      args.universe_limit, args.max_orders, args.test_now))
    if args.rule in ("B", "ALL"):
        print("\n▶ 매수 규칙 B (분산 채우기) dry-run 시작...")
        summaries.append(run_buy_rule("B", args.market, args.budget,
                                      args.universe_limit, args.max_orders, args.test_now))
    if args.rule in ("SELL", "ALL"):
        print("\n▶ 매도 규칙 (손절/익절) dry-run 시작...")
        summaries.append(run_sell_rule(args.test_now))

    print("\n" + "=" * 60)
    print("실행 요약")
    print("=" * 60)
    for s in summaries:
        if "error" in s:
            print(f"  [{s.get('run_id', '?')}] ❌ 에러: {s['error']}")
        else:
            print(f"  [{s['run_id']}] 규칙 {s.get('rule_tag', '?')}: "
                  f"후보 {s.get('candidates', 0)}건 / 기록 {s.get('records', 0)}건 / "
                  f"주문서 {s.get('drafted', 0)}건 ({'전부 dry-run' if DRY_RUN else '실주문 모드'})"
                  + ((f" — 승인 {s.get('approved', 0)}건 · 거절 {s.get('rejected', 0)}건"
                      if APPROVAL_REQUIRED else
                      f" — 전송 {s.get('approved', 0)}건 (승인 면제)")
                     if s.get('drafted', 0) else ""))
            for o in s.get("orders", []):  # 후보 ⑦ 종목당 1줄
                _p = o.get("price")
                _p_txt = ((f"@{_p:,.2f} USD" if o.get("currency") == "USD" else f"@{_p:,.0f}")
                          if isinstance(_p, (int, float)) else "@—")
                _no = o.get("order_no")
                print(f"    └ {o.get('side')} {o.get('ticker')} {o.get('name')} "
                      f"{o.get('qty')}주 {_p_txt} "
                      f"{('전송✓' + ('(응답 지연 후 확인)' if o.get('recovered') else '')) if o.get('sent') else ('결과 미확인⚠' if o.get('unknown') else '미전송')}"
                      f"{' 주문번호 ' + str(_no) if _no else ''}")
    print(f"\n상세 기록: {DRYRUN_LOG_PATH}")
    _lk = _unknown_lock_status()   # 2026-09-30 결정 3
    if _lk is not None:
        print(f"⛔ 결과 미확인 주문 잠금 활성 — {ORDER_UNKNOWN_LOCK_PATH} "
              "(다음 회차부터 매수 차단, 매도는 계속). KIS 앱 대조·장부 보정 후 파일을 logs/로 옮겨 해제하세요.")
    if _us_lock_status() is not None:   # 2026-11-06 D4·D5
        print(f"⛔ 미국 실주문 잠금 활성 — {ORDER_UNKNOWN_LOCK_US_PATH} "
              "(미국 실주문 중단, dry-run 기록·국내는 계속). KIS 앱 대조 후 파일을 logs/로 옮겨 해제하세요.")
    if _is_live_mode() and PHASE == 4:
        print("🔴 4단계 승인 면제 모드로 실행되었습니다. 실제 전송 결과는 각 기록의 execution 필드를 확인하세요.")
    elif _is_live_mode():
        print(f"🔴 {PHASE}단계 실주문 모드로 실행되었습니다. 실제 전송 결과는 각 기록의 execution 필드를 확인하세요.")
    else:
        print("⚠️  이 프로그램은 0단계 관찰용입니다. 실제 주문은 단 1건도 전송되지 않았습니다.")


if __name__ == "__main__":
    main()
