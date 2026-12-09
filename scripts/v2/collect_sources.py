#!/usr/bin/env python3
"""Multi-source web search grounding and primary webpage crawler for Round 2 guests."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from v2.gemini_client import GeminiPool, REPO_ROOT

logger = logging.getLogger(__name__)

CONFIG_PATH = REPO_ROOT / "configs" / "round2_guests.json"
RESEARCH_DIR = REPO_ROOT / "research" / "round2_2026"

SKIP_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".css", ".js", ".woff", ".woff2", ".mp3", ".mp4", ".m4a",
    ".pdf", ".zip", ".xml",
)

SKIP_DOMAINS = (
    "xiaoyuzhoufm.com",
    "podcasts.apple.com",
    "open.spotify.com",
    "youtube.com",
    "youtu.be",
    "mp.weixin.qq.com",  # Frequently blocked by anti-bot verification
    "weibo.com",
    "douyin.com",
    "bilibili.com",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

SEARCH_SYSTEM_INSTRUCTION = """你是一名严谨的深度人物与媒体研究助理（当前时间：2026年12月）。
请使用 Google 搜索针对指定嘉宾做彻底的事实检索，重点提供可用于高水准访谈主持的“一手细节”而非百科套话：
1. 务必核查并写出**准确的文章篇名、播客单集名、书名、译作书名、资助计划届数与入选者/作品案例**。
2. 明确标出具体年份、时间线、机构头衔变动（以及官方简介未写到的早期经历、转型契机或争议）。
3. 尽可能摘录嘉宾本人在访谈、演讲、发刊词或文章中的**原话或核心观点**。
4. 特别核查人称代词（他/她），绝不混淆同名人物，不确定处明确说明“待核实”。"""


def _slugify(value: str, max_len: int = 50) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", value).strip("_")
    return (cleaned[:max_len] or "item")


def _extract_html_content(html: str, url: str) -> dict[str, Any]:
    """Extract clean readable text, title, description, and links from HTML."""
    soup = BeautifulSoup(html, "lxml")
    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    meta_desc = ""
    desc_tag = soup.find("meta", attrs={"name": "description"}) or soup.find(
        "meta", attrs={"property": "og:description"}
    )
    if desc_tag and desc_tag.get("content"):
        meta_desc = str(desc_tag["content"]).strip()

    links: list[str] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urljoin(url, href).split("#")[0]
        if abs_url.startswith(("http://", "https://")):
            links.append(abs_url)

    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()

    main_container = (
        soup.find("article")
        or soup.find("main")
        or soup.find(attrs={"role": "main"})
        or soup.body
        or soup
    )
    raw_lines = [line.strip() for line in main_container.get_text("\n").splitlines()]
    lines = [line for line in raw_lines if len(line) > 1]
    text = "\n".join(lines)
    return {
        "url": url,
        "title": title,
        "meta_description": meta_desc,
        "text": text[:30000],
        "text_length": len(text),
        "links": list(dict.fromkeys(links)),
    }


def _fetch_url(client: httpx.Client, url: str) -> dict[str, Any] | None:
    try:
        resp = client.get(url, headers=HEADERS, follow_redirects=True, timeout=15.0)
        if resp.status_code >= 400:
            logger.debug("HTTP %s for %s", resp.status_code, url)
            return None
        content_type = resp.headers.get("content-type", "").lower()
        if "text/html" not in content_type and "application/xhtml" not in content_type:
            return None
        html_text = resp.text
        if "\ufffd" in html_text[:2000] or "gb2312" in html_text[:2000].lower() or "gbk" in html_text[:2000].lower():
            decoded = resp.content.decode("gb18030", errors="replace")
            if decoded.count("\ufffd") < html_text.count("\ufffd"):
                html_text = decoded
        parsed = _extract_html_content(html_text, str(resp.url))
        if parsed["text_length"] < 120:
            return None
        return parsed
    except Exception as exc:
        logger.debug("Failed fetching %s: %s", url, exc)
        return None


def _is_crawlable_article(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if not host or any(host.endswith(d) for d in SKIP_DOMAINS):
        return False
    if any(path.endswith(ext) for ext in SKIP_EXTENSIONS):
        return False
    return parsed.scheme in {"http", "https"}


def collect_guest_web_search(
    pool: GeminiPool,
    guest: dict[str, Any],
    force: bool = False,
) -> list[dict[str, Any]]:
    """Run all grounded search queries for a single guest."""
    name = guest["name"]
    out_dir = RESEARCH_DIR / "web_search" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    dossier_path = out_dir / "search_dossier.md"

    queries = guest.get("search_queries", [])
    results: list[dict[str, Any]] = [None] * len(queries)  # type: ignore[list-item]

    def _run_one(idx: int, query: str) -> tuple[int, dict[str, Any]]:
        q_file = out_dir / f"query_{idx + 1:02d}.json"
        if q_file.exists() and not force:
            return idx, json.loads(q_file.read_text(encoding="utf-8"))
        prompt = (
            f"研究对象：{name}（{guest.get('english_name', '')}）\n"
            f"已知官方简介：{guest['organizer_bio']}\n\n"
            f"本次检索主题：{query}\n\n"
            "请全面检索并返回真实可查的事实、具体篇名/单集名/项目细节、时间线、关键原话与可靠来源。"
        )
        res = pool.grounded_search(
            prompt,
            system_instruction=SEARCH_SYSTEM_INSTRUCTION,
            resolve_urls=True,
        )
        payload = {"index": idx + 1, "query": query, **res}
        q_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return idx, payload

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(_run_one, i, q) for i, q in enumerate(queries)]
        for fut in as_completed(futures):
            idx, payload = fut.result()
            results[idx] = payload
            print(f"  [{name}] Search {idx + 1}/{len(queries)} -> {len(payload['sources'])} sources")

    with dossier_path.open("w", encoding="utf-8") as f:
        f.write(f"# {name} - Google Search Grounding Dossier\n\n")
        for item in results:
            f.write(f"## Query {item['index']}: {item['query']}\n\n")
            f.write(item["text"] + "\n\n")
            if item["sources"]:
                f.write("### Sources\n")
                for src in item["sources"]:
                    f.write(f"- [{src.get('title') or src['url']}]({src['url']})\n")
                f.write("\n")
            f.write("---\n\n")

    return results


def crawl_guest_primary_docs(
    guest: dict[str, Any],
    search_results: list[dict[str, Any]],
    max_site_pages: int = 12,
    max_article_pages: int = 12,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Crawl guest-owned websites and top discovered web articles."""
    name = guest["name"]
    out_dir = RESEARCH_DIR / "crawled_docs" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    index_file = out_dir / "crawled_index.json"
    if index_file.exists() and not force:
        return json.loads(index_file.read_text(encoding="utf-8"))

    crawled: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    with httpx.Client() as client:
        # 1. Crawl owned websites + internal subpages first
        for site_url in guest.get("websites", []):
            if site_url in seen_urls:
                continue
            seen_urls.add(site_url)
            home = _fetch_url(client, site_url)
            if not home:
                print(f"  [{name}] Could not fetch website: {site_url}")
                continue
            crawled.append({"source_type": "official_website", **home})
            site_host = urlparse(home["url"]).netloc.lower()
            subpages = [
                u
                for u in home["links"]
                if urlparse(u).netloc.lower() == site_host
                and u not in seen_urls
                and not any(urlparse(u).path.lower().endswith(ext) for ext in SKIP_EXTENSIONS)
            ]
            for sub_url in subpages[:max_site_pages]:
                if sub_url in seen_urls:
                    continue
                seen_urls.add(sub_url)
                sub_doc = _fetch_url(client, sub_url)
                if sub_doc:
                    crawled.append({"source_type": "official_subpage", **sub_doc})

        # 2. Crawl top discovered article URLs from search results
        candidate_urls: list[str] = []
        for item in search_results:
            for src in item.get("sources", []):
                u = src.get("url", "")
                if u and u not in seen_urls and _is_crawlable_article(u):
                    candidate_urls.append(u)
                    seen_urls.add(u)

        fetched_articles = 0
        for url in candidate_urls:
            if fetched_articles >= max_article_pages:
                break
            doc = _fetch_url(client, url)
            if doc:
                crawled.append({"source_type": "web_article", **doc})
                fetched_articles += 1

    saved_records: list[dict[str, Any]] = []
    for idx, doc in enumerate(crawled, 1):
        url_hash = hashlib.sha1(doc["url"].encode("utf-8")).hexdigest()[:8]
        title_slug = _slugify(doc.get("title") or f"doc_{idx}", 40)
        filename = f"{idx:02d}_{title_slug}_{url_hash}.json"
        clean_doc = {k: v for k, v in doc.items() if k != "links"}
        (out_dir / filename).write_text(
            json.dumps(clean_doc, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        saved_records.append(
            {
                "file": filename,
                "source_type": doc["source_type"],
                "url": doc["url"],
                "title": doc["title"],
                "text_length": doc["text_length"],
            }
        )

    index_file.write_text(json.dumps(saved_records, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [{name}] Crawled {len(saved_records)} primary pages/articles")
    return saved_records


def run_collection(guests_filter: set[str] | None = None, force: bool = False) -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    pool = GeminiPool()
    for guest in cfg["guests"]:
        if guests_filter and guest["name"] not in guests_filter:
            continue
        print(f"\n=== Collecting web & primary docs for {guest['name']} ===")
        search_results = collect_guest_web_search(pool, guest, force=force)
        crawl_guest_primary_docs(guest, search_results, force=force)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guests", help="Comma-separated guest names to process")
    parser.add_argument("--force", action="store_true", help="Re-fetch existing cached files")
    args = parser.parse_args()
    guests_filter = {g.strip() for g in args.guests.split(",") if g.strip()} if args.guests else None
    run_collection(guests_filter=guests_filter, force=args.force)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
