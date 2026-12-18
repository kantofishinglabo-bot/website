import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai

# 既存の日次収集モジュールから抽出・デコード関数をそのまま再利用（スキーマ100%統一）
from collect_daily import (
    BASE_DIR,
    BOATS_PATH,
    DATA_DIR,
    TACHIUO_PATTERN,
    configure_stdio,
    extract_all_sources_in_one_call,
)

STATE_PATH = DATA_DIR / "history_state.json"
ARCHIVE_PATH = DATA_DIR / "history_archive.json"
CACHE_DIR = BASE_DIR / "cache" / "history_html"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DATE_PATTERN = re.compile(r"(202[0-9])[-/年\.]\s*(1[0-2]|0?[1-9])[-/月\.]\s*(3[01]|[12][0-9]|0?[1-9])")
NEXT_LINK_PATTERN = re.compile(r"次へ|古い|過去|prev|older|next|»|＞", re.IGNORECASE)
ARCHIVE_PATH_PATTERN = re.compile(r"(/202[0-9]/[01]?[0-9]/|/page/\d+|pageID=\d+|paged=\d+|archive)", re.IGNORECASE)


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def extract_oldest_date(text: str) -> str | None:
    dates = []
    for y, m, d in DATE_PATTERN.findall(text):
        try:
            dt = datetime(int(y), int(m), int(d)).date()
            dates.append(dt.isoformat())
        except ValueError:
            continue
    return min(dates) if dates else None


def build_fishing_v_page_url(base_url: str, page_id: int) -> str:
    parsed = urlparse(base_url)
    qs = parse_qs(parsed.query)
    qs["pageID"] = [str(page_id)]
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def fetch_raw_html(url: str) -> str | None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    cache_file = CACHE_DIR / f"{h}.html"
    if cache_file.exists():
        return cache_file.read_text(encoding="utf-8", errors="replace")

    try:
        res = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
        if res.status_code != 200:
            print(f"    [HTTP {res.status_code}] スキップ: {url}")
            return None
        res.encoding = res.apparent_encoding or "utf-8"
        html = res.text
        cache_file.write_text(html, encoding="utf-8")
        return html
    except Exception as e:
        print(f"    [通信エラー] {url} -> {e}")
        return None


def discover_next_urls(base_url: str, html: str, link_selector: str | None) -> tuple[list[str], list[str]]:
    """
    ページ内の (詳細記事URLリスト, 次ページ/月別アーカイブURLリスト) を汎用的に抽出する
    """
    soup = BeautifulSoup(html, "html.parser")
    base_domain = urlparse(base_url).netloc

    article_urls: list[str] = []
    nav_urls: list[str] = []

    if link_selector:
        for a in soup.select(link_selector):
            href = (a.get("href") or "").strip()
            if href:
                full = urljoin(base_url, href)
                if urlparse(full).netloc == base_domain and full not in article_urls:
                    article_urls.append(full)

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        if parsed.netloc != base_domain:
            continue
        text = a.get_text(" ", strip=True)

        # ブログ記事・釣果詳細パターン
        if any(k in parsed.path.lower() for k in ("/chokadetail/", "/post-", "/diary/", "/choka/", "/result/")):
            if full != base_url and full not in article_urls:
                article_urls.append(full)

        # ページネーション・月別アーカイブパターン
        if NEXT_LINK_PATTERN.search(text) or ARCHIVE_PATH_PATTERN.search(full):
            if full != base_url and full not in nav_urls:
                nav_urls.append(full)

    return article_urls, nav_urls


def html_to_clean_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n").splitlines() if ln.strip()]
    return "\n".join(lines)


def extract_with_backoff(sources: list[dict], client: genai.Client) -> list:
    """8ページ単位のチャンク分割 + 503/通信切断時の指数バックオフリトライ付き抽出"""
    results = []
    chunk_size = 3
    for i in range(0, len(sources), chunk_size):
        chunk = sources[i : i + chunk_size]
        for attempt in range(1, 5):
            try:
                res = extract_all_sources_in_one_call(chunk, client)
                results.extend(res)
                break
            except Exception as e:
                wait = 15 * attempt
                print(f"  [リトライ {attempt}/4] API一時混雑のため {wait}秒待機します... ({type(e).__name__})")
                time.sleep(wait)
        else:
            print(f"  [警告] チャンク {i // chunk_size + 1} の抽出をスキップして続行します。")
        time.sleep(2.0)
    return results


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="過去3年分の釣果履歴をサーバー負荷配慮で段階収集する")
    parser.add_argument("--years", type=int, default=3, help="遡る年数（デフォルト: 3年）")
    parser.add_argument("--max-pages", type=int, default=120, help="1回の実行で取得する新規ページ上限（デフォルト: 120）")
    parser.add_argument("--sleep", type=float, default=5.0, help="リクエスト間の待機秒数（デフォルト: 5.0秒）")
    parser.add_argument("--boat-id", type=str, default="", help="特定のboat_idのみ実行する場合に指定")
    parser.add_argument("--dry-run", action="store_true", help="通信・API実行を行わず未完了船宿の確認のみ表示")
    args = parser.parse_args()

    load_dotenv(BASE_DIR / ".env")
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        print("エラー: .env に GEMINI_API_KEY が設定されていません。", file=sys.stderr)
        return 1

    boats = load_json(BOATS_PATH, [])
    if not boats:
        print(f"エラー: {BOATS_PATH} が空または見つかりません。", file=sys.stderr)
        return 1

    jst = timezone(timedelta(hours=9))
    cutoff_date = (datetime.now(jst) - timedelta(days=365 * args.years)).strftime("%Y-%m-%d")

    state: dict = load_json(STATE_PATH, {"cutoff_date": cutoff_date, "boats": {}})
    archive: dict = load_json(ARCHIVE_PATH, {"updated_at": "", "reports": []})

    # 既存アーカイブの重複排除キーセット
    existing_keys = {
        (r.get("boat_id"), r.get("catch_date"), r.get("source_url"), r.get("catch_max"))
        for r in archive.get("reports", [])
    }

    target_boats = [b for b in boats if not args.boat_id or b.get("boat_id") == args.boat_id]

    print(f"=== 過去{args.years}年分 釣果履歴バックフィル (基準日: {cutoff_date} まで遡及) ===")
    print(f"設定: 1回上限 {args.max_pages} ページ / リクエスト間隔 {args.sleep} 秒")

    pending_boats = []
    for b in target_boats:
        bid = b["boat_id"]
        bstate = state["boats"].setdefault(
            bid,
            {
                "boat_name": b["boat_name"],
                "catch_url": b["catch_url"],
                "completed": False,
                "oldest_date": None,
                "fv_next_page": 1,
                "queue_urls": [b["catch_url"]],
                "visited_urls": [],
            },
        )
        # URLが変更されていた場合は自動で再収集対象にリセット
        if bstate.get("catch_url") != b["catch_url"]:
            bstate["catch_url"] = b["catch_url"]
            bstate["completed"] = False
            bstate["fv_next_page"] = 1
            bstate["queue_urls"] = [b["catch_url"]]
            bstate["visited_urls"] = []

        status_str = "完了済" if bstate.get("completed") else f"未完了 (最古日付: {bstate.get('oldest_date') or '未取得'})"
        print(f"  - [{bid}] {b['boat_name']}: {status_str}")
        if not bstate.get("completed"):
            pending_boats.append(b)

    if args.dry_run:
        print(f"\n[DRY-RUN] 未完了の船宿数: {len(pending_boats)} / {len(target_boats)} 軒")
        return 0

    if not pending_boats:
        print("\n全船宿の過去3年分バックフィルはすでに完了しています！")
        return 0

    client = genai.Client(api_key=api_key)
    fetched_count = 0
    candidate_sources: list[dict] = []
    source_map: dict[int, dict] = {}
    idx_counter = 1

    # 前回ダウンロード済みで未抽出のHTMLキャッシュがあれば先に救済（サーバー通信ゼロ）
    archived_urls = {r.get("source_url") for r in archive.get("reports", []) if r.get("source_url")}
    for b in target_boats:
        bid = b["boat_id"]
        bstate = state["boats"].get(bid, {})
        for u in bstate.get("visited_urls", []):
            if u in archived_urls:
                continue
            h = hashlib.sha256(u.encode("utf-8")).hexdigest()[:24]
            cfile = CACHE_DIR / f"{h}.html"
            if cfile.exists():
                ctext = html_to_clean_text(cfile.read_text(encoding="utf-8", errors="replace"))
                if TACHIUO_PATTERN.search(ctext):
                    candidate_sources.append({
                        "index": idx_counter,
                        "boat_id": bid,
                        "boat_name": b["boat_name"],
                        "departure_port": b["departure_port"],
                        "source_url": u,
                        "text": ctext,
                    })
                    source_map[idx_counter] = {
                        "boat_id": bid,
                        "boat_name": b["boat_name"],
                        "departure_port": b["departure_port"],
                        "source_url": u,
                    }
                    idx_counter += 1

    if candidate_sources:
        print(f"\n[キャッシュ救済] 前回取得済みの未抽出 {len(candidate_sources)} ページを先にAI構造化します...")
        extracted = extract_with_backoff(candidate_sources, client)
        added = 0
        for item in extracted:
            meta = source_map.get(item.source_index)
            if not meta:
                continue
            rec = item.model_dump(exclude={"source_index"})
            rec.update(meta)
            dup_key = (rec.get("boat_id"), rec.get("catch_date"), rec.get("source_url"), rec.get("catch_max"))
            if dup_key not in existing_keys:
                existing_keys.add(dup_key)
                archive["reports"].append(rec)
                added += 1
        archive["updated_at"] = datetime.now(jst).isoformat(timespec="seconds")
        save_json(ARCHIVE_PATH, archive)
        print(f"  -> キャッシュから新規 {added} 件をアーカイブへ保存完了（累計: {len(archive['reports'])} 件）\n")
        candidate_sources.clear()
        source_map.clear()

    # 同一サーバーへの連続負荷を防ぐためラウンドロビン（1船宿1ページずつ巡回）で取得
    while fetched_count < args.max_pages:
        progressed_in_round = False

        for b in pending_boats:
            if fetched_count >= args.max_pages:
                break
            bid = b["boat_id"]
            bstate = state["boats"][bid]
            if bstate.get("completed"):
                continue

            is_fishing_v = "fishing-v.jp" in b["catch_url"]
            visited = set(bstate.get("visited_urls", []))

            if is_fishing_v:
                page_id = bstate.get("fv_next_page", 1)
                target_url = build_fishing_v_page_url(b["catch_url"], page_id)
                bstate["fv_next_page"] = page_id + 1
            else:
                queue = [u for u in bstate.get("queue_urls", []) if u not in visited]
                if not queue:
                    bstate["completed"] = True
                    print(f"[{b['boat_name']}] 巡回キュー終了 -> 履歴取得完了マーク")
                    continue
                target_url = queue.pop(0)
                bstate["queue_urls"] = queue

            if target_url in visited:
                continue

            progressed_in_round = True
            visited.add(target_url)
            bstate["visited_urls"] = list(visited)

            print(f"[{fetched_count + 1}/{args.max_pages}] {b['boat_name']} -> {target_url}")
            html = fetch_raw_html(target_url)
            fetched_count += 1

            if not html:
                if is_fishing_v:
                    bstate["completed"] = True
                    print(f"  -> {b['boat_name']} 最終ページ到達（完了）")
                time.sleep(args.sleep)
                continue

            clean_text = html_to_clean_text(html)
            oldest = extract_oldest_date(clean_text)
            if oldest:
                if not bstate["oldest_date"] or oldest < bstate["oldest_date"]:
                    bstate["oldest_date"] = oldest
                if oldest < cutoff_date:
                    bstate["completed"] = True
                    print(f"  -> 基準日({cutoff_date})より前の日付({oldest})に到達したため完了！")

            # 独自ブログの場合は次のリンク・月別アーカイブをキューに補充
            if not is_fishing_v and not bstate.get("completed"):
                art_urls, nav_urls = discover_next_urls(target_url, html, b.get("link_selector"))
                existing_q = set(bstate.get("queue_urls", []))
                new_q = list(bstate.get("queue_urls", []))
                for u in art_urls + nav_urls:
                    if u not in visited and u not in existing_q:
                        new_q.append(u)
                        existing_q.add(u)
                bstate["queue_urls"] = new_q

            # タチウオ記載ページのみAI構造化バッチへ追加
            if TACHIUO_PATTERN.search(clean_text):
                candidate_sources.append({
                    "index": idx_counter,
                    "boat_id": bid,
                    "boat_name": b["boat_name"],
                    "departure_port": b["departure_port"],
                    "source_url": target_url,
                    "text": clean_text,
                })
                source_map[idx_counter] = {
                    "boat_id": bid,
                    "boat_name": b["boat_name"],
                    "departure_port": b["departure_port"],
                    "source_url": target_url,
                }
                idx_counter += 1
                print(f"  -> タチウオ記載あり（バッチキュー: {len(candidate_sources)}件）")

            # 25ページ溜まるごとにAI一括抽出を実行し、途中経過を保存（中断耐性）
            if len(candidate_sources) >= 6:
                print(f"\n[AIバッチ抽出] {len(candidate_sources)} ページ分を構造化中...")
                extracted = extract_with_backoff(candidate_sources, client)
                added = 0
                for item in extracted:
                    meta = source_map.get(item.source_index)
                    if not meta:
                        continue
                    rec = item.model_dump(exclude={"source_index"})
                    rec.update(meta)
                    dup_key = (rec.get("boat_id"), rec.get("catch_date"), rec.get("source_url"), rec.get("catch_max"))
                    if dup_key not in existing_keys:
                        existing_keys.add(dup_key)
                        archive["reports"].append(rec)
                        added += 1
                archive["updated_at"] = datetime.now(jst).isoformat(timespec="seconds")
                save_json(ARCHIVE_PATH, archive)
                save_json(STATE_PATH, state)
                print(f"  -> 新規 {added} 件をアーカイブへ保存（累計: {len(archive['reports'])} 件）\n")
                candidate_sources.clear()
                source_map.clear()

            time.sleep(args.sleep)

        if not progressed_in_round:
            break

    # 端数のバッチを処理
    if candidate_sources:
        print(f"\n[AIバッチ抽出・最終] 残り {len(candidate_sources)} ページ分を構造化中...")
        extracted = extract_with_backoff(candidate_sources, client)
        added = 0
        for item in extracted:
            meta = source_map.get(item.source_index)
            if not meta:
                continue
            rec = item.model_dump(exclude={"source_index"})
            rec.update(meta)
            dup_key = (rec.get("boat_id"), rec.get("catch_date"), rec.get("source_url"), rec.get("catch_max"))
            if dup_key not in existing_keys:
                existing_keys.add(dup_key)
                archive["reports"].append(rec)
                added += 1
        print(f"  -> 新規 {added} 件をアーカイブへ保存")

    # 釣行日降順でソートして保存
    archive["reports"].sort(key=lambda r: r.get("catch_date") or "0000-00-00", reverse=True)
    archive["updated_at"] = datetime.now(jst).isoformat(timespec="seconds")
    save_json(ARCHIVE_PATH, archive)
    save_json(STATE_PATH, state)

    rem = sum(1 for b in boats if not state["boats"].get(b["boat_id"], {}).get("completed"))
    print(f"\n=== 今回のバックフィル処理完了 ===")
    print(f"・取得ページ数: {fetched_count} ページ")
    print(f"・アーカイブ累計釣果数: {len(archive['reports'])} 件 ({ARCHIVE_PATH})")
    print(f"・残り未完了船宿数: {rem} / {len(boats)} 軒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

