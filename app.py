import json
import gspread
import numpy as np
import pandas as pd
import streamlit as st
import yfinance as yf
from google.oauth2.service_account import Credentials

# =========================================================
# 1. 기본 설정
# =========================================================
st.set_page_config(page_title="가족 자산 대시보드", page_icon="📊", layout="wide")

SHEET_KEY = "12hQFqNwUUqPr1Fhlqp5hT0nwhGKLI3mfGM0qBr0NM_w"
ASSET_SHEET = "자산"
TARGET_SHEET = "타겟주가"
GOLD_OZ_TO_G = 31.1034768

DEFAULT_TARGETS = [
    {"종목명": "S&P 500 (지수)", "티커": "^GSPC", "타겟주가": 5500.0, "메모": "ETF 기준이면 VOO/SPY로 수정"},
    {"종목명": "나스닥 100 (지수)", "티커": "^NDX", "타겟주가": 19000.0, "메모": "ETF 기준이면 QQQ/QQQM으로 수정"},
    {"종목명": "엔비디아", "티커": "NVDA", "타겟주가": 110.0, "메모": ""},
    {"종목명": "메타", "티커": "META", "타겟주가": 550.0, "메모": ""},
    {"종목명": "AMD", "티커": "AMD", "타겟주가": 100.0, "메모": ""},
    {"종목명": "알파벳(구글)", "티커": "GOOGL", "타겟주가": 160.0, "메모": ""},
    {"종목명": "마이크로소프트", "티커": "MSFT", "타겟주가": 380.0, "메모": ""},
    {"종목명": "애플", "티커": "AAPL", "타겟주가": 200.0, "메모": ""},
    {"종목명": "브로드컴", "티커": "AVGO", "타겟주가": 170.0, "메모": ""},
    {"종목명": "TSMC", "티커": "TSM", "타겟주가": 170.0, "메모": ""},
]


# =========================================================
# 2. 공통 함수 & 시세/구글시트 연동
# =========================================================
def n(v, default=0.0):
    try:
        if v is None or str(v).strip() in ("", "-"):
            return default
        cleaned = (
            str(v)
            .replace(",", "")
            .replace("원", "")
            .replace("₩", "")
            .replace("$", "")
            .replace("USD", "")
            .replace("usd", "")
            .replace("KRW", "")
            .replace("krw", "")
            .replace("달러", "")
            .replace("%", "")
            .strip()
        )
        return float(cleaned)
    except Exception:
        return default


def won(v):
    return f"{v:,.0f}원"


def usd(v):
    return f"${v:,.2f}"


def pct(v):
    return f"{v:+.2f}%"


def qty_fmt(v):
    if v == 0:
        return "-"
    if abs(v) >= 100:
        return f"{v:,.2f}".rstrip("0").rstrip(".")
    return f"{v:,.6f}".rstrip("0").rstrip(".")


def normalize_ticker(raw_ticker):
    """시트의 .KR, BTC, ETH, 금현물 코드 등을 yfinance 표준 티커로 자동 보정"""
    t = str(raw_ticker or "").strip().upper()
    if not t or t in ("-", "KRW", "USD", "없음"):
        return ""
    if t.endswith(".KR"):
        return t[:-3] + ".KS"
    if t in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        return f"{t}-USD"
    if t == "M04020000":
        return "GC=F"
    if len(t) == 6 and t[0].isdigit() and t.isalnum():
        return f"{t}.KS"
    return t


def detect_dividend_cols(columns):
    """시트 헤더에서 원화 배당 열과 달러 배당 열을 유연하게 자동 탐색"""
    def key_norm(name):
        base = str(name).split("__")[0]
        return "".join(base.split()).lower()

    div_cols = [c for c in columns if ("배당" in key_norm(c) or "분배" in key_norm(c))]
    krw_col = None
    usd_col = None
    generic_cols = []

    for c in div_cols:
        k = key_norm(c)
        if any(tok in k for tok in ("usd", "달러", "$")):
            if usd_col is None:
                usd_col = c
        elif any(tok in k for tok in ("원화", "krw", "(원)", "원)")):
            if krw_col is None:
                krw_col = c
        else:
            generic_cols.append(c)

    if krw_col is None and len(generic_cols) >= 1:
        krw_col = generic_cols[0]
    if usd_col is None:
        if len(generic_cols) >= 2:
            usd_col = generic_cols[1]
        elif len(generic_cols) == 1:
            usd_col = generic_cols[0]

    return krw_col, usd_col


@st.cache_resource
def get_spreadsheet():
    raw = st.secrets["GCP_JSON"]
    info = json.loads(raw) if isinstance(raw, str) else dict(raw)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(info, scopes=scopes)
    gc = gspread.authorize(creds)
    return gc.open_by_key(SHEET_KEY)


@st.cache_data(ttl=120)
def load_sheet_safe(sheet_name):
    """빈 헤더 열과 중복 헤더 열(예: 원화/달러 둘 다 '배당수익')을 안전하게 로드"""
    sh = get_spreadsheet()
    try:
        ws = sh.worksheet(sheet_name)
    except gspread.WorksheetNotFound:
        return pd.DataFrame(), False

    values = ws.get_all_values()
    if not values or len(values) < 2:
        return pd.DataFrame(), True

    raw_headers = [" ".join(h.split()) for h in values[0]]
    valid_indices = []
    clean_headers = []
    counts = {}

    for idx, h in enumerate(raw_headers):
        if not h:
            continue
        counts[h] = counts.get(h, 0) + 1
        col_name = h if counts[h] == 1 else f"{h}__{counts[h]}"
        valid_indices.append(idx)
        clean_headers.append(col_name)

    rows = []
    for row in values[1:]:
        if not any(cell.strip() for cell in row):
            continue
        padded = row + [""] * max(0, len(raw_headers) - len(row))
        rows.append([padded[i] for i in valid_indices])

    return pd.DataFrame(rows, columns=clean_headers), True


def save_targets_sheet(sheet_name, df):
    """구글시트에 '타겟주가' 탭을 자동 생성(없을 시)하고 저장"""
    sh = get_spreadsheet()
    try:
        ws = sh.worksheet(sheet_name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=sheet_name, rows=100, cols=10)

    clean = df[["종목명", "티커", "타겟주가", "메모"]].copy()
    clean = clean[clean["티커"].astype(str).str.strip() != ""]
    clean["타겟주가"] = clean["타겟주가"].apply(lambda x: round(n(x), 4))
    clean = clean.fillna("")
    values = [clean.columns.tolist()] + clean.values.tolist()

    ws.clear()
    try:
        ws.update(range_name="A1", values=values)
    except TypeError:
        ws.update("A1", values)
    load_sheet_safe.clear()


@st.cache_data(ttl=600)
def get_usdkrw():
    try:
        p = getattr(yf.Ticker("KRW=X").fast_info, "last_price", None)
        if p and float(p) > 0:
            return float(p)
    except Exception:
        pass
    try:
        h = yf.Ticker("KRW=X").history(period="5d", auto_adjust=False)
        if not h.empty:
            return float(h["Close"].dropna().iloc[-1])
    except Exception:
        pass
    return np.nan


@st.cache_data(ttl=600)
def get_price(ticker):
    if not ticker:
        return np.nan, "NO_TICKER"
    try:
        obj = yf.Ticker(ticker)
        try:
            p = getattr(obj.fast_info, "last_price", None)
            if p and float(p) > 0:
                return float(p), "OK"
        except Exception:
            pass
        h = obj.history(period="5d", auto_adjust=False)
        if not h.empty:
            return float(h["Close"].dropna().iloc[-1]), "OK"
    except Exception as e:
        return np.nan, f"ERR:{type(e).__name__}"
    return np.nan, "NO_PRICE"


# =========================================================
# 3. '자산' 시트 -> 원화자산 / 달러자산 자동 분리 및 계산
# =========================================================
def build_assets(df, usdkrw):
    if df.empty:
        return pd.DataFrame(), pd.DataFrame(), {"krw_div_col": None, "usd_div_col": None, "headers": []}

    krw_div_col, usd_div_col = detect_dividend_cols(df.columns)
    col_info = {
        "krw_div_col": krw_div_col,
        "usd_div_col": usd_div_col,
        "headers": list(df.columns),
    }

    krw_rows = []
    usd_rows = []

    for _, r in df.iterrows():
        owner = str(r.get("소유자", "")).strip()
        name = str(r.get("종목명", "")).strip()
        if not name:
            continue

        account = str(r.get("금융사/계좌", "")).strip()
        raw_ticker = str(r.get("티커", "")).strip()
        ticker = normalize_ticker(raw_ticker)
        etc = str(r.get("기타", "")).strip()

        qty = n(r.get("보유수량"))
        cost_krw = n(r.get("총 매수금액(원화)"))
        avg_krw = n(r.get("주당매수단가"))
        sheet_eval_krw = n(r.get("총 평가금액(원화)"))

        cost_usd = n(r.get("총 매수금액(달러)"))
        avg_usd = n(r.get("주당매수단가(달러)"))
        sheet_eval_usd = n(r.get("총 평가금액(달러)"))

        is_usd_asset = ("달러자산" in etc) or (cost_usd > 0)

        # ----- A. 달러자산 -----
        if is_usd_asset:
            div_usd = n(r.get(usd_div_col)) if usd_div_col else 0.0

            if qty <= 0 and avg_usd > 0 and cost_usd > 0:
                qty = cost_usd / avg_usd
            if cost_usd <= 0 and qty > 0 and avg_usd > 0:
                cost_usd = qty * avg_usd

            # 평균 매수환율 = 원화매수금액 / 달러매수금액
            avg_fx = (cost_krw / cost_usd) if (cost_krw > 0 and cost_usd > 0) else usdkrw
            if cost_krw <= 0 and cost_usd > 0 and np.isfinite(usdkrw):
                cost_krw = cost_usd * usdkrw
                avg_fx = usdkrw

            if not ticker:
                # 온라인전용_수시RP(USD) 등 티커 없는 외화자산
                if sheet_eval_usd > 0:
                    eval_usd = sheet_eval_usd
                    cur_usd = eval_usd / qty if qty > 0 else eval_usd
                    status = "시트잔액"
                else:
                    eval_usd = cost_usd
                    cur_usd = avg_usd
                    status = "현금/RP"
            else:
                qp, st_code = get_price(ticker)
                if np.isfinite(qp) and qty > 0:
                    cur_usd = qp
                    eval_usd = qty * cur_usd
                    status = "OK"
                elif sheet_eval_usd > 0:
                    eval_usd = sheet_eval_usd
                    cur_usd = eval_usd / qty if qty > 0 else avg_usd
                    status = f"시트값({st_code})"
                else:
                    cur_usd = avg_usd
                    eval_usd = cost_usd
                    status = f"원가({st_code})"

            # 달러 기준 손익
            price_pnl_usd = eval_usd - cost_usd
            total_pnl_usd = price_pnl_usd + div_usd  # 배당 포함 달러 총손익
            ret_usd = (total_pnl_usd / cost_usd * 100) if cost_usd > 0 else 0.0

            # 원화 환산 & 주가손익 / 환차손익 분리
            fx_now = usdkrw if np.isfinite(usdkrw) else avg_fx
            eval_krw = eval_usd * fx_now
            price_pnl_krw = price_pnl_usd * avg_fx
            fx_pnl_krw = eval_usd * (fx_now - avg_fx)
            div_krw = div_usd * fx_now
            eval_pnl_krw = eval_krw - cost_krw  # == price_pnl_krw + fx_pnl_krw
            total_pnl_krw = eval_pnl_krw + div_krw
            ret_krw = (total_pnl_krw / cost_krw * 100) if cost_krw > 0 else 0.0

            usd_rows.append({
                "소유자": owner,
                "계좌": account,
                "종목명": name,
                "티커": ticker or "-",
                "수량": qty,
                "매수단가($)": avg_usd,
                "현재가($)": cur_usd,
                "달러매수($)": cost_usd,
                "달러평가($)": eval_usd,
                "배당수익($)": div_usd,
                "달러손익($)": price_pnl_usd,
                "배당포함손익($)": total_pnl_usd,
                "달러수익률(%)": ret_usd,
                "매수환율": avg_fx,
                "원화매수": cost_krw,
                "원화평가": eval_krw,
                "주가손익(원)": price_pnl_krw,
                "환차손익(원)": fx_pnl_krw,
                "배당환산(원)": div_krw,
                "원화총손익": total_pnl_krw,
                "원화수익률(%)": ret_krw,
                "상태": status,
            })

        # ----- B. 원화자산 (국내주식·ETF·금·현금, 달러연동 포함) -----
        else:
            div_krw = n(r.get(krw_div_col)) if krw_div_col else 0.0

            if cost_krw <= 0 and sheet_eval_krw > 0:
                cost_krw = sheet_eval_krw
            if qty <= 0 and avg_krw > 0 and cost_krw > 0:
                qty = cost_krw / avg_krw
            if cost_krw <= 0 and qty > 0 and avg_krw > 0:
                cost_krw = qty * avg_krw

            category = etc if etc else "원화자산"

            if not ticker:
                cur_krw = 0.0
                eval_krw = cost_krw
                status = "현금/수동"
            elif ticker == "GC=F":
                gold_oz, st_code = get_price(ticker)
                if np.isfinite(gold_oz) and np.isfinite(usdkrw) and qty > 0:
                    cur_krw = gold_oz / GOLD_OZ_TO_G * usdkrw
                    eval_krw = qty * cur_krw
                    status = "OK(국제금)"
                elif sheet_eval_krw > 0:
                    eval_krw = sheet_eval_krw
                    cur_krw = eval_krw / qty if qty > 0 else avg_krw
                    status = f"시트값({st_code})"
                else:
                    cur_krw = avg_krw
                    eval_krw = cost_krw
                    status = f"원가({st_code})"
            else:
                qp, st_code = get_price(ticker)
                if np.isfinite(qp) and qty > 0:
                    cur_krw = qp
                    eval_krw = qty * cur_krw
                    status = "OK"
                elif sheet_eval_krw > 0:
                    eval_krw = sheet_eval_krw
                    cur_krw = eval_krw / qty if qty > 0 else avg_krw
                    status = f"시트값({st_code})"
                else:
                    cur_krw = avg_krw
                    eval_krw = cost_krw
                    status = f"원가({st_code})"

            price_pnl_krw = eval_krw - cost_krw
            total_pnl_krw = price_pnl_krw + div_krw
            ret_krw = (total_pnl_krw / cost_krw * 100) if cost_krw > 0 else 0.0

            krw_rows.append({
                "소유자": owner,
                "구분": category,
                "계좌": account,
                "종목명": name,
                "티커": ticker or "-",
                "수량": qty,
                "매수단가": avg_krw,
                "현재가": cur_krw,
                "총매수금액": cost_krw,
                "평가금액": eval_krw,
                "배당수익": div_krw,
                "평가손익": price_pnl_krw,
                "배당포함손익": total_pnl_krw,
                "수익률(%)": ret_krw,
                "상태": status,
            })

    return pd.DataFrame(krw_rows), pd.DataFrame(usd_rows), col_info


# =========================================================
# 4. 화면 상단 & 필터
# =========================================================
head_l, head_r = st.columns([5, 1])
with head_l:
    st.title("📊 가족 자산 대시보드")
with head_r:
    if st.button("🔄 시세 새로고침", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

usdkrw = get_usdkrw()
raw_assets, assets_ok = load_sheet_safe(ASSET_SHEET)
raw_targets, targets_ok = load_sheet_safe(TARGET_SHEET)

if not assets_ok:
    st.error(f"구글시트에서 '{ASSET_SHEET}' 탭을 찾지 못했습니다.")
    st.stop()

krw_all, usd_all, col_info = build_assets(raw_assets, usdkrw)

# 소유자 필터
owners = sorted(
    set(
        (krw_all["소유자"].tolist() if not krw_all.empty else [])
        + (usd_all["소유자"].tolist() if not usd_all.empty else [])
    )
)
owners = [o for o in owners if o]
owner_pick = st.radio("소유자 보기", ["전체"] + owners, horizontal=True)

krw_df = krw_all if (owner_pick == "전체" or krw_all.empty) else krw_all[krw_all["소유자"] == owner_pick]
usd_df = usd_all if (owner_pick == "전체" or usd_all.empty) else usd_all[usd_all["소유자"] == owner_pick]

# 요약 수치 집계
krw_cost = krw_df["총매수금액"].sum() if not krw_df.empty else 0.0
krw_eval = krw_df["평가금액"].sum() if not krw_df.empty else 0.0
krw_div = krw_df["배당수익"].sum() if not krw_df.empty else 0.0
krw_price_pnl = krw_eval - krw_cost
krw_total_pnl = krw_price_pnl + krw_div
usd_linked_eval = (
    krw_df.loc[krw_df["구분"].str.contains("달러연동", na=False), "평가금액"].sum()
    if not krw_df.empty
    else 0.0
)

usd_cost_usd = usd_df["달러매수($)"].sum() if not usd_df.empty else 0.0
usd_eval_usd = usd_df["달러평가($)"].sum() if not usd_df.empty else 0.0
usd_div_usd = usd_df["배당수익($)"].sum() if not usd_df.empty else 0.0
usd_cost_krw = usd_df["원화매수"].sum() if not usd_df.empty else 0.0
usd_eval_krw = usd_df["원화평가"].sum() if not usd_df.empty else 0.0
usd_price_pnl_krw = usd_df["주가손익(원)"].sum() if not usd_df.empty else 0.0
usd_fx_pnl_krw = usd_df["환차손익(원)"].sum() if not usd_df.empty else 0.0
usd_div_krw = usd_df["배당환산(원)"].sum() if not usd_df.empty else 0.0
usd_total_pnl_krw = usd_df["원화총손익"].sum() if not usd_df.empty else 0.0

total_cost = krw_cost + usd_cost_krw
total_eval = krw_eval + usd_eval_krw
total_pnl = krw_total_pnl + usd_total_pnl_krw
usd_exposure_pct = (
    (usd_eval_krw + usd_linked_eval) / total_eval * 100 if total_eval > 0 else 0.0
)
usd_avg_fx = (usd_cost_krw / usd_cost_usd) if usd_cost_usd > 0 else np.nan
avg_fx_text = f"{usd_avg_fx:,.2f}원" if np.isfinite(usd_avg_fx) else "-"
fx_diff_text = (
    f" (현재 대비 {usdkrw - usd_avg_fx:+,.2f}원)"
    if (np.isfinite(usd_avg_fx) and np.isfinite(usdkrw))
    else ""
)

c1, c2, c3, c4 = st.columns(4)
c1.metric(
    "총 평가자산",
    won(total_eval),
    delta=f"{won(total_pnl)} ({pct(total_pnl / total_cost * 100)})" if total_cost else None,
    help="원화자산 + 달러자산(원화환산), 손익은 원화·달러 배당수익 포함 기준",
)
c2.metric(
    "🇰🇷 원화자산",
    won(krw_eval),
    delta=f"{won(krw_total_pnl)} ({pct(krw_total_pnl / krw_cost * 100)})" if krw_cost else None,
    help=f"평가손익 {won(krw_price_pnl)} · 배당 {won(krw_div)}",
)
c3.metric(
    "🇺🇸 달러자산 (원화환산)",
    won(usd_eval_krw),
    delta=f"{won(usd_total_pnl_krw)} ({pct(usd_total_pnl_krw / usd_cost_krw * 100)})" if usd_cost_krw else None,
    help=f"달러 평가액 {usd(usd_eval_usd)} · 배당 {usd(usd_div_usd)}",
)
c4.metric(
    "현재 원/달러 환율",
    f"{usdkrw:,.2f}원" if np.isfinite(usdkrw) else "조회 실패",
    delta=f"환차손익 {won(usd_fx_pnl_krw)}" if not usd_df.empty else None,
)

st.caption(
    f"총 매수원금 {won(total_cost)} · 달러자산 평균 매수환율 **{avg_fx_text}**{fx_diff_text} · "
    f"달러 노출 비중(달러자산+달러연동) {usd_exposure_pct:.1f}%"
)
st.caption(
    f"원화자산 손익 분해 — 평가손익 {won(krw_price_pnl)} / 배당 {won(krw_div)}  |  "
    f"달러자산 손익 분해 — 주가손익 {won(usd_price_pnl_krw)} / 환차손익 {won(usd_fx_pnl_krw)} / 배당 {won(usd_div_krw)}"
)

st.divider()

# =========================================================
# 5. 메인 탭 3개
# =========================================================
tab_krw, tab_usd, tab_target = st.tabs(["🇰🇷 원화자산", "🇺🇸 달러자산", "🎯 타겟주가 알림"])

# --- 탭 1: 원화자산 ---
with tab_krw:
    st.caption("국내 주식·ETF·금현물·원화현금입니다. 국내 상장 미국채 ETF 등은 '구분'에 달러연동으로 표시됩니다.")
    if krw_df.empty:
        st.info("표시할 원화자산이 없습니다.")
    else:
        k1, k2, k3 = st.columns(3)
        k1.metric("원화 평가금액", won(krw_eval), delta=f"배당포함 {won(krw_total_pnl)}")
        k2.metric("평가손익 (주가)", won(krw_price_pnl))
        k3.metric("원화 누적 배당수익", won(krw_div))

        view = krw_df.sort_values(["구분", "평가금액"], ascending=[True, False]).copy()
        disp = pd.DataFrame({
            "소유자": view["소유자"],
            "구분": view["구분"],
            "계좌": view["계좌"],
            "종목명": view["종목명"],
            "티커": view["티커"],
            "수량": view["수량"].map(qty_fmt),
            "매수단가": view["매수단가"].map(lambda x: f"{x:,.0f}" if x > 0 else "-"),
            "현재가": view["현재가"].map(lambda x: f"{x:,.0f}" if x > 0 else "-"),
            "총매수금액": view["총매수금액"].map(lambda x: f"{x:,.0f}"),
            "평가금액": view["평가금액"].map(lambda x: f"{x:,.0f}"),
            "배당수익": view["배당수익"].map(lambda x: f"{x:,.0f}" if x > 0 else "-"),
            "평가손익(배당포함)": view["배당포함손익"].map(lambda x: f"{x:+,.0f}"),
            "수익률": view["수익률(%)"].map(pct),
            "상태": view["상태"],
        })
        total_row = pd.DataFrame([{
            "소유자": "합계", "구분": "", "계좌": "", "종목명": f"{len(view)}개 항목",
            "티커": "", "수량": "", "매수단가": "", "현재가": "",
            "총매수금액": f"{krw_cost:,.0f}",
            "평가금액": f"{krw_eval:,.0f}",
            "배당수익": f"{krw_div:,.0f}",
            "평가손익(배당포함)": f"{krw_total_pnl:+,.0f}",
            "수익률": pct(krw_total_pnl / krw_cost * 100) if krw_cost else "-",
            "상태": "",
        }])
        out_krw = pd.concat([disp, total_row], ignore_index=True)
        st.dataframe(
            out_krw,
            use_container_width=True,
            hide_index=True,
            height=min(120 + len(out_krw) * 35, 900),
        )

# --- 탭 2: 달러자산 ---
with tab_usd:
    if usd_df.empty:
        st.info("표시할 달러자산이 없습니다.")
    else:
        u1, u2, u3, u4 = st.columns(4)
        u1.metric("달러 평가금액", usd(usd_eval_usd), delta=f"배당포함 {usd((usd_eval_usd - usd_cost_usd) + usd_div_usd)}")
        u2.metric("누적 배당수익", usd(usd_div_usd), delta=won(usd_div_krw))
        u3.metric("주가 평가손익 (원화)", won(usd_price_pnl_krw))
        u4.metric("환차손익 (원화)", won(usd_fx_pnl_krw))

        view_mode = st.radio(
            "표시 범위",
            ["핵심 요약", "달러 상세", "원화·환차손익 상세", "전체 보기"],
            horizontal=True,
        )

        view = usd_df.sort_values("달러평가($)", ascending=False).copy()
        disp = pd.DataFrame({
            "소유자": view["소유자"],
            "종목명": view["종목명"],
            "티커": view["티커"],
            "수량": view["수량"].map(qty_fmt),
            "매수단가($)": view["매수단가($)"].map(lambda x: f"{x:,.2f}"),
            "현재가($)": view["현재가($)"].map(lambda x: f"{x:,.2f}"),
            "달러매수($)": view["달러매수($)"].map(lambda x: f"{x:,.2f}"),
            "달러평가($)": view["달러평가($)"].map(lambda x: f"{x:,.2f}"),
            "배당($)": view["배당수익($)"].map(lambda x: f"{x:,.2f}" if x > 0 else "-"),
            "달러손익(배당포함)": view["배당포함손익($)"].map(lambda x: f"{x:+,.2f}"),
            "달러수익률": view["달러수익률(%)"].map(pct),
            "매수환율": view["매수환율"].map(lambda x: f"{x:,.1f}"),
            "원화매수": view["원화매수"].map(lambda x: f"{x:,.0f}"),
            "원화평가": view["원화평가"].map(lambda x: f"{x:,.0f}"),
            "주가손익(원)": view["주가손익(원)"].map(lambda x: f"{x:+,.0f}"),
            "환차손익(원)": view["환차손익(원)"].map(lambda x: f"{x:+,.0f}"),
            "원화총손익": view["원화총손익"].map(lambda x: f"{x:+,.0f}"),
            "원화수익률": view["원화수익률(%)"].map(pct),
            "상태": view["상태"],
        })

        total_u = {c: "" for c in disp.columns}
        total_u.update({
            "소유자": "합계",
            "종목명": f"{len(view)}개 항목",
            "매수환율": f"{usd_avg_fx:,.1f}" if np.isfinite(usd_avg_fx) else "-",
            "달러매수($)": f"{usd_cost_usd:,.2f}",
            "달러평가($)": f"{usd_eval_usd:,.2f}",
            "배당($)": f"{usd_div_usd:,.2f}",
            "달러손익(배당포함)": f"{(usd_eval_usd - usd_cost_usd + usd_div_usd):+,.2f}",
            "달러수익률": pct((usd_eval_usd - usd_cost_usd + usd_div_usd) / usd_cost_usd * 100) if usd_cost_usd else "-",
            "원화매수": f"{usd_cost_krw:,.0f}",
            "원화평가": f"{usd_eval_krw:,.0f}",
            "주가손익(원)": f"{usd_price_pnl_krw:+,.0f}",
            "환차손익(원)": f"{usd_fx_pnl_krw:+,.0f}",
            "원화총손익": f"{usd_total_pnl_krw:+,.0f}",
            "원화수익률": pct(usd_total_pnl_krw / usd_cost_krw * 100) if usd_cost_krw else "-",
        })
        out_usd = pd.concat([disp, pd.DataFrame([total_u])], ignore_index=True)

        if view_mode == "핵심 요약":
            cols = ["소유자", "종목명", "현재가($)", "달러평가($)", "달러손익(배당포함)", "달러수익률", "주가손익(원)", "환차손익(원)", "원화총손익", "원화수익률"]
        elif view_mode == "달러 상세":
            cols = ["소유자", "종목명", "티커", "수량", "매수단가($)", "현재가($)", "달러매수($)", "달러평가($)", "배당($)", "달러손익(배당포함)", "달러수익률", "상태"]
        elif view_mode == "원화·환차손익 상세":
            cols = ["소유자", "종목명", "매수환율", "원화매수", "원화평가", "주가손익(원)", "환차손익(원)", "원화총손익", "원화수익률", "상태"]
        else:
            cols = list(disp.columns)

        st.dataframe(
            out_usd[cols],
            use_container_width=True,
            hide_index=True,
            height=min(120 + len(out_usd) * 35, 900),
        )

# --- 탭 3: 타겟주가 알림 ---
with tab_target:
    st.caption("현재가가 타겟주가 이하로 내려오면 초록색(🟢 매수 도달), +5% 이내면 노란색(🟡 근접)으로 표시됩니다.")

    if targets_ok and not raw_targets.empty and {"종목명", "티커", "타겟주가"}.issubset(raw_targets.columns):
        base_targets = raw_targets.copy()
        if "메모" not in base_targets.columns:
            base_targets["메모"] = ""
    else:
        base_targets = pd.DataFrame(DEFAULT_TARGETS)
        st.info("구글시트에 '타겟주가' 탭이 아직 없어 기본 리스트를 불러왔습니다. 아래에서 타겟주가를 수정하고 저장하면 시트에 탭이 자동 추가됩니다.")

    monitor_rows = []
    for _, r in base_targets.iterrows():
        tkr = str(r.get("티커", "")).strip()
        target_p = n(r.get("타겟주가"))
        cur_p, st_code = get_price(tkr)

        if np.isfinite(cur_p) and target_p > 0:
            gap_pct = (cur_p - target_p) / target_p * 100
            if cur_p <= target_p:
                signal = "🟢 매수 도달"
            elif gap_pct <= 5.0:
                signal = "🟡 근접 (+5% 이내)"
            else:
                signal = "⚪ 대기"
        else:
            gap_pct = np.nan
            signal = f"⚠️ {st_code}"

        monitor_rows.append({
            "신호": signal,
            "종목명": str(r.get("종목명", "")).strip(),
            "티커": tkr,
            "현재가": cur_p,
            "타겟주가": target_p,
            "괴리율(%)": gap_pct,
            "메모": str(r.get("메모", "")).strip(),
        })

    mon_df = pd.DataFrame(monitor_rows)

    def highlight_signal(row):
        sig = str(row["신호"])
        if "매수 도달" in sig:
            return ["background-color: #d1fae5; color: #065f46; font-weight: 600;"] * len(row)
        if "근접" in sig:
            return ["background-color: #fef3c7; color: #92400e;"] * len(row)
        return [""] * len(row)

    styled = (
        mon_df.style
        .apply(highlight_signal, axis=1)
        .format({
            "현재가": lambda x: f"{x:,.2f}" if np.isfinite(x) else "-",
            "타겟주가": lambda x: f"{x:,.2f}" if np.isfinite(x) else "-",
            "괴리율(%)": lambda x: f"{x:+.2f}%" if np.isfinite(x) else "-",
        })
    )
    st.dataframe(
        styled,
        use_container_width=True,
        hide_index=True,
        height=min(120 + len(mon_df) * 35, 800),
    )

    with st.expander("✏️ 타겟주가 수정 / 종목 추가 (구글시트 자동 저장)", expanded=not targets_ok):
        edit_df = base_targets[["종목명", "티커", "타겟주가", "메모"]].copy()
        edit_df["타겟주가"] = edit_df["타겟주가"].apply(n)
        edited = st.data_editor(
            edit_df,
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
        )
        if st.button("💾 구글시트에 '타겟주가' 저장", type="primary"):
            try:
                save_targets_sheet(TARGET_SHEET, edited)
                st.success("구글시트 '타겟주가' 탭에 저장했습니다.")
                st.rerun()
            except Exception as e:
                st.error(f"저장 실패: {e}")

with st.expander("🔍 시트 열 인식 상태 확인 (배당이 0원으로 나올 때)", expanded=False):
    st.write(f"- 원화 배당으로 인식된 열: `{col_info['krw_div_col']}`")
    st.write(f"- 달러 배당으로 인식된 열: `{col_info['usd_div_col']}`")
    st.write("- `자산` 탭 전체 인식 열 목록:", col_info["headers"])
