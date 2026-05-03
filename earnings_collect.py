"""
決算書類取得モジュール
- EDINET API (日本株 決算短信)
- SEC EDGAR submissions API (米国株 10-Q/10-K/8-K)
- PDF/HTML テキスト抽出
- 時価総額・為替レート取得
- 処理済み書類の重複排除管理

依存: pip install pdfplumber feedparser beautifulsoup4 yfinance pyyaml
"""

import io
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import feedparser
import requests
import yaml

WATCHLIST_PATH = os.getenv("WATCHLIST_PATH", "watchlist.yaml")
PROCESSED_FILINGS_PATH = "processed_filings.json"
FILINGS_RETENTION_DAYS = 7

EDINET_DECISION_CODES = {"120", "130", "140", "150", "160"}
EDINET_BASE_URL = "https://api.edinet-fsa.go.jp/api/v2"

# SEC EDGAR の利用規約に従い、User-Agent にメールアドレスを含めること
# https://www.sec.gov/os/accessing-edgar-data
EDGAR_HEADERS = {
    "User-Agent": "NoteGenerator/1.0 your-email@example.com",
    "Accept-Encoding": "gzip, deflate",
}

JST = timezone(timedelta(hours=9))
UTC = timezone.utc


# ─────────────────────────────────────────
# ウォッチリスト
# ─────────────────────────────────────────

def load_watchlist(path: str = WATCHLIST_PATH) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ─────────────────────────────────────────
# 処理済み書類の重複排除
# ─────────────────────────────────────────

def _load_processed() -> dict:
    if not os.path.exists(PROCESSED_FILINGS_PATH):
        return {}
    try:
        with open(PROCESSED_FILINGS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save_processed(data: dict) -> None:
    with open(PROCESSED_FILINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def is_already_processed(accession_number: str) -> bool:
    return accession_number in _load_processed()


def mark_as_processed(accession_number: str) -> None:
    data = _load_processed()
    data[accession_number] = datetime.now(JST).isoformat()
    _save_processed(data)


def cleanup_old_processed_filings(days: int = FILINGS_RETENTION_DAYS) -> None:
    data = _load_processed()
    cutoff = datetime.now(JST) - timedelta(days=days)
    cleaned = {}
    for k, v in data.items():
        try:
            if datetime.fromisoformat(v) > cutoff:
                cleaned[k] = v
        except (ValueError, TypeError):
            pass
    removed = len(data) - len(cleaned)
    if removed:
        print(f"処理済み記録を{removed}件削除しました（{days}日超過）")
    _save_processed(cleaned)


# ─────────────────────────────────────────
# EDINET API（日本株）
# ─────────────────────────────────────────

def fetch_edinet_documents(lookback_hours: int = 24) -> list:
    """EDINET APIから直近lookback_hours時間以内の全上場企業の決算短信を取得して返す。
    ウォッチリストによる絞り込みは行わない（全件取得→時価総額で上位選定）。
    """
    now = datetime.now(JST)
    cutoff = now - timedelta(hours=lookback_hours)

    days_to_cover = (lookback_hours // 24) + 2
    dates_to_check = [
        (now - timedelta(days=d)).strftime("%Y-%m-%d")
        for d in range(days_to_cover)
    ]

    filings = []
    seen_ids = set()

    api_key = os.getenv("EDINET_API_KEY", "")
    headers = {
        "Ocp-Apim-Subscription-Key": api_key,
        "Subscription-Key": api_key,
    } if api_key else {}

    for date_str in dates_to_check:
        url = f"{EDINET_BASE_URL}/documents.json"
        params = {"date": date_str, "type": 2}
        if api_key:
            params["Subscription-Key"] = api_key
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"EDINET API エラー ({date_str}): {e}")
            continue

        meta = data.get("metadata", {})
        results = data.get("results", []) or []
        decision_count = sum(1 for r in results if str(r.get("docTypeCode","")) in EDINET_DECISION_CODES)
        print(f"  {date_str}: status={meta.get('status')} 全書類={len(results)}件 決算短信={decision_count}件")

        for result in results:
            doc_type_code = str(result.get("docTypeCode", ""))
            if doc_type_code not in EDINET_DECISION_CODES:
                continue

            doc_id = result.get("docID", "")
            if not doc_id or doc_id in seen_ids:
                continue

            submitted_raw = result.get("submitDateTime", "")
            submit_dt = _parse_edinet_datetime(submitted_raw)
            if submit_dt is None or submit_dt < cutoff:
                continue

            securities_code = result.get("secCode") or ""
            if securities_code == "00000":
                continue

            doc_desc = result.get("docDescription", "")
            if "投資信託受益証券" in doc_desc or "投資証券" in doc_desc:
                continue
            if "信託受益証券等" in doc_desc:
                continue
            if doc_desc.startswith("訂正"):
                continue
            if "外国会社" in doc_desc or doc_desc.startswith("外国"):
                continue

            ticker = securities_code[:4] if len(securities_code) >= 4 else ""
            filer_name = result.get("filerName", "")

            seen_ids.add(doc_id)
            filings.append({
                "accession_number": doc_id,
                "doc_id": doc_id,
                "edinet_code": result.get("edinetCode", ""),
                "ticker": ticker,
                "name_ja": filer_name,
                "submitted_at": submitted_raw,
                "doc_type": result.get("docDescription", "決算短信"),
                "period": result.get("periodEnd", ""),
                "market": "JP",
            })

    return filings


def _parse_edinet_datetime(raw: str):
    """EDINET の submitDateTime（JST文字列）をdatetimeに変換"""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=JST)
        except (ValueError, TypeError):
            pass
    return None


def download_edinet_pdf(filing: dict) -> str | None:
    """EDINET APIからPDFをZIPでダウンロードし、一時ファイルパスを返す"""
    doc_id = filing["doc_id"]
    api_key = os.getenv("EDINET_API_KEY", "")
    headers = {
        "Ocp-Apim-Subscription-Key": api_key,
        "Subscription-Key": api_key,
    } if api_key else {}
    url = f"{EDINET_BASE_URL}/documents/{doc_id}"
    params = {"type": 2}
    if api_key:
        params["Subscription-Key"] = api_key
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=90)
        resp.raise_for_status()

        try:
            zip_data = io.BytesIO(resp.content)
            with zipfile.ZipFile(zip_data) as z:
                pdf_files = [f for f in z.namelist() if f.lower().endswith(".pdf")]
                if not pdf_files:
                    print(f"ZIP内にPDFなし: {doc_id}")
                    return None
                pdf_content = z.read(pdf_files[0])
        except zipfile.BadZipFile:
            if resp.content[:4] == b"%PDF":
                pdf_content = resp.content
            else:
                print(f"ZIP/PDF形式不明 ({doc_id})")
                return None

        fd, temp_path = tempfile.mkstemp(suffix=".pdf")
        with os.fdopen(fd, "wb") as f:
            f.write(pdf_content)
        return temp_path

    except Exception as e:
        print(f"PDF ダウンロードエラー ({doc_id}): {e}")
        return None


def extract_text_from_pdf(pdf_path: str, max_pages: int = 30) -> str | None:
    """pdfplumberでPDFからテキスト抽出（処理後に一時ファイルを削除）"""
    try:
        import pdfplumber
        with pdfplumber.open(pdf_path) as pdf:
            pages = pdf.pages[:max_pages]
            text = "\n".join(page.extract_text() or "" for page in pages)
        return text[:50000]
    except Exception as e:
        print(f"PDF テキスト抽出エラー: {e}")
        return None
    finally:
        try:
            os.unlink(pdf_path)
        except OSError:
            pass


# ─────────────────────────────────────────
# SEC EDGAR submissions API（米国株）
# ─────────────────────────────────────────

def fetch_edgar_filings(
    stocks: list,
    lookback_hours: int = 24,
    form_types: list | None = None,
) -> list:
    """EDGAR submissions APIから直近lookback_hours時間以内の書類を取得して返す。"""
    if form_types is None:
        form_types = ["10-Q", "10-K", "8-K"]

    form_types_set = set(form_types)
    now = datetime.now(UTC)
    cutoff_date = (now - timedelta(hours=lookback_hours)).date()

    filings = []
    seen_accessions = set()

    for stock in stocks:
        cik = stock.get("cik", "")
        if not cik:
            continue
        cik_padded = cik.zfill(10)
        cik_numeric = cik.lstrip("0") or "0"

        url = f"https://data.sec.gov/submissions/CIK{cik_padded}.json"
        try:
            resp = requests.get(url, headers=EDGAR_HEADERS, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            time.sleep(0.1)
        except Exception as e:
            print(f"  EDGAR submissions エラー ({stock['ticker']}): {e}")
            continue

        recent = data.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])

        for form, date_str, accession in zip(forms, dates, accessions):
            if form not in form_types_set:
                continue
            try:
                filing_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                continue
            if filing_date < cutoff_date:
                continue
            if accession in seen_accessions:
                continue

            seen_accessions.add(accession)
            index_url = _build_filing_index_url(cik_numeric, accession)

            filings.append({
                "accession_number": accession,
                "cik": cik_padded,
                "ticker": stock["ticker"],
                "name_ja": stock["name_ja"],
                "submitted_at": date_str,
                "doc_type": form,
                "filing_index_url": index_url,
                "market": "US",
                "period": "",
            })

    return filings


def _build_filing_index_url(cik_numeric: str, accession_number: str) -> str:
    accession_no_dashes = accession_number.replace("-", "")
    return (
        f"https://www.sec.gov/Archives/edgar/data/{cik_numeric}"
        f"/{accession_no_dashes}/{accession_number}-index.htm"
    )


def has_edgar_item_202(filing_index_url: str) -> bool:
    """8-KのindexページにItem 2.02が含まれるかチェック"""
    try:
        resp = requests.get(filing_index_url, headers=EDGAR_HEADERS, timeout=15)
        resp.raise_for_status()
        return "2.02" in resp.text
    except Exception:
        return False


def deduplicate_by_ticker(filings: list) -> list:
    """ticker単位でグループ化し、優先順位が最も高い1件のみ残す（US EDGAR用）。
    優先順位: 10-Q > 10-K > 8-K(Item 2.02) > その他8-K(スキップ)
    """
    from collections import defaultdict
    groups: dict[str, list] = defaultdict(list)
    for f in filings:
        groups[f["ticker"]].append(f)

    result = []
    for ticker, group in groups.items():
        if len(group) == 1:
            result.append(group[0])
            continue
        best = _select_best_filing_for_ticker(group)
        for s in group:
            if s is not best:
                print(f"  スキップ（同一銘柄重複）: {s.get('name_ja', '')} ({ticker}) {s.get('doc_type', '')}")
        if best:
            result.append(best)
        else:
            print(f"  スキップ（{ticker}：財務数値含む書類なし）")
    return result


def _select_best_filing_for_ticker(filings: list) -> dict | None:
    """同一tickerの複数書類から優先順位最上位の1件を返す。対象なければNone。"""
    for form in ("10-Q", "10-K"):
        for f in filings:
            if f.get("doc_type") == form:
                return f
    for f in filings:
        if f.get("doc_type") == "8-K":
            index_url = f.get("filing_index_url", "")
            if index_url and has_edgar_item_202(index_url):
                return f
    return None


def fetch_edgar_html(filing: dict) -> str | None:
    """EDGAR申請indexからHTML本文を取得してテキストとして返す"""
    index_url = filing.get("filing_index_url", "")
    if not index_url:
        return None

    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urlparse, parse_qs

        resp = requests.get(index_url, headers=EDGAR_HEADERS, timeout=30)
        resp.raise_for_status()
        time.sleep(0.1)

        soup = BeautifulSoup(resp.text, "html.parser")
        doc_url = _find_primary_document_url(soup, filing["doc_type"])
        if not doc_url:
            print(f"  書類URL未取得 ({filing.get('ticker','')} {filing.get('doc_type','')}): スキップ")
            return None

        if "/ix?doc=" in doc_url:
            doc_path = parse_qs(urlparse(doc_url).query).get("doc", [""])[0]
            if doc_path:
                doc_url = f"https://www.sec.gov{doc_path}" if doc_path.startswith("/") else doc_path

        doc_resp = requests.get(doc_url, headers=EDGAR_HEADERS, timeout=60)
        doc_resp.raise_for_status()
        return extract_text_from_html(doc_resp.text)

    except Exception as e:
        print(f"EDGAR HTML 取得エラー: {e}")
        return None


def _find_primary_document_url(soup, form_type: str) -> str | None:
    """EDGAR indexページから主要書類のURLを探す。
    8-K の場合は EX-99.1 / EX-99 を優先する（8-K 本体は表紙のみで数値がないため）。
    """
    ft = form_type.upper()
    primary_types = {ft, ft + "/A"}

    ex99_url = None
    primary_url = None

    for table in soup.find_all("table", class_="tableFile"):
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 3:
                continue
            desc_cell = cells[1].get_text(strip=True).upper()
            type_cell = cells[3].get_text(strip=True).upper() if len(cells) > 3 else ""
            link = cells[2].find("a")
            if not link or not link.get("href"):
                continue
            href = link["href"]
            if not href.startswith("http"):
                href = f"https://www.sec.gov{href}"

            is_ex99 = desc_cell.startswith("EX-99") or type_cell.startswith("EX-99")
            is_primary = desc_cell in primary_types or type_cell in primary_types

            if ex99_url is None and is_ex99:
                ex99_url = href
            if primary_url is None and is_primary:
                primary_url = href

    if ft in {"8-K", "8-K/A"}:
        return ex99_url or primary_url
    return primary_url or ex99_url


def extract_text_from_html(html_content: str, max_chars: int = 50000) -> str | None:
    """BeautifulSoupでHTMLからテキスト抽出。iXBRL隠しヘッダーは除去する。"""
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_content, "html.parser")

        _IXBRL_META_TAGS = {"ix:header", "ix:references", "xbrli:xbrl", "xbrl"}
        to_decompose, to_unwrap = [], []
        for tag in soup.find_all(True):
            tag_name = getattr(tag, "name", "") or ""
            if ":" in tag_name:
                if tag_name.lower() in _IXBRL_META_TAGS:
                    to_decompose.append(tag)
                else:
                    to_unwrap.append(tag)
                continue
            style = tag.get("style", "") if callable(getattr(tag, "get", None)) else ""
            normalized = style.replace(" ", "").lower()
            if "display:none" in normalized or "visibility:hidden" in normalized:
                to_decompose.append(tag)
        for tag in to_decompose:
            try:
                tag.decompose()
            except Exception:
                pass
        for tag in to_unwrap:
            try:
                tag.unwrap()
            except Exception:
                pass

        for tag in soup(["script", "style", "nav", "footer", "head"]):
            tag.decompose()

        text = soup.get_text(separator="\n", strip=True)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text[:max_chars]
    except Exception as e:
        print(f"HTML テキスト抽出エラー: {e}")
        return None


_FINANCIAL_KEYWORDS_RE = re.compile(
    r'\b(?:net\s+(?:revenue|revenues|sales|income|earnings)'
    r'|operating\s+(?:income|profit)'
    r'|revenue|revenues)\b',
    re.IGNORECASE,
)


def has_financial_data(text: str) -> bool:
    """テキスト中に売上高・営業利益・純利益いずれかのキーワードが含まれるか確認（EDGAR用）。"""
    return bool(_FINANCIAL_KEYWORDS_RE.search(text or ""))


# ─────────────────────────────────────────
# 時価総額・為替レート
# ─────────────────────────────────────────

_market_cap_cache: dict = {}


def get_usd_jpy_rate() -> float:
    """Yahoo Finance APIからUSD/JPYレートを取得（失敗時は150円を返す）"""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/USDJPY=X"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        rate = data["chart"]["result"][0]["meta"]["regularMarketPrice"]
        return float(rate)
    except Exception as e:
        print(f"USD/JPY 取得エラー: {e} → デフォルト150円を使用")
        return 150.0


def get_market_cap_jpy(ticker: str, market: str, usd_jpy_rate: float) -> float:
    """yfinanceで時価総額を取得してJPY換算（失敗時は0）"""
    cache_key = f"{ticker}_{market}"
    if cache_key in _market_cap_cache:
        return _market_cap_cache[cache_key]

    try:
        import yfinance as yf
        suffix = ".T" if market == "JP" else ""
        info = yf.Ticker(f"{ticker}{suffix}").info
        market_cap = info.get("marketCap") or 0
        jpy = market_cap * usd_jpy_rate if market == "US" else market_cap
        _market_cap_cache[cache_key] = jpy
        return jpy
    except Exception as e:
        print(f"時価総額取得エラー ({ticker}): {e}")
        _market_cap_cache[cache_key] = 0
        return 0


def select_top_n(
    filings: list,
    n: int,
    market: str,
    usd_jpy_rate: float,
) -> tuple[list, list]:
    """時価総額（JPY換算）上位N件を返す。戻り値: (selected, excluded)"""
    for f in filings:
        f["_market_cap_jpy"] = get_market_cap_jpy(f["ticker"], market, usd_jpy_rate)
        time.sleep(0.05)

    sorted_filings = sorted(filings, key=lambda f: f["_market_cap_jpy"], reverse=True)
    selected = sorted_filings[:n]
    excluded = sorted_filings[n:]
    return selected, excluded
