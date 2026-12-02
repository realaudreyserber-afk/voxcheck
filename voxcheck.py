#!/usr/bin/env python3
"""voxcheck - does your voice-over actually say your script?

Transcribes the audio track of a video (or an audio file) locally with Whisper,
then checks, line by line, how much of each scripted line is really heard.

    python voxcheck.py video.mp4 script.txt
    python voxcheck.py video.mp4 subtitles.srt --lang fr
    python voxcheck.py video.mp4 script.txt --mutation     # prove the check can fail

Exit codes: 0 = every line found, 3 = at least one line to listen to again,
1 = error, 2 = invalid command line (from argparse). With --mutation the file
is not judged: 0 = mutation caught, 1 = not caught (or error); run again
without --mutation for the verdict.
The tool POINTS at where to listen; it does not conclude for you.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

__version__ = "0.1.0"

EXIT_OK, EXIT_ERROR, EXIT_RELISTEN = 0, 1, 3
MUTATION_LINE = "Purple elephants quietly repair seventeen bicycles under the northern lighthouse every winter."
FRENCH_PLURALS = {"vingts": "vingt", "cents": "cent"}


# ---------------------------------------------------------------- text ----

def _base_lang(lang: str | None) -> str | None:
    return re.split(r"[-_]", lang.strip().lower())[0] if lang and lang.strip() else None


def _number_words(n: int, lang: str | None, to: str = "cardinal") -> list[str] | None:
    """Spell an integer in `lang` (needs the optional num2words package)."""
    if not lang or not lang.strip():
        return None
    try:
        from num2words import num2words
    except ImportError:
        return None
    cleaned = lang.strip()
    parts = re.split(r"[-_]", cleaned)
    # num2words knows "fr_BE" (septante) and "pt_BR", but reads "fr-BE" as the French of France
    region = f"{parts[0].lower()}_{parts[1].upper()}" if len(parts) > 1 and parts[0] and parts[1] else None
    for code in dict.fromkeys(c for c in (region, cleaned, cleaned.lower(), _base_lang(cleaned)) if c):
        try:
            return _tokens(num2words(n, lang=code, to=to))
        except NotImplementedError:
            continue
        except Exception:                       # num2words fails in odd ways on absurd numbers
            return None
    return None


def _tokens(text: str) -> list[str]:
    """Lower-case, strip accents, keep letters and digits."""
    text = unicodedata.normalize("NFD", text.lower().replace("\u0153", "oe").replace("\u00e6", "ae"))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    # the vowel signs of Indic scripts (category Mc) belong to their word, though \w does not see them
    return ["".join(run) for keep, run in itertools.groupby(
        text, lambda c: c.isalnum() or unicodedata.category(c) in ("Mc", "Me")) if keep]


CURRENCY = {"$": "dollars", "\u20ac": "euros"}
MAGNITUDE = r"(?i:thousand|million|billion|trillion|mille|millions?|milliards?)"
PERCENT = {"fr": "pour cent", "en": "percent", "es": "por ciento", "it": "per cento", "pt": "por cento",
           "de": "prozent"}
ORDINAL_SUFFIXES = {"fr": ("er", "re", "ere", "e", "eme", "ieme"), "en": ("st", "nd", "rd", "th")}
SPELL_MAX_DIGITS = {"am": 6}                    # num2words never returns on some 7-digit numbers in Amharic


def normalize(text: str, lang: str | None = None) -> list[str]:
    """Text -> comparable tokens. Whisper writes "$120" where a script says
    "one hundred and twenty dollars": numbers and currency signs are spelled
    out so both sides agree."""
    for sign, name in CURRENCY.items():         # "$120" / "120 $" -> "120 dollars", "$2 million" -> "2 million dollars"
        text = re.sub(re.escape(sign) + r"\s?(\d(?:[\d.,]|\s(?=\d{3}(?!\d)))*\d|\d)(\s+" + MAGNITUDE + r"\b)?",
                      lambda m: f"{m.group(1)}{m.group(2) or ''} {name} ", text)
        text = text.replace(sign, f" {name} ")
    base = _base_lang(lang)
    text = text.replace("%", f" {PERCENT.get(base or '', '')} ")
    # "10 000" / "10,000" -> 10000, but not "2026, 500" nor "1 000. 500": the same rule as for the heard words
    text = re.sub(r"(?<![\d.,])(\d{1,3})((?:[ \u00a0\u2007\u2009\u202f.,'\u2019]\d{3}){1,3})(?!\d)",
                  lambda m: m.group(1) + re.sub(r"\D", "", m.group(2)), text)
    ordinals = ORDINAL_SUFFIXES.get(base or "", ())
    # num2words reads a code it does not know by its first two letters: "amh" and "amharic" are "am" there
    limit = SPELL_MAX_DIGITS.get(base if base in SPELL_MAX_DIGITS else (base or "")[:2], 300)
    out = []
    for word in _tokens(text):
        ordinal = re.fullmatch(r"(\d+)([^\W\d_]+)", word)
        if ordinal and any(ordinal.group(2) in group for group in ORDINAL_SUFFIXES.values()):
            # "1er", "2nd": in words when the language and num2words allow it, else as written
            digits = ordinal.group(1)
            spelled = _number_words(int(digits), lang, "ordinal") \
                if ordinal.group(2) in ordinals and len(digits) <= limit else None
            out += spelled if spelled else [word]
            continue
        parts = re.findall(r"\d+|\D+", word)    # "21h30", "5km": the same words as "21 h 30", "5 km"
        if not all(p.isdecimal() or p.isalpha() for p in parts):
            parts = [word]
        for part in parts:
            spelled = _number_words(int(part), lang) if part.isdecimal() and len(part) <= limit else None
            out += spelled if spelled else [part]
    if base == "fr":
        out = [FRENCH_PLURALS.get(w, w) for w in out]
    return out


# -------------------------------------------------------------- script ----

def _as_float(value, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number, not bool")
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} must be a number, got {value!r}") from None
    if num != num or abs(num) == float("inf"):
        raise ValueError(f"{label} must be a finite number")
    return num


def _clock(stamp: str) -> float:
    parts = stamp.replace(",", ".").split(":")
    return sum(float(p) * 60 ** k for k, p in enumerate(reversed(parts)))


# stage directions such as [pause], [Music] or <break time="1s"/> are not spoken
DIRECTIONS = re.compile(r"\[[^\[\]\n]*\]|<[^<>\n]*>")


def _read_subtitles(text: str, source: str = "the subtitles", numbered: bool = True) -> list[dict]:
    """`numbered`: SRT, where every cue has a number. A WebVTT identifier is optional, so there a last
    line of digits before the next cue, with no blank line between them, is spoken text ("4096")."""
    lines, used, stamped = [], set(), False
    stamp = re.compile(r"^[ \t]*(\d+:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)[ \t]*-->[ \t]*"
                       r"(\d+:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)[^\n]*", re.M)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for chunk in re.split(r"\n[ \t]*\n+", normalized):
        if re.match(r"^NOTE(?:\s|$)", chunk.lstrip()):
            continue
        found = list(stamp.finditer(chunk))
        stamped = stamped or bool(found)
        head = chunk[:found[0].start()].strip().splitlines() if found else []
        # cue number or identifier; the lines that follow WEBVTT in its block are its header, never an identifier
        ident = head[-1].strip() if head and not head[0].startswith("WEBVTT") else ""
        for k, m in enumerate(found):
            body, next_ident = chunk[m.end():found[k + 1].start() if k + 1 < len(found) else len(chunk)], ""
            number = re.search(r"\n[ \t]*(\d+)[ \t]*\n?$", body) if numbered and k + 1 < len(found) else None
            if number:                          # no blank line before the next cue: its number ends this text
                body, next_ident = body[:number.start()], number.group(1)
            body = DIRECTIONS.sub(" ", re.sub(r"<[^<>]+>|\{[^{}]+\}", "", body).replace("\n", " "))
            body = html.unescape(body).strip()
            if _tokens(body):
                start, end = _clock(m.group(1)), _clock(m.group(2))
                line_id = ident if ident and ident not in used else next(
                    f"{n:03d}" for n in itertools.count(len(lines) + 1) if f"{n:03d}" not in used)
                if end < start:
                    raise ValueError(f"line {line_id} in {source}: end ({end}) is before start ({start})")
                used.add(line_id)
                lines.append({"id": line_id, "text": body, "start": start, "end": end})
            ident = next_ident
    if not stamped:
        raise ValueError(f"no subtitle timestamp recognised in {source}")
    return lines


def _read_text(path: Path) -> str:
    """UTF-8 text, or UTF-16 with its byte order mark (what a > redirection writes in Windows PowerShell 5.1)."""
    try:
        with path.open("rb") as handle:
            utf16 = handle.read(2) in (b"\xff\xfe", b"\xfe\xff")
        return path.read_text(encoding="utf-16" if utf16 else "utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8 text: save it as UTF-8") from None


TEXT_SUFFIXES = (".txt", ".text", ".md", "")


def read_script(path: str | Path) -> list[dict]:
    """Read a script. Returns [{"id", "text", "start"?, "end"?}].

    .txt        one spoken line per non-empty line (no timing needed; also .md, .text or no extension);
                a line that STARTS with # is a comment, there is no end-of-line comment
    .srt .vtt   subtitles (timed)
    .json       a list, or {"lines": [...]}, of {"text", "start", "end"|"duration", "id"}
    In all of them, [stage directions] and <tags> are not spoken and are ignored.
    """
    path = Path(path)
    if path.is_dir():
        raise IsADirectoryError(f"expected a file, got a directory: {path}")
    suffix = path.suffix.lower()
    if suffix not in (".srt", ".vtt", ".json") + TEXT_SUFFIXES:   # .ass, .sbv... would be read as plain lines
        raise ValueError(f"unsupported script format {suffix!r}: use .txt, .srt, .vtt or .json "
                         f"(the arguments are MEDIA then SCRIPT): {path}")
    text = _read_text(path)
    if suffix in (".srt", ".vtt"):
        lines = _read_subtitles(text, str(path), numbered=suffix == ".srt")
    elif suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as err:
            raise ValueError(f"invalid JSON in {path}: {err}") from None
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("lines") if "lines" in data else data.get("lignes")
            if items is None:
                items = []
        else:
            raise ValueError(f"invalid script JSON in {path}: expected a list or an object with 'lines'")
        if not isinstance(items, list):
            raise ValueError(f"invalid script JSON in {path}: 'lines' must be a list")
        lines = []
        for n, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise ValueError(f"invalid script item #{n} in {path}: expected an object")
            body = item.get("text")
            if body is None:
                body = item.get("texte")
            if body is None:
                continue
            if not isinstance(body, str):
                raise ValueError(f"invalid script item #{n} in {path}: 'text' must be a string")
            body = DIRECTIONS.sub(" ", body).strip()
            if not _tokens(body):
                continue
            raw_id = item.get("id")
            line_id = f"{len(lines) + 1:03d}" if raw_id is None else str(raw_id)
            start = item.get("start")
            if start is None:
                start = item.get("t")
            end = item.get("end")
            duration = item.get("duration")
            if duration is None:
                duration = item.get("d")
            line = {"id": line_id, "text": body}
            if start is not None:
                start_f = _as_float(start, f"line {line_id} start in {path}")
                if end is not None:
                    end_f = _as_float(end, f"line {line_id} end in {path}")
                elif duration is not None:
                    end_f = start_f + _as_float(duration, f"line {line_id} duration in {path}")
                else:
                    end_f = None
                if end_f is not None:
                    if end_f < start_f:
                        raise ValueError(f"line {line_id} in {path}: end ({end_f}) is before start ({start_f})")
                    line.update(start=start_f, end=end_f)
                else:
                    line["start"] = start_f     # not timed without an end: kept so that main can say so
            lines.append(line)
    else:
        rows = [DIRECTIONS.sub(" ", r).strip() for r in text.splitlines() if not r.lstrip().startswith("#")]
        lines = [{"id": f"{n:03d}", "text": r} for n, r in enumerate((r for r in rows if _tokens(r)), 1)]
    if not lines:
        raise ValueError(f"no spoken line found in {path}")
    return lines


# ---------------------------------------------------------- transcript ----

def _cache_dir() -> Path:
    base = os.environ.get("VOXCHECK_CACHE") or os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    path = Path(base) / "voxcheck"
    path.mkdir(parents=True, exist_ok=True)
    return path


RATE = 16000
_MODELS: dict = {}


def _run_ffmpeg(cmd: list[str]) -> None:
    """Run ffmpeg. Windows looks for a bare command name in the current folder before the PATH: an
    ffmpeg.exe left next to a downloaded video must not run (as for the DLLs, below). The setting is
    put back as it was afterwards."""
    name = "NoDefaultCurrentDirectoryInExePath"
    set_here = os.name == "nt" and name not in os.environ
    if set_here:
        os.environ[name] = "1"
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg not found: install it and put it on your PATH") from None
    except subprocess.CalledProcessError as err:
        raise RuntimeError("ffmpeg could not read the audio: "
                           + err.stderr.decode(errors="replace").strip()[:300]) from None
    finally:
        if set_here:
            os.environ.pop(name, None)


def load_audio(media: str | Path):
    """Audio track as 16 kHz mono float32 samples. Decoded by ffmpeg, read by
    us: no dependency on whichever audio library the speech engine ships."""
    import wave

    try:
        import numpy as np
    except ImportError:
        raise RuntimeError("numpy is missing: pip install numpy (it comes with faster-whisper or openai-whisper; "
                           "no engine yet? pip install faster-whisper), or pass your own transcript with --transcript"
                           ) from None
    with tempfile.TemporaryDirectory(prefix="voxcheck-") as tmp:
        wav = Path(tmp) / "audio.wav"
        _run_ffmpeg(["ffmpeg", "-y", "-v", "error", "-i", str(media), "-vn", "-ac", "1", "-ar", str(RATE),
                     "-c:a", "pcm_s16le", str(wav)])
        with wave.open(str(wav), "rb") as handle:
            samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
    return samples.astype(np.float32) / 32768.0


def _find_gpu_libraries() -> None:
    """On Windows the cuBLAS / cuDNN wheels (pip install nvidia-cublas-cu12
    nvidia-cudnn-cu12) put their DLLs in site-packages/nvidia/*/bin, where
    nothing looks for them. Put those folders on the search path."""
    if os.name != "nt" or _MODELS.get("gpu-libraries"):
        return
    _MODELS["gpu-libraries"] = True
    for entry in sys.path:
        if not entry or not Path(entry).is_absolute():
            continue                            # never load a DLL from the current directory
        for folder in Path(entry).glob("nvidia/*/bin"):
            os.environ["PATH"] = str(folder) + os.pathsep + os.environ.get("PATH", "")
            try:
                os.add_dll_directory(str(folder))
            except OSError:
                pass


GPU_ERROR = re.compile(r"cuda|cublas|cudnn|nvrtc|nvidia|gpu|\.dll\b|\.so\b", re.I)


def _run_whisper(audio, model: str, lang: str | None, engine: str, device: str,
                 offset: float = 0.0) -> tuple[list[dict], str, str]:
    """Samples -> (words, detected language, engine used). `offset` shifts the
    timings when `audio` is a slice of a longer file."""
    if engine not in ("auto", "faster-whisper", "whisper"):
        raise ValueError(f"unknown engine: {engine!r} (expected 'auto', 'faster-whisper', or 'whisper')")
    whisper_lang = _base_lang(lang)
    if engine in ("auto", "faster-whisper"):
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            if engine != "auto":
                raise RuntimeError("faster-whisper is not installed: pip install faster-whisper") from None
        else:
            def run(on: str):
                key = ("faster-whisper", model, on)
                if key not in _MODELS:
                    try:
                        # A model already on disk is used without any network call: a model server that stops
                        # answering would otherwise hang the check (measured: 12 minutes, still waiting).
                        _MODELS[key] = WhisperModel(model, device=on, local_files_only=True)
                    except Exception:
                        _MODELS[key] = WhisperModel(model, device=on)     # not on disk yet: downloaded once
                segments, info = _MODELS[key].transcribe(audio, language=whisper_lang, word_timestamps=True)
                return [{"word": w.word.strip(), "start": round(w.start + offset, 3),
                         "end": round(w.end + offset, 3)} for s in segments for w in s.words or []], info.language

            device = _MODELS.get(("device", device), device)
            if device != "cpu":
                _find_gpu_libraries()
            try:
                words, detected = run(device)
            except (RuntimeError, OSError) as err:  # typically: cuBLAS / cuDNN libraries not found
                # Only a failure of the card moves to the CPU. A model missing offline, a bad model name...
                # would fail the same way there, and their own message says what to do.
                if device == "cpu" or not GPU_ERROR.search(str(err)):
                    raise
                hint = "GPU not usable (" + str(err).strip()[:120] + "). pip install nvidia-cublas-cu12 nvidia-cudnn-cu12"
                if device != "auto":
                    raise RuntimeError(hint + "   or use --device cpu") from None
                _print("note: " + hint + " ; continuing on the CPU", file=sys.stderr)
                _MODELS[("device", "auto")] = "cpu"
                words, detected = run("cpu")
            return words, detected, "faster-whisper"
    try:
        import whisper
    except ImportError:
        if engine == "whisper":
            raise RuntimeError("openai-whisper is not installed: pip install openai-whisper") from None
        raise RuntimeError("no speech engine found: pip install faster-whisper   (or openai-whisper), "
                           "or pass your own transcript with --transcript") from None
    key = ("openai-whisper", model, device)
    if key not in _MODELS:
        _MODELS[key] = whisper.load_model(model, device=None if device == "auto" else device)
    result = _MODELS[key].transcribe(audio, language=whisper_lang, word_timestamps=True, verbose=None)
    words = [{"word": w["word"].strip(), "start": round(float(w["start"]) + offset, 3),
              "end": round(float(w["end"]) + offset, 3)} for s in result["segments"] for w in s.get("words", [])]
    return words, result.get("language") or (whisper_lang or ""), "openai-whisper"


def _cache_file(media: Path, model: str, lang: str | None, engine: str) -> Path:
    stat = media.stat()
    key = hashlib.sha1(f"{media}|{stat.st_mtime_ns}|{stat.st_size}|{model}|{lang}|{engine}".encode()).hexdigest()[:20]
    return _cache_dir() / f"{key}.json"


def transcribe(media: str | Path, model: str = "small", lang: str | None = None, engine: str = "auto",
               device: str = "auto", use_cache: bool = True) -> dict:
    """Transcribe with word timings. The cache key includes the file's date and
    size: a video rendered again under the same name is never judged on the
    old transcript. The cache keeps this first transcript only, never one
    repaired by the second pass. use_cache=False neither reads nor writes it."""
    media = Path(media).resolve()
    cached = None
    if use_cache:
        try:
            cached = _cache_file(media, model, lang, engine)
        except OSError:
            pass
    if cached is not None and cached.exists():
        try:
            data = json.loads(cached.read_text(encoding="utf-8"))
            # without the mark, it may be a transcript repaired by an older version: transcribed again
            if isinstance(data, dict) and isinstance(data.get("words"), list) and "engine" in data and "model" in data \
                    and data.pop("first_pass", None) is True:
                data["cached"] = True
                return data
        except (OSError, ValueError, TypeError):
            pass
    words, detected, used = _run_whisper(load_audio(media), model, lang, engine, device)
    data = {"words": words, "language": detected, "engine": used, "model": model}
    if cached is not None:
        try:
            # not if the file was replaced meanwhile: the key would not say which version was heard
            if _cache_file(media, model, lang, engine) == cached:
                cached.write_text(json.dumps(dict(data, first_pass=True), ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    data["cached"] = False
    return data


def listen_again(media: str | Path, lines: list[dict], data: dict, result: dict, model: str = "small",
                 lang: str | None = None, engine: str = "auto", device: str = "auto", margin: float = 1.5,
                 pad: float = 2.0, threshold: float = 0.7) -> list[tuple[float, float]]:
    """Second pass. On a long file, Whisper sometimes skips several seconds of
    speech (typically over music): the line is there but the transcript has a
    hole. Each flagged line is transcribed again on a slice of its own: from
    the line found before it to the line found after it, or its own time
    +/- (margin + pad) when timed. A slice that would be the whole file (no
    line found around the flagged ones) is skipped: it is the audio that the
    first pass already heard. What is heard in a slice replaces the words of
    that slice in `data["words"]`.
    A slice also covers neighbouring lines that were fine, and listening again
    can lose them: a slice is kept only if every line found before it is still
    found after it. Returns the slices that were listened to again."""
    flagged = [n for n, r in enumerate(result["lines"]) if not r["ok"]]
    if not flagged:
        return []
    audio = load_audio(media)
    total = len(audio) / RATE
    report = result["lines"]
    spans = []
    for n in flagged:
        if result["timed"]:
            a, b = lines[n]["start"] - margin - pad, lines[n]["end"] + margin + pad
        else:
            # From the start of the last line found before, to the end of the first line found after.
            # Not just the gap between them: a stray word matched across the hole can make a
            # neighbour look longer than it is, and the gap would then miss the missing speech.
            before = [r["start"] for r in report[:n] if r["ok"] and r["start"] is not None]
            after = [r["end"] for r in report[n + 1:] if r["ok"] and r["end"] is not None]
            a, b = (before[-1] if before else 0.0) - pad, (after[0] if after else total) + pad
        a, b = max(0.0, min(total, a)), max(0.0, min(total, b))
        if b - a > 0.2:
            spans.append((a, b))
    merged = []                                 # neighbouring flagged lines share one slice
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    # The whole file again would be the first pass again (same audio, same model): minutes for nothing.
    merged = [(a, b) for a, b in merged if a > 0.0 or b < total]
    words = data["words"]
    for a, b in merged:
        fresh, _, _ = _run_whisper(audio[int(a * RATE):int(b * RATE)], model, lang or data.get("language") or None,
                                   engine, device, offset=a)
        # A slice starts and ends in the middle of speech, and its first and last words come out
        # damaged: only its inside replaces the first transcript, not its edges.
        edge = min(1.0, max(0.0, pad) / 2, (b - a) / 4)
        lo, hi = (a + edge if a > 0 else a), (b - edge if b < total else b)

        def inside(w):
            return lo <= (w["start"] + w["end"]) / 2 <= hi

        replacement = sorted((w for w in fresh if inside(w)), key=lambda w: w["start"])
        if replacement:
            # The same word heard on both sides of an inner edge, its timing moved a little: keep it once.
            ends = (replacement[0], replacement[-1])
            kept = [w for w in words if not inside(w) and not any(
                w["start"] < r["end"] and r["start"] < w["end"] and _tokens(w["word"]) == _tokens(r["word"])
                for r in ends)]
            candidate = sorted(kept + replacement, key=lambda w: w["start"])
            after = check(lines, candidate, lang or data.get("language") or None, threshold, margin)["lines"]
            if all(new["ok"] for old, new in zip(report, after) if old["ok"]):
                words = candidate
    data["words"] = sorted(words, key=lambda w: w["start"])
    return merged


TRANSCRIPT_FORMAT = ('{"words": [{"word", "start", "end"}, ...]} (times in seconds), the same list alone, '
                     "or the JSON written by whisper --word_timestamps True")


def read_transcript(path: str | Path) -> dict:
    """Bring your own transcript: {"words": [{"word", "start", "end"}, ...]},
    the same list directly, or the JSON that the whisper command writes with
    --word_timestamps True (the words inside "segments")."""
    path = Path(path)
    if path.is_dir():
        raise IsADirectoryError(f"expected a file, got a directory: {path}")
    try:
        data = json.loads(_read_text(path))
    except json.JSONDecodeError as err:
        raise ValueError(f"invalid JSON in {path}: {err}") from None
    if isinstance(data, list):
        raw_words, raw_lang = data, None
    elif isinstance(data, dict) and "words" in data:
        raw_words, raw_lang = data["words"], data.get("language")
    elif isinstance(data, dict) and isinstance(data.get("segments"), list):
        segments = [s for s in data["segments"] if isinstance(s, dict)]
        if segments and not any("words" in s for s in segments):
            raise ValueError(f"no word timings in {path}: run whisper with --word_timestamps True")
        raw_words, raw_lang = [w for s in segments for w in (s.get("words") or [])], data.get("language")
    else:
        raise ValueError(f"invalid transcript in {path}: expected {TRANSCRIPT_FORMAT}")
    if raw_lang is not None and not isinstance(raw_lang, str):
        raise ValueError(f"invalid transcript in {path}: 'language' must be a string")
    lang = raw_lang or ""
    if not isinstance(raw_words, list):
        raise ValueError(f"invalid transcript in {path}: 'words' must be a list")
    words = []
    for n, item in enumerate(raw_words, 1):
        if not isinstance(item, dict) or "word" not in item or "start" not in item or "end" not in item:
            raise ValueError(f'invalid word #{n} in {path}: expected {{"word", "start", "end"}}')
        if not isinstance(item["word"], str):
            raise ValueError(f"invalid word #{n} in {path}: 'word' must be a string")
        words.append({
            "word": item["word"],
            "start": _as_float(item["start"], f"word #{n} start in {path}"),
            "end": _as_float(item["end"], f"word #{n} end in {path}"),
        })
    return {"words": words, "language": lang, "engine": "provided", "model": "", "cached": False}


# --------------------------------------------------------------- check ----

def _heard_tokens(words: list[dict], lang: str | None) -> list[tuple[str, float, float]]:
    """Normalised heard tokens, each with the time of the word it came from."""
    out, i = [], 0
    while i < len(words):
        text, start, end = words[i]["word"], words[i]["start"], words[i]["end"]
        # Whisper may split "$ 120" into two words: attach a standalone currency sign to the next number
        if text.strip() in CURRENCY and i + 1 < len(words) \
                and re.match(r"^[0-9]", words[i + 1]["word"].strip()):
            i += 1
            text, end = text.strip() + words[i]["word"].strip(), words[i]["end"]
        # Whisper may split "10 000" or "1 000 000" into several words: glue them back first
        lead = re.search(r"(?:^|[^0-9])([0-9]{1,3})$", text.rstrip())
        if lead:
            digits = len(lead.group(1))
            while digits <= 9 and i + 1 < len(words) \
                    and re.fullmatch(r"[0-9]{3}\W*", words[i + 1]["word"].strip()):
                i += 1
                piece = words[i]["word"].strip()
                text, end = text + piece, words[i]["end"]
                digits += 3
                if not piece[-1].isdecimal():
                    break
        # "$2" "million": keep the magnitude with its number, so that the currency name comes after both
        if text.strip()[:1] in CURRENCY and i + 1 < len(words) \
                and re.fullmatch(MAGNITUDE + r"\W*", words[i + 1]["word"].strip()):
            i += 1
            text, end = text.strip() + " " + words[i]["word"].strip(), words[i]["end"]
        out += [(tok, start, end) for tok in normalize(text, lang)]
        i += 1
    return out


def _join(items: list, text, vocabulary: set, glue) -> list:
    """"can not" on one side, "cannot" on the other: same words, different
    spelling. Wherever either side writes two neighbours as one word, both
    sides are brought to the one-word form."""
    out, i = [], 0
    while i < len(items):
        if i + 1 < len(items) and text(items[i]) + text(items[i + 1]) in vocabulary:
            out.append(glue(items[i], items[i + 1]))
            i += 2
        else:
            out.append(items[i])
            i += 1
    return out


NEAR_MAX_WORDS = 40     # a name or a homophone is a few words; comparing letters costs length x length
NEAR_OWN_LETTERS = 0.5  # a near match across lines: each line must find half of its own letters in it,
NEAR_OWN_MIN = 3        # and at least 3 of them (all of them below 3), or pass alone: "ah" finds an "a" in any name


def _score(expected: list[str], heard: list[str], drop_strays: bool = False, near: float = 0.7,
           owner: list[int] | None = None) -> tuple[list[float], dict[int, int], set[int], list[tuple[list, range]]]:
    """Align scripted tokens with heard tokens.

    Returns (credit per scripted token, heard index -> scripted index for the
    exact matches, heard indexes explained by the script, near-matched gaps).

    Exact matches are worth 1. Between two exact matches, what was heard in
    place of the missing scripted words is compared letter by letter: a
    foreign name spelled another way ("Vellmora di Quessa" / "velmora dikessa") or a
    homophone gets partial credit when the letters are close enough (`near`).
    `owner` gives the line of each scripted token: when a gap spans several
    lines, each line must find at least half of its own letters in what was
    heard, and at least three of them (all of them for a shorter line), unless
    its words are all heard as they are, in order, inside the gap. A line
    still under that floor is judged as it would be if its neighbour had been
    heard right: its letters against the whole heard words that hold them,
    at `near`. So two misheard names side by side keep their credit when each
    would keep it alone ("Lou" heard "lu"), a short "Ah." said between them
    keeps its own, and a missing "Voila." or "Ah." next to a misheard name
    does not take the name's credit.
    """
    matcher = difflib.SequenceMatcher(None, expected, heard, autojunk=False)
    blocks = [(b.a, b.b, b.size) for b in matcher.get_matching_blocks() if b.size]
    if drop_strays:
        # a lone word ("and", "the") matched in the middle of unrelated speech is a coincidence
        taken = {b + k for _, b, size in blocks for k in range(size)}
        blocks = [(a, b, size) for a, b, size in blocks
                  if size > 1 or b - 1 in taken or b + 1 in taken or len(heard) < 3]
    credit = [0.0] * len(expected)
    pair, explained, near_gaps = {}, set(), []
    for a, b, size in blocks:
        for k in range(size):
            credit[a + k] = 1.0
            pair[b + k] = a + k
            explained.add(b + k)
    edges = [(-1, -1, 1)] + blocks + [(len(expected), len(heard), 1)]
    for (a0, b0, n0), (a1, b1, _) in zip(edges, edges[1:]):
        gap_e, gap_h = range(a0 + n0, a1), range(b0 + n0, b1)
        if not gap_e or not gap_h or max(len(gap_e), len(gap_h)) > NEAR_MAX_WORDS:
            continue
        said = "".join(expected[i] for i in gap_e)
        letters = difflib.SequenceMatcher(None, said, "".join(heard[i] for i in gap_h), autojunk=False)
        ratio = letters.ratio()
        if ratio >= near:
            kept = list(gap_e)
            if owner is not None and len({owner[i] for i in gap_e}) > 1:
                # A missing line next to a misheard name must not share the name's credit.
                word_of = [k for k in gap_h for _ in heard[k]]      # heard letter -> the heard word it is in
                where = [None] * len(said)
                for blk in letters.get_matching_blocks():
                    where[blk.a:blk.a + blk.size] = [word_of[blk.b + k] for k in range(blk.size)]
                found, size, own, words, pos = {}, {}, {}, {}, 0
                for i in gap_e:
                    o, hs = owner[i], [h for h in where[pos:pos + len(expected[i])] if h is not None]
                    found[o] = found.get(o, 0) + len(hs)
                    size[o] = size.get(o, 0) + len(expected[i])
                    own[o] = own.get(o, "") + expected[i]
                    words.setdefault(o, set()).update(hs)
                    pos += len(expected[i])
                # A line heard word for word, in order, inside the gap keeps all its letters: its lone exact
                # match was set aside as a coincidence (a short "Ah." said between two misheard names).
                said_words = [heard[h] for h in gap_h]
                for o in found:
                    rest = iter(said_words)
                    if all(any(w == t for w in rest) for t in (expected[i] for i in gap_e if owner[i] == o)):
                        found[o] = size[o]

                def own_credit(o):
                    if found[o] < NEAR_OWN_LETTERS * size[o]:
                        return False
                    if found[o] >= min(size[o], NEAR_OWN_MIN):
                        return True
                    # Under the floor ("ah" finds an "a" in a name): judged as it would be if its neighbour had
                    # been heard right, its letters against the whole heard words that hold them ("lou"/"lu": 80 %).
                    span = "".join(heard[k] for k in range(min(words[o]), max(words[o]) + 1))
                    return difflib.SequenceMatcher(None, own[o], span, autojunk=False).ratio() >= near

                keep = {o: own_credit(o) for o in found}
                kept = [i for i in gap_e if keep[owner[i]]]
            for i in kept:
                credit[i] = ratio
            explained.update(gap_h)
            if kept:
                near_gaps.append((kept, gap_h))
    return credit, pair, explained, near_gaps


def check(lines: list[dict], words: list[dict], lang: str | None = None, threshold: float = 0.7,
          margin: float = 1.5, extra_min: int = 4, extra_seconds: float = 1.0) -> dict:
    """Compare scripted lines with heard words.

    Timed lines (start/end) are looked for around their own moment (+/- margin).
    Untimed lines are aligned, in order, against the whole transcript.
    Returns {"lines": [...], "extra": [...], "relisten": [ids], "ok": bool}.
    """
    heard = _heard_tokens(words, lang)
    expected_per_line = [normalize(line["text"], lang) for line in lines]
    known = {t for t, _, _ in heard} | {t for toks in expected_per_line for t in toks}
    expected_per_line = [_join(toks, lambda t: t, known, lambda a, b: a + b) for toks in expected_per_line]
    heard = _join(heard, lambda h: h[0], known, lambda a, b: (a[0] + b[0], a[1], b[2]))
    heard_tokens = [t for t, _, _ in heard]
    timed = bool(lines) and all("start" in line and "end" in line for line in lines)

    # one global alignment: used to score untimed lines and to spot extra speech (timed lines: in time order)
    flat, owner = [], []
    for n in (sorted(range(len(lines)), key=lambda k: lines[k]["start"]) if timed else range(len(lines))):
        flat += expected_per_line[n]
        owner += [n] * len(expected_per_line[n])
    credit, pair, explained, near_gaps = _score(flat, heard_tokens, drop_strays=True, owner=owner)
    matched = [[] for _ in lines]                   # heard indexes matched (exact or near), per line
    for h, e in pair.items():
        matched[owner[e]].append(h)
    for gap_e, gap_h in near_gaps:
        owners = {owner[i] for i in gap_e}
        if len(owners) == 1:
            matched[next(iter(owners))].extend(gap_h)
        else:
            for k, h in enumerate(gap_h):
                e = gap_e[k * len(gap_e) // len(gap_h)]
                matched[owner[e]].append(h)
            for j, e in enumerate(gap_e):
                if not matched[owner[e]]:
                    matched[owner[e]].append(gap_h[j * len(gap_h) // len(gap_e)])
    first = [0]
    for toks in expected_per_line:
        first.append(first[-1] + len(toks))

    report = []
    for n, line in enumerate(lines):
        expected = expected_per_line[n]
        if timed:
            lo, hi = line["start"] - margin, line["end"] + margin
            window = [(t, s, e) for t, s, e in heard if lo <= (s + e) / 2 <= hi]
            found = sum(_score(expected, [t for t, _, _ in window])[0])
            heard_text = " ".join(t for t, _, _ in window)
            start, end = line["start"], line["end"]
        else:
            idx = sorted(matched[n])
            found = sum(credit[first[n]:first[n + 1]])
            heard_text = " ".join(heard_tokens[i] for i in range(idx[0], idx[-1] + 1)) if idx else ""
            start = heard[idx[0]][1] if idx else None
            end = heard[idx[-1]][2] if idx else None
        share = found / len(expected) if expected else 1.0
        # Partial credits are sums of floats: six words at 0.7 add up to 0.69999... A share that is the
        # threshold counts as found; and the share is rounded DOWN, so that a line to listen to again
        # never shows the threshold itself.
        report.append({"id": line["id"], "text": line["text"], "start": start, "end": end,
                       "share": math.floor(share * 1000 + 1e-9) / 1000, "ok": share >= threshold - 1e-9,
                       "heard": heard_text})

    # speech that matches nothing in the script: a stray sentence, a line said twice...
    extra, run = [], []
    for i in range(len(heard) + 1):
        if i < len(heard) and i not in explained:
            run.append(i)
            continue
        length = heard[run[-1]][2] - heard[run[0]][1] if run else 0.0
        # Words heard where scripted words are missing are most likely those same words, misheard:
        # only what is said IN ADDITION to the script counts as extra.
        missing = (pair.get(run[-1] + 1, len(flat)) - pair.get(run[0] - 1, -1) - 1) if run else 0
        # At least a second long, and no faster than anyone can speak: near a long silence Whisper
        # sometimes stamps a whole sentence onto one instant, which is a timing glitch, not speech.
        if len(run) - max(0, missing) >= extra_min and length >= extra_seconds and length > 0 and len(run) / length <= 8:
            extra.append({"start": heard[run[0]][1], "end": heard[run[-1]][2],
                          "heard": " ".join(heard_tokens[j] for j in run)})
        run = []

    relisten = [r["id"] for r in report if not r["ok"]]
    return {"lines": report, "extra": extra, "relisten": relisten, "timed": timed,
            "threshold": threshold, "ok": not relisten}


# ------------------------------------------------- optional second ear ----

GEMINI_PROMPT = """You are an audio quality controller. LISTEN to the attached audio (do not guess from any text).
1. Transcribe word for word what is said, with an mm:ss timestamp at the start of each sentence. Write [unintelligible] where you cannot understand, and describe what you hear.
2. List every DEFECT you hear, each with its timestamp: a sentence or fragment said twice (repetition), unintelligible speech or gibberish, a mispronounced word (give the expected word and what is heard), an abrupt cut, a voice that changes speaker or timbre, a stray noise, an abnormal silence (over 1.5 s inside a sentence), music covering the voice.
3. {extra}
Answer ONLY in JSON: {{"transcript": [{{"t": "mm:ss", "text": "..."}}], "defects": [{{"t": "mm:ss", "type": "repetition|unintelligible|pronunciation|cut|voice|noise|silence|music|script_mismatch", "excerpt": "...", "severity": "blocking|to_check|minor"}}], "verdict": "ok|defect", "summary": "one sentence"}}"""
GEMINI_MAX_SECONDS = 600
GEMINI_MAX_CHARS = 12000


def _gemini_key() -> str:
    """The key, without the line end that a file or Get-Content -Raw leaves at its end. Never quoted."""
    key = (os.environ.get("GEMINI_API_KEY") or "").strip() or (os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("set GEMINI_API_KEY (or GOOGLE_API_KEY) to use --second-ear")
    if any(c.isspace() or not c.isprintable() for c in key):
        raise RuntimeError("GEMINI_API_KEY (or GOOGLE_API_KEY) contains a space or a control character: "
                           "set it again without them")
    return key


def second_ear(media: str | Path, script_text: str | None = None, start: float | None = None,
               end: float | None = None) -> dict:
    """Ask Gemini (multimodal) to listen. Hears what Whisper cannot: stray music,
    a changing voice, noise. Needs GEMINI_API_KEY (or GOOGLE_API_KEY);
    VOXCHECK_GEMINI_MODEL names the model tried first. Sends the audio (10
    minutes at most) and the first GEMINI_MAX_CHARS characters of the script.
    It is a second opinion, not a judge: on long audio with wanted silences it
    can invent defects."""
    key = _gemini_key()
    try:
        return _ask_gemini(key, media, script_text, start, end)
    except Exception as err:                    # an error message must never carry the key, even escaped
        text = hidden = str(err)
        raw = (os.environ.get("GEMINI_API_KEY"), os.environ.get("GOOGLE_API_KEY"))
        for value in {key} | {v for v in raw if v and v.strip()}:
            for form in sorted({value, value.strip(), repr(value)[1:-1], repr(value.encode("utf-8", "replace"))[2:-1]},
                               key=len, reverse=True):
                if len(form.strip()) >= 4:
                    hidden = hidden.replace(form, "***")
        if hidden == text:
            raise
        raise RuntimeError(hidden if type(err) is RuntimeError else f"{type(err).__name__}: {hidden}") from None


def _ask_gemini(key: str, media: str | Path, script_text: str | None, start: float | None,
                end: float | None) -> dict:
    import base64
    import urllib.error
    import urllib.request

    models = [m for m in (os.environ.get("VOXCHECK_GEMINI_MODEL"), "gemini-flash-latest", "gemini-2.5-flash") if m]
    extra = ("EXPECTED text (compare and report each difference as script_mismatch):\n" + script_text[:GEMINI_MAX_CHARS]
             if script_text else "No expected text was given.")
    if start is not None and start < 0:
        raise ValueError("start must be 0 or greater")
    if end is not None and end <= (start or 0):
        raise ValueError("end must be greater than start")
    with tempfile.TemporaryDirectory(prefix="voxcheck-") as tmp:
        clip = Path(tmp) / "clip.mp3"
        length = min((end - (start or 0)) if end is not None else GEMINI_MAX_SECONDS, GEMINI_MAX_SECONDS)
        _run_ffmpeg(["ffmpeg", "-y", "-v", "error"] + (["-ss", str(start)] if start else []) +
                    ["-i", str(media), "-t", str(length), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(clip)])
        audio = base64.b64encode(clip.read_bytes()).decode("ascii")
    body = json.dumps({
        "contents": [{"parts": [{"text": GEMINI_PROMPT.format(extra=extra)},
                                {"inline_data": {"mime_type": "audio/mp3", "data": audio}}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1}}).encode()
    last = "no Gemini model available"
    for model in models:
        request = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", data=body,
            headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                answer = json.loads(response.read())
        except urllib.error.HTTPError as err:
            # its own words tell a bad key from a spent quota or a refused access: keep a short extract
            try:
                detail = err.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            try:
                detail = json.loads(detail)["error"]["message"]
            except (ValueError, KeyError, IndexError, TypeError):
                pass
            detail = " ".join(str(detail).split())[:200]
            last = f"Gemini answered {err.code} for {model}" + (f": {detail}" if detail else "")
            if err.code == 404:
                continue
            raise RuntimeError(last) from None
        try:
            report = json.loads(answer["candidates"][0]["content"]["parts"][0]["text"])
            if not isinstance(report, dict):
                raise TypeError("expected a JSON object")
        except (KeyError, IndexError, TypeError, ValueError):
            raise RuntimeError(f"Gemini ({model}) gave no usable answer (blocked or empty)") from None
        report["model"] = model
        real = {"repetition", "unintelligible", "pronunciation", "script_mismatch", "voice", "cut"}
        defects = [d for d in (report.get("defects") or []) if isinstance(d, dict)]
        report["defects"] = defects

        def counts(d):                          # "Blocking" or "Cut" written by the model count too
            severity, kind = (str(d.get(k) or "").strip().lower() for k in ("severity", "type"))
            return severity == "blocking" or (kind in real and severity != "minor")
        report["blocking"] = [d for d in defects if counts(d)]
        return report
    raise RuntimeError(last)


# ----------------------------------------------------------------- cli ----

def _fmt(seconds: float | None) -> str:
    return "   ?  " if seconds is None else f"{seconds:6.1f}"


def _print(*args, file=None, sep: str = " ", end: str = "\n") -> None:
    """print(), except that a character the stream cannot encode (a Russian script on a cp1252 pipe) is
    written as "?" instead of ending the check in an error. The stream itself is never reconfigured: it may
    belong to a program that calls main(), and other threads of that program may be writing to it."""
    stream = sys.stdout if file is None else file
    if stream is None:                          # pythonw: no console at all
        return
    text = sep.join(str(a) for a in args) + end
    encoding = getattr(stream, "encoding", None)
    if encoding:
        try:
            text = text.encode(encoding, "replace").decode(encoding)
        except LookupError:
            pass
    stream.write(text)


class _ArgumentParser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):  # help and usage errors: same care as _print
        if message:
            try:
                _print(message, file=file or sys.stderr, end="")
            except (AttributeError, OSError):       # as argparse itself does: a reader gone (| head) is no error
                pass


def main(argv: list[str] | None = None) -> int:
    if argv is None:        # a command line: these streams are ours
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                # line by line, so that a log that takes both streams (> log 2>&1) keeps the order of events
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    return _main(argv)


def _main(argv: list[str] | None) -> int:
    ap = _ArgumentParser(
        prog="voxcheck", description="Does your voice-over actually say your script?",
        epilog="exit codes: 0 = every line found, 3 = at least one line to listen to again, 1 = error, "
               "2 = invalid command line. With --mutation: 0 = mutation caught, 1 = not caught (or error).")
    ap.add_argument("media", help="video or audio file (with --transcript, only --second-ear reads it)")
    ap.add_argument("script", help="script: .txt (one line per line), .srt/.vtt, or .json timeline")
    ap.add_argument("--lang", help="spoken language code (fr, en, es...). Default: detected by Whisper")
    ap.add_argument("--model", default="small",
                    help="Whisper model, or the folder of a faster-whisper model already on disk (default: small)")
    ap.add_argument("--engine", default="auto", choices=["auto", "faster-whisper", "whisper"])
    ap.add_argument("--device", default="auto", help="auto, cpu or cuda")
    ap.add_argument("--transcript", help="use this word-level transcript instead of running Whisper: " + TRANSCRIPT_FORMAT)
    ap.add_argument("--threshold", type=float, default=0.7, help="share of a line's words that must be heard (default 0.7)")
    ap.add_argument("--margin", type=float, default=1.5, help="seconds of tolerance around a timed line (default 1.5)")
    ap.add_argument("--json", dest="json_out", help="also write the full report to this file")
    ap.add_argument("--no-cache", action="store_true",
                    help="transcribe again, and neither read nor write the cache of transcripts")
    ap.add_argument("--no-second-pass", action="store_true",
                    help="do not transcribe flagged lines again on their own slice")
    ap.add_argument("--mutation", action="store_true",
                    help="self-test: replace one line by a foreign sentence; the check must flag it. This run does "
                         "not judge the file: exit code 0 = caught, 1 = not caught (or error)")
    ap.add_argument("--second-ear", choices=["gemini"],
                    help=f"also ask Gemini to listen: sends the audio ({GEMINI_MAX_SECONDS // 60} minutes at most) and "
                         f"the first {GEMINI_MAX_CHARS:,} characters of the script; needs GEMINI_API_KEY (or "
                         "GOOGLE_API_KEY); VOXCHECK_GEMINI_MODEL names the model tried first")
    ap.add_argument("--strict", action="store_true",
                    help="with --second-ear: exit code 3 if it reports a defect marked blocking, or a repetition, "
                         "unintelligible speech, mispronunciation, script mismatch, voice change or cut not marked minor")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    try:
        if not (0 < args.threshold <= 1):
            raise ValueError("--threshold must be between 0 and 1 (for example 0.7 for 70%)")
        if not (args.margin >= 0):
            raise ValueError("--margin must be 0 or greater")
        if args.strict and not args.second_ear:
            _print("note: --strict only acts with --second-ear; ignored here", file=sys.stderr)
        media = Path(args.media).resolve()
        if media.is_dir():
            raise IsADirectoryError(f"expected a file, got a directory: {media}")
        if not media.exists() and (not args.transcript or args.second_ear):   # with --transcript, only the ear reads it
            raise FileNotFoundError(f"file not found: {media}")
        # What would only fail at the end is checked now, before minutes of Whisper.
        if args.second_ear:
            _gemini_key()
        out_path = Path(args.json_out).resolve() if args.json_out else None
        if out_path is not None:
            inputs = [media, Path(args.script)] + ([Path(args.transcript)] if args.transcript else [])
            if out_path.exists() and any(p.exists() and os.path.samefile(out_path, p) for p in inputs):
                raise ValueError(f"--json would overwrite an input file: {out_path}")
            if out_path.is_dir():
                raise IsADirectoryError(f"--json expects a file, got a directory: {out_path}")
            if out_path.exists() and not os.access(out_path, os.W_OK):
                raise PermissionError(f"--json cannot write to {out_path}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
        lines = read_script(args.script)
        _print("file checked:", media)
        req_lang = args.lang.strip() if args.lang and args.lang.strip() else None
        data = read_transcript(args.transcript) if args.transcript else transcribe(
            media, args.model, req_lang, args.engine, args.device, not args.no_cache)
        lang = req_lang or data.get("language") or None
        source = "provided" if args.transcript else f"{data['engine']} {data['model']}" + (", cached" if data["cached"] else "")
        _print(f"transcript: {len(data['words'])} words ({source}, language: {lang or 'unknown'})")
        digits = any(c.isdigit() for l in lines for c in l["text"]) or any(
            c.isdigit() for w in data["words"] for c in w["word"])
        if digits and not _number_words(1, lang):
            try:
                import num2words  # noqa: F401
            except ImportError:
                _print("note: numbers are written as digits (on at least one side); if the other side spells them out, "
                      "install num2words (pip install num2words) so that \"120\" and \"one hundred and twenty\" are "
                      "compared as the same words")
            else:
                if not lang:
                    _print("note: numbers are written as digits, but the language is unknown; pass --lang (for example --lang en) "
                          "so that \"120\" and \"one hundred and twenty\" are compared as the same words")
                else:
                    _print(f"note: num2words does not support language {lang!r}; numbers are compared as written")
        untimed = [l["id"] for l in lines if "start" not in l or "end" not in l]
        if untimed and any("start" in l for l in lines):
            _print(f"note: {len(untimed)} line(s) without both start and end (or duration): "
                  f"{', '.join(untimed[:10])}{' ...' if len(untimed) > 10 else ''}; "
                  "so the whole script is checked untimed, in order")
        if Path(args.script).suffix.lower() in TEXT_SUFFIXES:
            # A spoken line written "#1 tip..." would be skipped without a word: say how many were skipped.
            comments = [r.strip() for r in _read_text(Path(args.script)).splitlines() if r.lstrip().startswith("#")]
            if comments:
                # quoted first: a line where # touches a word or a number ("#1 tip"), which may well be spoken
                shown = next((c for c in comments if re.match(r"#+\w", c)), comments[0])
                _print(f"note: {len(comments)} line(s) starting with # skipped as comments, not checked; "
                       f"one of them: \"{shown[:60]}\"")

        mutated = None
        if args.mutation:
            # Mutate a line that is found without the mutation: flagging a line that fails anyway proves nothing.
            found = [n for n, r in enumerate(check(lines, data["words"], lang, args.threshold, args.margin)["lines"])
                     if r["ok"]]
            mutated = min(1, len(lines) - 1)
            if mutated not in found:
                mutated = found[0] if found else None
            if mutated is None:
                _print("MUTATION: not done, no line is found even without it")
            else:
                lines = [dict(l) for l in lines]
                lines[mutated]["text"] = MUTATION_LINE
                _print(f"MUTATION: line {lines[mutated]['id']} replaced by a foreign sentence (it must come out as '!!')")

        result = check(lines, data["words"], lang, args.threshold, args.margin)
        failed = None                           # why the second pass crashed, if it did
        if not result["ok"] and not args.transcript and not args.no_second_pass:
            first = {n for n, r in enumerate(result["lines"]) if not r["ok"]}
            try:
                again = listen_again(media, lines, data, result, args.model, lang, args.engine, args.device,
                                     args.margin, threshold=args.threshold)
            except Exception as err:            # keep the verdict of the first pass, but do not say "all good"
                again, failed = [], f"{type(err).__name__}: {err}"
                result["second_pass"] = {"error": failed}
                _print(f"second pass failed: {failed}", file=sys.stderr)
            if again:
                # The repaired words are not cached: the next run starts from the same first transcript,
                # so the same command gives the same verdict.
                result = check(lines, data["words"], lang, args.threshold, args.margin)
                for n, r in enumerate(result["lines"]):
                    r["second_pass"] = n in first
            if failed is None and again:
                _print(f"second pass: {len(again)} slice(s) listened to again "
                      f"({sum(b - a for a, b in again):.0f} s) for {len(first)} flagged line(s)")
            elif failed is None:
                _print(f"second pass: nothing listened to again for {len(first)} flagged line(s): their slice would be "
                       "the whole file, already heard by the first pass, or lies outside the audio")
        for r in result["lines"]:
            r.setdefault("second_pass", False)
        if result["timed"] and data["words"]:
            last = max(w["end"] for w in data["words"])
            late = [l["id"] for l in lines if l["start"] > last + args.margin]
            if late:
                _print(f"note: {len(late)} line(s) start after the last word heard ({last:.1f} s): "
                      f"{', '.join(late[:10])}{' ...' if len(late) > 10 else ''}; "
                      "the audio may be cut short, or the times are not in seconds")
        _print(f"mode: {'timed lines' if result['timed'] else 'untimed lines, aligned in order'}\n")
        for r in result["lines"]:
            mark = "!!" if not r["ok"] else "ok" if r.get("second_pass") else "OK"
            # rounded down: a line to listen to again never shows the threshold ("!! 67%" next to "67% or more")
            percent = math.floor(r["share"] * 100 + 1e-9)
            _print(f"{mark} {r['id']:>4}  {_fmt(r['start'])}-{_fmt(r['end'])} s  {percent:3d}%  heard: {r['heard'][:110]}")
        for e in result["extra"]:
            _print(f"??  extra speech  {_fmt(e['start'])}-{_fmt(e['end'])} s  not in the script: {e['heard'][:110]}")
        total = len(result["lines"])
        # an id with a comma (a WebVTT identifier such as "Scene 1, take 2") is quoted: the list reads one way only
        relisten = ", ".join(json.dumps(i, ensure_ascii=False) if "," in i else i for i in result["relisten"])
        _print(f"\n{total - len(result['relisten'])}/{total} lines found at {args.threshold:.0%} or more; "
              f"listen again: {relisten or 'none'}"
              + (f"; extra speech: {len(result['extra'])}" if result["extra"] else ""))

        code = EXIT_OK if result["ok"] else EXIT_RELISTEN
        if args.mutation:
            if mutated is None:
                caught = False
                _print("mutation inconclusive: no line is found even without it, so the self-test proves nothing.")
            else:
                caught = not result["lines"][mutated]["ok"]     # by position: two lines may share an id
                _print("mutation", "caught: the check can fail." if caught else "NOT caught: do not trust this check here.")
            _print("this run does not judge the file: run it again without --mutation for the verdict")
            result["mutation"] = {"line": None if mutated is None else lines[mutated]["id"], "caught": caught}
            code = EXIT_OK if caught else EXIT_ERROR

        if args.second_ear:
            sent = lines
            if data["words"] and max(w["end"] for w in data["words"]) > GEMINI_MAX_SECONDS:
                # It hears the first 10 minutes only: asked for the lines said after them, it would report them missing.
                said = [n for n, r in enumerate(result["lines"]) if r["start"] is not None and r["start"] < GEMINI_MAX_SECONDS]
                sent = [l for n, (l, r) in enumerate(zip(lines, result["lines"]))
                        if said and n <= said[-1] and (r["start"] is None or r["start"] < GEMINI_MAX_SECONDS)]
                _print(f"note: the second ear only hears the first {GEMINI_MAX_SECONDS // 60} minutes; "
                      f"it gets the {len(sent)} line(s) said in them")
            script_text = "\n".join(l["text"] for l in sent)
            if len(script_text) > GEMINI_MAX_CHARS:
                _print(f"note: the second ear only gets the first {GEMINI_MAX_CHARS} characters of the script")
            try:
                ear = second_ear(media, script_text)
            except Exception as err:            # the main check is done: keep its report, but do not say "all good"
                ear = None
                result["second_ear"] = {"error": f"{type(err).__name__}: {err}"}
                _print(f"\nsecond ear failed: {type(err).__name__}: {err}", file=sys.stderr)
                code = EXIT_ERROR
            if ear:
                result["second_ear"] = ear
                _print(f"\nsecond ear ({ear['model']}): {ear.get('verdict')} - {ear.get('summary', '')}")
                for d in (ear.get("defects") or []):
                    if isinstance(d, dict):
                        _print(f"  {'*' if d in ear['blocking'] else ' '} [{d.get('severity')}] {d.get('t')} "
                              f"{d.get('type')}: {d.get('excerpt')}")
                if ear["blocking"]:
                    _print("  (* = counts for --strict)")
                if args.strict and ear["blocking"] and not args.mutation:
                    code = EXIT_RELISTEN
        if failed is not None:
            code = EXIT_ERROR

        if out_path is not None:
            # "ok" is the verdict of the line-by-line check alone; "exit_code" is the final one
            result.update(exit_code=code, version=__version__, margin=args.margin, language=lang,
                          transcript={"engine": data["engine"], "model": data["model"], "cached": data["cached"]})
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
            _print("report:", out_path)
        return code
    except Exception as err:  # an error must never look like "all good" (exit 0) nor like a defect (exit 3)
        if os.environ.get("VOXCHECK_DEBUG", "").strip().lower() not in ("", "0", "false", "no"):
            raise
        _print(f"error: {type(err).__name__}: {err}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
