"""
Production Storytelling / Commentary Engine for YouTube Shorts.
Uses Google Gemini Native Audio TTS (default: 'Aoede' - lively, warm, realistic woman voice)
with Groq Whisper word-level timestamps for millisecond-synced Shorts captions,
subtle channel branding watermark, and ambient audio ducking.
Includes automatic fallback to edge-tts and proportional caption alignment if needed.
"""
import asyncio
import base64
import os
import random
import re
import shutil
import subprocess
import tempfile
import time

import requests

GEMINI_TTS_MODELS = [
    "gemini-2.5-flash-preview-tts",
    "gemini-3.8-flash-tts",
    "gemini-3.1-flash-tts-preview",
]

GEMINI_FALLBACK_VOICES = ["Aoede", "Vindemiatrix", "Sulafat"]

EDGE_FALLBACK_VOICES = [
    "en-US-AvaMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "en-GB-SoniaNeural",
]


def _probe_duration(file_path):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path,
    ]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT).decode("utf-8").strip()
        return float(out)
    except Exception:
        return 0.0


def _has_audio_stream(file_path):
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path,
    ]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT).decode("utf-8").strip()
        return bool(out)
    except Exception:
        return False


def _clean_script_for_tts(text):
    text = re.sub(r"\[[^\]]*\]", "", text or "")
    text = re.sub(r"\([^)]*\)", "", text)
    text = re.sub(r"[#*_`~]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _synthesize_gemini_tts(text, out_wav, gemini_key, preferred_voice="Aoede", style_prompt=None):
    if not gemini_key:
        raise RuntimeError("No GEMINI_API_KEY available for Gemini Native TTS.")

    if not style_prompt:
        style_prompt = (
            "Read the following YouTube Shorts narration aloud in a natural, soft yet lively and expressive woman's voice. "
            "Keep a crisp, upbeat, engaging conversational pace — warm, genuinely fascinated, and fun to listen to! "
            "Do NOT speak slowly or sleepily; keep natural energy and smooth flow like a popular viral Shorts storyteller:"
        )

    full_prompt = f"{style_prompt}\n\n{text}"

    voices = [preferred_voice] + [v for v in GEMINI_FALLBACK_VOICES if v != preferred_voice]
    last_err = None

    for model in GEMINI_TTS_MODELS:
        for voice in voices:
            payload = {
                "contents": [{"parts": [{"text": full_prompt}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": voice}
                        }
                    },
                },
            }
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"

            for attempt in range(3):
                try:
                    res = requests.post(url, json=payload, timeout=60)
                except Exception as req_err:
                    last_err = f"{model}/{voice} request error: {req_err}"
                    time.sleep(2 + attempt * 2)
                    continue

                if res.status_code == 200:
                    try:
                        candidates = res.json().get("candidates", [])
                        part = candidates[0]["content"]["parts"][0]["inlineData"]
                        pcm_bytes = base64.b64decode(part["data"])
                        if len(pcm_bytes) < 2000:
                            raise ValueError("Returned PCM audio too small.")
                        pcm_path = out_wav + ".pcm"
                        with open(pcm_path, "wb") as f:
                            f.write(pcm_bytes)
                        subprocess.run(
                            ["ffmpeg", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", pcm_path, out_wav],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                        )
                        os.remove(pcm_path)
                        print(f"[storyteller] Gemini Native TTS OK: model={model}, voice={voice}", flush=True)
                        return f"gemini:{model}:{voice}"
                    except Exception as parse_err:
                        last_err = f"{model}/{voice} parse error: {parse_err}"
                        break
                elif res.status_code in (429, 500, 503):
                    last_err = f"{model}/{voice} HTTP {res.status_code}: {res.text[:160]}"
                    backoff = (3 * (attempt + 1)) + random.uniform(0.5, 1.5)
                    print(f"[storyteller] Transient {res.status_code} on {model}/{voice}, retrying in {backoff:.1f}s...", flush=True)
                    time.sleep(backoff)
                    continue
                else:
                    last_err = f"{model}/{voice} HTTP {res.status_code}: {res.text[:160]}"
                    print(f"[storyteller] Skipping {model}/{voice}: HTTP {res.status_code}", flush=True)
                    break
            # Only try fallback voices if voice itself failed; if model returned 404/400, move to next model
            if last_err and "HTTP 404" in str(last_err):
                break

    raise RuntimeError(f"Gemini Native TTS failed across models: {last_err}")


async def _synthesize_edge_fallback_async(text, out_mp3, voice):
    import edge_tts

    communicate = edge_tts.Communicate(
        text=text,
        voice=voice,
        rate="+0%",
        boundary="WordBoundary",
    )
    word_events = []
    with open(out_mp3, "wb") as f:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                f.write(chunk["data"])
            elif ctype == "WordBoundary":
                start_s = chunk["offset"] / 10_000_000.0
                dur_s = chunk["duration"] / 10_000_000.0
                word_events.append({
                    "word": chunk["text"],
                    "start": start_s,
                    "end": start_s + max(dur_s, 0.08),
                })
    return word_events


def _get_word_timestamps_groq(audio_path, groq_key):
    if not groq_key:
        return []
    try:
        with open(audio_path, "rb") as af:
            res = requests.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {groq_key}"},
                files={"file": (os.path.basename(audio_path), af, "audio/wav")},
                data={
                    "model": "whisper-large-v3-turbo",
                    "response_format": "verbose_json",
                    "timestamp_granularities[]": "word",
                },
                timeout=30,
            )
        if res.status_code == 200:
            words = res.json().get("words", [])
            parsed = [
                {"word": w["word"].strip(), "start": float(w["start"]), "end": float(w["end"])}
                for w in words
                if w.get("word", "").strip()
            ]
            if parsed:
                print(f"[storyteller] Whisper word sync OK ({len(parsed)} words).", flush=True)
                return parsed
        else:
            print(f"[storyteller] Whisper sync HTTP {res.status_code}, using proportional fallback.", flush=True)
    except Exception as e:
        print(f"[storyteller] Whisper sync warning ({e}), using proportional fallback.", flush=True)
    return []


def _proportional_word_timings(clean_text, vo_dur):
    words = clean_text.split()
    if not words or vo_dur <= 0:
        return []
    total_chars = sum(max(len(w), 1) for w in words) or 1
    cur = 0.0
    events = []
    for w in words:
        w_dur = vo_dur * (max(len(w), 1) / total_chars)
        events.append({"word": w, "start": cur, "end": cur + max(w_dur, 0.08)})
        cur += w_dur
    return events


def _fmt_ass_time(sec):
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        cs = 99
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _esc_ass(text):
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def build_ass_subtitles(
    word_events,
    out_ass_path,
    video_duration,
    watermark="@zoewhitley",
    highlight_color="&H0000E5FF&",
    font_size=60,
):
    """
    Creates viral Shorts-style 2-3 word chunk ASS subtitles with active-word highlight,
    plus a subtle semi-transparent channel watermark in the safe top zone.
    """
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,DejaVu Sans,{int(font_size)},&H00FFFFFF,{highlight_color},&H00000000,&H90000000,-1,0,0,0,100,100,1,0,1,6,2,2,90,90,410,1
Style: Watermark,DejaVu Sans,32,&H66FFFFFF,&H66FFFFFF,&H77000000,&H00000000,-1,0,0,0,100,100,1,0,1,2,1,8,40,40,120,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]

    if watermark:
        wm_end = _fmt_ass_time(max(video_duration, 1.0))
        lines.append(f"Dialogue: 0,0:00:00.00,{wm_end},Watermark,,0,0,0,,{_esc_ass(watermark)}\n")

    chunks = []
    current = []
    for ev in word_events:
        w = ev["word"].strip()
        cur_chars = sum(len(x["word"]) + 1 for x in current)
        if current and (cur_chars + len(w) > 22):
            chunks.append(current)
            current = []
        current.append(ev)
        ends_clause = w.endswith((".", "!", "?", ";", ","))
        if len(current) >= 3 or (ends_clause and len(current) >= 2):
            chunks.append(current)
            current = []
    if current:
        chunks.append(current)

    for chunk in chunks:
        chunk_end = chunk[-1]["end"]
        for i, active_ev in enumerate(chunk):
            seg_start = active_ev["start"]
            seg_end = chunk[i + 1]["start"] if (i + 1) < len(chunk) else chunk_end
            if seg_end <= seg_start:
                seg_end = seg_start + 0.08
            if video_duration and seg_start >= video_duration:
                continue
            if video_duration and seg_end > video_duration:
                seg_end = video_duration

            parts = []
            for j, wev in enumerate(chunk):
                wtxt = _esc_ass(wev["word"].upper())
                if j == i:
                    parts.append("{\\c" + highlight_color + "\\fscx108\\fscy108}" + wtxt + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(wtxt)

            dialogue_text = " ".join(parts)
            lines.append(
                f"Dialogue: 1,{_fmt_ass_time(seg_start)},{_fmt_ass_time(seg_end)},Caption,,0,0,0,,{dialogue_text}\n"
            )

    with open(out_ass_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def apply_storytelling_edit(
    input_video_path,
    output_video_path,
    commentary_script,
    voice="Aoede",
    watermark="@zoewhitley",
    orig_audio_vol=0.16,
    vo_audio_vol=1.28,
    base_tempo=1.05,
    pitch_shift=1.03,
    studio_eq=True,
    highlight_color="&H0000E5FF&",
    font_size=60,
    gemini_key=None,
    groq_key=None,
    style_prompt=None,
):
    """
    Produces a fully transformed, realistic narrated & word-captioned Shorts video.
    """
    clean_text = _clean_script_for_tts(commentary_script)
    if not clean_text:
        raise ValueError("Commentary script is empty.")

    video_duration = _probe_duration(input_video_path)
    if video_duration <= 0:
        raise RuntimeError(f"Could not probe input video duration: {input_video_path}")

    has_orig_audio = _has_audio_stream(input_video_path)
    work_dir = tempfile.mkdtemp(prefix="storyteller_")
    try:
        vo_audio = os.path.join(work_dir, "voiceover.wav")
        ass_path = os.path.join(work_dir, "captions.ass")

        used_voice = None
        word_events = []

        # 1. Try ultra-realistic Google Gemini Native Audio TTS first
        gkey = gemini_key or os.environ.get("GEMINI_API_KEY", "").strip()
        try:
            used_voice = _synthesize_gemini_tts(
                clean_text, vo_audio, gkey, preferred_voice=voice, style_prompt=style_prompt
            )
        except Exception as gem_err:
            print(f"[storyteller] Gemini TTS unavailable ({gem_err}), falling back to edge-tts...", flush=True)
            vo_audio = os.path.join(work_dir, "voiceover.mp3")
            for evoice in EDGE_FALLBACK_VOICES:
                try:
                    word_events = asyncio.run(_synthesize_edge_fallback_async(clean_text, vo_audio, evoice))
                    if os.path.exists(vo_audio) and os.path.getsize(vo_audio) > 1000:
                        used_voice = f"edge:{evoice}"
                        break
                except Exception:
                    continue
            if not used_voice:
                raise RuntimeError("Both Gemini Native TTS and edge-tts failed.")

        vo_dur = _probe_duration(vo_audio)
        print(f"[storyteller] Raw VO duration: {vo_dur:.2f}s / Video: {video_duration:.2f}s ({used_voice})", flush=True)

        # 2. Get exact word timestamps (Groq Whisper for Gemini TTS, or existing edge-tts boundaries, or proportional fallback)
        if not word_events:
            grkey = groq_key or os.environ.get("GROQ_API_KEY", "").strip()
            word_events = _get_word_timestamps_groq(vo_audio, grkey)
        if not word_events:
            word_events = _proportional_word_timings(clean_text, vo_dur)

        # 3. Compute lively pacing & ensure entire narration fits cleanly inside video duration
        delay_s = 0.20
        avail = max(2.8, video_duration - 0.55)
        needed_tempo = (vo_dur / avail) if vo_dur > avail else 1.0
        tempo = max(float(base_tempo), needed_tempo)
        tempo = min(1.30, tempo)

        adj_words = [
            {
                "word": w["word"],
                "start": (w["start"] / tempo) + delay_s,
                "end": (w["end"] / tempo) + delay_s,
            }
            for w in word_events
        ]

        build_ass_subtitles(
            adj_words,
            ass_path,
            video_duration,
            watermark=watermark,
            highlight_color=highlight_color,
            font_size=font_size,
        )

        os.makedirs(os.path.dirname(os.path.abspath(output_video_path)), exist_ok=True)

        vf = (
            "scale=1080:1920:force_original_aspect_ratio=decrease,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
            "setsar=1,"
            "eq=contrast=1.04:saturation=1.08,"
            "ass=captions.ass"
        )

        delay_ms = int(delay_s * 1000)
        vo_filters = ["aresample=24000"]
        p_shift = max(0.92, min(1.08, float(pitch_shift or 1.0)))
        if abs(p_shift - 1.0) > 0.002:
            new_sr = int(round(24000 * p_shift))
            vo_filters.append(f"asetrate={new_sr}")
            vo_filters.append("aresample=24000")
            eff_atempo = max(0.85, min(1.35, tempo / p_shift))
        else:
            eff_atempo = tempo

        if abs(eff_atempo - 1.0) > 0.005:
            vo_filters.append(f"atempo={eff_atempo:.4f}")

        if studio_eq:
            vo_filters.extend([
                "highpass=f=85",
                "equalizer=f=220:t=q:w=1.2:g=2.5",
                "equalizer=f=4800:t=q:w=1.5:g=2.0",
                "acompressor=threshold=-18dB:ratio=2.5:attack=10:release=120",
            ])

        vo_filters.append(f"adelay={delay_ms}|{delay_ms}")
        vo_filters.append(f"volume={vo_audio_vol}")
        vo_chain = f"[1:a]{','.join(vo_filters)}[vo]"

        if has_orig_audio:
            af = (
                f"[0:a]volume={orig_audio_vol}[bg];"
                f"{vo_chain};"
                "[bg][vo]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,"
                "alimiter=limit=0.95[aout]"
            )
        else:
            af = f"{vo_chain};[vo]alimiter=limit=0.95[aout]"

        cmd = [
            "ffmpeg", "-y",
            "-i", os.path.abspath(input_video_path),
            "-i", os.path.abspath(vo_audio),
            "-filter_complex", f"[0:v]{vf}[vout];{af}",
            "-map", "[vout]",
            "-map", "[aout]",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-r", "30",
            "-c:a", "aac",
            "-b:a", "160k",
            "-t", f"{video_duration:.3f}",
            "-movflags", "+faststart",
            os.path.abspath(output_video_path),
        ]

        print(f"[storyteller] Rendering realistic narrated Short ({video_duration:.1f}s, tempo={tempo:.2f}x)...", flush=True)
        res = subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg storytelling render failed:\n{res.stderr[-1500:]}")

        out_size = os.path.getsize(output_video_path)
        final_vo_dur = vo_dur / tempo
        print(
            f"[storyteller] Render complete! Voice={used_voice} | VO={final_vo_dur:.1f}s | Output={out_size/1024/1024:.2f}MB",
            flush=True,
        )
        return {
            "output_path": output_video_path,
            "voice_used": used_voice,
            "voiceover_duration": final_vo_dur,
            "video_duration": video_duration,
            "word_count": len(adj_words),
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
