"""
수급 × 10주 이동평균선 돌파 분석 — 투자 3원칙 중 '매수한다' 시점 검증.

질문 세 가지에 답한다.
    1. 수급 DB에 오른 종목들이 언제 10주선을 돌파했나       → 시트 '돌파일'
    2. 돌파(또는 수급 등장) 이후 수익률은 어땠나            → 1·4·8·12주 수익률, 12주 최대상승·최대하락
    3. '매수한다' 원칙(수급 + 10주선 돌파 확인 후 매수)이 맞았나 → 시트 '요약', '매수한다_검증'

정의
    주봉        : 일봉을 금요일 기준 주 단위로 묶음(시가=첫날 시가, 종가=마지막 날 종가). 수정주가.
    10주선      : 주봉 종가 10주 단순이동평균
    돌파        : 이번 주 종가 > 10주선 이고, 지난주 종가 <= 지난주 10주선
    수급 동반   : 돌파 주 포함 직전 K주(--lookback, 기본 2) 안에 수급 DB에 등장
    진입가      : 신호가 난 주의 다음 주 첫 거래일 시가 (주봉 확정 후 월요일 매수)
    n주 수익률  : 진입 후 n번째 주 종가 / 진입가 - 1, 왕복비용(--cost) 차감

비교 그룹 (요약 시트)
    ① 매수한다    : 수급 동반 10주선 돌파           ← 원칙대로 산 경우
    ② 돌파만      : 같은 종목들의 수급 없는 돌파
    ③ 수급 즉시   : 수급 등장 주에 위치 무관 매수
    ④ 수급·선 아래: 수급은 들어왔지만 10주선 아래   ← 원칙상 '기다림'
    ⑤ 수급·선 위  : 수급 등장 시 이미 선 위, 돌파는 K주보다 전 (추격)

사용법:
    python scripts/analyze_supply_ma10.py                       # 노션 수급 DB 전체
    python scripts/analyze_supply_ma10.py --from-xlsx 수급.xlsx  # 노션 내보내기 엑셀로
    python scripts/analyze_supply_ma10.py --investor 외국인      # 특정 투자주체만
    python scripts/analyze_supply_ma10.py --lookback 3 --cost 0.25
    python scripts/analyze_supply_ma10.py --prices-csv 시세.csv  # 미리 받은 일봉으로 (시험용)

환경변수:
    NOTION_TOKEN, NOTION_DATABASE_ID   노션 수급 DB 읽기 (--from-xlsx면 불필요)
    KRX_ID, KRX_PW                     pykrx 로그인 (필요한 경우)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("supply_ma10")

CACHE_DIR = ROOT / ".cache" / "ma10"
MA_WEEKS = 10
HORIZONS = [1, 4, 8, 12]
PATH_WEEKS = 12          # 최대상승·최대하락을 볼 기간
WARMUP_WEEKS = 30        # 10주선 계산 + 직전 돌파 확인용으로 앞쪽에 더 받는 기간
INVESTORS = ["외국인", "기관합계", "연기금"]

GROUPS = [
    ("① 매수한다 (수급+돌파)", "원칙대로: 수급이 들어온 종목이 10주선을 돌파한 주 확인 후 매수"),
    ("② 돌파만 (수급 없음)", "같은 종목들의 10주선 돌파 중 수급 동반이 없던 경우"),
    ("③ 수급 즉시 매수", "수급 DB 등장 주에 10주선 위치와 무관하게 매수"),
    ("④ 수급·10주선 아래", "수급은 들어왔지만 10주선 아래 — 원칙상 매수 보류"),
    ("⑤ 수급·10주선 위(추격)", "수급 등장 시 이미 선 위, 돌파는 lookback보다 앞 — 추격 매수"),
]


# --- 1. 수급 DB ---------------------------------------------------------------

def _week_label(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def load_supply(args) -> pd.DataFrame:
    if args.from_xlsx:
        df = pd.read_excel(args.from_xlsx, dtype={"종목코드": str})
    else:
        token, db = os.environ.get("NOTION_TOKEN"), os.environ.get("NOTION_DATABASE_ID")
        if not (token and db):
            raise SystemExit("NOTION_TOKEN 또는 NOTION_DATABASE_ID가 없습니다. --from-xlsx로 엑셀을 지정할 수도 있습니다.")
        from weekly_report import fetch_notion_rows  # 노션을 쓸 때만 불러온다
        df = fetch_notion_rows(token, db)

    need = {"종목코드", "종목명", "주차", "투자주체"}
    miss = need - set(df.columns)
    if miss:
        raise SystemExit(f"수급 데이터에 열이 없습니다: {', '.join(sorted(miss))}")
    df = df[df["주차"].notna() & df["종목코드"].notna()].copy()
    df["종목코드"] = df["종목코드"].astype(str).str.strip().str.zfill(6)
    df["순매수금액"] = pd.to_numeric(df.get("순매수금액"), errors="coerce").fillna(0)
    df = df[df["투자주체"].isin(INVESTORS)]
    if args.investor:
        df = df[df["투자주체"] == args.investor]
    df["주차"] = df["주차"].astype(str).str.strip()
    df = df[df["주차"].str.match(r"^\d{4}-W\d{2}$")]
    if df.empty:
        raise SystemExit("분석할 수급 데이터가 없습니다.")
    log.info("수급 데이터 %d행, 종목 %d개, 주차 %s ~ %s",
             len(df), df["종목코드"].nunique(), df["주차"].min(), df["주차"].max())
    return df


def supply_by_week(df: pd.DataFrame) -> pd.DataFrame:
    """종목·주차 단위로 묶는다 (같은 주에 외국인·기관이 함께 사면 한 신호)."""
    g = df.groupby(["종목코드", "주차"])
    out = g.agg(종목명=("종목명", "first"), 순매수합계=("순매수금액", "sum")).reset_index()
    out["투자주체"] = g["투자주체"].apply(lambda s: ", ".join(sorted(set(s)))).values
    return out


# --- 2. 시세 --------------------------------------------------------------------

def _fetch_ticker(ticker: str, start: date, end: date) -> pd.DataFrame:
    from pykrx import stock

    for attempt in range(3):
        try:
            df = stock.get_market_ohlcv(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), ticker)
            break
        except Exception as exc:  # 네트워크 일시 오류
            log.warning("%s 시세 조회 실패(%d/3): %s", ticker, attempt + 1, exc)
            time.sleep(3 * (attempt + 1))
    else:
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename_axis("일자").reset_index()
    return df[["일자", "시가", "고가", "저가", "종가", "거래량"]]


def load_prices(tickers: list[str], start: date, end: date, prices_csv: str | None) -> dict[str, pd.DataFrame]:
    """종목별 일봉. 오늘 받은 캐시는 다시 받지 않는다."""
    if prices_csv:
        allp = pd.read_csv(prices_csv, dtype={"종목코드": str})
        allp["종목코드"] = allp["종목코드"].str.zfill(6)
        allp["일자"] = pd.to_datetime(allp["일자"])
        return {t: g.drop(columns="종목코드").sort_values("일자") for t, g in allp.groupby("종목코드") if t in tickers}

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    today = date.today()
    out = {}
    for i, t in enumerate(tickers, 1):
        path = CACHE_DIR / f"{t}.csv.gz"
        df = None
        if path.exists() and datetime.fromtimestamp(path.stat().st_mtime).date() == today:
            df = pd.read_csv(path, parse_dates=["일자"])
            if df.empty or df["일자"].min().date() > start + timedelta(days=10):
                df = None  # 기간이 모자라면 다시 받는다
        if df is None:
            df = _fetch_ticker(t, start, end)
            if not df.empty:
                df.to_csv(path, index=False, compression="gzip")
            time.sleep(0.2)
        if not df.empty:
            out[t] = df.sort_values("일자").reset_index(drop=True)
        if i % 20 == 0:
            log.info("시세 준비 중… %d/%d", i, len(tickers))
    log.info("시세 준비: %d/%d 종목", len(out), len(tickers))
    return out


def to_weekly(daily: pd.DataFrame) -> pd.DataFrame:
    d = daily[daily["거래량"] > 0].set_index("일자")
    if d.empty:
        return pd.DataFrame()
    w = d.resample("W-FRI").agg({"시가": "first", "고가": "max", "저가": "min", "종가": "last",
                                 "거래량": "sum"}).dropna(subset=["종가"])
    days = pd.Series(d.index, index=d.index)
    w["주첫일"] = days.resample("W-FRI").min().reindex(w.index).values
    w["주말일"] = days.resample("W-FRI").max().reindex(w.index).values
    w["주차"] = [_week_label(pd.Timestamp(x).date()) for x in w.index]
    w["MA10"] = w["종가"].rolling(MA_WEEKS, min_periods=MA_WEEKS).mean()
    w["MA10상승"] = w["MA10"] > w["MA10"].shift(1)
    w["돌파"] = (w["종가"] > w["MA10"]) & (w["종가"].shift(1) <= w["MA10"].shift(1))
    return w.reset_index(drop=True)


# --- 3. 신호별 사후 수익률 -------------------------------------------------------

def forward(w: pd.DataFrame, i: int, cost: float) -> dict:
    """i주 신호 → i+1주 첫 시가 진입. 이후 n주 수익률과 12주 내 최대상승·최대하락."""
    res = {"진입일": None, "진입가": None}
    if i + 1 >= len(w):
        res.update({f"{h}주": None for h in HORIZONS})
        res.update({"12주최대상승": None, "12주최대하락": None, "상태": "진입 전(다음 주 미도래)"})
        return res
    entry = float(w.at[i + 1, "시가"])
    res["진입가"] = round(entry)
    res["진입일"] = pd.Timestamp(w.at[i + 1, "주첫일"]).date()
    for h in HORIZONS:
        j = i + h
        res[f"{h}주"] = round((w.at[j, "종가"] / entry - 1) * 100 - cost, 2) if j < len(w) else None
    seg = w.iloc[i + 1: i + 1 + PATH_WEEKS]
    res["12주최대상승"] = round((seg["고가"].max() / entry - 1) * 100, 2)
    res["12주최대하락"] = round((seg["저가"].min() / entry - 1) * 100, 2)
    res["상태"] = "완료" if i + PATH_WEEKS < len(w) else f"진행중({len(seg)}주 경과)"
    return res


def analyze(supply: pd.DataFrame, prices: dict[str, pd.DataFrame], lookback: int, cost: float):
    sw = supply_by_week(supply)
    first_week = sw["주차"].min()
    breakouts, checks = [], []

    for t, sdf in sw.groupby("종목코드"):
        if t not in prices:
            continue
        w = to_weekly(prices[t])
        if w.empty:
            continue
        name = sdf["종목명"].iloc[0]
        pos = {lab: k for k, lab in enumerate(w["주차"])}
        sup_pos = {pos[lab]: row for lab, row in zip(sdf["주차"], sdf.itertuples()) if lab in pos}
        bo_idx = [k for k in range(len(w)) if w.at[k, "돌파"]]

        # 3-1. 돌파일 (수급 DB 기간 안의 돌파만)
        for k in bo_idx:
            if w.at[k, "주차"] < first_week:
                continue
            hit = [p for p in range(k - lookback, k + 1) if p in sup_pos]
            rec = {
                "종목코드": t, "종목명": name, "돌파주차": w.at[k, "주차"],
                "돌파일(주 마지막 거래일)": pd.Timestamp(w.at[k, "주말일"]).date(),
                "돌파주 종가": round(w.at[k, "종가"]), "10주선": round(w.at[k, "MA10"], 1),
                "이격도%": round((w.at[k, "종가"] / w.at[k, "MA10"] - 1) * 100, 2),
                "10주선 기울기": "상승" if w.at[k, "MA10상승"] else "하락",
                "수급 동반": "예" if hit else "아니오",
                "동반 수급": "; ".join(f"{w.at[p, '주차']} {sup_pos[p].투자주체}" for p in hit),
                "그룹": GROUPS[0][0] if hit else GROUPS[1][0],
            }
            rec.update(forward(w, k, cost))
            breakouts.append(rec)

        # 3-2. 수급 등장 주마다 '매수한다' 원칙 점검
        for p, row in sorted(sup_pos.items()):
            ma = w.at[p, "MA10"]
            if pd.isna(ma):
                continue
            prev_bo = [k for k in bo_idx if k <= p]
            next_bo = [k for k in bo_idx if k > p]
            gap_prev = p - prev_bo[-1] if prev_bo else None
            above = w.at[p, "종가"] > ma
            if w.at[p, "돌파"]:
                verdict, grp = "부합 — 돌파 주에 수급 등장 (매수한다)", GROUPS[0][0]
            elif above and gap_prev is not None and gap_prev <= lookback:
                verdict, grp = f"부합 — 돌파 {gap_prev}주 뒤 수급 확인 (매수한다)", GROUPS[0][0]
            elif above:
                verdict, grp = "주의 — 이미 선 위, 돌파 후 오래됨 (추격)", GROUPS[4][0]
            else:
                verdict, grp = "보류 — 10주선 아래 (돌파 대기)", GROUPS[3][0]
            rec = {
                "종목코드": t, "종목명": row.종목명, "수급주차": row.주차, "투자주체": row.투자주체,
                "순매수합계": row.순매수합계, "주 종가": round(w.at[p, "종가"]), "10주선": round(ma, 1),
                "이격도%": round((w.at[p, "종가"] / ma - 1) * 100, 2),
                "10주선 기울기": "상승" if w.at[p, "MA10상승"] else "하락",
                "직전 돌파": w.at[prev_bo[-1], "주차"] if prev_bo else "",
                "다음 돌파": w.at[next_bo[0], "주차"] if (next_bo and not above) else "",
                "대기 주수": (next_bo[0] - p) if (next_bo and not above) else None,
                "원칙 판정": verdict, "그룹": grp,
            }
            rec.update(forward(w, p, cost))
            checks.append(rec)

    return pd.DataFrame(breakouts), pd.DataFrame(checks)


def summarize(bo: pd.DataFrame, ck: pd.DataFrame) -> pd.DataFrame:
    def stats(label: str, desc: str, df: pd.DataFrame) -> dict:
        r = {"그룹": label, "설명": desc, "신호 수": len(df)}
        for h in HORIZONS:
            s = pd.to_numeric(df[f"{h}주"], errors="coerce").dropna() if len(df) else pd.Series(dtype=float)
            r[f"{h}주 표본"] = len(s)
            r[f"{h}주 평균%"] = round(s.mean(), 2) if len(s) else None
            r[f"{h}주 중앙값%"] = round(s.median(), 2) if len(s) else None
            r[f"{h}주 승률%"] = round((s > 0).mean() * 100, 1) if len(s) else None
        for c in ("12주최대상승", "12주최대하락"):
            s = pd.to_numeric(df[c], errors="coerce").dropna() if len(df) else pd.Series(dtype=float)
            r[f"{c} 평균%"] = round(s.mean(), 2) if len(s) else None
        return r

    empty = pd.DataFrame(columns=["그룹"] + [f"{h}주" for h in HORIZONS] + ["12주최대상승", "12주최대하락"])
    bo = bo if len(bo) else empty
    ck = ck if len(ck) else empty
    rows = [
        stats(*GROUPS[0], bo[bo["그룹"] == GROUPS[0][0]]),
        stats(*GROUPS[1], bo[bo["그룹"] == GROUPS[1][0]]),
        stats(*GROUPS[2], ck),
        stats(*GROUPS[3], ck[ck["그룹"] == GROUPS[3][0]]),
        stats(*GROUPS[4], ck[ck["그룹"] == GROUPS[4][0]]),
    ]
    return pd.DataFrame(rows)


def conclusions(summary: pd.DataFrame, ck: pd.DataFrame, key_h: int = 8) -> list[str]:
    s = summary.set_index("그룹")
    col = f"{key_h}주 평균%"
    lines = []

    def val(g):
        v = s.at[g, col] if g in s.index else None
        return None if v is None or pd.isna(v) else float(v)

    a, b, c, d, e = (val(g[0]) for g in GROUPS)
    if a is not None and c is not None:
        diff = a - c
        lines.append(f"{key_h}주 평균: 매수한다(수급+돌파) {a:+.2f}% vs 수급 즉시 매수 {c:+.2f}% "
                     f"→ 원칙이 {abs(diff):.2f}%p {'유리' if diff > 0 else '불리'}")
    if a is not None and b is not None:
        lines.append(f"수급 동반 돌파 {a:+.2f}% vs 수급 없는 돌파 {b:+.2f}% "
                     f"→ 수급 확인의 가치 {a - b:+.2f}%p")
    if d is not None:
        lines.append(f"10주선 아래에서 수급만 보고 샀다면 {key_h}주 평균 {d:+.2f}% "
                     f"({'기다림이 옳았음' if a is not None and d < a else '기다림의 이득 불분명'})")
    if e is not None:
        lines.append(f"이미 오른 뒤 추격(선 위, 돌파 오래됨) {key_h}주 평균 {e:+.2f}%")
    if len(ck):
        n = len(ck)
        ok = ck["원칙 판정"].str.startswith("부합").sum()
        wait = ck["원칙 판정"].str.startswith("보류")
        waited = ck.loc[wait, "대기 주수"].dropna()
        lines.append(f"수급 등장 {n}건 중 매수 원칙 부합 {ok}건({ok / n * 100:.0f}%), 보류 {int(wait.sum())}건"
                     + (f" — 보류 건 중 {len(waited)}건은 이후 돌파(평균 {waited.mean():.1f}주 대기)" if len(waited) else ""))
    lines.append("표본이 적은 그룹(8주 표본 20건 미만)은 우연일 수 있으니 방향만 참고하세요.")
    return lines


# --- 4. 저장 --------------------------------------------------------------------

def save(out: Path, summary: pd.DataFrame, bo: pd.DataFrame, ck: pd.DataFrame, notes: list[str], meta: list[str]):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        pd.DataFrame({"결론": notes + [""] + meta}).to_excel(xw, sheet_name="요약", index=False)
        summary.to_excel(xw, sheet_name="요약", index=False, startrow=len(notes) + len(meta) + 3)
        ck.to_excel(xw, sheet_name="매수한다_검증", index=False)
        bo.to_excel(xw, sheet_name="돌파일", index=False)
        head = Font(name="맑은 고딕", bold=True, color="FFFFFF")
        fill = PatternFill("solid", fgColor="1F3864")
        for ws in xw.book.worksheets:
            for col in range(1, ws.max_column + 1):
                ws.column_dimensions[get_column_letter(col)].width = 14
            hdr_rows = [1] if ws.title != "요약" else [1, len(notes) + len(meta) + 4]
            for r in hdr_rows:
                for c in ws[r]:
                    if c.value is not None:
                        c.font, c.fill = head, fill
                        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if ws.title != "요약":
                ws.freeze_panes = "C2"
                ws.auto_filter.ref = ws.dimensions
        xw.book["요약"].column_dimensions["A"].width = 26
        xw.book["요약"].column_dimensions["B"].width = 40


def main() -> int:
    ap = argparse.ArgumentParser(description="수급 × 10주선 돌파, '매수한다' 시점 검증")
    ap.add_argument("--from-xlsx", help="노션 대신 수급 DB 내보내기 엑셀")
    ap.add_argument("--prices-csv", help="pykrx 대신 일봉 CSV(일자,종목코드,시가,고가,저가,종가,거래량)")
    ap.add_argument("--investor", choices=INVESTORS, help="이 투자주체만 분석")
    ap.add_argument("--lookback", type=int, default=2, help="돌파 주 포함 몇 주 전 수급까지 '동반'으로 볼지 (기본 2)")
    ap.add_argument("--cost", type=float, default=0.25, help="왕복비용 %% (기본 0.25)")
    ap.add_argument("--out", default="reports", help="엑셀 저장 폴더")
    args = ap.parse_args()

    supply = load_supply(args)
    y, wk = map(int, supply["주차"].min().split("-W"))
    start = date.fromisocalendar(y, wk, 1) - timedelta(weeks=WARMUP_WEEKS)
    end = date.today()
    tickers = sorted(supply["종목코드"].unique())
    prices = load_prices(tickers, start, end, args.prices_csv)
    if not prices:
        log.error("시세를 하나도 받지 못했습니다. 네트워크 또는 KRX_ID/KRX_PW를 확인하세요.")
        return 1

    bo, ck = analyze(supply, prices, args.lookback, args.cost)
    summary = summarize(bo, ck)
    notes = conclusions(summary, ck)
    meta = [f"기간: {supply['주차'].min()} ~ {supply['주차'].max()} / 종목 {len(prices)}개"
            + (f" / 투자주체 {args.investor}" if args.investor else ""),
            f"기준: 10주 단순이동평균, 수급 동반 = 돌파 주 포함 {args.lookback}주 전까지, "
            f"진입 = 신호 다음 주 첫 시가, 왕복비용 {args.cost}% 차감, 수정주가"]

    out_dir = ROOT / args.out if not Path(args.out).is_absolute() else Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"수급_10주선_매수검증_{date.today():%Y%m%d}.xlsx"
    save(out, summary, bo, ck, notes, meta)

    print("\n=== 매수한다 시점 검증 ===")
    for line in notes:
        print(" -", line)
    show = ["그룹", "신호 수"] + [f"{h}주 평균%" for h in HORIZONS] + ["8주 승률%", "12주최대하락 평균%"]
    with pd.option_context("display.width", 200, "display.max_columns", 20):
        print(summary[show].to_string(index=False))
    if len(bo):
        recent = bo.sort_values("돌파일(주 마지막 거래일)", ascending=False).head(10)
        print("\n최근 10주선 돌파")
        print(recent[["돌파주차", "종목명", "돌파주 종가", "10주선", "수급 동반", "동반 수급"]].to_string(index=False))
    print(f"\n저장: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
