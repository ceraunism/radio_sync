import asyncio
import base64
import json
import os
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
        "style": "Deadpan, calm, dry late-night FM radio broadcaster speaking softly into a studio mic with natural unhurried pauses",
        "edge_voice": "en-US-AndrewMultilingualNeural",
        "rate": "-4%",
    },
    "94.2": {
        "name": "Station Two",
        "playlist_id": "PLAKAKMUXfi18",
        "gemini_voice": "Kore",
        "style": "Understated, earnest, straight-faced civic FM radio newsreader with warm natural pacing and subtle pauses",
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


def generate_absurd_scripts(station_name: str, freq: str, count: int) -> list[dict]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("ERROR: GEMINI_API_KEY secret is empty; skipping AI talk generation.", flush=True)
        return []

    class Segment(BaseModel):
        label: str = Field(
            description="Short uppercase radio tag: CIVIC BULLETIN, WEATHER DESK, TRAFFIC, PUBLIC NOTICE, LOST AND FOUND, LATE HOST, or STATION IDENT"
        )
        lines: list[str] = Field(
            description="2 to 4 short complete sentences spoken on air."
        )

    class SegmentBatch(BaseModel):
        segments: list[Segment]

    sys_instruction = (
        "You are the late-night broadcast writer for an eccentric FM radio station. "
        "Write completely deadpan, earnest, straight-faced radio announcer segments featuring "
        "absurd, surreal, weirdly bureaucratic non-sequiturs that make listeners freeze and wonder what they just heard. "
        "Treat impossible or nonsensical situations as mundane municipal decrees, weather alerts, traffic detours, "
        "lost-and-found notices, or baffling listener dedications. "
        "Never explain the joke, never wink, never use emojis or hashtags, and use plain ASCII punctuation."
    )
    prompt = (
        f'Generate {count} completely distinct short radio segments for "{station_name}" ({freq} FM). '
        "Each segment must have 2 to 4 crisp, natural conversational sentences (about 10-18 seconds read aloud) on an unrelated bizarre premise."
    )

    print(f"[{freq}] Generating {count} AI scripts with gemini-3.5-flash-lite...", flush=True)
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=25_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    schema = SegmentBatch.model_json_schema()

    try:
        interaction = client.interactions.create(
            model="gemini-3.5-flash-lite",
            input=prompt,
            system_instruction=sys_instruction,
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
        print(f"[{freq}] Generated {len(out)} AI scripts.", flush=True)
        return out
    except Exception as exc:
        print(f"[{freq}] Gemini script generation failed: {exc}", flush=True)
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


def synthesize_gemini_tts(
    text: str, lines: list[str], out_mp3: Path, info: dict, audio_client
) -> tuple[float, list] | None:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_mp3.with_suffix(".wav")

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
            model="gemini-3.8-flash-tts",
            input=payload,
            response_format={"type": "audio"},
            generation_config={
                "speech_config": [
                    {"language": "en-US", "voice": info["gemini_voice"]}
                ]
            },
            store=False,
        )
        out_audio = getattr(interaction, "output_audio", None)
        if not out_audio or not getattr(out_audio, "data", None):
            return None

        wav_bytes = base64.b64decode(out_audio.data)
        tmp_wav.write_bytes(wav_bytes)
        with wave.open(str(tmp_wav), "rb") as wf:
            speech_dur = wf.getnframes() / float(wf.getframerate())

        if shutil.which("ffmpeg"):
            subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-i", str(tmp_wav),
                    "-af", "apad=pad_dur=0.5",
                    "-codec:a", "libmp3lame", "-b:a", "64k",
                    str(out_mp3),
                ],
                check=True,
                timeout=20,
            )
            tmp_wav.unlink(missing_ok=True)
            duration = float(MP3(str(out_mp3)).info.length)
        else:
            tmp_wav.replace(out_mp3)
            duration = speech_dur

        return round(duration, 2), proportional_cues(lines, speech_dur)
    except Exception as exc:
        print(f"  Gemini TTS failed: {exc}", flush=True)
        tmp_wav.unlink(missing_ok=True)
        return None


async def synthesize_edge_fallback(
    text: str, lines: list[str], out_path: Path, voice: str, rate: str
) -> tuple[float, list]:
    out_path.parent.mkdir(parents=True, exist_ok=True)

    async def _run():
        try:
            comm = edge_tts.Communicate(text, voice, rate=rate, boundary="SentenceBoundary")
        except TypeError:
            comm = edge_tts.Communicate(text, voice, rate=rate)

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

    cues, audio_chunks = await asyncio.wait_for(_run(), timeout=20)
    raw_mp3 = out_path.with_suffix(".raw.mp3")
    raw_mp3.write_bytes(bytes(audio_chunks))
    speech_dur = float(MP3(str(raw_mp3)).info.length)

    if shutil.which("ffmpeg"):
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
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
        cues = proportional_cues(lines, speech_dur)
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
                timeout=20_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        if api_key
        else None
    )

    if not bulletin_only and AUDIO_ROOT.exists():
        shutil.rmtree(AUDIO_ROOT)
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

    for freq, info in STATIONS.items():
        existing_mixed = load_existing_mixed(freq)
        custom_raw = load_custom_entries(freq)

        if bulletin_only:
            mixed = [x for x in existing_mixed if not x.get("is_custom_repeat")]
            scripts_to_synth = [(True, c) for c in custom_raw if c.get("is_bulletin")]
        else:
            songs = load_existing_songs(freq) if fast_mode else []
            if not songs:
                songs = fetch_youtube_songs(freq, info["playlist_id"])
            ai_raw = generate_absurd_scripts(info["name"], freq, SEGMENTS_PER_STATION)
            scripts_to_synth = [(True, c) for c in custom_raw] + [(False, a) for a in ai_raw]
            mixed = None

        bulletin = None
        repeat_item = None
        talk_items = []

        for idx, (is_custom, seg) in enumerate(scripts_to_synth):
            lines = seg["lines"]
            full_text = " ".join(lines)
            filename = f"{'custom' if is_custom else 'seg'}_{idx:02d}.mp3"
            rel_path = f"audio/{freq}/{filename}"
            out_path = Path(rel_path)

            print(f"[{freq}] Synthesizing {idx + 1}/{len(scripts_to_synth)} ({seg['label']})...", flush=True)
            res = None
            if audio_client and gemini_tts_failures < 2:
                try:
                    res = await run_daemon_with_timeout(
                        synthesize_gemini_tts, full_text, lines, out_path, info, audio_client, timeout_s=25.0
                    )
                except Exception as exc:
                    print(f"  Gemini TTS timed out/errored: {exc}", flush=True)
                if res is None:
                    gemini_tts_failures += 1

            if res is None:
                try:
                    res = await synthesize_edge_fallback(
                        full_text, lines, out_path, info["edge_voice"], info["rate"]
                    )
                except Exception as exc:
                    print(f"  Edge TTS failed for {freq} #{idx}: {exc}", flush=True)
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
            if is_custom and seg.get("is_bulletin"):
                if bulletin is None:
                    bulletin = {**item, "id": str(ts), "at": ts}
                if custom_repeat > 0:
                    repeat_item = {**item, "is_custom_repeat": True}
            else:
                talk_items.append(item)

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
            pos = time.time() % (est_total or 1)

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
