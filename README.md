# 睡眠アドバイス自動通知 PWA（GitHub完結型）

Android の **ヘルスコネクト（Health Connect）** から Google ドライブへ自動エクスポートされるバックアップ ZIP（SQLite）を、**GitHub Actions（Python）** で毎日 **10:20 JST にデータ更新**し、**朝 10:30・晩 19:50 JST にスマホ PWA へ直接 Web Push 通知**を送るリポジトリ一式です。

サーバー費用ゼロ・ビルド不要の静的構成で、氏名や住所などの個人情報は一切保存・表示しません。

---

## システム構成

```text
Android Health Connect（毎日 10:05 ごろ自動エクスポート）
        │  Health Connect.zip (SQLite)
        ▼
Google Drive（専用フォルダ / サービスアカウント読取専用）
        │
        ▼  毎日 10:20(データ更新のみ) / 10:30(朝通知) / 19:50(夜通知) JST
┌───────────────────────────────────────────────┐
│ 1. 10:20: 最新ZIPを取得し直近14日分を解析      │
│ 2. 睡眠負債・時差ボケ・質補正から就寝時刻を算出 │
│ 3. docs/data.json を更新・自動コミット＆Push   │
│ 4. 10:30・19:50: data.jsonからWeb Push送信     │
└───────────────┬───────────────────┬───────────┘
                ▼                   ▼
   GitHub Pages (docs/)      Android Chrome PWA
   ダッシュボード自動反映       通知タップで即起動
```

## ディレクトリ構成

```text
.
├── config.json                     # 起床時刻・基準睡眠時間などの設定ファイル
├── requirements.txt                # Python依存関係
├── scripts/
│   ├── main.py                     # メイン処理（Drive取得→SQLite解析→計算→data.json→Web Push）
│   └── generate_vapid.py           # 初回セットアップ用のVAPID鍵ペア生成スクリプト
├── tests/
│   └── test_sleep_pipeline.py      # ダミーSQLite DBを使った抽出・計算・JSON出力の自動テスト
├── .github/workflows/
│   └── daily.yml                   # 10:20更新・10:30/19:50通知 JST実行＆手動テスト用ワークフロー
└── docs/                           # GitHub Pages 公開ディレクトリ
    ├── index.html                  # 睡眠ダッシュボード本体
    ├── styles.css                  # モバイルファースト・ダークテーマUI
    ├── app.js                      # data.json描画・Chart.jsグラフ・Web Push購読管理
    ├── manifest.json               # PWAマニフェスト
    ├── sw.js                       # Service Worker（Push受信・通知クリック時の画面遷移）
    ├── icon.svg / icon-192.png / icon-512.png
    ├── vapid-public-key.txt        # VAPID公開鍵（初回セットアップ時に上書き）
    └── data.json                   # ダッシュボード表示データ（毎日自動更新）
```

---

## 初回セットアップ手順

以下の 5 ステップを初回のみ実施してください。

### Step 1. Android ヘルスコネクトの自動エクスポート設定

1. Google ドライブに専用フォルダ（例: `HealthConnectExport`）を作成します。
2. Android 端末で **設定 > セキュリティとプライバシー > プライバシー管理 > ヘルスコネクト**（またはヘルスコネクトアプリ）を開きます。
3. **データとアクセス > バックアップと復元 > スケジュール設定されたエクスポート** を開きます。
4. エクスポートを **ON** にし、以下を設定します：
   - **頻度**: `毎日`
   - **保存先**: Step 1-1 で作成した Google ドライブのフォルダ（例: `HealthConnectExport`）
5. 初回のエクスポートが実行され、フォルダ内に `Health Connect.zip` が作成されることを確認します。

---

### Step 2. Google Cloud サービスアカウント作成と Drive フォルダ共有

1. [Google Cloud Console](https://console.cloud.google.com/) で新しいプロジェクトを作成します（例: `sleep-log-reader`）。
2. **APIとサービス > ライブラリ** から **Google Drive API** を検索して **有効化** します。
3. **IAMと管理 > サービスアカウント > サービスアカウントを作成** を開きます。
   - 名前（例: `sleep-log-drive-reader`）を入力して作成（プロジェクトロールの付与は不要です）。
4. 作成したサービスアカウントのメールアドレス（`xxx@xxx.iam.gserviceaccount.com`）をコピーします。
5. サービスアカウントの **キー** タブ > **鍵を追加 > 新しい鍵を作成 > JSON** を選択し、JSON ファイルをダウンロードします（後ほど GitHub Secrets の `GCP_SERVICE_ACCOUNT_JSON` に中身を丸ごと貼り付けます）。
6. Google ドライブで Step 1 のフォルダ（`HealthConnectExport`）を右クリック > **共有** を開き、上記サービスアカウントのメールアドレスを **閲覧者（Viewer）** 権限で追加します。
7. そのフォルダをブラウザで開いたときの URL からフォルダ ID を控えます：
   - `https://drive.google.com/drive/folders/【ここが DRIVE_EXPORT_FOLDER_ID】`

---

### Step 3. VAPID 鍵ペアの生成と反映

Web Push 通知の署名に使う VAPID 鍵ペアを生成します。

```bash
pip install -r requirements.txt
python scripts/generate_vapid.py --write
```

- `--write` を付けると、**公開鍵** が自動的に `docs/vapid-public-key.txt` に書き込まれます。
- ターミナルに表示された **秘密鍵** を控えておきます（**絶対にリポジトリにコミットしないでください**）。
- 公開鍵を書き込んだ `docs/vapid-public-key.txt` をコミット＆Push します：

```bash
git add docs/vapid-public-key.txt
git commit -m "chore: set VAPID public key"
git push
```

---

### Step 4. GitHub Pages の有効化と GitHub Secrets 登録

#### 4-1. GitHub Pages を有効にする
1. リポジトリの **Settings > Pages** を開きます。
2. **Build and deployment > Source** で `Deploy from a branch` を選択します。
3. **Branch** で `main`、フォルダで `/docs` を選択して **Save** を押します。
4. 1〜2 分後に公開 URL（`https://<ユーザー名>.github.io/<リポジトリ名>/`）が発行されます。

> **Note**: GitHub Free プランではプライベートリポジトリの GitHub Pages が制限される場合があります（GitHub Pro / Team 以上で利用可能）。公開リポジトリにする場合でも、`docs/data.json` には睡眠時間やステージ分数などの集計数値のみが入り、氏名・住所・メール・メモ等の個人情報は一切含まれません。また認証情報や秘密鍵はすべて GitHub Secrets に隔離されます。

#### 4-2. GitHub Secrets を登録する
リポジトリの **Settings > Secrets and variables > Actions > New repository secret** から、以下の Secrets を登録します。

| Secret 名 | 値 | 備考 |
|---|---|---|
| `GCP_SERVICE_ACCOUNT_JSON` | Step 2 で取得した JSON キーの中身全体 | そのまま貼り付け |
| `DRIVE_EXPORT_FOLDER_ID` | Step 2 で控えた Google ドライブのフォルダ ID | URL 末尾の文字列 |
| `VAPID_PRIVATE_KEY` | Step 3 で生成した VAPID 秘密鍵 | 1行の文字列 |
| `VAPID_CLAIMS_SUB` | `mailto:your-email@example.com` | 連絡用メールアドレス形式 |
| `PUSH_SUBSCRIPTION_JSON` | Step 5 でスマホからコピーした JSON | 初回は空でもOK（Step 5で登録） |

> `PUSH_SUBSCRIPTION_JSON` が未設定の間は、バッチ実行時に警告ログだけ出して正常終了し、`docs/data.json` の更新のみ完了します。

---

### Step 5. スマホ Chrome で PWA を追加し Push 購読を登録

1. Android の Chrome で Step 4 の GitHub Pages URL を開きます。
2. 右上メニュー（⋮）> **ホーム画面に追加**（または **アプリをインストール**）を実行し、ホーム画面のアイコンから起動します。
3. 画面下部の **「通知設定（Web Push）」** パネルをタップして開きます。
4. **「通知をONにする」** をタップし、ブラウザの通知許可ダイアログで **許可** を選びます。
5. 表示された **PushSubscription JSON** の右上にある **「JSONをコピー」** ボタンをタップします。
6. GitHub リポジトリの **Settings > Secrets and variables > Actions** で `PUSH_SUBSCRIPTION_JSON` を新規作成し、コピーした JSON を貼り付けて保存します。
7. 動作確認のため、GitHub の **Actions > Daily Sleep Advice Sync & Push > Run workflow** を手動実行します：
   - まずは `skip_push: true` で Drive 同期と `docs/data.json` 更新を確認
   - 次に `skip_push: false` でスマホへ実際の Web Push 通知が届くことを確認

以降は毎日 **10:20 JST にデータ自動更新**、**10:30 JST（昨夜レポート）と 19:50 JST（今夜の就寝ガイド）にスマホ通知**が自動で届きます。

---

## 設定カスタマイズ（`config.json`）

`config.json` を編集してコミットするだけで、翌回の実行から計算ルールに反映されます。

```json
{
  "timezone": "Asia/Tokyo",
  "target_sleep_min": 450,
  "wake_up_weekday": "08:00",
  "wake_up_weekend": "09:30",
  "debt_lookback_days": 3,
  "debt_repay_ratio": 0.4,
  "max_advance_min": 45,
  "quality_bonus_min": 15,
  "wind_down_before_min": 30,
  "sjl_caution_min": 60,
  "sjl_warning_min": 120,
  "caffeine_before_min": 360,
  "dinner_before_min": 240,
  "bath_before_min": 90
}
```

| キー | デフォルト | 説明 |
|---|---|---|
| `timezone` | `Asia/Tokyo` | 集計・日付判定に使うタイムゾーン |
| `target_sleep_min` | `450` | 1日の目標睡眠時間（分）。450分 = 7時間30分 |
| `wake_up_weekday` | `08:00` | 翌朝が平日（月〜金）の場合の目標起床時刻 |
| `wake_up_weekend` | `09:30` | 翌朝が土日（土・日）の場合の目標起床時刻 |
| `debt_lookback_days` | `3` | 睡眠負債を合算する直近日数（実行日を含む） |
| `debt_repay_ratio` | `0.4` | 蓄積した睡眠負債のうち今夜に返済する割合 |
| `max_advance_min` | `45` | 負債返済による前倒しの上限（分） |
| `quality_bonus_min` | `15` | 深い睡眠率20%未満または中途覚醒30分以上のときの回復補正（分） |
| `wind_down_before_min` | `30` | 推奨就寝時刻の何分前を消灯・スマホ終了目安にするか |
| `sjl_caution_min` | `60` | 社会的時差ボケ（平日/休日の睡眠中央時刻差）の注意ライン（分） |
| `sjl_warning_min` | `120` | 社会的時差ボケの要注意ライン（分）。超過すると星評価 -1 ＆ 警告表示 |
| `caffeine_before_min` | `360` | タイムラインのカフェイン終了目安（就寝何分前か、デフォルト6時間前） |
| `dinner_before_min` | `240` | タイムラインの夕食終了目安（就寝何分前か、デフォルト4時間前） |
| `bath_before_min` | `90` | タイムラインの入浴目安（就寝何分前か、デフォルト90分前） |

---

## ローカル検証・テスト

ダミーの Health Connect SQLite DB を使った自動テストを実行できます：

```bash
pip install -r requirements.txt
pytest -v
```

手元の Health Connect バックアップ ZIP を使ってローカルで試す場合：

```bash
python scripts/main.py --local-zip "/path/to/Health Connect.zip" --skip-push
```

ダッシュボードのローカル確認：

```bash
python -m http.server 8000 --directory docs
# ブラウザで http://localhost:8000 を開く
```
