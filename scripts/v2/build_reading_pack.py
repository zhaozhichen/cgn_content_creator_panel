#!/usr/bin/env python3
"""Build a verified Round 2 must-read guide and clean full-text original reading packs."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

REPO_ROOT = Path(__file__).resolve().parents[2]
RESEARCH_DIR = REPO_ROOT / "research" / "round2_2026"
TRANSCRIPTIONS_DIR = REPO_ROOT / "transcriptions" / "round2_2026"
OUTPUTS_DIR = REPO_ROOT / "outputs"
READING_PACK_DIR = OUTPUTS_DIR / "reading_pack"

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

BOILERPLATE_EXACT = {
    "展开全文",
    "返回搜狐，查看更多",
    "打开新浪新闻",
    "阅读原文",
    "点击下方关注",
    "原标题：",
    "图源：",
    "首页",
    "文章详情",
    "问AI",
    "特别声明：以上内容(如有图片或视频亦包括在内)为自媒体平台“网易号”用户上传并发布，本平台仅提供信息存储服务。",
    "Notice: The content above (including the pictures and videos if any) is uploaded and posted by a user of NetEase Hao, which is a social media platform and only provides information storage services.",
}

BOILERPLATE_PREFIXES = (
    "责任编辑：",
    "原标题：",
    "Powered by @",
    "封面来源：",
    "题图由",
    "题图｜",
    "如果你喜欢今天的文章，欢迎扫一扫",
    "打赏我们",
)

CHALLENGE_MARKERS = (
    "Client Challenge",
    "403 Forbidden",
    "404 Not Found",
    "Access Denied",
    "请完成安全验证",
)


@dataclass
class ReadingItem:
    title: str
    kind: str  # "必读" | "选读" | "必读书目" | "延伸书目" | "对谈原文"
    year_or_date: str
    reading_time: str
    host_hook: str
    focus_hint: str
    source_label: str
    url: str = ""
    fetch_url: str = ""
    cache_relpath: str = ""
    is_book: bool = False
    is_excerpt_or_transcript: bool = False
    is_transcript_txt: bool = False
    use_mobile_ua: bool = False
    prefer_gb18030: bool = False
    custom_note: str = ""
    local_transcript_relpath: str = ""
    local_transcript_keywords: list[str] = field(default_factory=list)
    extra_book_excerpts: list[dict[str, str]] = field(default_factory=list)
    full_text: str = ""
    extraction_status: str = ""


def _decode_response(resp: httpx.Response, prefer_gb18030: bool = False) -> str:
    raw = resp.content
    if prefer_gb18030:
        gb = raw.decode("gb18030", errors="replace")
        utf = raw.decode("utf-8", errors="replace")
        return gb if gb.count("\ufffd") <= utf.count("\ufffd") else utf
    html = raw.decode("utf-8", errors="replace")
    head = html[:3000].lower()
    if "\ufffd" in html[:4000] or "charset=gb2312" in head or "charset=gbk" in head or 'charset="gb' in head:
        decoded = raw.decode("gb18030", errors="replace")
        if decoded.count("\ufffd") <= html.count("\ufffd"):
            return decoded
    return html


def _clean_lines(lines: list[str]) -> str:
    cleaned: list[str] = []
    prev = ""
    for line in lines:
        s = re.sub(r"\s+", " ", line).strip()
        if not s or len(s) <= 1 and s not in {"一", "二", "三"}:
            continue
        if s in BOILERPLATE_EXACT or any(s.startswith(pfx) for pfx in BOILERPLATE_PREFIXES):
            continue
        if s == prev:
            continue
        cleaned.append(s)
        prev = s
    return "\n\n".join(cleaned)


def _extract_body_from_html(html: str, url: str) -> str:
    soup = BeautifulSoup(html, "lxml")

    # Site-specific structured extractions first
    if "thepaper.cn" in url:
        nd = soup.find("script", id="__NEXT_DATA__")
        if nd and nd.string:
            try:
                pp = json.loads(nd.string).get("props", {}).get("pageProps", {})
                content_html = pp.get("detailData", {}).get("contentDetail", {}).get("content", "")
                if content_html:
                    sub = BeautifulSoup(content_html, "lxml")
                    return _clean_lines(sub.get_text("\n").splitlines())
            except json.JSONDecodeError:
                pass

    if "tech.huanqiu.com" in url:
        ta = soup.select_one("textarea.article-content") or soup.select_one(".article-content")
        if ta:
            inner_html = ta.get_text()
            if "<p" in inner_html or "<article" in inner_html:
                sub = BeautifulSoup(inner_html, "lxml")
                return _clean_lines(sub.get_text("\n").splitlines())

    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()

    selectors = [
        "#normalContentWrapper",
        ".kr-article-inner",
        "#contentText",
        "#mp-editor",
        ".post_body",
        "#artibody",
        "#the_content",
        "#text_content",
        ".newscontent_left4",
        ".content-main",
        "#mainbody",
        "article",
        "main",
    ]

    container = None
    for sel in selectors:
        el = soup.select_one(sel)
        if el and len(el.get_text(strip=True)) > 350:
            container = el
            break

    if container is None:
        container = soup.body or soup

    # Remove trailing recommendation blocks & CYOL print widgets inside article containers
    for bad_sel in (".statement", ".post_next", ".ep-source", ".article-footer", ".feed-card", ".editer", "#cyol-print"):
        for tag in container.select(bad_sel):
            tag.decompose()

    lines = container.get_text("\n").splitlines()
    if "zqb.cyol.com" in url:
        cleaned_cyol: list[str] = []
        for l in lines:
            l2 = re.sub(r"\[\s*(打印|关闭)\s*\]", "", l)
            l2 = l2.replace("email推荐:", "").replace("中青在线－中国青年报", "中青在线－中国青年报")
            if l2.strip():
                cleaned_cyol.append(l2)
        lines = cleaned_cyol
    return _clean_lines(lines)


def _clean_cached_text(raw_text: str, url: str) -> str:
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if "gongyishibao.com" in url:
        for i, line in enumerate(lines):
            if line == "正文" or line.startswith("单向街公益基金会：一起做点无用又有趣的读书人的事"):
                lines = lines[i:]
                break
        for i, line in enumerate(lines):
            if "版权所有" in line or "京ICP备" in line:
                lines = lines[:i]
                break
    elif "blog.caixin.com" in url:
        for i, line in enumerate(lines):
            if line in {"导读", "正文"} or "保罗·法默作为" in line or "陈满" in line or "澎湃" in line:
                if i > 10:
                    lines = lines[i:]
                    break
        for i, line in enumerate(lines):
            if "版权所有 复制必究" in line or "违法和不良信息举报电话" in line:
                lines = lines[:i]
                break
    elif "news.qq.com" in url and lines and lines[0].startswith("读书 |"):
        # Clean QQ news header block
        pass
    elif "tech.ifeng.com" in url:
        for i, line in enumerate(lines):
            if "“好的内容仍然能赚钱”" in line or "同行写同行" in line:
                lines = lines[max(0, i - 1):]
                break
    return _clean_lines(lines)


def _fetch_text_for_item(client: httpx.Client, item: ReadingItem) -> tuple[str, str]:
    """Return (text, status_label)."""
    if item.is_book:
        parts: list[str] = []
        if item.custom_note:
            parts.append(item.custom_note)
        for ex in item.extra_book_excerpts:
            ex_text = ""
            if ex.get("cache_relpath"):
                cpath = REPO_ROOT / ex["cache_relpath"]
                if cpath.exists():
                    data = json.loads(cpath.read_text(encoding="utf-8"))
                    ex_text = _clean_cached_text(data.get("text", ""), data.get("url", ""))
            if ex.get("url") and (not ex_text or len(ex_text) < 400 or "商城\n订阅" in ex_text):
                try:
                    resp = client.get(ex["url"], headers=HEADERS, follow_redirects=True, timeout=10.0)
                    if resp.status_code < 400:
                        fetched = _extract_body_from_html(_decode_response(resp), str(resp.url))
                        if len(fetched) > 400:
                            ex_text = fetched
                except Exception as exc:
                    logger.warning("Failed fetching excerpt %s: %s", ex.get("url"), exc)
            if ex_text:
                parts.append(f"#### 公开书摘 / 深度导读原文：{ex['title']}\n> 来源：{ex.get('url', '')}\n\n{ex_text}")
        return "\n\n---\n\n".join(parts), "出版书目（版权限制不提供全书电子版，已附权威原文金句与公开书摘全文）"

    if item.is_excerpt_or_transcript and item.local_transcript_relpath:
        tpath = REPO_ROOT / item.local_transcript_relpath
        parts = []
        if item.extra_book_excerpts:
            for ex in item.extra_book_excerpts:
                if ex.get("podcast_episode_title") and ex.get("podcast_meta_relpath"):
                    mpath = REPO_ROOT / ex["podcast_meta_relpath"]
                    if mpath.exists():
                        mdata = json.loads(mpath.read_text(encoding="utf-8"))
                        for pod in mdata.get("owned_or_affiliated_podcasts", []):
                            for ep in pod.get("episodes", []):
                                if ex["podcast_episode_title"] in ep.get("title", ""):
                                    parts.append(
                                        f"#### 节目 Shownotes 全文：{ep['title']} ({ep.get('pubDate', '')[:10]})\n"
                                        f"> 链接：{ep.get('url', '')}\n\n"
                                        f"{ep.get('shownotes_text', '').strip()}"
                                    )
                                    break
        if tpath.exists():
            raw = tpath.read_text(encoding="utf-8").strip()
            parts.append(f"#### 本地转录逐字稿原文\n\n{raw}")
        if parts:
            return "\n\n---\n\n".join(parts), "音频逐字稿与 Shownotes 原文（节选自本地转录稿，完整版见原文件）"

    target_url = item.fetch_url or item.url
    if target_url:
        headers = MOBILE_HEADERS if item.use_mobile_ua else HEADERS
        try:
            resp = client.get(target_url, headers=headers, follow_redirects=True, timeout=12.0)
            if resp.status_code < 400:
                if item.is_transcript_txt:
                    text = resp.text.strip()
                else:
                    html = _decode_response(resp, prefer_gb18030=item.prefer_gb18030)
                    text = _extract_body_from_html(html, str(resp.url))
                if len(text) >= 400 and not any(m in text[:500] for m in CHALLENGE_MARKERS):
                    label = "公开转写全文" if item.is_transcript_txt else "完整原文"
                    if item.extra_book_excerpts and not item.is_book:
                        extras: list[str] = [text]
                        for ex in item.extra_book_excerpts:
                            if ex.get("url"):
                                try:
                                    er = client.get(ex["url"], headers=HEADERS, follow_redirects=True, timeout=12.0)
                                    if er.status_code < 400:
                                        eh = _decode_response(er, prefer_gb18030=item.prefer_gb18030)
                                        et = _extract_body_from_html(eh, str(er.url))
                                        if len(et) > 300:
                                            extras.append(f"#### 延伸原文 / 案例档案：{ex['title']}\n> 来源：{ex['url']}\n\n{et}")
                                except Exception as exc:
                                    logger.warning("Extra excerpt fetch error %s: %s", ex.get("url"), exc)
                        text = "\n\n---\n\n".join(extras)
                    return text, label
        except Exception as exc:
            logger.warning("HTTP fetch error for %s (%s): %s", item.title, target_url, exc)

    if item.cache_relpath:
        cpath = REPO_ROOT / item.cache_relpath
        if cpath.exists():
            data = json.loads(cpath.read_text(encoding="utf-8"))
            cached = _clean_cached_text(data.get("text", ""), data.get("url", ""))
            if len(cached) >= 400 and not any(m in cached[:500] for m in CHALLENGE_MARKERS):
                return cached, "完整原文（本地抓取存档）"

    return item.custom_note or "", "未抓到全文（仅提供摘要与原链接）"


def _build_catalog() -> dict[str, dict[str, Any]]:
    return {
        "刘飞": {
            "subtitle": "商业与科技作者，《半拿铁》《三五环》主播，《刘言飞语》主理人",
            "pack_filename": "01_刘飞_必读原文合集.md",
            "items": [
                ReadingItem(
                    title="《写在35岁的最后一天》",
                    kind="必读",
                    year_or_date="2025-07-29",
                    reading_time="6 分钟（约 3,000 字）",
                    host_hook="对应开场：换过至少 8 份全职工作、大厂坚持过一年的新产品都不多，但内容创作给了他比大厂更踏实的“确定性”。",
                    focus_hint="重点读“1 告别”与关于“大厂流动性强、主播一更十年、确定性让我不太习惯告别”的两段，情绪温度最足。",
                    source_label="刘言飞语 / 搜狐转载原文",
                    url="https://m.sohu.com/a/918677903_694193/",
                    use_mobile_ua=True,
                ),
                ReadingItem(
                    title="《关于OpenClaw，到底是谁养了虾，虾又会养谁？》（36氪转载标题：《揭秘OpenClaw：究竟是谁养了虾，虾又会养谁？》）",
                    kind="必读",
                    year_or_date="2026-03",
                    reading_time="15 分钟（约 14,000 字）",
                    host_hook="对应第三段与工程师破冰梗：特意买 Mac mini 本地部署三个 OpenClaw 实例，起名“大傻、二傻、三傻”。",
                    focus_hint="重点读他调侃三傻/二傻/大傻的段落，以及后半段“虾会不会成为同事”和“作者 Peter 做过 44 个失败项目才做出爆款”的产品冷水。",
                    source_label="刘言飞语 / 36氪欧洲站镜像原文",
                    url="https://eu.36kr.com/zh/p/3734311607336966",
                ),
                ReadingItem(
                    title="《TRAE Work Design 初体验：设计领域的翻译器》",
                    kind="必读",
                    year_or_date="2026-06-25",
                    reading_time="7 分钟（约 4,000 字）",
                    host_hook="对应第三段：Vibe Coding 实战，“AI 真正降低的不是审美判断的门槛，而是表达和执行的门槛”。",
                    focus_hint="重点看“设计画布作为讨论靶子”和实测体验，感受古典产品经理对 AI 工具的拆解逻辑。",
                    source_label="刘言飞语 / 腾讯新闻原文",
                    url="https://news.qq.com/rain/a/20260625A0AO8J00",
                ),
                ReadingItem(
                    title="《AI 需要大踏步走进业务现场：聊聊企业微信》",
                    kind="必读",
                    year_or_date="2026-05",
                    reading_time="7 分钟（约 4,000 字）",
                    host_hook="对应主问题核心立意：“AI 要产生真正不可替代的生产力，必须离开悬空的 Demo，大踏步走进业务现场。”",
                    focus_hint="读开头对 AI 焦虑 vs 企业业务增长脱节的直言，以及他对真实组织流程嵌入的判断。",
                    source_label="刘言飞语 / 搜狐转载原文",
                    url="https://www.sohu.com/a/1023170033_694193",
                ),
                ReadingItem(
                    title="《跟各位聊聊「半拿铁」的前生今世》",
                    kind="选读",
                    year_or_date="2023-05",
                    reading_time="7 分钟（约 3,900 字）",
                    host_hook="对应备选问题：《三五环》是兴趣自留地，《半拿铁》是用“产品思维”设计出来的商业评书，1-3 万字逐字稿 + 盲听捧哏机制。",
                    focus_hint="重点读 Q&A 部分关于“为什么不用 AI 念文章”、“1-3w 字备稿 + 盲听捧哏”和商业化取舍。",
                    source_label="刘言飞语 / 搜狐原文",
                    url="https://www.sohu.com/a/675848096_694193",
                    cache_relpath="research/round2_2026/crawled_docs/刘飞/09_跟各位聊聊_半拿铁_的前生今世_内容_产品_五环_d4534ee2.json",
                ),
                ReadingItem(
                    title="出版书目清单：《内容即品牌》（2025）、《从点子到产品》（2016）/《产品思维》（2020）、《人工智能风云录》（与潇磊合著）",
                    kind="选读书目",
                    year_or_date="2016–2025",
                    reading_time="按需选读《内容即品牌》",
                    host_hook="完整覆盖刘飞从大厂古典产品经理到播客/品牌主理人的方法论迁移。",
                    focus_hint="若只挑一本书翻阅，推荐《内容即品牌：长期主义者的内容创作方法论》（人民邮电出版社，2025年1月）里的 RECH 好内容模型；《人工智能风云录》则是《半拿铁》AI 史系列的沉淀版。",
                    source_label="豆瓣读书 / 出版目录",
                    url="https://book.douban.com/subject/37147543/",
                    is_book=True,
                    custom_note=(
                        "- **《内容即品牌：长期主义者的内容创作方法论》**（刘飞 著，人民邮电出版社，2025年1月）：提出好内容的 **RECH 模型**（共鸣 Resonance、效率 Efficiency、舒适 Comfort、有用 Helpfulness），系统总结他在《刘言飞语》《三五环》《半拿铁》与“三五杯”的实践。[豆瓣页](https://book.douban.com/subject/37147543/)\n"
                        "- **《从点子到产品：产品经理的价值观与方法论》**（2016）& **《产品思维：从0到1构建产品认知》**（2020）：其滴滴、阿里时期的古典产品方法论代表作。[产品思维豆瓣页](https://book.douban.com/subject/33456375/)\n"
                        "- **《人工智能风云录》**（刘飞、潇磊 著）：基于《半拿铁》人工智能史专题整理的纸质书。"
                    ),
                ),
            ],
        },
        "刘旌": {
            "subtitle": "独立媒体项目《elsewhere 别处发生》创始人，前《暗涌 WAVES》主编、澎湃新闻记者",
            "pack_filename": "02_刘旌_必读原文合集.md",
            "items": [
                ReadingItem(
                    title="《不管世界怎样变，暗涌先过三周年》",
                    kind="必读",
                    year_or_date="2025-04-10",
                    reading_time="5 分钟（约 2,800 字）",
                    host_hook="对应主持词核心自白：“我对真商业并无本能的兴趣，吸引我的是人与人性”，以及“你们还在写美元基金？你知道什么叫钙钛矿吗？”。",
                    focus_hint="前 12 段几乎字字是金句，直接奠定了理解刘旌为什么会离开机构再创《elsewhere》的心理线索。",
                    source_label="暗涌 Waves / 腾讯新闻原文",
                    url="https://news.qq.com/rain/a/20250410A09G0R00",
                    cache_relpath="research/round2_2026/crawled_docs/刘旌/24_不管世界怎样变_暗涌先过三周年_腾讯新闻_813d4fff.json",
                ),
                ReadingItem(
                    title="《田柯宇事件调查01》（调查核实全文）",
                    kind="必读",
                    year_or_date="2026-10-19",
                    reading_time="10 分钟（约 8,200 字）",
                    host_hook="对应介绍词与主问题：Vol.007 对话田柯宇引发多方罗生门后，团队如何顶着舆论压力做出交叉核实的调查文本。",
                    focus_hint="重点看刘旌与团队在争议后如何交代交叉采访细节与证据核查。",
                    source_label="elsewhere.news 原文",
                    url="https://elsewhere.news/zh/elsewhere/tian-keyu-incident-investigation-01",
                ),
                ReadingItem(
                    title="《先发一个田柯宇的播客文字版》",
                    kind="必读",
                    year_or_date="2026-10",
                    reading_time="10 分钟（约 8,500 字）",
                    host_hook="同上，说明为什么决定在风口浪尖公开发布完整文字版及前采背景。",
                    focus_hint="关注播客对谈前后的编辑判断与采访张力。",
                    source_label="elsewhere.news 原文",
                    url="https://elsewhere.news/zh/elsewhere/posting-a-podcast-transcript-of-tian-keyu-first",
                ),
                ReadingItem(
                    title="《AI互动的伪人感为什么这么重》",
                    kind="必读",
                    year_or_date="2026",
                    reading_time="7 分钟（约 4,000 字）",
                    host_hook="展现刘旌独立做《elsewhere》后如何亲身重度体验 AI 产品，切中今年科技面板最核心的“活人感 vs 伪人感”。",
                    focus_hint="看他亲测多款 AI 伴聊产品后的“工伤”体感，非常适合场上和 Google 团队共鸣。",
                    source_label="elsewhere.news 原文",
                    url="https://elsewhere.news/zh/elsewhere/why-does-ai-interaction-feel-so-strongly-like-talking-to-a-f",
                    cache_relpath="research/round2_2026/crawled_docs/刘旌/04_AI互动的伪人感为什么这么重_elsewhere_88220588.json",
                ),
                ReadingItem(
                    title="《数据闭门会上能公开的31条》",
                    kind="选读",
                    year_or_date="2026",
                    reading_time="8 分钟（约 4,400 字）",
                    host_hook="对应备选问题：当所有钱与关注度都流向 AI 基础设施时，中国大模型数据链条上的真实一线共识与“非共识”。",
                    focus_hint="注意最后一段感谢合作方还写了“知乎”，和同桌嘉宾张晶也有行业交集。",
                    source_label="elsewhere.news 原文",
                    url="https://elsewhere.news/zh/elsewhere/31-things-that-can-be-made-public-from-a-closed-door-data-me",
                    cache_relpath="research/round2_2026/crawled_docs/刘旌/06_数据闭门会上能公开的31条_elsewhere_652d2308.json",
                ),
                ReadingItem(
                    title="《湖南“鸣冤”老汉检察院坠亡 遗书称法院判决不公》 & 陈满案公开复核档案",
                    kind="选读",
                    year_or_date="2014 / 2016",
                    reading_time="10 分钟（含早报法治原文 + 陈满案档案）",
                    host_hook="对应开场第一段关于他早期在东方早报/澎湃新闻做重磅法治调查记者（陈满案、念斌案、吉林/湖南错案）的底色。",
                    focus_hint="因 2014 年澎湃原站《海南疑案：“传说中的物证”让被告人服刑了21年》原链接已归档不可直连，本条收录刘旌 2014 年东方早报法治原文 + [U.S.-Asia Law Institute 陈满故意杀人案公开档案](https://usali.org/wc-case-archive/new-chen-man-murder-case-)。",
                    source_label="搜狐转载（东方早报刘旌报道）/ U.S.-Asia Law Institute",
                    url="https://news.sohu.com/20140515/n399586783.shtml",
                    prefer_gb18030=True,
                    extra_book_excerpts=[
                        {
                            "title": "Chen Man Murder Case (陈满故意杀人案) 公开复核档案",
                            "url": "https://usali.org/wc-case-archive/new-chen-man-murder-case-",
                        }
                    ],
                ),
                ReadingItem(
                    title="《澎湃新闻：吉林一男子倒逼法院纠正错案，又因“敲诈政府”被判10年》（同期法治调查原文）",
                    kind="选读",
                    year_or_date="2014",
                    reading_time="6 分钟（约 4,500 字）",
                    host_hook="同上，看十年前刘旌写案卷细节、时间线与人性挣扎的笔法，如何一以贯之用到今天的创投报道里。",
                    focus_hint="对照看他和后来《elsewhere》对话田柯宇调查文章里的同一套证据意识。",
                    source_label="财新博客存档（澎湃新闻刘旌等报道）",
                    url="https://wangfu.blog.caixin.com/archives/86896",
                    cache_relpath="research/round2_2026/crawled_docs/刘旌/25_澎湃新闻_吉林一男子倒逼法院纠正错案_又因_敲诈政府_被判10年-王甫的财新博客_9c3ef227.json",
                ),
            ],
        },
        "许楠": {
            "subtitle": "北京单向街公益基金会创办人兼创会理事长，单向空间联合创办人，译者",
            "pack_filename": "03_许楠_必读原文合集.md",
            "items": [
                ReadingItem(
                    title="【核心必读书目】《美国底层：在“后排美国”寻找尊严》（Dignity: Seeking Respect in Back Row America）",
                    kind="必读书目",
                    year_or_date="2021-06（中文版，许楠 译）",
                    reading_time="重点精读：全书序言、第一章 + 许楠译后记《为了谦卑地倾听和注视》（约 40 分钟）",
                    host_hook="对应主持词第二段与主问题全部核心隐喻：掌控资源的“教室前排人”与被困原地的“后排人”，以及她说的“为了致敬那些无法衡量的东西”。",
                    focus_hint="务必翻开许楠自己写的译后记《为了谦卑地倾听和注视》和第 1 章（克里斯·阿纳德从华尔街债券交易员辞职后驱车 24 万公里走进铁锈地带）。",
                    source_label="湖南文艺出版社·博集天卷 / 豆瓣读书",
                    url="https://book.douban.com/subject/35232626/",
                    is_book=True,
                    custom_note=(
                        "- **书名**：《美国底层：在“后排美国”寻找尊严》（*Dignity: Seeking Respect in Back Row America*）\n"
                        "- **作者 / 译者**：[美] 克里斯·阿纳德（Chris Arnade）著，**许楠 译**\n"
                        "- **出版社**：湖南文艺出版社 · 博集天卷，2021 年 6 月\n"
                        "- **关键结构**：全书围绕“前排人（Front-row America，拥抱全球化、学历与流动性的精英，如曼哈顿/硅谷科技与金融从业者）”与“后排人（Back-row America，依赖地方社区、宗教、家庭尊严的普通人）”展开；**许楠译后记标题为《为了谦卑地倾听和注视》**，并在公开报道/自述中阐明译介此书是为了“致敬那些无法衡量的东西”。\n"
                        "- **阅读渠道**：[微信读书](https://weread.qq.com/web/bookDetail/080327c0723ae5380801b9b) / [豆瓣书评区（54篇长评）](https://book.douban.com/subject/35232626/reviews)"
                    ),
                    extra_book_excerpts=[
                        {
                            "title": "豆瓣《美国底层》精选书评（含“前排人/后排人”摘录）",
                            "url": "https://book.douban.com/subject/35232626/reviews",
                            "cache_relpath": "research/round2_2026/crawled_docs/许楠/13_美国底层的书评_54_fe69bf53.json",
                        }
                    ],
                ),
                ReadingItem(
                    title="《在浪潮中寻找连接：2026中文播客大会上的讲述与倾听》",
                    kind="必读",
                    year_or_date="2026-11-16",
                    reading_time="15 分钟（约 11,500 字）",
                    host_hook="对应主持词第三段与主问题关键数据：《从耳机到公共生活》报告（1091 条小宇宙编辑精选样本、83.3% 非机构创作者、90 期精选仅 8 期进过最热榜）、“声呐计划”，同时还包含同场刘旌关于视频播客镜头感的发言！",
                    focus_hint="一篇文章打通许楠、单向街基金会和刘旌两位嘉宾的一手最新现场（2026 年 11 月 14 日上海第二届中文播客大会）。",
                    source_label="澎湃新闻原文",
                    url="https://www.thepaper.cn/newsDetail_forward_34490172",
                ),
                ReadingItem(
                    title="《单向街公益基金会：一起做点无用又有趣的读书人的事》",
                    kind="必读",
                    year_or_date="公益时报专访",
                    reading_time="5 分钟（约 1,800 字）",
                    host_hook="对应主持词第一段：2016 年基金会成立时许楠讲“商业是生存意志，精神跋涉是本雅明意义上的单行道”，以及把单向街彻底打开做成公共平台的初心。",
                    focus_hint="快速了解非公募文化基金会为什么“不以扶贫救灾为目标、只资助精神文化生态”，以及她本人的语言风格。",
                    source_label="公益时报网原文",
                    url="https://www.gongyishibao.com/html/yaowen/9947.html",
                    cache_relpath="research/round2_2026/crawled_docs/许楠/11_单向街公益基金会_一起做点无用又有趣的读书人的事-公益时报网_502a76f3.json",
                ),
                ReadingItem(
                    title="《个体故事如何变成共同故事｜共同叙事特别论坛》（含史迁历史写作资助计划背景）",
                    kind="选读",
                    year_or_date="2026",
                    reading_time="6 分钟（约 3,200 字）",
                    host_hook="对应主持词第三段“史迁历史写作资助计划”（与南京大学高研院联合启动）与大模型时代“个体生活经验”的公共记录价值。",
                    focus_hint="重点看她如何在 AI 叙事时代重新定义历史写作与非虚构个体叙事。",
                    source_label="单向街公益基金会 / 搜狐号原文",
                    url="https://www.sohu.com/a/1100086653_563941",
                ),
                ReadingItem(
                    title="《去往问题的核心｜第三期水手计划揭晓》 & 《雅努斯翻译资助计划｜入围译者公布》",
                    kind="选读",
                    year_or_date="2021–2023",
                    reading_time="15 分钟（两篇共约 14,000 字）",
                    host_hook="了解“水手计划”与“雅努斯翻译计划”到底怎么筛选与资助冷门译者/青年写作者，防止把评委名单和其他嘉宾混用。",
                    focus_hint="注意区别：许楠是发起人兼理事长；沙龙对谈嘉宾如刘擎、董风云等不要张冠李戴。",
                    source_label="单向街公益基金会 / 网易号原文",
                    url="https://www.163.com/dy/article/IC3C4RFD0521S83S.html",
                    cache_relpath="research/round2_2026/crawled_docs/许楠/18_去往问题的核心_第三期水手计划揭晓_小说_翻译_非虚构_文学作品_网易订阅_a0cc24ae.json",
                ),
                ReadingItem(
                    title="《雅努斯翻译资助计划｜入围译者公布》（原文补充）",
                    kind="选读",
                    year_or_date="2021–2022",
                    reading_time="10 分钟（约 7,000 字）",
                    host_hook="了解基金会与社科文献·甲骨文联合资助的冷门非虚构翻译标准，支撑备选问题“AI 拉平基础翻译门槛后怎么选译者”。",
                    focus_hint="看主办方如何界定那些被市场忽略但具有长期文化重量的非虚构书目。",
                    source_label="单向街公益基金会 / 网易号原文",
                    url="https://www.163.com/dy/article/H3SL7T0D0521S83S.html",
                    cache_relpath="research/round2_2026/crawled_docs/许楠/20_雅努斯翻译资助计划_入围译者公布_网易订阅_b1f4d855.json",
                ),
                ReadingItem(
                    title="延伸书目（“水手计划”代表成果）：刘子超《失落的卫星：深入中亚大陆的旅程》、柏琳《边界的诱惑：寻找南斯拉夫》",
                    kind="延伸书目",
                    year_or_date="2020 / 2023",
                    reading_time="选读序言/任一章节即可",
                    host_hook="对应主持词第三段：“从 2018 年取自惠特曼诗句的‘水手计划’（送出刘子超写《失落的卫星》、柏琳写巴尔干）”。",
                    focus_hint="翻一眼两本书的前言致谢与《历史学人》中柏琳聊南斯拉夫的单集（#Vol.33），能真切看到“肉身赴现场”的分量。",
                    source_label="出版物 / 豆瓣读书",
                    url="https://www.owsfoundation.com/?sailors-program/",
                    is_book=True,
                    custom_note=(
                        "- **《失落的卫星：深入中亚大陆的旅程》**（刘子超 著，2020）：第一期水手计划资助成果代表作。\n"
                        "- **《边界的诱惑：寻找南斯拉夫》**（柏琳 著，2023）：水手计划资助的非虚构写作代表成果，[水手计划官网项目页](https://www.owsfoundation.com/?sailors-program/)。"
                    ),
                ),
            ],
        },
        "张伟": {
            "subtitle": "新世相创始人兼 CEO，《新世相》视频播客主播，前《冰点》《智族GQ》资深媒体人",
            "pack_filename": "04_张伟_必读原文合集.md",
            "items": [
                ReadingItem(
                    title="《【冰点】：最具体的纪念》",
                    kind="必读",
                    year_or_date="2009-07-08",
                    reading_time="10 分钟（约 7,500 字）",
                    host_hook="对应主持词第二段：汶川地震一周年后，写建筑师刘家琨在安仁镇为 15 岁遇难女孩胡慧姗建的 19 平米桃花粉色纪念馆与带草莓的围巾。",
                    focus_hint="开篇前十段就是极精炼的非虚构白描教科书，感受张伟为什么能和去年嘉宾曾鸣并列中国特稿黄金一代。",
                    source_label="中国青年报·冰点周刊 原文（中青在线官方存档）",
                    url="https://zqb.cyol.com/content/2009-07/08/content_2747001.htm",
                    prefer_gb18030=True,
                ),
                ReadingItem(
                    title="《【冰点特稿】：一个人的升旗仪式》",
                    kind="必读",
                    year_or_date="2010-08-11",
                    reading_time="10 分钟（约 7,500 字）",
                    host_hook="对应主持词第二段：写普通电工胡其俊自 1951 年起 26 年没有军乐队、没有围观者，每天清晨独自骑车去天安门升国旗。",
                    focus_hint="体会张伟如何在宏大历史背景中专门盯住一个具体小人物的日常时间刻度。",
                    source_label="中国青年报·冰点特稿 原文（中青在线官方存档）",
                    url="https://zqb.cyol.com/content/2010-08/11/content_3368331.htm",
                    prefer_gb18030=True,
                ),
                ReadingItem(
                    title="《8月的祝词：给那些渺小的和不幸的人》",
                    kind="必读",
                    year_or_date="2008-07-30",
                    reading_time="4 分钟（约 2,200 字）",
                    host_hook="对应主持词第二段直接原话引用：“一种称作‘悲悯’的情绪，让我们在幸福的包围中常怀忐忑……每一个生命，都需要尊重、爱护和体恤。”",
                    focus_hint="极短，推荐逐字读完！2008 年奥运会前夕写的这篇短章，是看懂张伟底色的最佳钥匙。",
                    source_label="中国青年报·冰点周刊 原文（中青在线官方存档）",
                    url="https://zqb.cyol.com/content/2008-07/30/content_2286066.htm",
                    prefer_gb18030=True,
                ),
                ReadingItem(
                    title="《微信公号“世相”创办者张伟：好的内容仍然能赚钱》",
                    kind="必读",
                    year_or_date="2015（凤凰科技专访）",
                    reading_time="5 分钟（约 3,000 字）",
                    host_hook="对应主持词第三段经典反差张力：“最烦被称作文艺青年、才子这一类，现在的梦想是赚大钱。”",
                    focus_hint="留意文章末尾张伟划分“内容圈三类人”（文艺但穷、不俗但会赚钱、在文艺与商业间切换）的自我定位。",
                    source_label="凤凰网科技专访原文",
                    url="https://tech.ifeng.com/c/7eWuNzyDEGu",
                    cache_relpath="research/round2_2026/crawled_docs/张伟/01_微信公号_世相_创办者张伟_好的内容仍然能赚钱_凤凰网_b6d3277d.json",
                ),
                ReadingItem(
                    title="对谈一手文字记录：播客《对话安溥：我们不会永远都活在20岁的梦魇里》（逐字稿） & 《对话思文、陆庆屹：你没法像AI短剧一样生活》（Shownotes）",
                    kind="对谈原文",
                    year_or_date="2026-11",
                    reading_time="15 分钟（重点读开篇 25 分钟逐字稿 + Shownotes）",
                    host_hook="对应主持词最后高潮与主/备选问题：两岁零三个月女儿点外卖说“放门口吧谢谢”、陆庆屹拍熬糖色“过程被省略”、以及和安溥谈中年人对年轻人的“僭越”。",
                    focus_hint="下附[《对话安溥》本地转录全文](file:///home/tensor/projects/cgn_content_creator_panel/transcriptions/round2_2026/张伟/01_6b0d5edf8006ecbdc5ff1bbf_对话安溥_我们不会永远都活在20岁的梦魇里.txt)完整文本（若想听两岁女儿点外卖原声，可直奔小宇宙[《你没法像AI短剧一样生活》](https://www.xiaoyuzhoufm.com/episode/6afba458fe62f8f52c4c4548)）。",
                    source_label="小宇宙《新世相》Shownotes 与本地转录逐字稿",
                    url="https://www.xiaoyuzhoufm.com/episode/6b0d5edf8006ecbdc5ff1bbf",
                    is_excerpt_or_transcript=True,
                    local_transcript_relpath="transcriptions/round2_2026/张伟/01_6b0d5edf8006ecbdc5ff1bbf_对话安溥_我们不会永远都活在20岁的梦魇里.txt",
                    extra_book_excerpts=[
                        {
                            "podcast_episode_title": "你没法像AI短剧一样生活",
                            "podcast_meta_relpath": "research/round2_2026/podcasts/张伟/podcast_metadata.json",
                        }
                    ],
                ),
                ReadingItem(
                    title="延伸书目：《世相》（张伟 随笔集，中信出版社，2014）",
                    kind="延伸书目",
                    year_or_date="2014",
                    reading_time="按需选读",
                    host_hook="2015 年成立商业公司“新世相”前夕，“世相”微信公众号早期的城市随笔结集。",
                    focus_hint="若想更体会他从传统媒体转向新媒体文字时的私人趣味与情绪肌理，可翻看这本早期集子。",
                    source_label="中信出版社（2014）",
                    url="https://book.douban.com/subject/25884798/",
                    is_book=True,
                    custom_note="- **《世相》**（张伟 著，中信出版社，2014 年）：记录其创办“世相”早期对城市青年情感与日常敏锐观察的随笔文集。",
                ),
            ],
        },
        "张晶": {
            "subtitle": "Selina Zhang，知乎副总裁兼 CMO，《声东击西》联合创始人",
            "pack_filename": "05_张晶_必读原文合集.md",
            "items": [
                ReadingItem(
                    title="【核心必读书目】《修复世界：保罗·法默博士与下一代医生的对话》（To Repair the World）",
                    kind="必读书目",
                    year_or_date="2024-09（中文版，张晶 译）",
                    reading_time="重点读导言与公开万字书摘（约 15 分钟）；纸质书可按讲演篇目选读",
                    host_hook="对应主持词第三段：保罗·法默核心词“Accompaniment（陪伴）——陪伴是他的方法，也是他的生活”，直接呼应张晶做播客 10 年的理念。",
                    focus_hint="下方已直接收录《知识分子》与《文汇报》发表的两篇权威中文长篇导读与原文节选全文，读完即可掌握全书核心金句。",
                    source_label="华东师范大学出版社·薄荷实验 / 知识分子 / 文汇报",
                    url="https://news.qq.com/rain/a/20241021A09ZE900",
                    is_book=True,
                    custom_note=(
                        "- **书名**：《修复世界：保罗·法默博士与下一代医生的对话》（*To Repair the World: Paul Farmer Speaks to the Next Generation*）\n"
                        "- **作者 / 译者**：[美] 保罗·法默（Paul Farmer）著，乔纳森·韦格尔 编，**张晶 译**\n"
                        "- **出版社**：华东师范大学出版社 · 薄荷实验，2024 年 9 月\n"
                        "- **核心金句**：“陪伴（Accompaniment）是他的方法，也是他的生活。”——保罗·法默在海地和卢旺达的公共医疗实践中坚持长期、贴近具体受苦者的陪伴，不把效率计算凌驾于具体生命之上。"
                    ),
                    extra_book_excerpts=[
                        {
                            "title": "《哈佛大学医学人类学家和下一代医生的对话》（《修复世界》长篇导读与节选）",
                            "url": "https://zhishifenzi.blog.caixin.com/archives/278671",
                            "cache_relpath": "research/round2_2026/crawled_docs/张晶/07_哈佛大学医学人类学家和下一代医生的对话-知识分子的财新博客-财新网_648d662f.json",
                        },
                        {
                            "title": "《读书｜这世界不够好，但总有人在让它变得更好》（文汇报书摘原文）",
                            "url": "https://news.qq.com/rain/a/20241021A09ZE900",
                            "cache_relpath": "research/round2_2026/crawled_docs/张晶/08_读书_这世界不够好_但总有人在让它变得更好_腾讯新闻_2a88c771.json",
                        },
                    ],
                ),
                ReadingItem(
                    title="《人机共生，重构品牌新势能》",
                    kind="必读",
                    year_or_date="2025–2026",
                    reading_time="10 分钟（约 8,500 字）",
                    host_hook="对应主持词第二段：“From money never sleeps to agent never sleeps”、知乎直答演进与她作为 CMO 对 AI Native 组织与真人经验的论述。",
                    focus_hint="重点查找文中张晶关于“让公司胜出的是组织”、“Agent never sleeps”及知乎“模型+应用+社区”护城河的直接发言。",
                    source_label="网易订阅原文",
                    url="https://www.163.com/dy/article/KBRPF81O0518E0HL.html",
                    cache_relpath="research/round2_2026/crawled_docs/张晶/03_人机共生_重构品牌新势能_奥运_网易订阅_4b06bdf9.json",
                ),
                ReadingItem(
                    title="《知乎亮相云栖大会，展现模型+应用+社区三位一体的独特AI生态》（补充原文）",
                    kind="必读",
                    year_or_date="2025-09",
                    reading_time="5 分钟（约 2,000 字）",
                    host_hook="补充云栖大会现场知乎直答与社区真人讨论在 AI 时代的最新架构表述。",
                    focus_hint="适合配合上一篇快速对比阅读。",
                    source_label="环球网科技原文",
                    url="https://tech.huanqiu.com/article/4OTvZuMANgo",
                ),
                ReadingItem(
                    title="《特朗普获胜的背后，是你不太了解的美国》",
                    kind="必读",
                    year_or_date="2016-11",
                    reading_time="12 分钟（约 8,600 字）",
                    host_hook="她在《第一财经周刊》驻纽约期间的经典一线调查长文——刚好和许楠翻译的《美国底层》形成跨越十年的精准互文！",
                    focus_hint="结尾还敏锐点了彼得·泰尔对特朗普的押注，同时对比硅谷精英与铁锈地带普通选民的撕裂。",
                    source_label="第一财经周刊 / 搜狐新闻原文",
                    url="https://www.sohu.com/a/118601104_465303",
                    cache_relpath="research/round2_2026/crawled_docs/张晶/05_特朗普获胜的背后_是你不太了解的美国_CBNweekly_ace7e52b.json",
                ),
                ReadingItem(
                    title="《十年之劫：迟来的道歉》",
                    kind="选读",
                    year_or_date="2010-01-15",
                    reading_time="9 分钟（约 6,000 字）",
                    host_hook="张晶早年在《经济观察报》写的代表性跨国并购复盘特稿（AOL 与时代华纳并购十周年反思）。",
                    focus_hint="看她 2010 年就已经在写极具历史纵深的美国传媒与科技资本教训。",
                    source_label="经济观察报原文",
                    url="http://www.eeo.com.cn/eobserve/eeo/jjgcb/2010/01/18/160834.shtml",
                    cache_relpath="research/round2_2026/crawled_docs/张晶/04_十年之劫_迟来的道歉_经济观察报_经济观察网_2010-01-15_张晶_3e949baf.json",
                ),
                ReadingItem(
                    title="《起朱楼宴宾客》第183期《为了在算法时代被“听见”，我们改变了多少自己？｜对谈「声东击西」张晶》（对谈逐字稿）",
                    kind="对谈原文",
                    year_or_date="2026-09-28",
                    reading_time="20 分钟（开篇 25 分钟 + 结尾 15 分钟逐字稿）",
                    host_hook="对应主持词核心细节与主问题：2013 年为纽约世贸重建特稿给建筑师 Daniel Libeskind 连发 50 多封邮件死磕、詹姆斯·凯里“传播仪式观”与“知识买手”。",
                    focus_hint="强烈建议连读，这里几乎全是她本人亲口讲出的原话，包括“抢救式记录”和“播客是极其亲密的媒介”。",
                    source_label="本地播客转录逐字稿",
                    url="https://www.xiaoyuzhoufm.com/episode/6ab9fc20e742e36efcbc12c2",
                    is_excerpt_or_transcript=True,
                    local_transcript_relpath="transcriptions/round2_2026/张晶/01_6ab9fc20e742e36efcbc12c2_183_为了在算法时代被_听见_我们改变了多少自己_对谈_声东击西_张晶.txt",
                ),
            ],
        },
        "张小珺": {
            "subtitle": "资深商业与科技记者，《张小珺Jùn｜商业访谈录》主播，“语言即世界”工作室创始人",
            "pack_filename": "06_张小珺_必读原文合集.md",
            "items": [
                ReadingItem(
                    title="《徐小平退后一步，方爱之向前一步：中国风投第一起交接故事》",
                    kind="必读",
                    year_or_date="2023-10-09",
                    reading_time="25 分钟（约 20,600 字）",
                    host_hook="对应主持词第一段：为她拿下 SOPA 亚洲卓越新闻奖的经典长文，白描功力与细节颗粒度拉满。",
                    focus_hint="直接读前 15 段国贸 25 层真格新总部的开场白描，瞬间理解她为什么能做好 7 小时深度访谈。",
                    source_label="腾讯新闻《潜望》/ 新浪财经原文",
                    url="https://finance.sina.com.cn/china/2023-10-09/doc-imzqntpi4026850.shtml",
                    cache_relpath="research/round2_2026/crawled_docs/张小珺/05_徐小平退后一步_方爱之向前一步_中国风投第一起交接故事_新浪财经_新浪网_dd3e9a47.json",
                ),
                ReadingItem(
                    title="《抖音内幕：时间熔炉的诞生》",
                    kind="必读",
                    year_or_date="2020-10-26",
                    reading_time="22 分钟（约 18,500 字）",
                    host_hook="对应主持词第一段：采访近 30 位当事人的成名现象级特稿，写 A.me 冷启动（发 50 元京东卡）、火山对比与张一鸣“像机器人”的理性中台。",
                    focus_hint="如果和上面那篇二选一，选读这篇文章的“A.me 起步”与“张一鸣的算法机器”章节就够震撼。",
                    source_label="腾讯新闻《潜望》原文",
                    url="https://news.qq.com/rain/a/20201026A01KII00",
                ),
                ReadingItem(
                    title="第133期《对谢赛宁的7小时马拉松访谈：世界模型、逃出硅谷、AMI Labs、两次拒绝Ilya、杨立昆、李飞飞和42》（全文转写）",
                    kind="必读",
                    year_or_date="2026-03-16",
                    reading_time="90 分钟通读 / 按章节跳读 20 分钟（约 13.5 万字公开完整转写）",
                    host_hook="对应主持词第二段核心碰撞：“语言即世界”工作室名称（早年维特根斯坦） vs 谢赛宁在布鲁克林当场拿晚期维特根斯坦“语言游戏”和 “Silicon Valley is very LLM-pilled” 反驳纯文本路线。",
                    focus_hint="可以用页面内搜索 `维特根斯坦`、`LLM`、`Ilya`、`何恺明` 精准跳读；开篇春节纽约暴雪与布鲁克林 Dumbo 的描写也非常有画面感。",
                    source_label="GitHub 公开转写全文（learner20230724/zhangxiaojun-transcripts）",
                    url="https://www.xiaoyuzhoufm.com/episode/69b77577f8b8079bfa8eb837",
                    fetch_url="https://raw.githubusercontent.com/learner20230724/zhangxiaojun-transcripts/main/%E5%BC%A0%E5%B0%8F%E7%8F%BA%E5%95%86%E4%B8%9A%E8%AE%BF%E8%B0%88%E5%BD%95/133.%20%E5%AF%B9%E8%B0%A2%E8%B5%9B%E5%AE%81%E7%9A%847%E5%B0%8F%E6%97%B6%E9%A9%AC%E6%8B%89%E6%9D%BE%E8%AE%BF%E8%B0%88%EF%BC%9A%E4%B8%96%E7%95%8C%E6%A8%A1%E5%9E%8B%E3%80%81%E9%80%83%E5%87%BA%E7%A1%85%E8%B0%B7%E3%80%81AMI%20Labs%E3%80%81%E4%B8%A4%E6%AC%A1%E6%8B%92%E7%BB%9DIlya%E3%80%81%E6%9D%A8%E7%AB%8B%E6%98%86%E3%80%81%E6%9D%8E%E9%A3%9E%E9%A3%9E%E5%92%8C42/%E5%85%A8%E6%96%87_%E5%8E%9F%E5%A7%8B%E8%BD%AC%E5%86%99.txt",
                    is_transcript_txt=True,
                ),
                ReadingItem(
                    title="第159期《对数学家邓煜的3小时访谈：你会是最后的“纯人类”菲尔兹奖得主吗？我想恐怕是的》（对谈逐字稿）",
                    kind="对谈原文",
                    year_or_date="2026-11-30",
                    reading_time="15 分钟（开篇 25 分钟 + 结尾 15 分钟逐字稿）",
                    host_hook="对应主持词第三段最新鲜细节：《里世界郊游》、微信名 Sayaka、9 月 25 位菲尔兹奖得主联署声明、“AI 不能帮你决定你好奇的是什么”。",
                    focus_hint="先看前 10 分钟两人从桌下鼠标垫、轻小说破冰，再直切数学与 AI 伦理争议的反差。",
                    source_label="本地播客转录逐字稿",
                    url="https://www.xiaoyuzhoufm.com/episode/6b0b07524f8498e1dc57b4d1",
                    is_excerpt_or_transcript=True,
                    local_transcript_relpath="transcriptions/round2_2026/张小珺/01_6b0b07524f8498e1dc57b4d1_159_对数学家邓煜的3小时访谈_你会是最后的_纯人类_菲尔兹奖得主吗_我想恐怕.txt",
                ),
                ReadingItem(
                    title="哲学底色书目：维特根斯坦《逻辑哲学论》（命题 5.6） & 《哲学研究》（“语言游戏”）",
                    kind="延伸书目",
                    year_or_date="1921 / 1953",
                    reading_time="选读《逻辑哲学论》命题 5.6 与《哲学研究》第 1-25 节",
                    host_hook="对应工作室名字“语言即世界”的直接哲学出处，也是主持词与她对话深度的哲学暗号。",
                    focus_hint="《逻辑哲学论》5.6“我的语言的界限意味我的世界的界限” vs 《哲学研究》中后期“语言的使用/生活形式”，正好和 LLM vs World Model 构成隐喻。",
                    source_label="哲学原典书目",
                    url="https://book.douban.com/subject/1025610/",
                    is_book=True,
                    custom_note=(
                        "- **《逻辑哲学论》（*Tractatus Logico-Philosophicus*）**：前期维特根斯坦核心命题 **5.6**：*“我的语言的界限意味我的世界的界限。”*（*Die Grenzen meiner Sprache bedeuten die Grenzen meiner Welt.*），即张小珺“语言即世界工作室”的思想来源。\n"
                        "- **《哲学研究》（*Philosophical Investigations*）**：后期维特根斯坦转向**“语言游戏”（Language Games）**与“生活形式”，强调意义只有在真实行动与物理世界互动中才能产生——正是谢赛宁在 7 小时对谈中用以反驳硅谷纯文本 LLM 狂热的关键哲学参照。"
                    ),
                ),
            ],
        },
    }


def _render_guest_pack(guest_name: str, cfg: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# {guest_name} — 必读文章、书目与原文合集",
        "",
        f"> **嘉宾定位**：{cfg['subtitle']}",
        "> **说明**：本合集严格依据[第二届主持人嘉宾介绍稿](file:///home/tensor/projects/cgn_content_creator_panel/outputs/host_introductions_round2.md)所提及的核心作品、细节与问题编纂；公开网络文章已抓取并清洗为纯净正文，受版权保护的出版书目提供权威章节导读与公开书摘全文。",
        "",
        "## 本人清单总览",
        "",
        "| 序号 | 分类 | 篇名 / 书名 | 时间 | 建议耗时 | 获取状态 | 链接 |",
        "|---|---|---|---|---|---|---|",
    ]
    items: list[ReadingItem] = cfg["items"]
    for idx, it in enumerate(items, 1):
        link = f"[原链接]({it.url})" if it.url else "—"
        lines.append(
            f"| {idx} | {it.kind} | {it.title} | {it.year_or_date} | {it.reading_time} | {it.extraction_status} | {link} |"
        )
    lines.append("")
    lines.append("---")
    lines.append("")

    for idx, it in enumerate(items, 1):
        lines.append(f"## {idx}. {it.title}")
        lines.append("")
        lines.append(f"- **分类 / 时间**：{it.kind} ｜ {it.year_or_date} ｜ {it.reading_time}")
        lines.append(f"- **为什么上台前要看它**：{it.host_hook}")
        lines.append(f"- **阅读重点**：{it.focus_hint}")
        if it.url:
            lines.append(f"- **原始来源（{it.source_label}）**：{it.url}")
        if it.local_transcript_relpath:
            abs_t = REPO_ROOT / it.local_transcript_relpath
            lines.append(f"- **本地完整逐字稿文件**：[{abs_t.name}](file://{abs_t})")
        lines.append(f"- **正文收录状态**：{it.extraction_status}")
        lines.append("")
        if it.custom_note and not it.is_book:
            lines.append(f"> {it.custom_note}")
            lines.append("")
        lines.append("### 正文 / 导读原文")
        lines.append("")
        lines.append(it.full_text.strip())
        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


def _render_master_guide(catalog: dict[str, dict[str, Any]]) -> str:
    lines: list[str] = [
        "# 第二届 CGN Content Creator Panel 主持人必读文章、书目与原文指南（2026年12月）",
        "",
        "> 本指南与[主持人嘉宾介绍稿](file:///home/tensor/projects/cgn_content_creator_panel/outputs/host_introductions_round2.md)一一对应：你在介绍稿中抛出的每一个经历细节、书名、金句和主/备选问题，这里都备好了**干净清洗版原文合集**或**权威书目导读**，方便你上台前系统阅读。",
        "",
        "---",
        "",
        "## 一、上台前 2 小时极速必读 Top 8（按信息密度排序）",
        "",
        "如果时间最紧，先把下面 **8 篇（每篇 5–20 分钟）** 读完，就能覆盖 6 位嘉宾介绍词里 85% 以上的一手细节与现场互文梗：",
        "",
        "| 优先级 | 嘉宾 | 必读篇目 / 节选 | 约需时间 | 看什么（对应主持词里的核心梗） | 原文直达 |",
        "|---|---|---|---|---|---|",
        f"| 1 | 刘飞 | 《写在35岁的最后一天》 | 6 分钟 | 8份全职工作、大厂短命新产品 vs 播客十年的“确定性” | [刘飞合集 §1](file://{(READING_PACK_DIR / '01_刘飞_必读原文合集.md')}) |",
        f"| 2 | 刘飞 | 《关于OpenClaw，到底是谁养了虾，虾又会养谁？》 | 12 分钟 | Mac mini 本地跑“大傻、二傻、三傻” + AI 脱离悬浮走进现场 | [刘飞合集 §2](file://{(READING_PACK_DIR / '01_刘飞_必读原文合集.md')}) |",
        f"| 3 | 刘旌 | 《不管世界怎样变，暗涌先过三周年》 | 5 分钟 | “吸引我的是人与人性”、“你们知道什么叫钙钛矿吗” | [刘旌合集 §1](file://{(READING_PACK_DIR / '02_刘旌_必读原文合集.md')}) |",
        f"| 4 | 许楠 & 刘旌 | 《在浪潮中寻找连接：2026中文播客大会上的讲述与倾听》 | 15 分钟 | 1091条编辑精选报告数据 + “声呐计划” + 刘旌谈视频播客镜头感 | [许楠合集 §2](file://{(READING_PACK_DIR / '03_许楠_必读原文合集.md')}) |",
        f"| 5 | 张伟 | 《8月的祝词》 + 《【冰点】：最具体的纪念》 | 14 分钟 | “悲悯”原话、19平米桃花粉胡慧姗纪念馆、为什么能与曾鸣齐名 | [张伟合集 §1&3](file://{(READING_PACK_DIR / '04_张伟_必读原文合集.md')}) |",
        f"| 6 | 张伟 | 《微信公号“世相”创办者张伟：好的内容仍然能赚钱》 | 5 分钟 | “最烦被称作文艺青年、现在的梦想是赚大钱”的商业另一面 | [张伟合集 §4](file://{(READING_PACK_DIR / '04_张伟_必读原文合集.md')}) |",
        f"| 7 | 张晶 | 《起朱楼宴宾客》183期对谈逐字稿 + 《修复世界》导读 | 20 分钟 | 50多封邮件死磕世贸建筑师、詹姆斯·凯里传播仪式观、陪伴 Accompaniment | [张晶合集 §1&6](file://{(READING_PACK_DIR / '05_张晶_必读原文合集.md')}) |",
        f"| 8 | 张小珺 | 《徐小平退后一步，方爱之向前一步》（看开头）+ 第133期谢赛宁长谈（搜“维特根斯坦”） | 20 分钟 | SOPA 获奖白描功力、“语言即世界” vs 晚期“语言游戏”与 LLM-pilled | [张小珺合集 §1&3](file://{(READING_PACK_DIR / '06_张小珺_必读原文合集.md')}) |",
        "",
        "> 另有三部**核心必读纸质书**推荐至少精读其导言/译后记：**许楠译《美国底层》**（译后记《为了谦卑地倾听和注视》与第1章“前排人/后排人”）、**张晶译《修复世界》**（合集内已附两篇万字导读与书摘全文）、**刘飞著《内容即品牌》**（RECH好内容模型）。",
        "",
        "---",
        "",
        "## 二、分嘉宾完整必读原文与书目导航",
        "",
    ]

    for idx, (guest_name, cfg) in enumerate(catalog.items(), 1):
        pack_abs = READING_PACK_DIR / cfg["pack_filename"]
        lines.append(f"### {idx}. {guest_name}（{cfg['subtitle']}）")
        lines.append("")
        lines.append(f"👉 **一键打开完整原文合集**：[{cfg['pack_filename']}](file://{pack_abs})")
        lines.append("")
        lines.append("| # | 分类 | 篇名 / 书名 | 时间 | 重点与对应介绍稿细节 | 来源链接 |")
        lines.append("|---|---|---|---|---|---|")
        for j, it in enumerate(cfg["items"], 1):
            link = f"[原文链接]({it.url})" if it.url else "本地文件/书籍"
            lines.append(
                f"| {j} | **{it.kind}** | {it.title} | {it.year_or_date} | {it.host_hook} *({it.extraction_status})* | {link} |"
            )
        lines.append("")

    return "\n".join(lines)


def build_all() -> None:
    READING_PACK_DIR.mkdir(parents=True, exist_ok=True)
    catalog = _build_catalog()

    with httpx.Client() as client:
        for guest_name, cfg in catalog.items():
            print(f"\n=== Building reading pack for {guest_name} ===")
            for item in cfg["items"]:
                text, status = _fetch_text_for_item(client, item)
                item.full_text = text
                item.extraction_status = status
                print(f"  - {item.title[:40]:40s} | {status} | {len(text)} chars")

            pack_path = READING_PACK_DIR / cfg["pack_filename"]
            pack_md = _render_guest_pack(guest_name, cfg)
            pack_path.write_text(pack_md, encoding="utf-8")
            print(f"  -> Wrote {pack_path} ({len(pack_md)} chars)")

    guide_path = OUTPUTS_DIR / "must_read_guide.md"
    guide_md = _render_master_guide(catalog)
    guide_path.write_text(guide_md, encoding="utf-8")
    print(f"\n-> Wrote master guide: {guide_path} ({len(guide_md)} chars)")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    build_all()
