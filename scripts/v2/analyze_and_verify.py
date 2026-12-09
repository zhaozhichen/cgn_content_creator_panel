#!/usr/bin/env python3
"""Full-corpus multi-source synthesis and strict fact-verification gate for Round 2 guests."""

from __future__ import annotations

import argparse
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from v2.gemini_client import GeminiPool, REPO_ROOT

logger = logging.getLogger(__name__)

CONFIG_PATH = REPO_ROOT / "configs" / "round2_guests.json"
RESEARCH_DIR = REPO_ROOT / "research" / "round2_2026"
PODCAST_AUDIO_DIR = REPO_ROOT / "podcasts" / "round2_2026"
TRANSCRIPTIONS_DIR = REPO_ROOT / "transcriptions" / "round2_2026"

MAX_RAW_EVIDENCE_CHARS = 110_000


DOSSIER_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "english_name": {"type": "STRING"},
        "pronoun": {"type": "STRING"},
        "role_summary": {"type": "STRING"},
        "verified_timeline": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "period": {"type": "STRING"},
                    "organization_or_project": {"type": "STRING"},
                    "role": {"type": "STRING"},
                    "insider_detail": {"type": "STRING"},
                    "source_ref": {"type": "STRING"},
                },
                "required": [
                    "period",
                    "organization_or_project",
                    "role",
                    "insider_detail",
                    "source_ref",
                ],
            },
        },
        "signature_works": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "medium": {"type": "STRING"},
                    "date_or_edition": {"type": "STRING"},
                    "concrete_details_and_scenes": {"type": "STRING"},
                    "memorable_quotes": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "source_url": {"type": "STRING"},
                },
                "required": [
                    "title",
                    "medium",
                    "date_or_edition",
                    "concrete_details_and_scenes",
                    "memorable_quotes",
                    "source_url",
                ],
            },
        },
        "core_philosophy_and_style": {"type": "STRING"},
        "ai_and_content_stance": {"type": "STRING"},
        "expression_style": {"type": "STRING"},
        "host_connection_hooks": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
        "uncertainty_or_gaps": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
    },
    "required": [
        "name",
        "english_name",
        "pronoun",
        "role_summary",
        "verified_timeline",
        "signature_works",
        "core_philosophy_and_style",
        "ai_and_content_stance",
        "expression_style",
        "host_connection_hooks",
        "uncertainty_or_gaps",
    ],
}

FACT_CHECK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "guest": {"type": "STRING"},
        "pronoun_verified": {"type": "STRING"},
        "overall_confidence": {"type": "STRING"},
        "claims_checked": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "claim": {"type": "STRING"},
                    "status": {
                        "type": "STRING",
                        "enum": ["verified", "corrected", "unverified_remove"],
                    },
                    "source_url_or_file": {"type": "STRING"},
                    "correction_note": {"type": "STRING"},
                },
                "required": ["claim", "status", "source_url_or_file", "correction_note"],
            },
        },
        "corrected_role_summary": {"type": "STRING"},
        "corrections_to_apply": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
    },
    "required": [
        "guest",
        "pronoun_verified",
        "overall_confidence",
        "claims_checked",
        "corrected_role_summary",
        "corrections_to_apply",
    ],
}


def _compress_chunk_if_needed(
    pool: GeminiPool,
    guest_name: str,
    title: str,
    text: str,
    budget: int = 8000,
) -> str:
    """Preserve verbatim titles, dates, quotes, and numbers while shrinking long raw docs."""
    if len(text) <= budget:
        return text
    prompt = f"""请把下面关于嘉宾【{guest_name}】的原始资料压缩到约 {budget // 2} 字以内的精炼证据摘要。
**严格要求**：
- 必须原样保留所有出现过的**人名、机构名、文章篇名、书名、译作名、播客单集名、具体年份/日期、数字（订阅数、届数、金额等）、金句原话、以及页面 URL**。
- 删除网页导航噪音、重复客套话和无关广告。
- 不要自行脑补任何原文未出现的信息。

文档标题：{title}
原文内容：
{text[:45000]}
"""
    return pool.generate_text("MULTIMODAL", prompt, temperature=0.1)


def gather_guest_evidence(pool: GeminiPool, guest: dict[str, Any]) -> str:
    """Aggregate web searches, crawled primary docs, podcast shownotes, and transcripts."""
    name = guest["name"]
    sections: list[str] = []

    # 1. Official bio
    sections.append(
        f"## 0. 活动主办方官方简介\n姓名：{name} ({guest.get('english_name', '')})\n"
        f"预设代词：{guest.get('pronoun', '')}\n简介：{guest['organizer_bio']}\n"
    )

    # 2. Grounded Search Dossier
    ws_md = RESEARCH_DIR / "web_search" / name / "search_dossier.md"
    if ws_md.exists():
        ws_text = ws_md.read_text(encoding="utf-8")
        sections.append(f"## 1. Google 搜索溯源档案\n{ws_text}")

    # 3. Podcast Metadata & Shownotes
    pod_md = RESEARCH_DIR / "podcasts" / name / "shownotes_digest.md"
    if pod_md.exists():
        pod_text = pod_md.read_text(encoding="utf-8")
        sections.append(f"## 2. 小宇宙播客与客座单集 Shownotes\n{pod_text}")

    # 4. Audio Transcriptions
    trans_dir = TRANSCRIPTIONS_DIR / name
    if trans_dir.exists():
        trans_parts: list[str] = []
        for tf in sorted(trans_dir.glob("*.txt")):
            content = tf.read_text(encoding="utf-8")
            if len(content) > 22000:
                content = _compress_chunk_if_needed(pool, name, f"音频转录 {tf.name}", content, budget=15000)
            trans_parts.append(f"### 转录文件：{tf.name}\n{content}")
        if trans_parts:
            sections.append("## 3. 播客语音转录全文/摘要\n" + "\n\n".join(trans_parts))

    # 5. Crawled Primary Websites & Articles
    crawl_dir = RESEARCH_DIR / "crawled_docs" / name
    if crawl_dir.exists():
        docs_to_prepare = []
        for jf in sorted(crawl_dir.glob("*.json")):
            if jf.name == "crawled_index.json":
                continue
            docs_to_prepare.append(json.loads(jf.read_text(encoding="utf-8")))

        def _prepare_doc(doc: dict[str, Any]) -> str:
            doc_text = doc.get("text", "")
            if len(doc_text) > 18000:
                doc_text = _compress_chunk_if_needed(
                    pool, name, doc.get("title") or doc.get("url", ""), doc_text, budget=10000
                )
            return (
                f"### 网页：{doc.get('title', '')} ({doc.get('source_type', '')})\n"
                f"URL: {doc.get('url', '')}\n{doc_text}"
            )

        if docs_to_prepare:
            with ThreadPoolExecutor(max_workers=4) as executor:
                crawl_parts = list(executor.map(_prepare_doc, docs_to_prepare))
            sections.append("## 4. 一手官网与深度报道正文抓取\n" + "\n\n".join(crawl_parts))

    combined = "\n\n".join(sections)
    if len(combined) > MAX_RAW_EVIDENCE_CHARS:
        # Second-stage trim on oversized sections in parallel
        per_section_budget = MAX_RAW_EVIDENCE_CHARS // max(1, len(sections))
        with ThreadPoolExecutor(max_workers=3) as executor:
            trimmed_sections = list(
                executor.map(
                    lambda sec: (
                        _compress_chunk_if_needed(pool, name, sec[:80], sec, budget=per_section_budget)
                        if len(sec) > per_section_budget
                        else sec
                    ),
                    sections,
                )
            )
        combined = "\n\n".join(trimmed_sections)

    return combined


def synthesize_guest_dossier(
    pool: GeminiPool,
    guest: dict[str, Any],
    host_meta: dict[str, Any],
    evidence_text: str,
) -> dict[str, Any]:
    """Use GEMINI_QUALITY_MODEL (gemini-3.1-pro-preview) to build a deep dossier."""
    name = guest["name"]
    print(f"  [{name}] Synthesizing dossier with {pool.model_for('QUALITY')} ({len(evidence_text)} chars evidence)...")

    prompt = f"""当前日期：2026年12月。
你正在协助本次 Panel 主持人 **{host_meta['name']}（{host_meta['english_name']}）** 准备嘉宾深度档案。
主持人背景：{host_meta['role']}，中文播客《{host_meta['podcast']}》主播，听众为 {host_meta['audience']}。

请阅读以下针对嘉宾 **【{name}】** 采集到的多信源一手资料，输出一份极其扎实、信息密度极高、零场面话的深度研究档案（JSON）。

**关键指令**：
1. **挖出官方简介之外的“功课细节”**：例如早期媒体/产品经历、具体代表文章/书/译作/单集名称、作品里的真实人物细节、场景描写、作者原话、项目届数和具体受助人/主题、或商业/创作转型背后的真实张力。
2. **绝对诚实与可溯源**：所有提到的单集名、文章名、书名、年份、订阅量、机构头衔，必须严格来源于下面提供的证据，并填写真实的 `source_url` 或 `source_ref`；找不到的不要硬编，写入 `uncertainty_or_gaps`。
3. **核查时间锚点**：现在是 **2026年12月**。请把 2025年发生的事准确标为“去年/2025年”，2026年发生的事标为“今年/2026年”。
4. **找准“主持人共鸣钩子（host_connection_hooks）”**：结合主持人作为 Google AI Innovation and Research (AIR) 研究员（关注 Deep Research、Personalized AI、Agentic AI、Vibe Coding、知识与“干货 vs 湿货”的边界）、中文播客听众/主播、以及非虚构阅读者的视角，找出 3–5 个最自然、不讨好、有思想锋芒的切入点。
5. **特别说明**：如果嘉宾是 **张晶 (Selina)**，请注意她与主持人是 2017 年在纽约结识的老朋友（当时她任《第一财经周刊》驻纽约代表，两人曾在 Google NYC 食堂 Panorama Seasoned 吃牛腩），今年（2026）她的视角更加聚焦知乎直答与 AI 时代真人经验社区价值。

=== 多信源证据库 ===
{evidence_text}
"""
    return pool.generate_json("QUALITY", prompt, json_schema=DOSSIER_SCHEMA, temperature=0.15)


def verify_dossier_facts(
    pool: GeminiPool,
    guest: dict[str, Any],
    dossier: dict[str, Any],
    evidence_text: str,
) -> dict[str, Any]:
    """Run dedicated anti-hallucination verification gate with GEMINI_MULTIMODAL_MODEL."""
    name = guest["name"]
    print(f"  [{name}] Running fact-check gate with {pool.model_for('MULTIMODAL')}...")

    prompt = f"""当前日期：2026年12月。
你是一名极其挑剔的事实核查编辑（Fact-Checker）。
请逐条核查下方为嘉宾 **【{name}】** 生成的深度档案（JSON），对照**原始多信源证据**，检查是否存在以下任何错误：
1. 姓名、人称代词（他/她）是否准确无误；
2. 职业头衔、履历时间线、过往供职机构是否有张冠李戴或过度推断；
3. 引用的**文章篇名、书名、译作名、播客单集名、项目名称、届数、订阅数、日期**是否在原始证据中有明确依据；
4. 是否把某位播客受访嘉宾的经历误当成了主播本人的经历；
5. 时间表述是否符合当前时间 **2026年12月**。

对每一条重要事实，给出 `verified`（证据充分）、`corrected`（需修正并在 `correction_note` 写出准确事实）或 `unverified_remove`（证据不足应删除）。

=== 待核查档案 ===
{json.dumps(dossier, ensure_ascii=False, indent=2)}

=== 原始多信源证据库（截取对照） ===
{evidence_text[:85000]}
"""
    fc_report = pool.generate_json("MULTIMODAL", prompt, json_schema=FACT_CHECK_SCHEMA, temperature=0.05)

    # Apply critical corrections back into dossier cleanly
    config_pronoun = guest.get("pronoun")
    if config_pronoun in {"他", "她"}:
        dossier["pronoun"] = config_pronoun
        fc_report["pronoun_verified"] = config_pronoun
    elif fc_report.get("pronoun_verified") in {"他", "她"}:
        dossier["pronoun"] = fc_report["pronoun_verified"]

    # Multimodal acoustic ground-truth check when config pronoun is not already locked
    audio_dir = PODCAST_AUDIO_DIR / name
    if config_pronoun not in {"他", "她"} and audio_dir.exists() and guest.get("role_type") in {
        "podcaster_author_product",
        "independent_media_journalist",
        "media_founder_storyteller",
        "tech_journalist_deep_interviewer",
    }:
        audio_files = sorted(
            [p for p in audio_dir.iterdir() if p.suffix.lower() in {".mp3", ".m4a", ".wav"}]
        )
        if audio_files:
            try:
                voice_check = pool.verify_speaker_gender_from_audio(audio_files[0], name)
                if voice_check.get("speaker_introduced") and voice_check.get("pronoun") in {"他", "她"}:
                    verified_p = voice_check["pronoun"]
                    if dossier.get("pronoun") != verified_p:
                        fc_report.setdefault("corrections_to_apply", []).append(
                            f"将人称代词由 {dossier.get('pronoun')} 修正为 {verified_p}（音频多模态核查：{voice_check.get('evidence_note', '')}）"
                        )
                    dossier["pronoun"] = verified_p
                    fc_report["pronoun_verified"] = verified_p
                    fc_report.setdefault("claims_checked", []).append(
                        {
                            "claim": f"{name} 的真实声音性别/人称代词为 {verified_p}",
                            "status": "verified",
                            "source_url_or_file": str(audio_files[0].name),
                            "correction_note": voice_check.get("evidence_note", ""),
                        }
                    )
            except Exception as exc:
                logger.warning("Audio gender verification failed for %s: %s", name, exc)

    if fc_report.get("corrected_role_summary"):
        dossier["role_summary"] = fc_report["corrected_role_summary"]

    removed_or_corrected = [
        c for c in fc_report.get("claims_checked", []) if c.get("status") != "verified"
    ]
    if removed_or_corrected:
        dossier.setdefault("fact_check_notes", []).extend(
            [f"[{c['status']}] {c['claim']} -> {c['correction_note']}" for c in removed_or_corrected]
        )

    return fc_report


def run_analysis(guests_filter: set[str] | None = None, force: bool = False) -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    host_meta = cfg["panel_metadata"]["host"]
    pool = GeminiPool()

    dossiers_path = RESEARCH_DIR / "guest_dossiers.json"
    fc_path = RESEARCH_DIR / "fact_check_report.json"
    md_path = RESEARCH_DIR / "guest_dossiers.md"

    existing_dossiers: dict[str, Any] = (
        json.loads(dossiers_path.read_text(encoding="utf-8"))
        if dossiers_path.exists() and not (force and not guests_filter)
        else {}
    )
    existing_fc: dict[str, Any] = (
        json.loads(fc_path.read_text(encoding="utf-8"))
        if fc_path.exists() and not (force and not guests_filter)
        else {}
    )

    save_lock = threading.Lock()
    guests_to_run = [
        g
        for g in cfg["guests"]
        if (not guests_filter or g["name"] in guests_filter)
        and not (g["name"] in existing_dossiers and g["name"] in existing_fc and not force)
    ]

    for g in cfg["guests"]:
        if (not guests_filter or g["name"] in guests_filter) and g not in guests_to_run:
            print(f"\n=== [{g['name']}] Cached dossier & fact-check found; skipping ===")

    def _process_one(guest: dict[str, Any]) -> None:
        name = guest["name"]
        print(f"\n=== Analyzing & Fact-Checking {name} ===")
        evidence = gather_guest_evidence(pool, guest)
        dossier = synthesize_guest_dossier(pool, guest, host_meta, evidence)
        fc_report = verify_dossier_facts(pool, guest, dossier, evidence)

        if fc_report.get("corrections_to_apply"):
            print(f"  [{name}] Applying {len(fc_report['corrections_to_apply'])} fact-check correction(s)...")
            fix_prompt = f"""请根据事实核查意见，严格修订下面关于【{name}】的 JSON 档案：
删除所有标记为 `unverified_remove` 的内容，将 `corrected` 的条目更新为准确事实，其余已验证的细节全部保留。

核查报告：
{json.dumps(fc_report, ensure_ascii=False, indent=2)}

原档案：
{json.dumps(dossier, ensure_ascii=False, indent=2)}
"""
            dossier = pool.generate_json("QUALITY", fix_prompt, json_schema=DOSSIER_SCHEMA, temperature=0.05)

        with save_lock:
            existing_dossiers[name] = dossier
            existing_fc[name] = fc_report
            dossiers_path.write_text(json.dumps(existing_dossiers, ensure_ascii=False, indent=2), encoding="utf-8")
            fc_path.write_text(json.dumps(existing_fc, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  [{name}] Persisted verified dossier & fact-check report.")

    if guests_to_run:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(_process_one, g) for g in guests_to_run]
            for fut in as_completed(futures):
                fut.result()

    dossiers_path.write_text(json.dumps(existing_dossiers, ensure_ascii=False, indent=2), encoding="utf-8")
    fc_path.write_text(json.dumps(existing_fc, ensure_ascii=False, indent=2), encoding="utf-8")

    # Render readable Markdown dossier summary
    with md_path.open("w", encoding="utf-8") as f:
        f.write("# Round 2 嘉宾深度研究档案与事实核查报告（2026年12月）\n\n")
        for guest in cfg["guests"]:
            name = guest["name"]
            if name not in existing_dossiers:
                continue
            d = existing_dossiers[name]
            fc = existing_fc.get(name, {})
            f.write(f"## {name} ({d.get('english_name', '')}) [{d.get('pronoun', '')}]\n\n")
            f.write(f"**核查后定位**：{d.get('role_summary', '')}\n\n")
            f.write(f"**事实核查置信度**：{fc.get('overall_confidence', 'N/A')}（核查条目：{len(fc.get('claims_checked', []))}）\n\n")

            f.write("### 职业与项目轨迹（含简介外细节）\n\n")
            for item in d.get("verified_timeline", []):
                f.write(
                    f"- **{item['period']} | {item['organization_or_project']}（{item['role']}）**："
                    f"{item['insider_detail']} （来源：{item['source_ref']}）\n"
                )
            f.write("\n### 代表作品、单集与资助案例\n\n")
            for w in d.get("signature_works", []):
                raw_t = w["title"].strip()
                fmt_t = raw_t if ("《" in raw_t or raw_t.startswith("Vol.")) else f"《{raw_t}》"
                f.write(f"- **{fmt_t}**（{w['medium']} / {w['date_or_edition']}）：{w['concrete_details_and_scenes']}\n")
                for q in w.get("memorable_quotes", []):
                    f.write(f"  - 原话/细节：「{q}」\n")
                f.write(f"  - 来源：{w['source_url']}\n")
            f.write(f"\n### 核心理念与创作张力\n\n{d.get('core_philosophy_and_style', '')}\n\n")
            f.write(f"### AI 与内容生态立场（2025-2026）\n\n{d.get('ai_and_content_stance', '')}\n\n")
            f.write(f"### 表达风格\n\n{d.get('expression_style', '')}\n\n")
            f.write("### 主持人（Fred）共鸣切入点\n\n")
            for hook in d.get("host_connection_hooks", []):
                f.write(f"- {hook}\n")
            if d.get("uncertainty_or_gaps"):
                f.write("\n### 待核实或信息空白\n\n")
                for gap in d["uncertainty_or_gaps"]:
                    f.write(f"- {gap}\n")
            f.write("\n---\n\n")

    print(f"\n✅ Saved dossiers -> {dossiers_path}")
    print(f"✅ Saved fact-check report -> {fc_path}")
    print(f"✅ Saved Markdown summary -> {md_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guests", help="Comma-separated guest names")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    guests_filter = {g.strip() for g in args.guests.split(",") if g.strip()} if args.guests else None
    run_analysis(guests_filter=guests_filter, force=args.force)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
