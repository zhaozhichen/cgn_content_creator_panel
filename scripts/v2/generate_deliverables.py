#!/usr/bin/env python3
"""Generate Fred Zhao's Round 2 host introductions, interview outline, and research summaries."""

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
OUTPUTS_DIR = REPO_ROOT / "outputs"
ROUND1_TEMPLATE_PATH = REPO_ROOT / "archive" / "round1_2025" / "outputs" / "interview_outline.md"

HOST_INTRO_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "guest_name": {"type": "STRING"},
        "host_intro_script": {"type": "STRING"},
        "main_question": {"type": "STRING"},
        "backup_question": {"type": "STRING"},
        "homework_checklist": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "item_title": {"type": "STRING"},
                    "item_type": {"type": "STRING"},
                    "why_listen_or_read": {"type": "STRING"},
                    "url": {"type": "STRING"},
                },
                "required": ["item_title", "item_type", "why_listen_or_read", "url"],
            },
        },
        "selina_note": {"type": "STRING"},
    },
    "required": [
        "guest_name",
        "host_intro_script",
        "main_question",
        "backup_question",
        "homework_checklist",
        "selina_note",
    ],
}

OPENING_OUTLINE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "opening_monologue": {"type": "STRING"},
        "google_icebreaker": {"type": "STRING"},
        "agentic_ai_closing": {"type": "STRING"},
    },
    "required": ["opening_monologue", "google_icebreaker", "agentic_ai_closing"],
}

HOST_STYLE_SYSTEM = """你是 CGN Content Creator Panel 主持人赵智沉（Fred Zhao，Google NYC AIR 团队软件工程师，播客《选修课》主播）的个人写作搭档。
你的任务是严格仿照他在第一届 Panel（2025年）亲手撰写的口播稿风格，写出自然、真诚、有知识分子好奇心、有真实生活温度与技术人视角的主持人介绍词与提问。

**绝对红线（违反即重写）**：
1. **严禁场面话和 AI 腔**：绝不使用“深耕多年”“硕果累累”“赋能”“行业标杆”“破圈”“令人动容的是”“值得一提的是”“总而言之”“让我们以热烈的掌声欢迎”“不仅是…更是…”等公关/八股文句式。
2. **用“我”说话，直白、松弛、有细节**：像一个真的听过对方播客、翻过对方长文和译作、并且自己在 Google 做 AI 的朋友在台上聊天。可以说“我准备这个访谈时才发现……”“最打动我的一个细节是……”。
3. **细节必须百分之百真实且来自档案**：每一个文章篇名、播客单集名、书名、译作名、项目届数、年份、数据，必须严格对应提供的研究档案与事实核查报告。当前时间是 **2026年12月**。
4. **介绍后自然落到问题**：像第一届那样，介绍词最后几句话自然把逻辑推向一个有锐度、也有全桌讨论空间的定向问题。
5. **人称代词零差错**：严格遵守核查确认的“他/她”。"""


def _load_round1_template() -> str:
    if ROUND1_TEMPLATE_PATH.exists():
        return ROUND1_TEMPLATE_PATH.read_text(encoding="utf-8")
    return ""


def generate_guest_intro_and_questions(
    pool: GeminiPool,
    guest_cfg: dict[str, Any],
    dossier: dict[str, Any],
    fact_check: dict[str, Any],
    template_text: str,
) -> dict[str, Any]:
    """Generate a tailored host intro + main/backup questions + homework card for one guest."""
    name = guest_cfg["name"]
    print(f"  [{name}] Drafting host introduction with {pool.model_for('QUALITY')}...")

    special_guidance = ""
    if name == "张晶":
        special_guidance = (
            "特别注意：张晶（Selina）是主持人赵智沉 2017 年在纽约结识的老朋友，也是上一届（2025年12月）已经参加过第一届 Panel 的返场嘉宾。"
            "在模板里你可以看到去年 Fred 已经提过 2017 年去 Panorama Seasoned 吃牛腩以及她 2016 年联合创办《声东击西》的往事。"
            "今年（2026年12月）的介绍请写得有“老友再次在纽约同台”的新鲜感与延续性——简要带过这段老友渊源（也照顾今年没听过去年场的新同事），"
            "把重头戏放在 2025-2026 年的新进展与新观察（如“知乎直答”、AI 搜索/算法时代对“真人经验”社区的新冲击、以及她在《声东击西》近期关于算法与个体生存的讨论），"
            "并在 `selina_note` 字段简要说明“如果现场大多是新观众 vs 去年来过的老观众，开场一两句可以怎么微调”。"
        )

    prompt = f"""当前时间：2026年12月。

请参考主持人赵智沉第一届（2025年）亲手撰写的开场与定向问题文本风格：
=== 参考模板（第一届主持人原稿）===
{template_text}
=== 参考模板结束 ===

现在请为第二届嘉宾 **【{name}】** 撰写主持人专属介绍稿与提问。

=== 主办方简介（这是观众已知的表面信息，不要简单复述，要在介绍中给出“做了充分功课”的纵深细节）===
{guest_cfg['organizer_bio']}

=== 已验证多信源研究档案 ===
{json.dumps(dossier, ensure_ascii=False, indent=2)}

=== 事实核查报告（凡标注 unverified_remove 的绝不要引用）===
{json.dumps(fact_check, ensure_ascii=False, indent=2)}

{special_guidance}

**交付字段要求**：
1. `host_intro_script`（320–450 字）：
   - 第一人称口播稿，能直接念出来。
   - 开头自然引出这位嘉宾（如姓名、身份反差或一段官网简介里没写的职业源流）。
   - 核心部分给出 **1-2 个极其具体的作品/单集/文章/书籍/资助案例细节**（如具体单集标题、书里/文章里的某个真实场景或原话），并写出**主持人的真实个人感受或作为 AI 从业者的思考触发**。
   - 不要把“问题”直接混在 intro 正文最后当问答环节抢戏，或者在结尾自然留一个引子顺接到 `main_question`。
2. `main_question`：1-2 句犀利、有画面感、且能让同场其他 5 位嘉宾也接得上话的定制主问题。
3. `backup_question`：1 个同样有细节支撑的备选问题（偏 AI / 行业实践角度）。
4. `homework_checklist`：列出本段介绍里引用的 2–3 个具体播客单集、文章、书籍或网页项目，写清 `item_title`、`item_type`、`why_listen_or_read`（主持人上台前花 15 分钟快速补听/速览哪一段），以及**真实可点击的 `url`**（严禁编造 URL，必须来自研究档案或官网）。
5. `selina_note`：非张晶嘉宾可填简短的现场衔接提示（1-2句话）。
"""
    return pool.generate_json(
        "QUALITY",
        prompt,
        json_schema=HOST_INTRO_SCHEMA,
        system_instruction=HOST_STYLE_SYSTEM,
        temperature=0.35,
    )


def generate_opening_and_closings(
    pool: GeminiPool,
    cfg: dict[str, Any],
    dossiers: dict[str, Any],
    template_text: str,
) -> dict[str, Any]:
    """Generate Round 2 opening monologue and general Google/Agentic AI questions."""
    guest_summaries = "\n".join(
        f"- {g['name']}：{dossiers[g['name']].get('role_summary', g['organizer_bio'])}"
        for g in cfg["guests"]
        if g["name"] in dossiers
    )
    prompt = f"""当前时间：2026年12月。
请严格参考第一届（2025年）主持稿的风格与人设，为第二届 CGN Content Creator Panel 撰写开场介绍（`opening_monologue`）、Google 破冰问题（`google_icebreaker`）和结尾通用 AI 问题（`agentic_ai_closing`）。

=== 第一届参考模板 ===
{template_text}

=== 本届 6 位嘉宾核查后画像 ===
{guest_summaries}

要求：
1. `opening_monologue`：延续赵智沉的口吻（自我介绍 AIR 团队、向现场听众摸底互动、自然带出《选修课》、解释今年阵容不仅有头部商业科技播客，还有独立媒体、非虚构/文化公益基金会、内容叙事公司和社区平台；解释今年如何用更彻底的 Multi-Source Agentic Research 工作流——不仅听播客，也搜官网、翻文章、核查事实——来准备嘉宾，最后说明规则与免责声明）。
2. `google_icebreaker`：适合 6 位不同背景创作者破冰的 Google 相关问题（1-2句）。
3. `agentic_ai_closing`：贴合 2026 年年底语境的 Agentic AI / 多智能体协作与内容生态通用讨论题（延续他个人用 Agent 做研究和日常工作的视角）。
"""
    return pool.generate_json(
        "QUALITY",
        prompt,
        json_schema=OPENING_OUTLINE_SCHEMA,
        system_instruction=HOST_STYLE_SYSTEM,
        temperature=0.35,
    )


def run_generation(guests_filter: set[str] | None = None) -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    dossiers = json.loads((RESEARCH_DIR / "guest_dossiers.json").read_text(encoding="utf-8"))
    fact_checks = json.loads((RESEARCH_DIR / "fact_check_report.json").read_text(encoding="utf-8"))
    template_text = _load_round1_template()

    pool = GeminiPool()
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

    intro_cache_path = RESEARCH_DIR / "generated_intros.json"
    intro_results: dict[str, Any] = (
        json.loads(intro_cache_path.read_text(encoding="utf-8")) if intro_cache_path.exists() else {}
    )

    intro_lock = threading.Lock()
    guests_to_gen = [
        g for g in cfg["guests"] if not guests_filter or g["name"] in guests_filter
    ]
    for g in guests_to_gen:
        if g["name"] not in dossiers:
            raise KeyError(f"Dossier missing for {g['name']}; run analyze_and_verify.py first")

    def _gen_one(guest: dict[str, Any]) -> None:
        name = guest["name"]
        res = generate_guest_intro_and_questions(
            pool,
            guest,
            dossiers[name],
            fact_checks.get(name, {}),
            template_text,
        )
        with intro_lock:
            intro_results[name] = res
            intro_cache_path.write_text(json.dumps(intro_results, ensure_ascii=False, indent=2), encoding="utf-8")

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [executor.submit(_gen_one, g) for g in guests_to_gen]
        for fut in as_completed(futures):
            fut.result()

    opening_data = generate_opening_and_closings(pool, cfg, dossiers, template_text)

    # 1. Primary Deliverable: outputs/host_introductions_round2.md
    intros_md = OUTPUTS_DIR / "host_introductions_round2.md"
    with intros_md.open("w", encoding="utf-8") as f:
        f.write("# 第二届 CGN Content Creator Panel 主持人嘉宾介绍稿与功课核查卡（2026年12月）\n\n")
        f.write("> **风格定位**：第一人称口播定稿，零场面话，锚定一手作品细节与真实阅读/收听体感。\n\n")
        f.write("---\n\n")
        for idx, guest in enumerate(cfg["guests"], 1):
            name = guest["name"]
            item = intro_results.get(name)
            if not item:
                continue
            d = dossiers[name]
            f.write(f"## {idx}. {name}（{d.get('role_summary', '')}）\n\n")
            f.write("### 主持人介绍词（口播版）\n\n")
            f.write(item["host_intro_script"].strip() + "\n\n")
            f.write("### 顺势抛出的定制问题\n\n")
            f.write(f"- **主问题**：{item['main_question'].strip()}\n")
            f.write(f"- **备选问题**：{item['backup_question'].strip()}\n\n")
            if item.get("selina_note"):
                f.write(f"> **现场衔接提示**：{item['selina_note'].strip()}\n\n")
            f.write("### 功课核查卡（上台前速览/补听清单）\n\n")
            for hw in item.get("homework_checklist", []):
                url = hw.get("url", "")
                title_md = f"[{hw['item_title']}]({url})" if url.startswith("http") else f"《{hw['item_title']}》"
                f.write(f"- **{title_md}**（{hw['item_type']}）：{hw['why_listen_or_read']}\n")
            f.write("\n---\n\n")

    # 2. Full Panel Outline: outputs/interview_outline.md
    outline_md = OUTPUTS_DIR / "interview_outline.md"
    with outline_md.open("w", encoding="utf-8") as f:
        f.write("# 第二届 CGN Content Creator Panel 访谈大纲（2026年12月）\n\n")
        f.write("## 时间分配\n\n")
        f.write("1. **开场介绍**（10分钟）：主题引入、听众摸底与 6 位嘉宾介绍\n")
        f.write("2. **破冰问题：关于 Google**（10分钟）\n")
        f.write("3. **定向问题环节**（45分钟，约 7 分钟/人，欢迎全桌随时补充）\n")
        f.write("4. **通用讨论：AI 与内容创作新范式**（10分钟）\n")
        f.write("5. **观众提问 Q&A**（15分钟）\n\n")
        f.write("## 开场介绍\n\n")
        f.write(opening_data["opening_monologue"].strip() + "\n\n")
        f.write("## 通用问题：关于 Google\n\n")
        f.write(f"**问题**：{opening_data['google_icebreaker'].strip()}\n\n")
        for guest in cfg["guests"]:
            name = guest["name"]
            if name in dossiers:
                f.write(f"* **{name}**——{dossiers[name].get('role_summary', '')}\n")
        f.write("\n## 定向介绍与问题\n\n")
        for guest in cfg["guests"]:
            name = guest["name"]
            item = intro_results.get(name)
            if not item:
                continue
            f.write(f"### {name}\n\n")
            f.write(item["host_intro_script"].strip() + "\n\n")
            f.write(f"**主问题**：{item['main_question'].strip()}\n\n")
            f.write(f"**备选问题**：{item['backup_question'].strip()}\n\n")
        f.write("## 通用问题：关于 Agentic AI\n\n")
        f.write(opening_data["agentic_ai_closing"].strip() + "\n\n")
        f.write("## QA\n")

    # 3. Research Notes & Guest Profiles
    notes_md = OUTPUTS_DIR / "research_notes.md"
    src_dossier_md = RESEARCH_DIR / "guest_dossiers.md"
    if src_dossier_md.exists():
        notes_md.write_text(src_dossier_md.read_text(encoding="utf-8"), encoding="utf-8")

    profiles_zh = OUTPUTS_DIR / "guest_profiles_zh.md"
    profiles_json = OUTPUTS_DIR / "guest_profiles.json"
    profiles_payload: list[dict[str, Any]] = []
    with profiles_zh.open("w", encoding="utf-8") as f:
        f.write("# 第二届 Panel 嘉宾简介卡片（2026年12月）\n\n")
        for guest in cfg["guests"]:
            name = guest["name"]
            d = dossiers.get(name, {})
            f.write(f"## {name} ({d.get('english_name', '')})\n\n")
            f.write(f"**定位**: {d.get('role_summary', '')}\n\n")
            f.write("**核心亮点与代表作品**:\n\n")
            for w in d.get("signature_works", [])[:5]:
                raw_t = w["title"].strip()
                fmt_t = raw_t if ("《" in raw_t or raw_t.startswith("Vol.")) else f"《{raw_t}》"
                f.write(f"- {fmt_t}（{w['date_or_edition']}）：{w['concrete_details_and_scenes']}\n")
            f.write("\n---\n\n")
            profiles_payload.append(
                {
                    "name": name,
                    "english_name": d.get("english_name", ""),
                    "pronoun": d.get("pronoun", ""),
                    "role_summary": d.get("role_summary", ""),
                    "signature_works": d.get("signature_works", [])[:5],
                    "ai_and_content_stance": d.get("ai_and_content_stance", ""),
                }
            )
    profiles_json.write_text(json.dumps(profiles_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n✅ Generated primary deliverable -> {intros_md}")
    print(f"✅ Generated panel outline -> {outline_md}")
    print(f"✅ Updated research notes & profiles -> {notes_md}, {profiles_zh}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guests", help="Comma-separated guest names")
    args = parser.parse_args()
    guests_filter = {g.strip() for g in args.guests.split(",") if g.strip()} if args.guests else None
    run_generation(guests_filter=guests_filter)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
