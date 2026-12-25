import asyncio
import base64
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import wave
from pathlib import Path

import edge_tts
from google import genai
from google.genai import types
from mutagen.mp3 import MP3
from pydantic import BaseModel, Field

# ---------------- CONFIG ----------------
REPO_RAW_BASE = "https://raw.githubusercontent.com/ceraunism/radio_sync/main"

STATIONS = {
    "88.4": {
        "name": "Station One",
        "playlist_id": "PLebtTzZ3H-x4",
        "gemini_voice": "Charon",
        "style": "Cold, clinical, unhurried late-night AP wire radio newsreader speaking deadpan into a studio mic with crisp pauses",
        "edge_voice": "en-US-AndrewMultilingualNeural",
        "rate": "-4%",
    },
    "94.2": {
        "name": "Station Two",
        "playlist_id": "PLAKAKMUXfi18",
        "gemini_voice": "Kore",
        "style": "Detached, literal, straight-faced civic radio wire anchor with dry journalistic pacing and crisp pauses",
        "edge_voice": "en-US-BrianMultilingualNeural",
        "rate": "-3%",
    },
}

SEGMENTS_PER_STATION = 5
SONGS_BETWEEN_TALK = 1
AUDIO_ROOT = Path("audio")
PLAYLIST_FILE = Path("playlist.json")
CUSTOM_NOTES_FILE = Path("custom_notes.json")
# ----------------------------------------


def clean_ascii(text: str) -> str:
    text = (
        str(text or "")
        .replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return re.sub(r"\s+", " ", text).strip()


def get_ffmpeg_exe() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", clean_ascii(text)) if p.strip()]
    return parts or [clean_ascii(text)]


def load_existing_mixed(freq: str) -> list[dict]:
    if not PLAYLIST_FILE.exists():
        return []
    try:
        data = json.loads(PLAYLIST_FILE.read_text(encoding="utf-8"))
        items = data.get(freq, {}).get("songs", [])
        return items if isinstance(items, list) else []
    except Exception:
        return []


def load_existing_songs(freq: str) -> list[dict]:
    songs = []
    for it in load_existing_mixed(freq):
        if it.get("type") == "talk":
            continue
        if it.get("id") and it.get("duration"):
            songs.append(
                {
                    "type": "song",
                    "id": it["id"],
                    "title": it.get("title", "Unknown Track"),
                    "duration": int(it["duration"]),
                }
            )
    return songs


def load_existing_talks(freq: str) -> list[dict]:
    seen = {}
    for it in load_existing_mixed(freq):
        if it.get("type") != "talk" or it.get("is_custom_repeat"):
            continue
        aud = it.get("audio")
        if aud and it.get("duration") and aud not in seen:
            seen[aud] = it
    return list(seen.values())


def load_existing_epoch(freq: str) -> int:
    if not PLAYLIST_FILE.exists():
        return 0
    try:
        data = json.loads(PLAYLIST_FILE.read_text(encoding="utf-8"))
        return int(data.get(freq, {}).get("epoch") or 0)
    except Exception:
        return 0


def shuffle_fresh_songs(
    songs: list[dict], existing_mixed: list[dict], old_epoch: int, now_ts: int
) -> list[dict]:
    # Deduplicate by YouTube video ID while preserving first occurrence
    deduped = []
    seen_ids = set()
    for s in songs:
        sid = s.get("id")
        if not sid or sid in seen_ids:
            continue
        seen_ids.add(sid)
        deduped.append(s)
    if len(deduped) <= 1:
        return deduped

    recent_ids = set()
    if existing_mixed:
        old_tot = sum(float(x.get("duration") or 0) for x in existing_mixed) or 1.0
        pos = ((now_ts - old_epoch) % old_tot + old_tot) % old_tot
        cur_idx = 0
        for i, x in enumerate(existing_mixed):
            dur = float(x.get("duration") or 0)
            if pos < dur:
                cur_idx = i
                break
            pos -= dur
        n_old = len(existing_mixed)
        back_steps = min(60, max(10, n_old // 5))
        fwd_steps = min(24, max(4, n_old // 12))
        for offset in range(-back_steps, fwd_steps):
            it = existing_mixed[(cur_idx + offset) % n_old]
            if it.get("type") != "talk" and it.get("id"):
                recent_ids.add(it["id"])
        top_limit = min(30, max(10, len(deduped) // 5))
        seen_top = 0
        for it in existing_mixed:
            if it.get("type") != "talk" and it.get("id"):
                recent_ids.add(it["id"])
                seen_top += 1
                if seen_top >= top_limit:
                    break

    fresh = [s for s in deduped if s["id"] not in recent_ids]
    older = [s for s in deduped if s["id"] in recent_ids]
    if len(fresh) < max(15, len(deduped) // 5):
        fresh = list(deduped)
        older = []
    rng = random.SystemRandom()
    rng.shuffle(fresh)
    rng.shuffle(older)
    return fresh + older


def fetch_youtube_songs(freq: str, playlist_id: str) -> list[dict]:
    url = f"https://youtube.com/playlist?list={playlist_id}"
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--socket-timeout",
        "15",
        "--retries",
        "2",
        url,
    ]
    print(f"[{freq}] Fetching YouTube playlist {playlist_id}...", flush=True)
    try:
        raw = subprocess.check_output(cmd, text=True, timeout=45)
        data = json.loads(raw)
        songs = []
        for entry in data.get("entries", []):
            if not entry or not entry.get("id") or not entry.get("duration"):
                continue
            songs.append(
                {
                    "type": "song",
                    "id": entry["id"],
                    "title": entry.get("title", "Unknown Track"),
                    "duration": int(entry["duration"]),
                }
            )
        if songs:
            print(f"[{freq}] Fetched {len(songs)} songs from YouTube.", flush=True)
            return songs
    except Exception as exc:
        print(f"[{freq}] yt-dlp failed/timed out ({exc}); falling back to cached playlist.json.", flush=True)
    return load_existing_songs(freq)


def extract_interaction_text(interaction) -> str:
    txt = getattr(interaction, "output_text", None)
    if txt:
        return txt.strip()
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) == "model_output":
            for blk in getattr(step, "content", None) or []:
                if getattr(blk, "text", None):
                    txt = (txt or "") + blk.text
    if txt:
        return txt.strip()
    for out in getattr(interaction, "outputs", None) or []:
        if getattr(out, "text", None):
            return out.text.strip()
    return ""


async def run_daemon_with_timeout(fn, *args, timeout_s: float = 25.0):
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def _worker():
        try:
            res = fn(*args)
            if not loop.is_closed() and not fut.done():
                loop.call_soon_threadsafe(fut.set_result, res)
        except Exception as exc:
            if not loop.is_closed() and not fut.done():
                loop.call_soon_threadsafe(fut.set_exception, exc)

    threading.Thread(target=_worker, daemon=True).start()
    return await asyncio.wait_for(fut, timeout=timeout_s)


TOPIC_DECK = [
    "pigeons hanging around outside bakeries",
    "a broken shopping cart with one loud wobbly wheel",
    "public bus drivers and missed bus stops",
    "crosswalk buttons that nobody trusts",
    "vending machines eating dollar bills",
    "office microwaves and leftover fish",
    "elevators where everyone stares at the floor numbers",
    "umbrellas flipping inside out in light wind",
    "late-night laundromats and missing single socks",
    "traffic cones guarding a hole nobody is fixing",
    "speed bumps built way too tall",
    "free public Wi-Fi that drops every five minutes",
    "park benches with one suspiciously wet spot",
    "squirrels stealing snacks from picnic tables",
    "escalators turning into normal stairs",
    "alarm clocks and the five-minute snooze button",
    "parking tickets issued two minutes early",
    "coffee shops spelling regular names completely wrong",
    "noisy ceiling fans spinning at one slow speed",
    "library books returned three years late",
    "streetlights flickering on and off all night",
    "self-checkout machines asking for help on one banana",
    "automatic sliding doors refusing to open for one person",
    "grocery store plastic bags that refuse to open",
    "phone chargers that only work at one exact angle",
    "restaurant chairs with one short leg",
    "napkin dispensers giving out either zero or forty napkins",
    "neighbors mowing the lawn way too early on Sunday",
    "group chats that explode at two in the morning",
    "weather forecasts saying light drizzle right before a flood",
    "shoelaces coming untied ten steps after tying them",
    "waiting rooms playing the exact same piano song on loop",
    "refrigerators full of mystery leftovers in old containers",
    "toaster ovens burning bread on setting two",
    "public restrooms with sensor faucets that turn off instantly",
    "sidewalk puddles that somehow soak both socks",
    "cats sitting on keyboards right before sending an email",
    "train announcements nobody can actually hear through the speaker",
    "delivery drivers knocking softly and running away",
    "dentists asking full life questions while your mouth is wide open",
    "treadmills nobody uses after the first week of January",
    "plastic forks snapping in half on salad",
    "receipts longer than the actual item you bought",
    "car alarms going off for no reason at midnight",
]

ANGLE_DECK = [
    "Overconfident Official Advice: treat a tiny everyday annoyance like a serious city rule and give calm, deadpan instructions for handling it",
    "Petty Achievement: report an ordinary object, animal, or minor habit winning an award, getting promoted, or hitting a milestone as if it is major news",
    "Weirdly Honest Public Notice: write a polite announcement that bluntly admits an awkward, relatable truth everyone usually pretends not to notice",
    "Low-Stakes Emergency: cover a completely harmless street or household mishap with calm breaking-news urgency and a practical final tip",
    "Confused Authority: have city officials proudly announce a confident solution that clearly solves nothing or makes the annoyance slightly funnier",
    "Grudge or Opinion: report a familiar object or local animal acting like it has a strict schedule, a stubborn opinion, or a personal grudge",
]


def generate_absurd_scripts(
    station_name: str,
    freq: str,
    count: int,
    assigned_topics: list[str] | None = None,
    avoid_headlines: list[str] | None = None,
) -> list[dict]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("ERROR: GEMINI_API_KEY secret is empty; skipping AI talk generation.", flush=True)
        return []

    class Segment(BaseModel):
        label: str = Field(
            description="Short uppercase radio tag: LOCAL NEWS, PUBLIC NOTICE, WEATHER DESK, TRAFFIC, CITY UPDATE, SCIENCE BRIEF, or BREAKING"
        )
        lines: list[str] = Field(
            description="2 to 3 short, easy-to-follow deadpan sentences read aloud (~8-14 seconds total)."
        )

    class SegmentBatch(BaseModel):
        segments: list[Segment]

    sys_instruction = (
        "You write short, funny, deadpan radio bulletins for an indie music station. "
        "The announcer sounds calm, polite, and totally seriousâ€”like a classic local radio newsreaderâ€”while reporting something instantly relatable and quietly ridiculous. "
        "Think dry comedy everyone gets on the very first listen and smirks at, NOT dense gibberish or sci-fi jargon. "
        "STRICT RULES: "
        "1) PLAIN EVERYDAY ENGLISH: Write the way normal people actually talk. Every sentence must be effortless to picture in one second while half-listening to music. "
        "2) BAN JARGON & WORD SALAD: Never use stiff academic, engineering, or corporate words like "
        "'resonance', 'spatial', 'telemetry', 'perimeter', 'infrastructure', 'reclassified', 'inventory', 'manifest', "
        "'acoustic', 'rubric', 'structural', 'hemisphere', 'coefficient', 'protocol', 'authorized', 'remedial', "
        "'conductivity', 'benchmark', 'continental', 'automated', 'calibration', 'barometric', 'geodetic', 'landmass', 'indexing', 'audit', 'vessel', 'manifold'. "
        "3) COMEDY STRUCTURE: Keep each bulletin to 2 or 3 crisp sentences (~22-36 words total, max ~15 words per sentence). "
        "Sentence 1 gives a clear, funny, visual setup everyone recognizes right away. "
        "Sentence 2 (and optional 3) lands a dry, specific, matter-of-fact punchline, consequence, quote, or unhelpful official advice. "
        "4) TONE: Stay completely straight-faced and understated. Never explain the joke, never sound wacky or hyper, never use exclamation marks, emojis, hashtags, or filler like 'quirky'/'zany'/'bizarre'. Use plain ASCII punctuation. "
        "5) NO REPEAT CLICHES: Never recycle tired tropes about colors, numbers expiring, days of the week having smells/weights, oceans shifting inches, or the sun cooling down. Follow your assigned everyday subject and angle."
    )

    rng = random.SystemRandom()
    topics = assigned_topics or rng.sample(TOPIC_DECK, k=min(count, len(TOPIC_DECK)))
    angles = [ANGLE_DECK[i % len(ANGLE_DECK)] for i in range(count)]
    rng.shuffle(angles)
    assignments = "\n".join(
        f"- Segment {i + 1}: Everyday Topic = {topics[i % len(topics)]} | Comedy Angle = {angles[i]}"
        for i in range(count)
    )
    avoid_block = ""
    if avoid_headlines:
        snippets = "; ".join(h[:110] for h in avoid_headlines[:12])
        avoid_block = (
            f"\nDO NOT repeat or echo any premise, object, or joke from these recent broadcasts: {snippets}"
        )

    prompt = (
        f'Write {count} distinct, funny, deadpan radio bulletins for "{station_name}" ({freq} FM).\n'
        f"Use these exact topic and comedy angle pairings:\n{assignments}"
        f"{avoid_block}\n"
        "Read each line in your head: if it sounds like a confusing textbook, an ad, or corporate jargon, rewrite it in simpler, punchier everyday words that make a listener actually smirk. "
        "2 to 3 short sentences per bulletin (~22-36 words total)."
    )

    print(f"[{freq}] Generating {count} AI scripts with gemini-3.5-flash-lite...", flush=True)
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=35_000,
            retry_options=types.HttpRetryOptions(attempts=2),
        ),
    )
    schema = SegmentBatch.model_json_schema()

    for attempt in range(1, 4):
        try:
            interaction = client.interactions.create(
                model="gemini-3.5-flash-lite",
                input=prompt,
                system_instruction=sys_instruction,
                generation_config={"seed": rng.randint(1, 2_000_000_000)},
                store=False,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            raw_text = extract_interaction_text(interaction)
            parsed = SegmentBatch.model_validate_json(raw_text)
            out = []
            for seg in parsed.segments[:count]:
                lines = [clean_ascii(l) for l in seg.lines if clean_ascii(l)]
                if lines:
                    out.append(
                        {
                            "label": clean_ascii(seg.label).upper()[:24] or "ON AIR",
                            "lines": lines,
                        }
                    )
            if out:
                print(f"[{freq}] Generated {len(out)} AI scripts.", flush=True)
                return out
            print(f"[{freq}] Gemini script attempt {attempt}/3 returned 0 scripts.", flush=True)
        except Exception as exc:
            print(f"[{freq}] Gemini script generation attempt {attempt}/3 failed: {repr(exc)}", flush=True)
        if attempt < 3:
            time.sleep(2 * attempt)
    return []


def proportional_cues(lines: list[str], duration: float) -> list:
    cues = []
    if not lines or duration <= 0:
        return cues
    total_chars = sum(len(l) for l in lines) or 1
    cursor = 0.0
    for l in lines:
        span = duration * (len(l) / total_chars)
        cues.append([round(cursor, 2), round(cursor + span, 2), l])
        cursor += span
    return cues


def detect_silences(
    wav_path: Path,
    total_dur: float,
    noise_db: str = "-32dB",
    min_d: float = 0.22,
    ffmpeg_exe: str | None = None,
    edge_margin: float = 1.5,
) -> list[tuple[float, float, float]]:
    ff = ffmpeg_exe or get_ffmpeg_exe() or "ffmpeg"
    res = subprocess.run(
        [
            ff, "-hide_banner", "-nostats",
            "-i", str(wav_path),
            "-af", f"silencedetect=noise={noise_db}:d={min_d}",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=25,
    )
    silences = []
    cur_start = None
    for line in res.stderr.splitlines():
        m_start = re.search(r"silence_start:\s*([\d.]+)", line)
        if m_start:
            cur_start = float(m_start.group(1))
            continue
        m_end = re.search(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", line)
        if m_end and cur_start is not None:
            s_t = cur_start
            e_t = float(m_end.group(1))
            dur = float(m_end.group(2))
            cur_start = None
            if s_t >= edge_margin and e_t <= total_dur - edge_margin:
                silences.append((s_t, e_t, dur))
    return silences


def choose_split_silences(
    silences: list[tuple[float, float, float]], seg_lens: list[int], total_dur: float, min_seg: float = 2.5
) -> list[tuple[float, float, float]] | None:
    k = len(seg_lens) - 1
    if k <= 0:
        return []
    if len(silences) < k:
        return None

    total_chars = sum(seg_lens) or 1
    exp_t = [total_dur * sum(seg_lens[: j + 1]) / total_chars for j in range(k)]
    m = len(silences)
    mids = [(s + e) * 0.5 for s, e, _ in silences]
    durs = [d for _, _, d in silences]

    neg_inf = float("-inf")
    dp = [[neg_inf] * m for _ in range(k)]
    parent = [[-1] * m for _ in range(k)]

    for i in range(m):
        if mids[i] >= min_seg and (total_dur - mids[i]) >= min_seg * k:
            dp[0][i] = min(durs[i], 2.5) * 3.0 - 0.45 * abs(mids[i] - exp_t[0])

    for j in range(1, k):
        rem_segs = k - j
        for i in range(j, m):
            if (total_dur - mids[i]) < min_seg * rem_segs:
                continue
            step_score = min(durs[i], 2.5) * 3.0 - 0.45 * abs(mids[i] - exp_t[j])
            best_prev = neg_inf
            best_pi = -1
            for pi in range(j - 1, i):
                if dp[j - 1][pi] == neg_inf:
                    continue
                if mids[i] - mids[pi] < min_seg:
                    continue
                if dp[j - 1][pi] > best_prev:
                    best_prev = dp[j - 1][pi]
                    best_pi = pi
            if best_pi != -1:
                dp[j][i] = best_prev + step_score
                parent[j][i] = best_pi

    best_last = max(range(m), key=lambda i: dp[k - 1][i])
    if dp[k - 1][best_last] == neg_inf:
        return None

    chosen_idx = [0] * k
    cur_i = best_last
    for j in range(k - 1, -1, -1):
        chosen_idx[j] = cur_i
        cur_i = parent[j][cur_i]

    return [silences[i] for i in chosen_idx]


def align_cues_to_audio(lines: list[str], audio_path: Path, total_dur: float, ff: str | None) -> list:
    speech_end = max(0.3, total_dur - 0.52)
    if len(lines) <= 1 or not ff or speech_end <= 1.2:
        return proportional_cues(lines, speech_end)

    seg_lens = [len(l) for l in lines]
    for noise_db, min_d in (("-32dB", 0.20), ("-28dB", 0.14)):
        sils = detect_silences(
            audio_path,
            speech_end,
            noise_db=noise_db,
            min_d=min_d,
            ffmpeg_exe=ff,
            edge_margin=0.65,
        )
        chosen = choose_split_silences(sils, seg_lens, speech_end, min_seg=0.75)
        if chosen and len(chosen) == len(lines) - 1:
            cuts = [0.0] + [round((s + e) * 0.5, 2) for s, e, _ in chosen] + [round(speech_end, 2)]
            return [[cuts[i], cuts[i + 1], lines[i]] for i in range(len(lines))]

    return proportional_cues(lines, speech_end)


def extract_audio_b64(interaction) -> str | None:
    out_audio = getattr(interaction, "output_audio", None)
    if out_audio and getattr(out_audio, "data", None):
        return out_audio.data
    for out in getattr(interaction, "outputs", None) or []:
        if getattr(out, "type", None) == "audio" and getattr(out, "data", None):
            return out.data
        for blk in getattr(out, "content", None) or []:
            if getattr(blk, "type", None) == "audio" and getattr(blk, "data", None):
                return blk.data
    return None


def synthesize_gemini_batch(
    segs: list[dict], out_paths: list[Path], info: dict, audio_client
) -> list[tuple[float, list]] | None:
    if not segs:
        return None
    if len(segs) == 1:
        single = synthesize_gemini_tts(
            " ".join(segs[0]["lines"]), segs[0]["lines"], out_paths[0], info, audio_client
        )
        return [single] if single else None
    ff = get_ffmpeg_exe()
    if not ff:
        print("  ffmpeg not found (install imageio-ffmpeg or system ffmpeg); skipping batch split.", flush=True)
        return None

    out_paths[0].parent.mkdir(parents=True, exist_ok=True)
    batch_wav = out_paths[0].parent / "_batch.wav"
    joined_text = "\n\n".join(" ".join(s["lines"]) for s in segs)

    for model_name in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"):
        try:
            payload = [
                {
                    "type": "text",
                    "text": joined_text,
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "style": f"{info['style']}. Speak each paragraph steadily and leave a clear two-second silent pause between paragraphs.",
                        }
                    ],
                }
            ]
            interaction = audio_client.interactions.create(
                model=model_name,
                input=payload,
                response_format={"type": "audio"},
                generation_config={
                    "speech_config": [
                        {"language": "en-US", "voice": info["gemini_voice"]}
                    ]
                },
                store=False,
            )
            audio_b64 = extract_audio_b64(interaction)
            if not audio_b64:
                print(
                    f"  Gemini TTS batch ({model_name}) returned no audio "
                    f"(status={getattr(interaction, 'status', None)}, error={getattr(interaction, 'error', None)}).",
                    flush=True,
                )
                continue

            batch_wav.write_bytes(base64.b64decode(audio_b64))
            with wave.open(str(batch_wav), "rb") as wf:
                total_dur = wf.getnframes() / float(wf.getframerate())

            seg_lens = [len(" ".join(s["lines"])) for s in segs]
            silences = detect_silences(batch_wav, total_dur, noise_db="-32dB", min_d=0.22, ffmpeg_exe=ff)
            chosen = choose_split_silences(silences, seg_lens, total_dur)
            if chosen is None:
                silences = detect_silences(batch_wav, total_dur, noise_db="-28dB", min_d=0.14, ffmpeg_exe=ff)
                chosen = choose_split_silences(silences, seg_lens, total_dur)
            if chosen is None:
                print(
                    f"  Batch WAV ({model_name}, {total_dur:.1f}s) lacked {len(segs) - 1} clean split pauses.",
                    flush=True,
                )
                return None

            bounds = []
            cur_start = 0.0
            for s_t, e_t, _ in chosen:
                cut_end = min(e_t, s_t + 0.12)
                bounds.append((cur_start, cut_end))
                cur_start = max(s_t, e_t - 0.08)
            bounds.append((cur_start, total_dur))

            results = []
            for seg, out_mp3, (b_start, b_end) in zip(segs, out_paths, bounds):
                span = max(0.5, b_end - b_start)
                subprocess.run(
                    [
                        ff, "-y", "-loglevel", "error",
                        "-ss", f"{b_start:.3f}", "-t", f"{span:.3f}",
                        "-i", str(batch_wav),
                        "-af", (
                            "silenceremove=start_periods=1:start_threshold=-34dB:start_silence=0.04,"
                            "areverse,silenceremove=start_periods=1:start_threshold=-34dB:start_silence=0.04,areverse,"
                            "asetpts=PTS-STARTPTS,afade=t=in:d=0.02,apad=pad_dur=0.5"
                        ),
                        "-codec:a", "libmp3lame", "-b:a", "64k",
                        str(out_mp3),
                    ],
                    check=True,
                    timeout=20,
                )
                dur = float(MP3(str(out_mp3)).info.length)
                cues = align_cues_to_audio(seg["lines"], out_mp3, dur, ff)
                results.append((round(dur, 2), cues))

            print(
                f"  Split 1 {model_name} batch ({total_dur:.1f}s) into {len(results)} clips cleanly.",
                flush=True,
            )
            return results
        except Exception as exc:
            print(f"  Gemini TTS batch ({model_name}) failed: {repr(exc)}", flush=True)
        finally:
            batch_wav.unlink(missing_ok=True)
    return None


def synthesize_gemini_tts(
    text: str, lines: list[str], out_mp3: Path, info: dict, audio_client
) -> tuple[float, list] | None:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_mp3.with_suffix(".wav")

    for model_name in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"):
        try:
            payload = [
                {
                    "type": "text",
                    "text": text,
                    "annotations": [
                        {"type": "speech_metadata", "style": info["style"]}
                    ],
                }
            ]
            interaction = audio_client.interactions.create(
                model=model_name,
                input=payload,
                response_format={"type": "audio"},
                generation_config={
                    "speech_config": [
                        {"language": "en-US", "voice": info["gemini_voice"]}
                    ]
                },
                store=False,
            )
            audio_b64 = extract_audio_b64(interaction)
            if not audio_b64:
                print(
                    f"  Gemini TTS ({model_name}) returned no audio "
                    f"(status={getattr(interaction, 'status', None)}, error={getattr(interaction, 'error', None)}).",
                    flush=True,
                )
                continue

            wav_bytes = base64.b64decode(audio_b64)
            tmp_wav.write_bytes(wav_bytes)
            with wave.open(str(tmp_wav), "rb") as wf:
                speech_dur = wf.getnframes() / float(wf.getframerate())

            ff = get_ffmpeg_exe()
            if ff:
                subprocess.run(
                    [
                        ff, "-y", "-loglevel", "error",
                        "-i", str(tmp_wav),
                        "-af", (
                            "silenceremove=start_periods=1:start_threshold=-34dB:start_silence=0.04,"
                            "areverse,silenceremove=start_periods=1:start_threshold=-34dB:start_silence=0.04,areverse,"
                            "asetpts=PTS-STARTPTS,afade=t=in:d=0.02,apad=pad_dur=0.5"
                        ),
                        "-codec:a", "libmp3lame", "-b:a", "64k",
                        str(out_mp3),
                    ],
                    check=True,
                    timeout=20,
                )
                tmp_wav.unlink(missing_ok=True)
                duration = float(MP3(str(out_mp3)).info.length)
                cues = align_cues_to_audio(lines, out_mp3, duration, ff)
            else:
                tmp_wav.replace(out_mp3)
                duration = speech_dur
                cues = proportional_cues(lines, speech_dur)

            return round(duration, 2), cues
        except Exception as exc:
            print(f"  Gemini TTS ({model_name}) failed: {repr(exc)}", flush=True)
            tmp_wav.unlink(missing_ok=True)
    return None


async def synthesize_edge_fallback(
    text: str, lines: list[str], out_path: Path, voice: str, rate: str
) -> tuple[float, list]:
    out_path.parent.mkdir(parents=True, exist_ok=True)

    async def _run(use_voice: str):
        try:
            comm = edge_tts.Communicate(text, use_voice, rate=rate, boundary="SentenceBoundary")
        except TypeError:
            comm = edge_tts.Communicate(text, use_voice, rate=rate)

        cues = []
        audio_chunks = bytearray()
        async for chunk in comm.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                audio_chunks.extend(chunk["data"])
            elif ctype == "SentenceBoundary":
                start = chunk["offset"] / 10_000_000.0
                dur = chunk["duration"] / 10_000_000.0
                line_txt = clean_ascii(chunk.get("text", ""))
                if line_txt:
                    cues.append([round(start, 2), round(start + dur, 2), line_txt])
        return cues, audio_chunks

    cues = []
    audio_chunks = bytearray()
    last_exc = None
    voices_to_try = [voice, "en-US-ChristopherNeural" if voice != "en-US-ChristopherNeural" else "en-US-BrianMultilingualNeural"]
    for attempt, use_voice in enumerate(voices_to_try):
        try:
            cues, audio_chunks = await asyncio.wait_for(_run(use_voice), timeout=20)
            if audio_chunks:
                break
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                await asyncio.sleep(0.8)
    if not audio_chunks:
        raise last_exc or RuntimeError("Edge TTS returned empty audio")
    raw_mp3 = out_path.with_suffix(".raw.mp3")
    raw_mp3.write_bytes(bytes(audio_chunks))
    speech_dur = float(MP3(str(raw_mp3)).info.length)

    ff = get_ffmpeg_exe()
    if ff:
        subprocess.run(
            [
                ff, "-y", "-loglevel", "error",
                "-i", str(raw_mp3),
                "-af", "apad=pad_dur=0.5",
                "-codec:a", "libmp3lame", "-b:a", "64k",
                str(out_path),
            ],
            check=True,
            timeout=20,
        )
        raw_mp3.unlink(missing_ok=True)
        duration = float(MP3(str(out_path)).info.length)
    else:
        raw_mp3.replace(out_path)
        duration = speech_dur

    if not cues:
        cues = align_cues_to_audio(lines, out_path, duration, ff) if ff else proportional_cues(lines, speech_dur)
    return round(duration, 2), cues


def load_custom_entries(freq: str) -> list[dict]:
    entries = []
    custom_text = clean_ascii(os.environ.get("CUSTOM_TEXT", ""))
    custom_label = clean_ascii(os.environ.get("CUSTOM_LABEL", "FROM THE DESK")).upper() or "FROM THE DESK"
    custom_station = os.environ.get("CUSTOM_STATION", "all").strip()
    if custom_text and custom_station in ("all", freq):
        entries.append(
            {
                "label": custom_label[:24],
                "lines": split_sentences(custom_text),
                "is_bulletin": True,
            }
        )

    if CUSTOM_NOTES_FILE.exists():
        try:
            notes = json.loads(CUSTOM_NOTES_FILE.read_text(encoding="utf-8"))
            if isinstance(notes, list):
                for note in notes:
                    target = str(note.get("station", "all")).strip()
                    txt = clean_ascii(note.get("text", ""))
                    lbl = clean_ascii(note.get("label", "NOTICE")).upper() or "NOTICE"
                    if txt and target in ("all", freq):
                        entries.append(
                            {
                                "label": lbl[:24],
                                "lines": split_sentences(txt),
                                "is_bulletin": False,
                            }
                        )
        except Exception as exc:
            print(f"Could not read {CUSTOM_NOTES_FILE}: {exc}", flush=True)

    return entries


async def build_all():
    ts = int(time.time())
    has_custom_text = bool(clean_ascii(os.environ.get("CUSTOM_TEXT", "")))
    fast_mode = os.environ.get("FAST_BROADCAST", "").lower() == "true" or has_custom_text
    existing_ready = all(bool(load_existing_mixed(f)) for f in STATIONS)
    bulletin_only = fast_mode and has_custom_text and existing_ready

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    audio_client = (
        genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version="v1beta",
                timeout=50_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        if api_key
        else None
    )

    AUDIO_ROOT.mkdir(parents=True, exist_ok=True)

    try:
        custom_repeat = max(0, int(os.environ.get("CUSTOM_REPEAT", "0") or 0))
    except ValueError:
        custom_repeat = 0
    try:
        custom_every = max(1, int(os.environ.get("CUSTOM_EVERY", "2") or 2))
    except ValueError:
        custom_every = 2

    output = {}
    gemini_tts_failures = 0
    rng = random.SystemRandom()
    shuffled_topics = list(TOPIC_DECK)
    rng.shuffle(shuffled_topics)
    topic_cursor = 0
    recent_headlines = []
    for f in STATIONS:
        for t in load_existing_talks(f):
            cues = t.get("cues") or []
            if cues and len(cues[0]) >= 3:
                recent_headlines.append(str(cues[0][2]))

    for freq, info in STATIONS.items():
        existing_mixed = load_existing_mixed(freq)
        custom_raw = load_custom_entries(freq)

        if bulletin_only:
            mixed = [x for x in existing_mixed if not x.get("is_custom_repeat")]
            custom_to_synth = [c for c in custom_raw if c.get("is_bulletin")]
            ai_to_synth = []
            station_epoch = load_existing_epoch(freq)
        else:
            old_epoch = load_existing_epoch(freq)
            songs = load_existing_songs(freq) if fast_mode else []
            if not songs:
                songs = fetch_youtube_songs(freq, info["playlist_id"])
            songs = shuffle_fresh_songs(songs, existing_mixed, old_epoch, ts)
            station_epoch = ts
            custom_to_synth = custom_raw
            station_topics = [
                shuffled_topics[(topic_cursor + i) % len(shuffled_topics)]
                for i in range(SEGMENTS_PER_STATION)
            ]
            topic_cursor += SEGMENTS_PER_STATION
            ai_to_synth = generate_absurd_scripts(
                info["name"],
                freq,
                SEGMENTS_PER_STATION,
                assigned_topics=station_topics,
                avoid_headlines=recent_headlines,
            )
            for seg in ai_to_synth:
                if seg.get("lines"):
                    recent_headlines.insert(0, seg["lines"][0])
            mixed = None

        bulletin = None
        repeat_item = None
        talk_items = []

        # 1) Custom entries (synthesized individually for instant bulletin accuracy)
        for idx, seg in enumerate(custom_to_synth):
            lines = seg["lines"]
            full_text = " ".join(lines)
            rel_path = f"audio/{freq}/custom_{idx:02d}.mp3"
            out_path = Path(rel_path)

            print(f"[{freq}] Synthesizing custom {idx + 1}/{len(custom_to_synth)} ({seg['label']})...", flush=True)
            res = None
            if audio_client and gemini_tts_failures < 2:
                try:
                    res = await run_daemon_with_timeout(
                        synthesize_gemini_tts, full_text, lines, out_path, info, audio_client, timeout_s=45.0
                    )
                except Exception as exc:
                    print(f"  Gemini TTS timed out/errored: {repr(exc)}", flush=True)
                if res is None:
                    gemini_tts_failures += 1

            if res is None:
                try:
                    res = await synthesize_edge_fallback(
                        full_text, lines, out_path, info["edge_voice"], info["rate"]
                    )
                except Exception as exc:
                    print(f"  Edge TTS failed for {freq} custom #{idx}: {repr(exc)}", flush=True)
                    continue

            dur, cues = res
            if dur <= 0.4:
                continue

            item = {
                "type": "talk",
                "label": seg["label"],
                "title": seg["label"],
                "audio": f"{REPO_RAW_BASE}/{rel_path}?v={ts}",
                "duration": dur,
                "cues": cues,
            }
            if seg.get("is_bulletin"):
                if bulletin is None:
                    bulletin = {**item, "id": str(ts), "at": ts}
                if custom_repeat > 0:
                    repeat_item = {**item, "is_custom_repeat": True}
            else:
                talk_items.append(item)

        # 2) AI segments: 1 single Gemini TTS batch call per station + ffmpeg silence split
        if ai_to_synth:
            ai_rel_paths = [f"audio/{freq}/seg_{i:02d}.mp3" for i in range(len(ai_to_synth))]
            ai_out_paths = [Path(p) for p in ai_rel_paths]
            batch_res = None

            if audio_client and gemini_tts_failures < 2:
                print(f"[{freq}] Synthesizing {len(ai_to_synth)} AI clips in 1 Gemini TTS batch call...", flush=True)
                try:
                    batch_res = await run_daemon_with_timeout(
                        synthesize_gemini_batch, ai_to_synth, ai_out_paths, info, audio_client, timeout_s=110.0
                    )
                except Exception as exc:
                    print(f"  Gemini TTS batch timed out/errored: {repr(exc)}", flush=True)
                if batch_res is None:
                    gemini_tts_failures += 1

            if batch_res is None:
                batch_res = []
                for idx, (seg, out_path) in enumerate(zip(ai_to_synth, ai_out_paths)):
                    print(f"[{freq}] Edge fallback {idx + 1}/{len(ai_to_synth)} ({seg['label']})...", flush=True)
                    try:
                        r = await synthesize_edge_fallback(
                            " ".join(seg["lines"]), seg["lines"], out_path, info["edge_voice"], info["rate"]
                        )
                        batch_res.append(r)
                    except Exception as exc:
                        print(f"  Edge TTS failed for {freq} seg #{idx}: {repr(exc)}", flush=True)
                        batch_res.append(None)

            for seg, rel_path, res in zip(ai_to_synth, ai_rel_paths, batch_res):
                if not res:
                    continue
                dur, cues = res
                if dur <= 0.4:
                    continue
                talk_items.append(
                    {
                        "type": "talk",
                        "label": seg["label"],
                        "title": seg["label"],
                        "audio": f"{REPO_RAW_BASE}/{rel_path}?v={ts}",
                        "duration": dur,
                        "cues": cues,
                    }
                )

        if not bulletin_only and not talk_items:
            cached_talks = load_existing_talks(freq)
            if cached_talks:
                talk_items = cached_talks
                print(f"[{freq}] Preserved {len(talk_items)} existing talk clips (AI generation unavailable).", flush=True)

        if mixed is None:
            mixed = []
            t_idx = 0
            for i, song in enumerate(songs):
                mixed.append(song)
                if talk_items and (i + 1) % SONGS_BETWEEN_TALK == 0:
                    mixed.append(talk_items[t_idx % len(talk_items)])
                    t_idx += 1

        if repeat_item and custom_repeat > 0 and mixed:
            est_total = sum(x["duration"] for x in mixed) + (repeat_item["duration"] * custom_repeat)
            pos = ((time.time() - station_epoch) % (est_total or 1))

            cur_idx = 0
            for i, x in enumerate(mixed):
                if pos < x["duration"]:
                    cur_idx = i
                    break
                pos -= x["duration"]

            inserted = 0
            song_counter = 0
            idx = (cur_idx + 1) % len(mixed)
            max_loops = len(mixed) * custom_every * (custom_repeat + 2)
            loops = 0
            while inserted < custom_repeat and loops < max_loops:
                loops += 1
                if mixed[idx].get("type") == "song":
                    song_counter += 1
                    if song_counter % custom_every == 0:
                        mixed.insert(idx + 1, repeat_item)
                        inserted += 1
                        idx = (idx + 2) % len(mixed)
                        continue
                idx = (idx + 1) % len(mixed)

        station_obj = {"name": info["name"], "songs": mixed}
        if station_epoch > 0:
            station_obj["epoch"] = station_epoch
        if bulletin:
            station_obj["bulletin"] = bulletin
        output[freq] = station_obj
        print(
            f"Synced {info['name']} ({freq} FM): {len(mixed)} items"
            f"{', +1 live bulletin' if bulletin else ''}"
            f"{f', +{custom_repeat} scheduled repeats' if repeat_item else ''}.",
            flush=True,
        )

    PLAYLIST_FILE.write_text(json.dumps(output, indent=2), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(build_all())
