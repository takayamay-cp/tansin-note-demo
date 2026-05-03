# 決算短信自動取得パイプライン（デモ版）

EDINET（日本株）および SEC EDGAR（米国株）から最新の決算短信を自動取得し、
`pending_articles.json` へ保存・Slack へ通知するパイプラインのデモ実装です。

> **注意**: これはデモ版です。記事本文の生成・ファクトチェック等の実運用機能は含まれていません。
> 制限事項の詳細は本 README 末尾を参照してください。

---

## 使用技術スタック

| カテゴリ | 技術 |
|---|---|
| 言語 | Python 3.11+ |
| AI 記事生成（非デモ版） | [Anthropic Claude API](https://www.anthropic.com/) (claude-sonnet-4-6) |
| 日本株データ取得 | [EDINET API v2](https://disclosure2.edinet-fsa.go.jp/) |
| 米国株データ取得 | [SEC EDGAR submissions API](https://data.sec.gov/) |
| 時価総額・為替レート | [yfinance](https://github.com/ranaroussi/yfinance) / Yahoo Finance |
| PDF テキスト抽出 | [pdfplumber](https://github.com/jsvine/pdfplumber) |
| HTML パース | [BeautifulSoup4](https://www.crummy.com/software/BeautifulSoup/) |
| 通知 | Slack Incoming Webhook |
| 設定管理 | python-dotenv / YAML |

---

## セットアップ手順

### 1. リポジトリのクローン

```bash
git clone <repository-url>
cd tansin-note-demo
```

### 2. 依存パッケージのインストール

```bash
pip install -r requirements.txt
```

### 3. 環境変数の設定

`.env.example` をコピーして `.env` にリネームし、各 API キーを設定します。

```bash
cp .env.example .env
```

`.env` を編集して以下を設定してください。

| 変数名 | 説明 | 取得先 |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude API キー（非デモ版で使用） | https://console.anthropic.com/ |
| `EDINET_API_KEY` | EDINET API キー（日本株） | https://disclosure2.edinet-fsa.go.jp/ |
| `SLACK_WEBHOOK_APPROVALS` | Slack 通知用 Webhook URL | https://api.slack.com/messaging/webhooks |
| `SLACK_WEBHOOK_URGENT` | Slack 緊急通知用 Webhook URL | 同上 |

### 4. 監視銘柄の設定（任意）

`watchlist.yaml` を編集して、監視したい銘柄を追加・変更します。

- **日本株**: EDINET コードと証券コード（4桁）を指定
- **米国株**: SEC EDGAR の CIK と Ticker を指定

### 5. 動作確認（ドライラン）

書類の取得のみ行い、記事生成はスキップします。

```bash
# 日本株
python earnings_main.py --market JP --mode summary --dry-run

# 米国株
python earnings_main.py --market US --mode summary --dry-run
```

### 6. 実行

```bash
# 日本株まとめ（直近24時間の決算短信）
python earnings_main.py --market JP --mode summary

# 米国株まとめ（直近24時間の 10-Q/10-K/8-K）
python earnings_main.py --market US --mode summary

# 米国株速報（直近4時間の 8-K のみ）
python earnings_main.py --market US --mode breaking
```

---

## 動作イメージ

- EDINET API から直近の決算短信一覧を自動取得（日本株は全上場企業対象）
- SEC EDGAR submissions API から指定銘柄の 10-Q/10-K/8-K を取得（米国株は watchlist.yaml の銘柄のみ）
- 取得件数が上限（`DAILY_MAX_ARTICLES`）を超えた場合は時価総額上位 N 件に自動絞り込み
- 同一銘柄で複数の書類が存在する場合は優先順位（10-Q > 10-K > 8-K）に従い1件のみ処理
- 処理済み書類は `processed_filings.json` に記録され、7日間は重複処理されない
- 生成した記事は `pending_articles.json` に保存される
- 処理完了後に Slack チャンネルへ通知が送られる

---

## ファイル構成

```
tansin-note-demo/
├── earnings_main.py      # メインスクリプト（CLI エントリポイント）
├── earnings_collect.py   # EDINET / SEC EDGAR からの書類取得
├── earnings_generate.py  # 記事生成・保存・Slack 通知
├── watchlist.yaml        # 監視銘柄リスト（日本株・米国株）
├── .env.example          # 環境変数サンプル
├── requirements.txt      # 依存パッケージ
└── README.md             # 本ファイル
```

実行後に以下のファイルが自動生成されます。

```
├── pending_articles.json   # 生成された記事の保留キュー
└── processed_filings.json  # 処理済み書類の重複排除記録
```

---

## スケジュール実行の設定例

### Linux / macOS（cron）

```cron
0  5 * * * cd /path/to/tansin-note-demo && python earnings_main.py --market JP --mode summary
0  8 * * * cd /path/to/tansin-note-demo && python earnings_main.py --market US --mode breaking
0 18 * * * cd /path/to/tansin-note-demo && python earnings_main.py --market US --mode summary
```

### Windows（タスクスケジューラ）

タスクスケジューラで上記と同等のスケジュールを設定してください。

---

## デモ版による制限事項

### 機能制限

- **記事本文の簡略化**: 生成される記事本文は「○○社の短信が提出されました」のみです。  
  実際のシステムでは Claude API を使用して財務サマリー記事を自動生成します（売上高・営業利益・純利益の抽出、前年比計算、通期予想の要約など）。

- **ファクトチェック機能の省略**: 実際のシステムには以下の品質チェックが含まれていますが、本デモでは省略しています。
  - 日本株: J-GAAP/IFRS に準拠した数値・会計用語のファクトチェック（最大3回の自動修正ループ）
  - 米国株: 英日翻訳チェック + US GAAP ファクトチェック

- **Note/X への自動投稿機能は含まれない**: 記事の投稿機能は本デモに含まれていません。

### 設定値

- API キーはすべてダミー値です。実際に動作させるには `.env.example` を `.env` にコピーし、各自で取得した値を設定してください。
- `watchlist.yaml` の EDINET コード・CIK は公開情報ですが、変更・廃止される場合があります。使用前に最新情報を確認してください。
- SEC EDGAR の利用規約に従い、`earnings_collect.py` の `EDGAR_HEADERS` 内 `User-Agent` を実際のメールアドレスに変更してください。
