import os
import re  # ← この1行を追加
import sys
import json
import time
import random
import smtplib
import urllib.parse
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
import pandas as pd

# --- 設定値 ---
BATCH_SIZE = 25          # 1回の実行で検索するブランド数
MAX_ITEMS_PER_BRAND = 15 # 1ブランドあたりチェックする新着件数
MAX_SEEN_URLS = 50000    # seen_urls.txtの最大保持行数

BRANDS_FILE = "brands.txt"
STATE_FILE = "state.json"
SEEN_FILE = "seen_urls.txt"
PENDING_FILE = "pending_items.csv"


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


def save_seen_urls(seen_set):
    urls_list = list(seen_set)[-MAX_SEEN_URLS:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        for u in urls_list:
            f.write(u + "\n")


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
    consecutive_errors = 0
    base_domain = "https://jp." + "mercari.com"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="ja-JP"
        )
        page = context.new_page()

        for brand in target_brands:
            encoded_kw = urllib.parse.quote(brand)
            # ファッション(category_id=3088)・新着順・販売中のみで検索
            url = f"{base_domain}/search?keyword={encoded_kw}&category_id=3088&sort=created_time&order=desc&status=on_sale"

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_selector('li[data-testid="item-cell"]', timeout=10000)
                time.sleep(random.uniform(1.5, 2.5))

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

                    # テキスト情報とaria-labelを取得
                    item_text = item.inner_text()
                    thumb_el = item.query_selector('[role="img"]')
                    aria_label = thumb_el.get_attribute('aria-label') if thumb_el else ""

                    # 商品名の取得
                    name_el = item.query_selector('[data-testid="thumbnail-item-name"]')
                    if name_el and name_el.inner_text().strip():
                        title = name_el.inner_text().strip()
                    elif aria_label:
                        title = re.sub(r'\s*[¥￥]?\s*[\d,]+円?.*$', '', aria_label).replace("の画像", "").strip()
                    else:
                        title = item_text.split('\n')[0].strip()

                    # --- 金額の取得（4段階フォールバック） ---
                    price = None

                    # 方法1: price関連の属性（classやdata-testid）を持つ要素から数字を抽出
                    price_el = item.query_selector('[class*="price" i], [data-testid*="price" i]')
                    if price_el:
                        m = re.search(r'([\d,]+)', price_el.inner_text())
                        if m:
                            price = int(m.group(1).replace(",", ""))

                    # 方法2: ¥記号付きの数字をテキスト全体・aria-labelから検索（改行対応）
                    if price is None:
                        for target_str in [item_text, aria_label]:
                            m = re.search(r'[¥￥]\s*([\d,]+)', target_str)
                            if m:
                                price = int(m.group(1).replace(",", ""))
                                break

                    # 方法3: テキストを行ごとに分割し、数字とカンマだけの行（例: "12,800"）を探す
                    if price is None:
                        for line in item_text.split('\n'):
                            clean_line = line.strip()
                            if re.fullmatch(r'[\d,]+', clean_line):
                                val = int(clean_line.replace(",", ""))
                                if val >= 300:  # メルカリの最低出品価格は300円
                                    price = val
                                    break

                    # どうしても取れなかった場合（原因特定用に1件だけHTML構造をログ出力）
                    if price is None:
                        price = "取得不可"
                        if len(new_items) == 0:
                            print(f"[デバッグ用HTML] {item.inner_html()[:500]}")

                    seen_urls.add(item_url)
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
                if consecutive_errors >= 5:
                    print("連続エラーを検知したため、ブロック回避のため処理を中断します。")
                    break

            time.sleep(random.uniform(5.0, 9.0))

        browser.close()
    return new_items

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

    seen_urls = set(load_list(SEEN_FILE))
    extracted_items = scrape_batch(batch_brands, seen_urls)

    next_idx = end_idx if end_idx < total else 0
    save_state(next_idx)
    save_seen_urls(seen_urls)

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
    excel_filename = f"mercari_daily_{today_str}.xlsx"
    df.to_excel(excel_filename, index=False)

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
        f"詳細は添付のExcelファイルをご確認ください。\n"
    )
    msg.attach(MIMEText(body, "plain", "utf-8"))

    with open(excel_filename, "rb") as f:
        part = MIMEBase("application", "octet-stream")
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f"attachment; filename={excel_filename}")
    msg.attach(part)

    smtp_host = "smtp." + "gmail.com"
    with smtplib.SMTP_SSL(smtp_host, 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)

    print(f"日次レポート送信完了: {item_count}件")

    os.remove(PENDING_FILE)
    print("蓄積リスト（pending_items.csv）をリセットしました。")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--report":
        run_report()
    else:
        run_scrape()
