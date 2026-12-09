# CGN Content Creator Panel

Research, fact-verification, and host script preparation materials for the **Chinese Google Network (CGN) Content Creator Panel** at Google NYC.

## Overview

The repository supports two rounds of panel preparation:
- **Round 2 (December 2026) — `scripts/v2/`**: Upgraded multi-source research and verification pipeline designed for a diverse panel spanning podcast hosts, independent investigative media, cultural philanthropy/translation, content/brand storytelling, and knowledge platforms.
- **Round 1 (2025) — `archive/round1_2025/`**: Preserved outputs and research notes from the inaugural panel (including [archive/round1_2025/outputs/interview_outline.md](archive/round1_2025/outputs/interview_outline.md), used as the host's first-person style template).

## Round 2 Panel Guests (Dec 2026)

1. **刘飞 (Liu Fei)** — 商业与科技内容创作者，播客《半拿铁 | 商业沉浮录》《三五环》主播，微信公众号《刘言飞语》主理人，著有《从点子到产品》《产品思维》《内容即品牌》；前锤子科技产品经理、嘟嘟美甲联合创始人、滴滴出行及阿里巴巴高级产品专家。
2. **刘旌 (Liu Jing)** — 独立媒体与视频播客项目《elsewhere 别处发生》（`elsewhere.news`）创始人兼主理人；前 36 氪投资报道总监、《暗涌 WAVES》创刊主编，曾任《东方早报》《澎湃新闻》法治调查记者。
3. **许楠 (Xu Nan)** — 北京单向街公益基金会（`owsfoundation.com`）创办人兼创会理事长、单向空间联合创办人，图书译者（克里斯·阿纳德《美国底层》、叔本华《叔本华的辩论艺术》）；联合发起“水手计划”（五届）、“雅努斯翻译资助计划”、“史迁历史写作资助计划”、中文播客大会与“声呐计划”，基金会出品《历史学人》《黄昏时起飞》。
4. **张伟 (Zhang Wei)** — 新世相创始人兼 CEO，《新世相》视频播客主播；曾任《中国青年报·冰点周刊》记者/编辑、《博客天下》执行主编、《智族 GQ》副主编兼主笔；2015 年创立新世相，策划《逃离北上广》《丢书大作战》及“新世相 AI”创意厂牌。
5. **张晶 (Selina Zhang)** — 知乎副总裁兼首席市场官（CMO），《声东击西》联合创始人；曾任《经济观察报》《彭博商业周刊》记者、《第一财经周刊》驻纽约代表；译有保罗·法默《修复世界》。
6. **张小珺 (Jun Zhang)** — 资深商业与科技记者，音视频播客《张小珺Jùn｜商业访谈录》主播，“语言即世界”工作室创始人；曾任凤凰卫视驻外记者、《财经》杂志记者、腾讯新闻《潜望》高级科技编辑/主笔，三届亚洲卓越新闻奖（SOPA）得主。

## V2 Multi-Source Pipeline Architecture

Because several Round 2 guests are primarily writers, editors, translators, charity leaders, or platform executives rather than pure podcasters, `scripts/v2/` expands far beyond podcast-only audio analysis:

```text
scripts/
├── run_round2.py                  # End-to-end Round 2 orchestrator
└── v2/
    ├── gemini_client.py           # Central ai.env loader, dual-key quota pool, v1beta + Interactions API
    ├── collect_sources.py         # Parallel Google Search grounding + redirect resolution + GB18030-safe web crawler
    ├── collect_podcasts.py        # Xiaoyuzhou __NEXT_DATA__ scraper + guest-appearance finder + strategic ffmpeg chunk transcription
    ├── analyze_and_verify.py      # Full-corpus synthesis + anti-hallucination fact-check gate + multimodal pronoun verification
    └── generate_deliverables.py   # Generates host introductions, homework cards, panel outline & profiles
```

### Key Improvements Over Round 1
- **Centralized Model Roles (`~/ktizo/ktizo_io/config/ai.env`)**: Uses `GEMINI_TEXT_MODEL` (`gemini-3.5-flash-lite`), `GEMINI_MULTIMODAL_MODEL` (`gemini-3.8-flash`), `GEMINI_QUALITY_MODEL` (`gemini-3.1-pro-preview`), and `GEMINI_TRANSCRIPTION_MODEL` (`gemini-3.5-transcribe`) with zero silent model fallbacks and round-robin dual API key rotation.
- **Broad Primary-Source Acquisition**: Crawls guest-owned sites (`elsewhere.news`, `owsfoundation.com`), news archives (`zqb.cyol.com`, `thepaper.cn`, `36kr.com`, `eeo.com.cn`), book pages (`book.douban.com`), and external podcast guest appearances alongside owned podcasts.
- **Surgical Long-Audio Transcription**: Uses `ffprobe`/`ffmpeg` to capture opening 25 minutes + closing 15 minutes of long-form episodes (>45m) and transcribes via `/v1beta/interactions` (`gemini-3.5-transcribe`) with speaker diarization.
- **Anti-Hallucination & Multimodal Fact-Check Gate**: Cross-checks titles, dates (anchored to December 2026), speaker attributions, and pronouns (including direct inspection of podcast episode covers and opening voice audio) before rendering outputs.

## Key Deliverables (`outputs/`)

- **`outputs/host_introductions_round2.md`** — Primary host script: 6 zero-cliché, first-person panel introductions matching the host's authentic voice, tailored main & backup questions, and clickable "homework check" reading/listening cards.
- **`outputs/interview_outline.md`** — Complete Round 2 panel outline (`时间分配`, `开场介绍`, `关于 Google` icebreaker, `定向介绍与问题`, `Agentic AI` closing, `QA`).
- **`outputs/research_notes.md`** — Comprehensive fact-checked multi-source research dossiers (`research/round2_2026/guest_dossiers.md`).
- **`outputs/guest_profiles_zh.md` & `outputs/guest_profiles.json`** — Concise guest profile cards and structured metadata.

## Setup & Usage

1. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
   Requires `ffmpeg` and `ffprobe` on `PATH` for audio chunking.

2. **Configure `.env`** (gitignored; copy from `.env.example` and never commit keys):
   ```ini
   KTIZO_AI_ENV=/home/tensor/ktizo/ktizo_io/config/ai.env
   GEMINI_API_KEYS=your-key-1,your-key-2
   GEMINI_API_KEY=your-key-1
   ```

3. **Run the Round 2 pipeline**:
   ```bash
   PYTHONPATH=scripts python3 scripts/run_round2.py
   # Or run individual stages:
   PYTHONPATH=scripts python3 -m v2.collect_sources
   PYTHONPATH=scripts python3 -m v2.collect_podcasts --max-episodes 12 --max-transcribe 1
   PYTHONPATH=scripts python3 -m v2.analyze_and_verify
   PYTHONPATH=scripts python3 -m v2.generate_deliverables
   ```
