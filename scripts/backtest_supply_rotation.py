"""
수급 갈아타기 백테스트 — 매주 그 시점 수급 DB에 오른 종목만 10주선 규칙으로 매매.

종목 선정 편향(나중에 고른 종목으로 과거를 돌리는 문제)을 없애기 위해,
각 주에는 그 주까지 수급 DB에 나타난 종목만 매수 후보가 된다.

규칙
    후보  : 돌파 주 포함 최근 --lookback 주(기본 2) 안에 수급 DB(외국인·기관합계·연기금)에 등장
    매수  : 후보가 주봉 10주선을 아래→위로 돌파 → 다음 거래일 시가
    매도  : 익절(--tp-grid 후보별) · 손절 -8% · 금요일 종가 10주선 이탈
    자금  : --slots 칸(기본 10)으로 나눠 동시 최대 N종목. 빈 칸이 없으면 그 신호는 건너뜀
            같은 날 신호가 칸보다 많으면 그 주 순매수합계가 큰 종목부터
            한 칸 금액 = 그 시점 실현 자산 / N

사용법
    python scripts/backtest_supply_rotation.py                     # 노션 수급 DB
    python scripts/backtest_supply_rotation.py --from-xlsx 수급.xlsx
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from analyze_supply_ma10 import load_prices, load_supply, supply_by_week, to_weekly  # noqa: E402
from backtest_ma10_rules import MARKET_PROXY, load_market, parse_tp, simulate  # noqa: E402

log = logging.getLogger("supply_rotation")


def week_friday(label: str) -> pd.Timestamp:
    y, w = label.split("-W")
    return pd.Timestamp(date.fromisocalendar(int(y), int(w), 5))


def candidate_trades(prices, weeklies, allowed, names, start, tp, sl, cost) -> pd.DataFrame:
    rows = []
    for t, daily in prices.items():
        if t not in allowed:
            continue
        for x in simulate(daily, weeklies[t], start, tp, sl, cost, False, allowed[t]):
            rows.append({"종목코드": t, "종목명": names.get(t, t), **x})
    return pd.DataFrame(rows)


def portfolio(trades: pd.DataFrame, power: dict, slots: int) -> tuple[pd.DataFrame, float]:
    """칸 제한을 두고 실제로 살 수 있었던 매매만 골라 자산 변화를 계산한다."""
    if trades.empty:
        return trades, 0.0
    tr = trades.copy()
    tr["신호강도"] = [power.get((r.종목코드, r.매수일), 0) for r in tr.itertuples()]
    tr = tr.sort_values(["매수일", "신호강도"], ascending=[True, False]).reset_index(drop=True)
    equity, open_pos, taken = 1.0, [], []
    for i, r in tr.iterrows():
        # 매수일 전에 끝난 매매는 정산
        still = []
        for p in open_pos:
            if p["매도일"] < r["매수일"]:
                equity += p["금액"] * p["수익률%"] / 100
            else:
                still.append(p)
        open_pos = still
        if len(open_pos) >= slots:
            continue
        amt = equity / slots
        open_pos.append({"매도일": r["매도일"], "금액": amt, "수익률%": r["수익률%"]})
        taken.append(i)
    for p in open_pos:
        equity += p["금액"] * p["수익률%"] / 100
    return tr.loc[taken], (equity - 1) * 100


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-xlsx")
    ap.add_argument("--investor")
    ap.add_argument("--lookback", type=int, default=2)
    ap.add_argument("--slots", type=int, default=10)
    ap.add_argument("--sl", type=float, default=8.0)
    ap.add_argument("--cost", type=float, default=0.25)
    ap.add_argument("--tp-grid", default="5,8,10,15,20,25,30,없음,8/20,8/없음")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--prices-csv")
    ap.add_argument("--out", default=str(ROOT / "reports" / "supply_rotation"))
    a = ap.parse_args()

    sup = supply_by_week(load_supply(a))
    sup["금요일"] = sup["주차"].map(week_friday)
    names = dict(zip(sup["종목코드"], sup["종목명"]))
    first_fri = sup["금요일"].min()
    start = first_fri - timedelta(days=4)  # 첫 수급 주 월요일
    end = pd.Timestamp(a.end).date()

    # 종목별 '수급 동반'으로 인정되는 금요일: 등장 주 ~ lookback-1주 뒤
    allowed: dict[str, set] = {}
    power: dict = {}
    for r in sup.itertuples():
        for k in range(a.lookback):
            f = r.금요일 + timedelta(weeks=k)
            allowed.setdefault(r.종목코드, set()).add(f)
            power[(r.종목코드, f)] = max(power.get((r.종목코드, f), 0), r.순매수합계)

    tickers = sorted(allowed)
    log.info("수급 종목 %d개, 기간 %s ~ %s", len(tickers), start.date(), end)
    prices = load_prices(tickers + [MARKET_PROXY], start.date() - timedelta(weeks=30), end, a.prices_csv)
    load_market(prices.pop(MARKET_PROXY, None))
    weeklies = {}
    for t, d in prices.items():
        d["일자"] = pd.to_datetime(d["일자"])
        weeklies[t] = to_weekly(d)
        # 금요일이 휴장이면 주의 마지막 거래일이 목요일 등이 되므로, 실제 주말일로 바꿔 둔다
        ends = pd.to_datetime(weeklies[t]["주말일"])
        fri = ends + pd.to_timedelta((4 - ends.dt.weekday) % 7, unit="D")
        real = dict(zip(fri, ends))
        allowed[t] = {real[f] for f in allowed.get(t, set()) if f in real}
        for f in list(real):
            if (t, f) in power:
                power[(t, real[f])] = power[(t, f)]

    # 신호강도를 매수일(다음 거래일) 기준으로 옮긴다
    def entry_power(tr):
        out = {}
        for r in tr.itertuples():
            ends = pd.to_datetime(weeklies[r.종목코드]["주말일"])
            prev = ends[ends < r.매수일]
            out[(r.종목코드, r.매수일)] = power.get((r.종목코드, prev.iloc[-1]), 0) if len(prev) else 0
        return out

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows, keep = [], {}
    for spec in [s.strip() for s in a.tp_grid.split(",") if s.strip()]:
        tp, label, ratio = parse_tp(spec, a.sl)
        cand = candidate_trades(prices, weeklies, allowed, names, start, tp, a.sl / 100, a.cost / 100)
        taken, ret = portfolio(cand, entry_power(cand), a.slots)
        keep[label] = taken
        n = len(taken)
        reasons = taken["사유_매도"] if n else pd.Series(dtype=str)
        yearly = ({f"{y}년 합계%p": g["수익률%"].sum()
                   for y, g in taken.groupby(pd.to_datetime(taken["매수일"]).dt.year)} if n else {})
        rows.append({"익절%": label, "손익비": ratio, "후보신호": len(cand), "실제매매": n,
                     "익절": int(reasons.str.startswith("익절").sum()),
                     "손절": int(reasons.str.startswith("손절").sum()),
                     "10주선이탈": int(reasons.str.startswith("10주선").sum()),
                     "승률%": (taken["수익률%"] > 0).mean() * 100 if n else None,
                     "평균%": taken["수익률%"].mean() if n else None,
                     "평균보유일": (pd.to_datetime(taken["매도일"]) - pd.to_datetime(taken["매수일"])).dt.days.mean() if n else None,
                     f"포트폴리오%({a.slots}칸)": ret, **yearly})
    g = pd.DataFrame(rows)

    mk = None
    try:
        from pykrx import stock  # 비교 기준: KODEX 200 같은 기간
        mk = stock.get_market_ohlcv(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), MARKET_PROXY)
    except Exception:
        pass
    bench = (mk["종가"].iloc[-1] / mk["시가"].iloc[0] - 1) * 100 if mk is not None and not mk.empty else None

    best = g.loc[g[f"포트폴리오%({a.slots}칸)"].idxmax()]
    lines = [f"# 수급 갈아타기 10주선 백테스트 ({start.date()} ~ {end})",
             f"후보: 최근 {a.lookback}주 수급 등장 · 손절 -{a.sl:g}% · 금요일 10주선 이탈 매도 · {a.slots}칸 균등 · 왕복비용 {a.cost:g}%",
             f"수급 DB: {sup['주차'].min()} ~ {sup['주차'].max()} · 종목 {len(tickers)}개 · 시세 {len(prices)}개",
             f"비교: KODEX 200 같은 기간 {bench:+.2f}%" if bench is not None else "비교: KODEX 200 조회 실패",
             f"최고: 익절 {best['익절%']} → {best[f'포트폴리오%({a.slots}칸)']:+.2f}%", "",
             g.to_markdown(index=False, floatfmt=".2f"), ""]
    lab = best["익절%"]
    if not keep[lab].empty:
        lines += [f"## 최고 규칙({lab}) 매매 상위·하위 5건",
                  keep[lab].nlargest(5, "수익률%").to_markdown(index=False, floatfmt=".2f"), "",
                  keep[lab].nsmallest(5, "수익률%").to_markdown(index=False, floatfmt=".2f"), ""]
    g.to_csv(out / "grid.csv", index=False)
    with pd.ExcelWriter(out / "supply_rotation.xlsx") as xw:
        g.to_excel(xw, sheet_name="익절률비교", index=False)
        for lab_, tr in keep.items():
            tr.to_excel(xw, sheet_name=f"매매_{lab_}"[:31].replace("/", "-"), index=False)
    (out / "supply_rotation.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
