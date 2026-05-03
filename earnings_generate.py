"""
決算サマリー生成・通知モジュール（デモ版）

デモ版の制限:
  記事本文は「○○社の短信が投稿されました」のみを出力します。
  実際のシステムでは Claude API を用いた詳細な記事生成・ファクトチェックを行います。

処理フロー:
  1. generate_article()  — 記事本文の生成
  2. save_to_pending()   — pending_articles.json への保存
  3. notify_slack_*()    — Slack 通知
"""

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import requests
from dotenv import load_dotenv

load_dotenv()

PENDING_ARTICLES_PATH = "pending_articles.json"
JST = timezone(timedelta(hours=9))


# ─────────────────────────────────────────
# 記事生成
# ─────────────────────────────────────────

def generate_article(document_text: str, filing: dict, market: str) -> str | None:
    """決算書類から記事を生成する。

    デモ版: 本文は簡略化されたメッセージのみを出力します。
    実際のシステムでは Claude API を呼び出して詳細な財務サマリーを生成し、
    ファクトチェック・翻訳チェックを行います。
    """
    ticker = filing.get("ticker", "")
    name_ja = filing.get("name_ja", ticker)
    period = filing.get("period", "")
    doc_type = filing.get("doc_type", "決算短信")

    period_str = f"【{period}】" if period else ""
    title = f"# 【{ticker}】{name_ja}{period_str}— 短信が提出されました"
    body = f"{name_ja}の{doc_type}が提出されました。\n\n{{LINKS_PLACEHOLDER}}"

    return f"{title}\n\n{body}"


# ─────────────────────────────────────────
# リンク付記
# ─────────────────────────────────────────

def replace_links_placeholder(article: str, ticker: str, market: str, name_ja: str = "") -> str:
    """{LINKS_PLACEHOLDER} を株価情報リンクで置換する"""
    if ticker:
        if market == "JP":
            links = [
                f"・[Yahooファイナンス](https://finance.yahoo.co.jp/quote/{ticker}.T)",
                f"・[みんかぶ](https://minkabu.jp/stock/{ticker})",
            ]
            chart_embed = f"^{ticker}"
        else:
            links = [
                f"・[Yahooファイナンス](https://finance.yahoo.co.jp/quote/{ticker})",
                f"・[みんかぶ](https://us.minkabu.jp/stocks/{ticker})",
            ]
            chart_embed = f"${ticker}"
        link_block = "---\n📊 最新の株価・詳細情報\n" + "\n".join(links) + f"\n\n{chart_embed}"
    else:
        link_block = ""

    return article.replace("{LINKS_PLACEHOLDER}", link_block)


# ─────────────────────────────────────────
# 保留キューへの保存
# ─────────────────────────────────────────

def save_to_pending(article_body: str, filing: dict, score: int = 95) -> str:
    """pending_articles.json に記事を追加して article_id を返す"""
    import hashlib
    article_id = hashlib.sha256(
        f"{filing['ticker']}{filing['accession_number']}".encode()
    ).hexdigest()[:8]

    try:
        with open(PENDING_ARTICLES_PATH, "r", encoding="utf-8") as f:
            pending = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pending = {}

    lines = article_body.strip().splitlines()
    title_line = lines[0].lstrip("#").strip() if lines else filing.get("name_ja", "")

    pending[article_id] = {
        "article_id": article_id,
        "type": "earnings",
        "title": title_line,
        "body": article_body,
        "ticker": filing["ticker"],
        "name_ja": filing.get("name_ja", ""),
        "market": filing.get("market", ""),
        "doc_type": filing.get("doc_type", ""),
        "period": filing.get("period", ""),
        "score": score,
        "status": "pending",
        "created_at": datetime.now(JST).isoformat(),
    }

    with open(PENDING_ARTICLES_PATH, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False, indent=2)

    return article_id


# ─────────────────────────────────────────
# Slack 通知
# ─────────────────────────────────────────

def _post_slack(webhook_url: str, text: str) -> None:
    try:
        requests.post(webhook_url, json={"text": text}, timeout=10)
    except Exception as e:
        print(f"Slack 送信エラー: {e}")


def notify_slack_approval(filing: dict, article: str, score: int, article_id: str = "") -> None:
    """記事1件の生成完了を Slack へ通知する"""
    webhook = os.getenv("SLACK_WEBHOOK_APPROVALS")
    if not webhook:
        return

    preview = article[:300] + "..." if len(article) > 300 else article
    text = (
        f"【決算速報】{filing.get('name_ja', '')}（{filing['ticker']}）{filing.get('period', '')}\n"
        "────────────────\n"
        f"{preview}\n"
        "────────────────"
    )
    _post_slack(webhook, text)


def notify_slack_batch_done(article_ids: list[str], filings_done: list[dict] | None = None) -> None:
    """全件完了後に生成件数と article_id の一覧を Slack へ送る"""
    webhook = os.getenv("SLACK_WEBHOOK_APPROVALS")
    if not webhook or not article_ids:
        return

    ids_str = " ".join(article_ids)
    text = (
        f"✅ 本日の記事生成完了（{len(article_ids)}件）\n"
        "────────────────\n"
        f"article_ids: {ids_str}"
    )
    _post_slack(webhook, text)


def notify_slack_limit_exceeded(total: int, selected: list, excluded: list) -> None:
    """上限超過時に除外銘柄を Slack へ通知する"""
    webhook = os.getenv("SLACK_WEBHOOK_APPROVALS")
    if not webhook:
        return

    excluded_names = [f"{e.get('name_ja', '')}({e['ticker']})" for e in excluded[:10]]
    text = (
        f"【ℹ️ 本日の決算書類数】{total}件（上限超過のため上位{len(selected)}件を選定）\n"
        f"選定基準：時価総額（円換算）上位\n"
        f"除外銘柄：{', '.join(excluded_names)}"
    )
    _post_slack(webhook, text)


# ─────────────────────────────────────────
# フルパイプライン（1件）
# ─────────────────────────────────────────

def run_pipeline_for_filing(
    filing: dict,
    document_text: str,
    market: str,
    mode: str = "summary",
) -> str | None:
    """1件の決算書類に対してパイプラインを実行。成功時は article_id を返す。"""
    name = filing.get("name_ja", filing["ticker"])
    print(f"  [{name}] 記事生成中...")

    article = generate_article(document_text, filing, market)
    if not article:
        print(f"  [{name}] 記事生成失敗")
        return None

    article = replace_links_placeholder(article, filing["ticker"], market, filing.get("name_ja", ""))

    article_id = save_to_pending(article, filing)
    notify_slack_approval(filing, article, score=95, article_id=article_id)
    print(f"  [{name}] 完了 → article_id={article_id}")
    return article_id
