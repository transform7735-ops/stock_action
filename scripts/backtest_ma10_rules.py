"""
10주선 규칙 매매 백테스트 — 주간 수급 보고서에 오른 종목으로 '매수한다·보유한다·매도한다' 검증.

규칙 (기본값)
    매수  : 주봉 종가가 10주선을 아래→위로 돌파한 주가 확정되면 다음 거래일 시가에 매수
    익절  : 매수가 대비 +15% (장중 고가 도달 시 그 가격, 시가가 이미 넘으면 시가)
    손절  : 매수가 대비 -8%  (장중 저가 도달 시 그 가격, 시가가 이미 밑이면 시가)
            같은 날 익절·손절 가격이 모두 닿으면 보수적으로 손절로 본다
    이탈  : 매주 마지막 거래일(보통 금요일) 종가가 그 주 10주선 아래면 종가에 매도
    재진입: 매도 후 다시 아래→위 돌파가 나오면 다시 매수
    미청산: 종료일 종가로 평가
    비용  : 왕복 --cost %(기본 0.25) 차감

변형 (--include-above)
    시작 주에 이미 10주선 위에 있던 종목도 시작 주 확정 후 매수한 것으로 본다

사용법
    python scripts/backtest_ma10_rules.py --start 2026-10-12 --end 2026-12-09
    python scripts/backtest_ma10_rules.py --prices-csv 시세.csv   # 미리 받은 일봉으로
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from analyze_supply_ma10 import load_prices, to_weekly  # noqa: E402

log = logging.getLogger("ma10_rules")

# 노션 '26 10월 둘째주 수급 분석 (2026-W41)' 페이지 종목 (신호판 22 + 6주 누적 상위 10 중 추가 6)
UNIVERSE = {
    "006400": ("삼성SDI", "신호판"), "402340": ("SK스퀘어", "신호판"),
    "373220": ("LG에너지솔루션", "신호판"), "036930": ("주성엔지니어링", "신호판"),
    "096770": ("SK이노베이션", "신호판"), "058470": ("리노공업", "신호판"),
    "007660": ("이수페타시스", "신호판"), "011070": ("LG이노텍", "신호판"),
    "005930": ("삼성전자", "신호판"), "000990": ("DB하이텍", "신호판"),
    "039030": ("이오테크닉스", "신호판"), "272210": ("한화시스템", "신호판"),
    "000150": ("두산", "신호판"), "222800": ("심텍", "신호판"),
    "009540": ("HD한국조선해양", "신호판"), "098460": ("고영", "신호판"),
    "051910": ("LG화학", "신호판"), "278470": ("에이피알", "신호판"),
    "010950": ("S-Oil", "신호판"), "036570": ("NC", "신호판"),
    "018880": ("한온시스템", "신호판"), "281820": ("케이씨텍", "신호판"),
    "316140": ("우리금융지주", "6주누적"), "047050": ("포스코인터내셔널", "6주누적"),
    "000660": ("SK하이닉스", "6주누적"), "009150": ("삼성전기", "6주누적"),
    "005935": ("삼성전자우", "6주누적"), "042700": ("한미반도체", "6주누적"),
}


# 시장 국면: KODEX 200(069500) 주봉 종가가 10주선 아래면 약세. {주말일: 약세여부}
MARKET_PROXY = "069500"
MARKET_WEAK: dict = {}


def market_weak_before(day) -> bool | None:
    """day 이전에 확정된 마지막 주의 시장 약세 여부."""
    keys = [k for k in MARKET_WEAK if k < day]
    return MARKET_WEAK[max(keys)] if keys else None


def load_market(mk: pd.DataFrame | None) -> None:
    if mk is None or mk.empty:
        log.warning("시장 지표(%s) 시세가 없어 국면별 익절은 강세로만 처리됩니다", MARKET_PROXY)
        return
    mk = mk.copy()
    mk["일자"] = pd.to_datetime(mk["일자"])
    mw = to_weekly(mk)
    mw["주말일"] = pd.to_datetime(mw["주말일"])
    if mw["주말일"].iloc[-1].weekday() != 4:
        mw = mw.iloc[:-1]
    mw = mw[mw["MA10"].notna()]
    MARKET_WEAK.update(dict(zip(mw["주말일"], mw["종가"] < mw["MA10"])))
    log.info("시장 국면: 약세 %d주 / 전체 %d주", sum(MARKET_WEAK.values()), len(MARKET_WEAK))


def simulate(daily: pd.DataFrame, weekly: pd.DataFrame, start: pd.Timestamp, tp: float, sl: float,
             cost: float, include_above: bool, allowed_days: set | None = None) -> list[dict]:
    d = daily[daily["거래량"] > 0].sort_values("일자").reset_index(drop=True)
    wk = weekly.copy()
    wk["주말일"] = pd.to_datetime(wk["주말일"])
    # 진행 중인 마지막 주(금요일 전)는 주봉이 확정되지 않았으므로 신호·이탈 판정에서 뺀다
    if not wk.empty and wk["주말일"].iloc[-1].weekday() != 4:
        wk = wk.iloc[:-1]
    week_end = dict(zip(wk["주말일"], zip(wk["종가"], wk["MA10"], wk["돌파"])))
    # 신호: 시작일 이후 끝난 주의 돌파
    sig = wk[(wk["주말일"] >= start) & wk["MA10"].notna()]
    signal_days = set(sig.loc[sig["돌파"], "주말일"])
    if allowed_days is not None:  # 수급 동반 주만 신호로 인정
        signal_days &= allowed_days
    if include_above and not sig.empty:
        first = sig.iloc[0]
        if first["종가"] > first["MA10"]:
            signal_days.add(first["주말일"])

    trades, pos, pending = [], None, False
    for _, r in d.iterrows():
        day = r["일자"]
        if day < start:
            continue
        if pos is None and pending:
            pos = {"매수일": day, "매수가": float(r["시가"]), "사유_매수": pending}
            if isinstance(tp, tuple):  # (약세장 익절, 강세장 익절)
                weak = market_weak_before(day)
                pos["시장"] = "약세" if weak else "강세"
                pos["익절기준%"] = (tp[0] if weak else tp[1]) * 100
            else:
                pos["익절기준%"] = tp * 100
            pending = False
        if pos is not None:
            ep = pos["매수가"]
            cur_tp = pos["익절기준%"] / 100
            tp_px, sl_px = ep * (1 + cur_tp), ep * (1 - sl)
            exit_px = reason = None
            if day > pos["매수일"] and r["시가"] <= sl_px:
                exit_px, reason = float(r["시가"]), "손절(갭)"
            elif day > pos["매수일"] and r["시가"] >= tp_px:
                exit_px, reason = float(r["시가"]), "익절(갭)"
            elif r["저가"] <= sl_px:
                exit_px, reason = sl_px, "손절 -%d%%" % round(sl * 100)
            elif r["고가"] >= tp_px:
                exit_px, reason = tp_px, "익절 +%d%%" % round(cur_tp * 100)
            elif day in week_end:
                c, ma, _ = week_end[day]
                if pd.notna(ma) and c < ma:
                    exit_px, reason = float(r["종가"]), "10주선 이탈(주말 종가)"
            if exit_px is not None:
                trades.append({**pos, "매도일": day, "매도가": exit_px, "사유_매도": reason,
                               "수익률%": (exit_px / ep - 1 - cost) * 100, "보유중": False})
                pos = None
        if pos is None and day in signal_days:
            pending = "10주선 돌파" if week_end[day][2] else "시작 시 선 위(변형)"
    if pos is not None:
        last = d.iloc[-1]
        trades.append({**pos, "매도일": last["일자"], "매도가": float(last["종가"]), "사유_매도": "보유중(종가 평가)",
                       "수익률%": (float(last["종가"]) / pos["매수가"] - 1 - cost) * 100, "보유중": True})
    return trades


def run(prices, start, tp, sl, cost, include_above):
    rows, per = [], []
    for t, (name, src) in UNIVERSE.items():
        daily = prices.get(t)
        if daily is None or daily.empty:
            per.append({"종목코드": t, "종목명": name, "출처": src, "비고": "시세 없음"})
            continue
        daily = daily.copy()
        daily["일자"] = pd.to_datetime(daily["일자"])
        w = to_weekly(daily)
        tr = simulate(daily, w, start, tp, sl, cost, include_above)
        for x in tr:
            rows.append({"종목코드": t, "종목명": name, "출처": src, **x})
        comp = 1.0
        for x in tr:
            comp *= 1 + x["수익률%"] / 100
        after = daily[daily["일자"] >= start]
        bh = (after["종가"].iloc[-1] / after["시가"].iloc[0] - 1) * 100 if not after.empty else None
        sw = w[pd.to_datetime(w["주말일"]) < start].tail(1)
        pos0 = "위" if (not sw.empty and sw["종가"].iloc[0] > sw["MA10"].iloc[0]) else "아래"
        per.append({"종목코드": t, "종목명": name, "출처": src, "시작 전 10주선": pos0, "매매수": len(tr),
                    "누적수익률%": (comp - 1) * 100, "단순보유%": bh, "비고": ""})
    return pd.DataFrame(rows), pd.DataFrame(per)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-10-12")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--tp", type=float, default=15.0)
    ap.add_argument("--sl", type=float, default=8.0)
    ap.add_argument("--cost", type=float, default=0.25, help="왕복 비용 %%")
    ap.add_argument("--prices-csv")
    ap.add_argument("--tp-grid", default="", help="익절률 후보(%%) 쉼표 목록, 예: 5,8,10,15 — 손절은 --sl 고정")
    ap.add_argument("--out", default=str(ROOT / "reports" / "ma10_rules"))
    a = ap.parse_args()

    start = pd.Timestamp(a.start)
    end = datetime.strptime(a.end, "%Y-%m-%d").date()
    fetch_from = start.date() - timedelta(weeks=30)
    prices = load_prices(list(UNIVERSE) + [MARKET_PROXY], fetch_from, end, a.prices_csv)
    load_market(prices.pop(MARKET_PROXY, None))

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lines = [f"# 10주선 규칙 백테스트 ({a.start} ~ {a.end})",
             f"규칙: 10주선 돌파 다음날 시가 매수 · +{a.tp:g}% 익절 · -{a.sl:g}% 손절 · 주말 종가 10주선 이탈 매도 · 왕복비용 {a.cost:g}%", ""]
    with pd.ExcelWriter(out / "ma10_rules.xlsx") as xw:
        for label, inc in [("기본(돌파만)", False), ("변형(시작 시 선 위 포함)", True)]:
            tr, per = run(prices, start, a.tp / 100, a.sl / 100, a.cost / 100, inc)
            tr.to_excel(xw, sheet_name=f"매매_{label[:2]}", index=False)
            per.to_excel(xw, sheet_name=f"종목_{label[:2]}", index=False)
            tr.to_csv(out / f"trades_{'base' if not inc else 'above'}.csv", index=False)
            per.to_csv(out / f"per_stock_{'base' if not inc else 'above'}.csv", index=False)
            n = len(tr)
            lines.append(f"## {label}")
            if n:
                closed = tr[~tr["보유중"]]
                lines += [f"- 매매 {n}건(청산 {len(closed)}, 보유 {n - len(closed)}) · 매매 종목 {tr['종목코드'].nunique()}개",
                          f"- 승률 {(tr['수익률%'] > 0).mean() * 100:.1f}% · 평균 {tr['수익률%'].mean():+.2f}% · 중앙값 {tr['수익률%'].median():+.2f}%",
                          f"- 매도 사유: {tr['사유_매도'].value_counts().to_dict()}",
                          f"- 28종목 균등배분(미매매 종목은 현금 0%) 포트폴리오: {per['누적수익률%'].fillna(0).mean():+.2f}%",
                          f"- 매매한 종목만 균등배분: {per.loc[per['매매수'].fillna(0) > 0, '누적수익률%'].mean():+.2f}%"]
            else:
                lines.append("- 매매 없음")
            lines.append(f"- 비교: 같은 28종목 시작일 시가 매수·보유 평균 {per['단순보유%'].mean():+.2f}%")
            lines.append("")
            lines.append(tr.to_markdown(index=False, floatfmt=".2f") if n else "")
            lines.append("")
            lines.append("### 종목별")
            lines.append(per.to_markdown(index=False, floatfmt=".2f"))
            lines.append("")
    if a.tp_grid:
        lines += tp_grid(prices, start, [x.strip() for x in a.tp_grid.split(",") if x.strip()], a.sl, a.cost, out)
    (out / "ma10_rules.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    return 0


def _tp_value(v: str) -> float:
    return 999.0 if v.strip() in ("없음", "none", "0") else float(v)


def parse_tp(spec: str, sl: float):
    """'15' 고정, '8/20' 약세/강세, '없음' 익절 없이 10주선 이탈·손절로만 매도."""
    show = lambda x: "없음" if x >= 999 else f"{x:g}"
    if "/" in spec:
        lo, hi = (_tp_value(v) for v in spec.split("/"))
        return (lo / 100, hi / 100), f"약세{show(lo)}/강세{show(hi)}", "국면별"
    v = _tp_value(spec)
    return v / 100, show(v), ("-" if v >= 999 else f"{v / sl:.2f}:1")


def tp_grid(prices, start, tps, sl, cost, out) -> list[str]:
    """손절 고정, 익절률만 바꿔 가며 같은 조건으로 다시 돌린다."""
    rows = []
    for label, inc in [("기본(돌파만)", False), ("변형(시작 시 선 위 포함)", True)]:
        for spec in tps:
            tp, tp_label, ratio = parse_tp(spec, sl)
            tr, per = run(prices, start, tp, sl / 100, cost / 100, inc)
            n = len(tr)
            reasons = tr["사유_매도"] if n else pd.Series(dtype=str)
            rows.append({
                "규칙": label, "익절%": tp_label, "손익비": ratio, "매매": n,
                "익절": int(reasons.str.startswith("익절").sum()),
                "손절": int(reasons.str.startswith("손절").sum()),
                "10주선이탈": int(reasons.str.startswith("10주선").sum()),
                "보유중": int(tr["보유중"].sum()) if n else 0,
                "승률%": (tr["수익률%"] > 0).mean() * 100 if n else None,
                "평균%": tr["수익률%"].mean() if n else None,
                "합계%p": tr["수익률%"].sum() if n else 0.0,
                "28종목 포트폴리오%": per["누적수익률%"].fillna(0).mean(),
                "매매종목만%": per.loc[per["매매수"].fillna(0) > 0, "누적수익률%"].mean() if n else None,
                **({f"{y}년 합계%p": g["수익률%"].sum() for y, g in tr.groupby(pd.to_datetime(tr["매수일"]).dt.year)} if n else {}),
            })
    g = pd.DataFrame(rows)
    g.to_csv(out / "tp_grid.csv", index=False)
    lines = [f"## 익절률 비교 (손절 -{sl:g}% 고정)", ""]
    for label in g["규칙"].unique():
        sub = g[g["규칙"] == label]
        best = sub.loc[sub["28종목 포트폴리오%"].idxmax()]
        lines += [f"### {label} — 최고 익절 {best['익절%']}% (포트폴리오 {best['28종목 포트폴리오%']:+.2f}%)",
                  sub.drop(columns="규칙").to_markdown(index=False, floatfmt=".2f"), ""]
    return lines


if __name__ == "__main__":
    sys.exit(main())
