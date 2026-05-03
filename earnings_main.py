"""
決算サマリー自動生成パイプライン — メインスクリプト

Usage:
  python earnings_main.py --market JP --mode summary    # 日本株まとめ（05:00 JST）
  python earnings_main.py --market US --mode breaking  # 米国株速報（08:00 JST）
  python earnings_main.py --market US --mode summary   # 米国株まとめ（18:00 JST）
  python earnings_main.py --market JP --mode summary --dry-run

cron設定例（Linux / macOS）:
  0 5  * * * python earnings_main.py --market JP --mode summary
  0 8  * * * python earnings_main.py --market US --mode breaking
  0 18 * * * python earnings_main.py --market US --mode summary
"""

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

# Windows cp932 での文字化けを防ぐ（UTF-8 出力に統一）
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from earnings_collect import (
    cleanup_old_processed_filings,
    deduplicate_by_ticker,
    download_edinet_pdf,
    extract_text_from_html,
    extract_text_from_pdf,
    fetch_edgar_filings,
    fetch_edgar_html,
    fetch_edinet_documents,
    get_usd_jpy_rate,
    has_edgar_item_202,
    has_financial_data,
    is_already_processed,
    load_watchlist,
    mark_as_processed,
    select_top_n,
)
from earnings_generate import (
    notify_slack_batch_done,
    notify_slack_limit_exceeded,
    run_pipeline_for_filing,
)

JST = timezone(timedelta(hours=9))

DAILY_LIMIT_SUMMARY = int(os.getenv("DAILY_MAX_ARTICLES", "20"))
DAILY_LIMIT_BREAKING = int(os.getenv("DAILY_MAX_ARTICLES_BREAKING", "10"))
LOOKBACK_SUMMARY = int(os.getenv("LOOKBACK_HOURS", "24"))
LOOKBACK_BREAKING = 4


def _parse_args():
    parser = argparse.ArgumentParser(description="決算サマリー生成パイプライン")
    parser.add_argument("--market", choices=["JP", "US"], required=True, help="対象市場")
    parser.add_argument("--lookback", type=int, default=None, help="遡り時間（時間単位）。省略時はmodeに応じた既定値")
    parser.add_argument(
        "--mode",
        choices=["summary", "breaking"],
        required=True,
        help="summary=24時間分, breaking=4時間分（米国速報）",
    )
    parser.add_argument("--dry-run", action="store_true", help="書類取得のみ・記事生成なし")
    return parser.parse_args()


def main():
    args = _parse_args()
    now = datetime.now(JST)
    print(f"[{now.strftime('%Y-%m-%d %H:%M JST')}] 決算パイプライン開始 "
          f"market={args.market} mode={args.mode}"
          + (" [DRY-RUN]" if args.dry_run else ""))

    cleanup_old_processed_filings()

    watchlist = load_watchlist()
    us_stocks = watchlist.get("us", [])

    if args.mode == "breaking":
        lookback_hours = LOOKBACK_BREAKING
        daily_limit = DAILY_LIMIT_BREAKING
        form_types = ["8-K"]
    else:
        lookback_hours = LOOKBACK_SUMMARY
        daily_limit = DAILY_LIMIT_SUMMARY
        form_types = ["10-Q", "10-K", "8-K"]

    if args.lookback is not None:
        lookback_hours = args.lookback
        form_types = ["10-Q", "10-K", "8-K"]

    usd_jpy_rate = get_usd_jpy_rate()
    print(f"USD/JPY レート: {usd_jpy_rate:.2f}")

    print(f"書類を取得中（過去{lookback_hours}時間）...")
    if args.market == "JP":
        filings = fetch_edinet_documents(lookback_hours=lookback_hours)
    else:
        filings = fetch_edgar_filings(
            us_stocks,
            lookback_hours=lookback_hours,
            form_types=form_types,
        )
        if args.mode == "breaking":
            filings = _filter_breaking_8k(filings)

    print(f"取得: {len(filings)}件")

    filings = [f for f in filings if not is_already_processed(f["accession_number"])]
    print(f"未処理: {len(filings)}件")

    if args.market == "US" and filings:
        before = len(filings)
        filings = deduplicate_by_ticker(filings)
        if len(filings) < before:
            print(f"銘柄重複除外: {before}件 → {len(filings)}件")

    if not filings:
        print("新規決算書類なし。終了します。")
        sys.exit(0)

    if args.dry_run:
        print("\n[DRY-RUN] 処理対象書類一覧:")
        for f in filings:
            print(f"  {f['name_ja']} ({f['ticker']}) — {f.get('doc_type','')} {f.get('period','')}")
        sys.exit(0)

    if len(filings) > daily_limit:
        selected, excluded = select_top_n(filings, daily_limit, args.market, usd_jpy_rate)
        print(f"上限超過：{len(filings)}件中上位{len(selected)}件を選定")
        notify_slack_limit_exceeded(len(filings), selected, excluded)
    else:
        selected = filings

    ok = 0
    ng = 0
    done_ids = []
    done_filings = []
    for filing in selected:
        name = filing.get("name_ja", filing["ticker"])
        print(f"\n処理: {name} ({filing['ticker']}) {filing.get('doc_type','')}")

        document_text = _fetch_document(filing, args.market)
        if not document_text:
            print(f"  テキスト取得失敗 → スキップ")
            ng += 1
            continue

        if args.market == "US" and not has_financial_data(document_text):
            print(f"  財務数値なし → スキップ")
            mark_as_processed(filing["accession_number"])
            ng += 1
            continue

        article_id = run_pipeline_for_filing(
            filing=filing,
            document_text=document_text,
            market=args.market,
            mode=args.mode,
        )
        if article_id:
            mark_as_processed(filing["accession_number"])
            done_ids.append(article_id)
            done_filings.append(filing)
            ok += 1
        else:
            ng += 1

    print(f"\nパイプライン完了: 成功={ok}件 / 失敗={ng}件")

    notify_slack_batch_done(done_ids, done_filings)


def _fetch_document(filing: dict, market: str) -> str | None:
    """書類テキストを取得（JP=PDF, US=HTML）"""
    if market == "JP":
        pdf_path = download_edinet_pdf(filing)
        if not pdf_path:
            return None
        return extract_text_from_pdf(pdf_path)
    else:
        html = fetch_edgar_html(filing)
        if not html:
            return None
        return html


def _filter_breaking_8k(filings: list) -> list:
    """速報バッチ用：Item 2.02（業績発表）を含む8-Kのみ残す"""
    filtered = []
    for f in filings:
        index_url = f.get("filing_index_url", "")
        if index_url and has_edgar_item_202(index_url):
            filtered.append(f)
        else:
            print(f"  スキップ（Item 2.02 なし）: {f.get('name_ja', '')} ({f['ticker']})")
    return filtered


if __name__ == "__main__":
    main()
