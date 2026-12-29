import os
import re
import sys
import glob
import json
import time
import random
import shutil
import smtplib
import urllib.parse
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
import pandas as pd

# --- 設定値（2,000ブランド対応・軽量運用版） ---
BATCH_SIZE = 28           # 1回の実行で検索するブランド数
MAX_ITEMS_PER_BRAND = 30  # 1ブランドあたりチェックする新着件数
HISTORY_RETENTION_DAYS = 14 # 履歴ファイルを保持する日数（14日を超えた古いファイルは自動削除）
EXCEL_CHUNK_SIZE = 5000   # 1つのExcelファイルに入れる最大件数（超えたら自動分割）

BRANDS_FILE = "brands.txt"
STATE_FILE = "state.json"
PENDING_FILE = "pending_items.csv"
HISTORY_DIR = "history"   # 日付別の履歴ファイルを格納するフォルダ

def load_list(filepath):
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]

def load_state():
    if not os.path.exists(STATE_FILE):
        return 0
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f).get("last_index", 0)

def save_state(next_index):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_index": next_index}, f, indent=2)

def load_all_seen_urls():
    """historyフォルダ内の全日付ファイル（および旧seen_urls.txt）から既読URLを読み込む"""
    os.makedirs(HISTORY_DIR, exist_ok=True)
    seen = set()

    # 旧ファイルが残っていれば読み込む（移行用）
    if os.path.exists("seen_urls.txt"):
        seen.update(load_list("seen_urls.txt"))

    # 日付別の分割ファイルをすべて読み込む
    for filepath in glob.glob(os.path.join(HISTORY_DIR, "seen_*.txt")):
        seen.update(load_list(filepath))

    return seen

def save_new_seen_urls(new_urls):
    """今回新しく見つけたURLだけを「今日の日付ファイル」に追記し、古いファイルを削除する"""
    os.makedirs(HISTORY_DIR, exist_ok=True)
    if new_urls:
        today_str = datetime.now().strftime("%Y%m%d")
        today_file = os.path.join(HISTORY_DIR, f"seen_{today_str}.txt")
        with open(today_file, "a", encoding="utf-8") as f:
            for u in new_urls:
                f.write(u + "\n")

    # 保持期間（HISTORY_RETENTION_DAYS）を過ぎた古い履歴ファイルを自動削除
    cutoff_date = datetime.now() - timedelta(days=HISTORY_RETENTION_DAYS)
    for filepath in glob.glob(os.path.join(HISTORY_DIR, "seen_*.txt")):
        filename = os.path.basename(filepath)
        m = re.match(r"seen_(\d{8})\.txt", filename)
        if m:
            file_date = datetime.strptime(m.group(1), "%Y%m%d")
            if file_date < cutoff_date:
                os.remove(filepath)
                print(f"古い履歴ファイルを削除しました: {filename}")

def append_pending_items(new_items):
    if not new_items:
        return
    df_new = pd.DataFrame(new_items)
    if os.path.exists(PENDING_FILE):
        df_old = pd.read_csv(PENDING_FILE)
        df_combined = pd.concat([df_old, df_new], ignore_index=True)
        df_combined.drop_duplicates(subset=["URL"], keep="first", inplace=True)
    else:
        df_combined = df_new
    df_combined.to_csv(PENDING_FILE, index=False, encoding="utf-8-sig")

def scrape_batch(target_brands, seen_urls):
    from playwright.sync_api import sync_playwright
    new_items = []
    newly_found_urls = []
    consecutive_errors = 0
    base_domain = "https://jp." + "mercari.com"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="ja-JP",
            timezone_id="Asia/Tokyo"
        )
        context.add_init_script("""
            localStorage.setItem('currency', 'JPY');
            localStorage.setItem('country', 'JP');
        """)
        context.add_cookies([
            {"name": "currency", "value": "JPY", "domain": ".mercari.com", "path": "/"},
            {"name": "country_code", "value": "JP", "domain": ".mercari.com", "path": "/"}
        ])

        page = context.new_page()

        for brand in target_brands:
            encoded_kw = urllib.parse.quote(brand)
            url = f"{base_domain}/search?keyword={encoded_kw}&category_id=3088&sort=created_time&order=desc&status=on_sale"

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_selector('li[data-testid="item-cell"]', timeout=10000)

                # 30件目まで確実に描画させるため2段階スクロール
                page.evaluate("window.scrollBy(0, 1500)")
                time.sleep(1.0)
                page.evaluate("window.scrollBy(0, 1500)")
                time.sleep(random.uniform(1.0, 2.0))

                items = page.query_selector_all('li[data-testid="item-cell"]')
                consecutive_errors = 0

                for item in items[:MAX_ITEMS_PER_BRAND]:
                    link_el = item.query_selector('a')
                    href = link_el.get_attribute('href') if link_el else ""
                    if not href:
                        continue

                    clean_path = href.split("?")[0]
                    item_url = f"{base_domain}{clean_path}" if clean_path.startswith("/") else clean_path

                    if item_url in seen_urls:
                        continue

                    item_text = item.inner_text()
                    lines = [line.strip() for line in item_text.split('\n') if line.strip()]

                    name_el = item.query_selector('[data-testid="thumbnail-item-name"]')
                    if name_el and name_el.inner_text().strip():
                        title = name_el.inner_text().strip()
                    else:
                        title = lines[-1] if lines else "商品名不明"

                    price = "取得不可"
                    m_jpy = re.search(r'[¥￥]\s*([\d,]+)', item_text)
                    if m_jpy:
                        price = int(m_jpy.group(1).replace(",", ""))
                    else:
                        m_usd = re.search(r'US\$\s*([\d,.]+)', item_text)
                        if m_usd:
                            price = f"US${m_usd.group(1)}"

                    seen_urls.add(item_url)
                    newly_found_urls.append(item_url)
                    new_items.append({
                        "ブランド名": brand,
                        "商品名": title,
                        "金額": price,
                        "URL": item_url,
                        "検出日時": datetime.now().strftime("%Y-%m-%d %H:%M")
                    })

                print(f"[{brand}] チェック完了（対象上位{min(len(items), MAX_ITEMS_PER_BRAND)}件確認）")

            except Exception as e:
                print(f"[{brand}] 取得スキップ: {e}")
                consecutive_errors += 1
                if consecutive_errors >= 10:
                    print("連続エラーを検知したため、ブロック回避のため処理を中断します。")
                    break

            time.sleep(random.uniform(5.0, 9.0))

        browser.close()
    return new_items, newly_found_urls

def run_scrape():
    all_brands = load_list(BRANDS_FILE)
    total = len(all_brands)
    if total == 0:
        print("brands.txt にブランドが登録されていません。")
        return

    start_idx = load_state()
    if start_idx >= total:
        start_idx = 0

    end_idx = min(start_idx + BATCH_SIZE, total)
    batch_brands = all_brands[start_idx:end_idx]

    print(f"実行範囲: {start_idx+1} 〜 {end_idx} / 全 {total} 件")

    seen_urls = load_all_seen_urls()
    extracted_items, newly_found_urls = scrape_batch(batch_brands, seen_urls)

    next_idx = end_idx if end_idx < total else 0
    save_state(next_idx)
    save_new_seen_urls(newly_found_urls)

    if extracted_items:
        append_pending_items(extracted_items)
        print(f"新規出品 {len(extracted_items)} 件を蓄積リストに追加しました。")
    else:
        print("今回のバッチでは新規出品はありませんでした。")

def run_report():
    if not os.path.exists(PENDING_FILE):
        print("報告対象の新着データはありません（ファイルなし）。")
        return

    df = pd.read_csv(PENDING_FILE)
    if df.empty:
        print("報告対象の新着データはありません（0件）。")
        os.remove(PENDING_FILE)
        return

    item_count = len(df)
    today_str = datetime.now().strftime("%Y%m%d")
    generated_files = []

    # 5,000件ごとにExcelファイルを分割して作成
    num_chunks = (item_count - 1) // EXCEL_CHUNK_SIZE + 1
    for i in range(num_chunks):
        chunk_df = df.iloc[i * EXCEL_CHUNK_SIZE : (i + 1) * EXCEL_CHUNK_SIZE]
        if num_chunks == 1:
            filename = f"mercari_daily_{today_str}.xlsx"
        else:
            filename = f"mercari_daily_{today_str}_part{i+1}.xlsx"
        chunk_df.to_excel(filename, index=False)
        generated_files.append(filename)

    gmail_user = os.environ.get("GMAIL_USER")
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD")
    gmail_to = os.environ.get("GMAIL_TO")

    if not all([gmail_user, gmail_pass, gmail_to]):
        print("Gmailの環境変数が未設定のため送信をスキップします。")
        return

    msg = MIMEMultipart()
    msg["From"] = gmail_user
    msg["To"] = gmail_to
    msg["Subject"] = f"【メルカリ日次レポート】新着 {item_count} 件 ({datetime.now().strftime('%Y/%m/%d')})"

    body = (
        f"過去24時間で検出されたメルカリの新着商品は {item_count} 件です。\n"
        f"添付のExcelファイル（全 {len(generated_files)} ファイル）をご確認ください。\n"
    )
    msg.attach(MIMEText(body, "plain", "utf-8"))

    for filepath in generated_files:
        with open(filepath, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", f"attachment; filename={filepath}")
        msg.attach(part)

    smtp_host = "smtp." + "gmail.com"
    with smtplib.SMTP_SSL(smtp_host, 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)

    print(f"日次レポート送信完了: {item_count}件（{len(generated_files)}ファイル）")

    # 送信完了後、蓄積用CSVと一時Excelをすべて削除してリポジトリを軽量に保つ
    os.remove(PENDING_FILE)
    for filepath in generated_files:
        if os.path.exists(filepath):
            os.remove(filepath)
    print("蓄積リストと一時Excelを削除しました。")

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--report":
        run_report()
    else:
        run_scrape()
