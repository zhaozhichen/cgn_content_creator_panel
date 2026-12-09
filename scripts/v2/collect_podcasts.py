#!/usr/bin/env python3
"""Xiaoyuzhou metadata/shownotes scraper, guest-appearance finder, and surgical audio transcriber."""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from v2.gemini_client import GeminiPool, REPO_ROOT

logger = logging.getLogger(__name__)

CONFIG_PATH = REPO_ROOT / "configs" / "round2_guests.json"
RESEARCH_DIR = REPO_ROOT / "research" / "round2_2026"
PODCAST_AUDIO_DIR = REPO_ROOT / "podcasts" / "round2_2026"
TRANSCRIPTIONS_DIR = REPO_ROOT / "transcriptions" / "round2_2026"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.xiaoyuzhoufm.com/",
}


def _html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "lxml")
    lines = [line.strip() for line in soup.get_text("\n").splitlines()]
    return "\n".join(line for line in lines if line)


def _slugify(value: str, max_len: int = 45) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", value).strip("_")
    return cleaned[:max_len] or "episode"


def _extract_next_data(html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return {}
    try:
        return json.loads(tag.string).get("props", {}).get("pageProps", {})
    except json.JSONDecodeError:
        return {}


def _format_episode(ep: dict[str, Any], source_label: str) -> dict[str, Any]:
    enclosure = ep.get("enclosure") or {}
    shownotes_html = ep.get("shownotes") or ep.get("description") or ""
    pod_info = ep.get("podcast") or {}
    return {
        "eid": ep.get("eid") or ep.get("id"),
        "pid": ep.get("pid") or pod_info.get("pid"),
        "podcast_title": pod_info.get("title") or source_label,
        "title": ep.get("title") or "",
        "pubDate": ep.get("pubDate") or "",
        "duration": ep.get("duration") or 0,
        "playCount": ep.get("playCount"),
        "commentCount": ep.get("commentCount"),
        "shownotes_text": _html_to_text(shownotes_html),
        "audio_url": enclosure.get("url") or "",
        "url": f"https://www.xiaoyuzhoufm.com/episode/{ep.get('eid') or ep.get('id')}",
        "has_xiaoyuzhou_transcript": bool(ep.get("transcript")),
    }


def fetch_podcast_data(client: httpx.Client, pid: str, max_episodes: int = 12) -> dict[str, Any] | None:
    """Fetch podcast metadata and latest episodes from Xiaoyuzhou __NEXT_DATA__."""
    url = f"https://www.xiaoyuzhoufm.com/podcast/{pid}"
    try:
        resp = client.get(url, headers=HEADERS, follow_redirects=True, timeout=20.0)
        if resp.status_code >= 400:
            logger.warning("HTTP %s fetching podcast %s", resp.status_code, pid)
            return None
        pp = _extract_next_data(resp.text)
        pod = pp.get("podcast")
        if not pod:
            logger.warning("No podcast payload in __NEXT_DATA__ for %s", pid)
            return None
        episodes = [
            _format_episode(ep, pod.get("title") or "")
            for ep in (pod.get("episodes") or [])[:max_episodes]
        ]
        return {
            "pid": pod.get("pid") or pid,
            "title": pod.get("title") or "",
            "subscriptionCount": pod.get("subscriptionCount"),
            "description": _html_to_text(pod.get("description") or ""),
            "url": url,
            "episodes": episodes,
        }
    except Exception as exc:
        logger.warning("Failed fetching podcast %s: %s", pid, exc)
        return None


def fetch_episode_data(client: httpx.Client, eid: str) -> dict[str, Any] | None:
    """Fetch a single Xiaoyuzhou episode metadata and audio URL."""
    url = f"https://www.xiaoyuzhoufm.com/episode/{eid}"
    try:
        resp = client.get(url, headers=HEADERS, follow_redirects=True, timeout=20.0)
        if resp.status_code >= 400:
            return None
        pp = _extract_next_data(resp.text)
        ep = pp.get("episode")
        if not ep:
            return None
        return _format_episode(ep, (ep.get("podcast") or {}).get("title") or "")
    except Exception as exc:
        logger.warning("Failed fetching episode %s: %s", eid, exc)
        return None


def _discover_episode_ids_from_search(guest_name: str) -> list[str]:
    """Extract Xiaoyuzhou episode IDs from saved web search JSON files."""
    ws_dir = RESEARCH_DIR / "web_search" / guest_name
    eids: list[str] = []
    if not ws_dir.exists():
        return eids
    pattern = re.compile(r"xiaoyuzhoufm\.com/episode/([a-f0-9]{24})")
    for q_file in sorted(ws_dir.glob("query_*.json")):
        content = q_file.read_text(encoding="utf-8")
        for eid in pattern.findall(content):
            if eid not in eids:
                eids.append(eid)
    return eids


def collect_guest_podcasts_metadata(
    guest: dict[str, Any],
    max_episodes: int = 12,
    force: bool = False,
) -> dict[str, Any]:
    """Collect owned/related podcast metadata and external guest-appearance episodes."""
    name = guest["name"]
    out_dir = RESEARCH_DIR / "podcasts" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "podcast_metadata.json"
    md_path = out_dir / "shownotes_digest.md"

    if json_path.exists() and not force:
        return json.loads(json_path.read_text(encoding="utf-8"))

    owned_podcasts: list[dict[str, Any]] = []
    known_eids: set[str] = set()

    with httpx.Client() as client:
        for pod_cfg in guest.get("podcasts", []):
            pdata = fetch_podcast_data(client, pod_cfg["id"], max_episodes=max_episodes)
            if pdata:
                pdata["relationship"] = pod_cfg.get("relationship", "unknown")
                owned_podcasts.append(pdata)
                for ep in pdata["episodes"]:
                    if ep.get("eid"):
                        known_eids.add(ep["eid"])
                print(
                    f"  [{name}] Podcast '{pdata['title']}' subs={pdata.get('subscriptionCount')} eps={len(pdata['episodes'])}"
                )

        # Fetch external/discovered episode URLs (e.g., where guest was interviewed)
        discovered_eids = _discover_episode_ids_from_search(name)
        external_episodes: list[dict[str, Any]] = []
        for eid in discovered_eids:
            if eid in known_eids:
                continue
            ep_data = fetch_episode_data(client, eid)
            if not ep_data:
                continue
            haystack = f"{ep_data['title']}\n{ep_data['shownotes_text']}\n{ep_data['podcast_title']}"
            if name in haystack or (guest.get("english_name") and guest["english_name"].lower() in haystack.lower()):
                external_episodes.append(ep_data)
                known_eids.add(eid)
            if len(external_episodes) >= 8:
                break

    payload = {
        "guest": name,
        "owned_or_affiliated_podcasts": owned_podcasts,
        "external_or_discovered_episodes": external_episodes,
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    with md_path.open("w", encoding="utf-8") as f:
        f.write(f"# {name} - 播客节目与 Shownotes 摘要\n\n")
        for pod in owned_podcasts:
            f.write(
                f"## {pod['title']}（订阅：{pod.get('subscriptionCount')} | 关系：{pod['relationship']}）\n\n"
            )
            f.write(f"{pod['description'][:600]}\n\n")
            for idx, ep in enumerate(pod["episodes"], 1):
                mins = round((ep.get("duration") or 0) / 60)
                f.write(f"### {idx}. {ep['title']} ({ep['pubDate'][:10]}, {mins}分钟)\n")
                f.write(f"- URL: {ep['url']}\n\n")
                f.write(ep["shownotes_text"][:2500] + "\n\n")
        if external_episodes:
            f.write("## 外部/检索发现的单集（客座/专题）\n\n")
            for idx, ep in enumerate(external_episodes, 1):
                mins = round((ep.get("duration") or 0) / 60)
                f.write(
                    f"### {idx}. [{ep['podcast_title']}] {ep['title']} ({ep['pubDate'][:10]}, {mins}分钟)\n"
                )
                f.write(f"- URL: {ep['url']}\n\n")
                f.write(ep["shownotes_text"][:2500] + "\n\n")

    print(
        f"  [{name}] Saved {len(owned_podcasts)} podcasts + {len(external_episodes)} external episodes"
    )
    return payload


def _select_target_episodes(guest: dict[str, Any], meta: dict[str, Any], max_per_guest: int = 2) -> list[dict[str, Any]]:
    """Choose highest-signal episodes for surgical audio transcription."""
    name = guest["name"]
    candidates: list[dict[str, Any]] = []
    ext_eps = [ep for ep in meta.get("external_or_discovered_episodes", []) if ep.get("audio_url")]
    owned_pods = meta.get("owned_or_affiliated_podcasts", [])

    if guest["role_type"] in {"foundation_translator_cultural_advocate", "platform_exec_media_veteran"}:
        # Prioritize episodes where Xu Nan or Zhang Jing is explicitly named as interviewee/co-host
        for ep in ext_eps:
            if ep not in candidates:
                candidates.append(ep)
        for pod in owned_pods:
            for ep in pod.get("episodes", []):
                if name in f"{ep['title']}\n{ep['shownotes_text']}" and ep.get("audio_url"):
                    if ep not in candidates:
                        candidates.append(ep)
        # Fallback to latest foundation episode if Xu Nan still has < 1
        if not candidates and owned_pods:
            for ep in owned_pods[0].get("episodes", [])[:1]:
                if ep.get("audio_url"):
                    candidates.append(ep)
    elif guest["role_type"] == "media_founder_storyteller":
        # Prefer 张伟's own podcast episodes (new ones) + external interview
        for pod in owned_pods:
            for ep in pod.get("episodes", [])[:2]:
                if ep.get("audio_url"):
                    candidates.append(ep)
        for ep in ext_eps:
            if ep not in candidates:
                candidates.append(ep)
    else:
        # 刘飞 (prefer 1 三五环 + 1 半拿铁), 刘旌 (elsewhere), 张小珺 (商业访谈录)
        for pod in owned_pods:
            eps = [ep for ep in pod.get("episodes", []) if ep.get("audio_url")]
            if eps:
                # For 刘飞, prefer 三五环 first since it has more personal guest/host dialogue
                if pod["title"] == "三五环":
                    candidates.insert(0, eps[0])
                else:
                    candidates.append(eps[0])
        if len(candidates) < max_per_guest:
            for pod in owned_pods:
                for ep in pod.get("episodes", [])[1:]:
                    if ep.get("audio_url") and ep not in candidates:
                        candidates.append(ep)
                        if len(candidates) >= max_per_guest:
                            break
        if len(candidates) < max_per_guest:
            for ep in ext_eps:
                if ep not in candidates:
                    candidates.append(ep)

    return candidates[:max_per_guest]


def _probe_duration(audio_path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ],
        text=True,
    ).strip()
    return float(out)


def _split_strategic_chunks(audio_path: Path, work_dir: Path) -> list[tuple[str, Path]]:
    """Split audio into 10-min mono 16kHz MP3 chunks; cap long episodes to opening 25m + closing 15m."""
    duration = _probe_duration(audio_path)
    chunks: list[tuple[str, Path]] = []

    if duration <= 2700:  # <= 45 min: transcribe whole episode in 10-min chunks
        pattern = work_dir / "full-%03d.mp3"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(audio_path),
                "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-b:a", "64k",
                "-f", "segment", "-segment_time", "600", str(pattern),
            ],
            check=True,
        )
        for idx, p in enumerate(sorted(work_dir.glob("full-*.mp3"))):
            start_min = idx * 10
            chunks.append((f"full_{start_min}m-{start_min + 10}m", p))
    else:
        # Extract opening 25 minutes (0..1500s) -> 3 chunks (0-10, 10-20, 20-25)
        open_dir = work_dir / "open"
        open_dir.mkdir(exist_ok=True)
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", "0", "-t", "1500", "-i", str(audio_path),
                "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-b:a", "64k",
                "-f", "segment", "-segment_time", "600", str(open_dir / "open-%03d.mp3"),
            ],
            check=True,
        )
        for idx, p in enumerate(sorted(open_dir.glob("open-*.mp3"))):
            s_m = idx * 10
            e_m = min(25, s_m + 10)
            chunks.append((f"opening_{s_m}m-{e_m}m", p))

        # Extract closing 15 minutes (duration-900..duration) -> 2 chunks
        tail_start = max(1500, int(duration - 900))
        tail_dir = work_dir / "tail"
        tail_dir.mkdir(exist_ok=True)
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(tail_start), "-i", str(audio_path),
                "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-b:a", "64k",
                "-f", "segment", "-segment_time", "600", str(tail_dir / "tail-%03d.mp3"),
            ],
            check=True,
        )
        for idx, p in enumerate(sorted(tail_dir.glob("tail-*.mp3"))):
            s_m = round((tail_start + idx * 600) / 60)
            e_m = round(min(duration, tail_start + (idx + 1) * 600) / 60)
            chunks.append((f"closing_{s_m}m-{e_m}m", p))

    return chunks


def _label_speakers(
    pool: GeminiPool,
    guest_name: str,
    ep: dict[str, Any],
    raw_transcript: str,
) -> str:
    """Use GEMINI_TEXT_MODEL to map diarized speaker IDs (e.g. speaker_0) to real names."""
    sample = raw_transcript[:9000]
    prompt = f"""请根据播客节目信息，推断下面语音识别转录稿中的说话人编号（如 speaker_0、speaker_1 等）分别对应谁。

目标关注嘉宾：{guest_name}
播客名称：{ep.get('podcast_title')}
单集标题：{ep.get('title')}
Shownotes 摘要：
{ep.get('shownotes_text', '')[:1500]}

转录稿片段：
{sample}

请输出 JSON 对象，映射每个出现的 speaker 标签到真实姓名或角色（例如 {{"speaker_0": "{guest_name}", "speaker_1": "主持人或嘉宾姓名"}}）。如果只有一人或无法判断，保守标注为“说话人A”等。"""
    schema = {
        "type": "OBJECT",
        "properties": {
            "mapping": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "speaker_id": {"type": "STRING"},
                        "label": {"type": "STRING"},
                    },
                    "required": ["speaker_id", "label"],
                },
            }
        },
        "required": ["mapping"],
    }
    try:
        res = pool.generate_json("TEXT", prompt, json_schema=schema, temperature=0.1)
        mapping = {item["speaker_id"]: item["label"] for item in res.get("mapping", [])}
        labeled = raw_transcript
        for spk_id, label in mapping.items():
            labeled = re.sub(rf"^\[{re.escape(spk_id)}\]:", f"[{label}]:", labeled, flags=re.MULTILINE)
        return labeled
    except Exception as exc:
        logger.warning("Speaker labeling failed for %s: %s", ep.get("title"), exc)
        return raw_transcript


def transcribe_guest_episodes(
    pool: GeminiPool,
    guest: dict[str, Any],
    meta: dict[str, Any],
    max_per_guest: int = 2,
    force: bool = False,
) -> list[Path]:
    """Download and surgically transcribe selected high-signal episodes for a guest."""
    name = guest["name"]
    audio_dir = PODCAST_AUDIO_DIR / name
    trans_dir = TRANSCRIPTIONS_DIR / name
    audio_dir.mkdir(parents=True, exist_ok=True)
    trans_dir.mkdir(parents=True, exist_ok=True)

    targets = _select_target_episodes(guest, meta, max_per_guest=max_per_guest)
    if not targets:
        print(f"  [{name}] No target episodes with audio found; skipping transcription.")
        return []

    saved_paths: list[Path] = []
    for idx, ep in enumerate(targets, 1):
        eid = ep["eid"]
        slug = _slugify(ep["title"], 40)
        out_txt = trans_dir / f"{idx:02d}_{eid}_{slug}.txt"
        if out_txt.exists() and not force:
            print(f"  [{name}] Transcript exists, skipping: {out_txt.name}")
            saved_paths.append(out_txt)
            continue

        audio_url = ep["audio_url"]
        ext = ".m4a" if ".m4a" in audio_url.lower() else ".mp3"
        audio_file = audio_dir / f"{idx:02d}_{eid}_{slug}{ext}"

        if not audio_file.exists() or force:
            print(f"  [{name}] Downloading episode {idx}/{len(targets)}: {ep['title'][:50]}...")
            with httpx.Client(follow_redirects=True, timeout=180.0) as client:
                with client.stream("GET", audio_url, headers=HEADERS) as resp:
                    resp.raise_for_status()
                    with audio_file.open("wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            f.write(chunk)

        with tempfile.TemporaryDirectory(prefix=f"cgn-{eid}-") as tmpdir:
            chunks = _split_strategic_chunks(audio_file, Path(tmpdir))
            print(f"  [{name}] Transcribing {len(chunks)} chunk(s) for {ep['title'][:45]}...")
            chunk_texts: dict[int, str] = {}

            def _transcribe_one(c_idx: int, label: str, c_path: Path) -> tuple[int, str]:
                segs = pool.transcribe_audio_chunk(c_path, language_codes=["zh-CN"])
                lines = [f"[{s['speaker']}]: {s['text']}" for s in segs if s.get("text", "").strip()]
                return c_idx, f"=== 分段 {label} ===\n" + "\n".join(lines)

            with ThreadPoolExecutor(max_workers=3) as executor:
                futs = [
                    executor.submit(_transcribe_one, i, lbl, p)
                    for i, (lbl, p) in enumerate(chunks)
                ]
                for fut in as_completed(futs):
                    c_idx, block = fut.result()
                    chunk_texts[c_idx] = block

            raw_transcript = "\n\n".join(chunk_texts[i] for i in range(len(chunks)))
            labeled_transcript = _label_speakers(pool, name, ep, raw_transcript)

            header = (
                f"# {ep['title']}\n"
                f"播客：{ep['podcast_title']} | 发布日期：{ep['pubDate']} | 时长：{round((ep.get('duration') or 0)/60)} 分钟\n"
                f"链接：{ep['url']}\n"
                f"备注：长节目（>45分钟）采用策略性分段转录（开篇25分钟 + 结尾15分钟）。\n\n"
            )
            out_txt.write_text(header + labeled_transcript + "\n", encoding="utf-8")
            saved_paths.append(out_txt)
            print(f"  [{name}] Saved transcript -> {out_txt.name} ({len(labeled_transcript)} chars)")

    return saved_paths


def run_podcasts(
    guests_filter: set[str] | None = None,
    skip_transcribe: bool = False,
    max_episodes: int = 12,
    max_transcribe_per_guest: int = 2,
    force: bool = False,
) -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    pool = GeminiPool()
    for guest in cfg["guests"]:
        if guests_filter and guest["name"] not in guests_filter:
            continue
        print(f"\n=== Collecting podcast metadata & appearances for {guest['name']} ===")
        meta = collect_guest_podcasts_metadata(guest, max_episodes=max_episodes, force=force)
        if not skip_transcribe:
            transcribe_guest_episodes(
                pool,
                guest,
                meta,
                max_per_guest=max_transcribe_per_guest,
                force=force,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guests", help="Comma-separated guest names")
    parser.add_argument("--skip-transcribe", action="store_true", help="Only collect metadata & shownotes")
    parser.add_argument("--max-episodes", type=int, default=12)
    parser.add_argument("--max-transcribe", type=int, default=2)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    guests_filter = {g.strip() for g in args.guests.split(",") if g.strip()} if args.guests else None
    run_podcasts(
        guests_filter=guests_filter,
        skip_transcribe=args.skip_transcribe,
        max_episodes=args.max_episodes,
        max_transcribe_per_guest=args.max_transcribe,
        force=args.force,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
