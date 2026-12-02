# voxcheck

**Does your voice-over actually say your script?**

You generated a voice with a text-to-speech engine, cut it, mixed it, rendered the video.
Somewhere a sentence got clipped, a line was dropped, or a stray phrase slipped in.
`voxcheck` listens to the final file and tells you, line by line, what is really there.

- Runs **locally** with Whisper (the model is downloaded once, on the first run). No account, no API key.
- Works on a video or an audio file, in languages written with spaces between words (see Limits).
- Gives an **exit code** you can put in front of your "publish" step.

[Version française](README.fr.md)

```
$ voxcheck final.mp4 script.txt
...
OK  001     0.0-   1.4 s  100%  heard: bienvenue sur la chaine
!!  002     2.4-   3.4 s   25%  heard: aujourd hui on
OK  003     4.9-   6.4 s  100%  heard: il vous faut une seule cle plate
??  extra speech     6.9-  10.0 s  not in the script: pensez a vous abonner et a activer la cloche

2/3 lines found at 70% or more; listen again: 002; extra speech: 1
```

## Install

```
pip install "voxcheck[whisper] @ git+https://github.com/realaudreyserber-afk/voxcheck"
```

or, from a copy of this folder:

```
pip install ".[whisper]"
```

`[whisper]` installs faster-whisper, the default engine. For `--engine whisper`, add `pip install openai-whisper`.
You also need [ffmpeg](https://ffmpeg.org/) on your PATH.

The first run downloads the Whisper model: a few hundred MB for `small`, over 1 GB for `medium` (from Hugging
Face for faster-whisper, from OpenAI for openai-whisper). Later runs read it from the disk and need no network.
`--model` also takes the folder of a faster-whisper model you already have.

To use an NVIDIA card, add `pip install nvidia-cublas-cu12 nvidia-cudnn-cu12`. If the card cannot be
used, voxcheck says so and continues on the CPU; with `--device cuda`, it stops with an error instead.
`voxcheck.py` is a single file: you can also just copy it and run `python voxcheck.py` (add
`pip install num2words` to compare numbers written in digits with numbers said in words).

## Use

```
voxcheck MEDIA SCRIPT [options]
```

The script can be:

| File | Content | Mode |
|---|---|---|
| `.txt` (or `.md`, `.text`, no extension) | one spoken line per line; a line that starts with `#` is a comment | lines are aligned, in order, against the whole audio |
| `.srt` `.vtt` | subtitles; each line keeps the subtitle's number (or WebVTT identifier) as its id | each line is looked for around its own time |
| `.json` | `[{"id", "text", "start", "end"}]` or `{"lines": [...]}` (`duration` may replace `end`) | timed only if every line has `start` and `end` (or `duration`), in seconds |

- One sentence per line catches more than one paragraph per line (see Limits).
- `#` only counts at the start of a line: there is no end-of-line comment.
- In every format, stage directions in brackets (`[pause]`, `[Music]`) and `<tags>` are not spoken and are
  ignored; a line made only of them is skipped.
- A `.json` script where some lines lack `start` and `end` (or `duration`) is checked untimed, in order, and a
  note says so. A note also says when timed lines start after the last word heard: the audio may be cut short,
  or the times are not in seconds.
- Subtitle times may have milliseconds or not, HTML entities (`&amp;`) are decoded, and a subtitle that ends
  before it starts is an error.
- Files are read as UTF-8, or as UTF-16 with a byte order mark (what `>` writes in Windows PowerShell 5.1).
  Any other script extension (`.ass`, `.docx`...) is refused.

Useful options:

| Option | Effect |
|---|---|
| `--lang fr` | spoken language (`fr-BE`, `pt-BR`... for regional numbers). Default: detected by Whisper |
| `--model small` | Whisper model, or the folder of a faster-whisper model. `small` is a good default on a CPU |
| `--engine whisper` | `auto` (default), `faster-whisper` or `whisper` (openai-whisper) |
| `--device cuda` | `auto` (default), `cpu` or `cuda` |
| `--threshold 0.7` | share of a line's words that must be heard (between 0 and 1) |
| `--margin 1.5` | seconds of tolerance around a timed line |
| `--json report.json` | write the full report, see below |
| `--transcript words.json` | skip Whisper and use your own word-level transcript, see below |
| `--no-cache` | transcribe again, and neither read nor write the cache |
| `--no-second-pass` | do not listen again to the flagged lines |
| `--mutation` | self-test, see below |
| `--second-ear gemini` | second opinion from a multimodal model, see below |
| `--strict` | with `--second-ear`: the defects it counts also give exit code 3 (alone, it is ignored with a note) |

Exit codes: `0` every line found, `3` at least one line to listen to again, `1` error (a second pass or a second
ear that fails included), `2` invalid command line (an unknown option, `--threshold 0,7`...). With `--mutation`,
see below.

```
voxcheck final.mp4 script.txt && ./publish.sh
```

The percentage shown is rounded down: with a threshold in whole percent (`0.7`, `0.85`...), a line under the
threshold never shows the threshold itself.

Try it without installing Whisper, from a copy of this folder (`git clone https://github.com/realaudreyserber-afk/voxcheck`,
then `cd voxcheck`):

```
python voxcheck.py final.mp4 examples/script.txt --transcript examples/transcript-cut.json
```

With `--transcript`, the media is not read and need not exist. This one gives exit code 3: line 002 is cut and
a sentence was added. `examples/transcript-good.json` gives 0.

### Your own transcript

`--transcript` takes `{"words": [{"word", "start", "end"}, ...]}` (times in seconds), the same list alone, or
the JSON written by `whisper --word_timestamps True`. The media is then only read by `--second-ear`, and there
is no second pass.

### The JSON report

`--json` writes each line (`id`, `text`, `start`, `end`, `share`, `ok`, `heard`, and `second_pass`: listened to
again), the extra speech (`extra`), the lines to listen to again (`relisten`) and the settings (`threshold`,
`margin`, `language`, `version`, `transcript`). `ok` is the verdict of the line-by-line check alone; `exit_code`
is the final one, after `--mutation`, `--strict` and errors. `second_ear` holds what the second ear reported,
`mutation` the line replaced and whether it was caught. When the second pass or the second ear fails,
`second_pass` or `second_ear`, at the top of the report, holds its `error`. `share` is rounded down to three
decimals. The report is checked before transcribing: it never overwrites an input file, and its folder is
created.

### Cache

Transcripts are cached in the `voxcheck` folder of `VOXCHECK_CACHE`, else of `XDG_CACHE_HOME`, else of
`~/.cache`; delete that folder to clear it. The key includes the file's date and size: a video rendered again
under the same name is transcribed again. Only the first transcript is kept, never the one repaired by the
second pass, so the same command gives the same verdict. `--no-cache` neither reads nor writes it.

### Environment variables

| Variable | Effect |
|---|---|
| `VOXCHECK_CACHE` | where the cache goes, see above |
| `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | key for `--second-ear gemini` |
| `VOXCHECK_GEMINI_MODEL` | Gemini model tried first, before `gemini-flash-latest` and `gemini-2.5-flash` |
| `VOXCHECK_DEBUG` | any value but empty, `0`, `false` or `no` shows the Python traceback of an error |

## What it catches

| Problem | How it shows |
|---|---|
| a line is missing | `!!` at 0 %, unless a neighbour says its words (see Limits) |
| a line is cut by more than 30 % of its words (default `--threshold 0.7`) | `!!` with the part that was heard |
| a line is said at the wrong time (timed scripts) | `!!` at its expected time |
| a sentence added to the script, or a line said twice (4 words or more once numbers are spelled out, lasting a second or more) | `??  extra speech` |

A line passes from 70 % of its words: a shorter cut (the last word or two of a long line), or a sentence
missing or replaced inside a paragraph, comes out `OK`. A sentence said in place of a scripted one is not extra
speech: it only lowers the score of its line. See Limits.

Numbers are compared as words: `120` in the script matches "one hundred and twenty" in the audio
(through [num2words](https://pypi.org/project/num2words/), for the languages it supports; `--lang fr-BE` gives
"septante"). `$120` and `120 €` are read as "120 dollars" and "120 euros", `$2 million` as "2 million
dollars". `%` is read as a word in English, French, Spanish, Italian, Portuguese and German ("percent",
"pour cent"...), and ignored in other languages. A number glued to a unit or an hour (`250g`, `21h30`) gives
the same words as `250 g`, `21 h 30`. With num2words, abbreviated ordinals (`1st`, `2nd`, `1er`, `2e`) are
spelled out in English and French.
One word or two is the same: "can not" matches "cannot", "battle-field" matches "battlefield"; `œ` and `oe`
are the same too.

Speech recognition writes names its own way (a name like "Vellmora di Quessa" can come back as
"velmora dikessa") and picks the wrong homophone. Where scripted words are missing, what was heard in their
place is compared letter by letter, and gets partial credit when the letters are at least 70 % alike. Alike is
about spelling, not meaning: "thirty" heard for "thirteen" gets partial credit too. And in a plain-text
script, when the words of a short line that were heard right stand alone, with no other word heard right next
to them (a script of one line, for instance), the whole line is compared that way. If its letters are still at
least 70 % alike, even a word spelled very differently, a wrong number included, shares the credit of the words
around it: "Absolutely 2 wonderful." heard as "absolutely seven wonderful" passes at 82 % (see Limits). If not,
the whole line, words heard right included, comes out at 0 % with nothing heard, as if it were missing: "Use 2
screws." heard as "use seven screws". A timed line keeps the credit of the words heard right: both give 66 %
there. A gap of more than 40 words gets no credit.

## Second pass

On a long file, Whisper sometimes skips several seconds of speech, typically over music: the line
is there, but the transcript has a hole. So every flagged line is transcribed again before the verdict, on a
slice that runs from the line found before it to the line found after it (for a timed line: its own time,
plus the margin and 2 s on each side). A line recovered that way is printed `ok` in lower case.

On a real 5 min 50 tutorial with background music, the first pass missed 20 seconds of speech and
flagged 2 lines out of 24. The second pass (25 seconds of audio) found both.

A slice also covers the neighbouring lines that were fine, and listening again can lose one of them.
A slice is therefore kept only if every line that was found before is still found after it.

In a plain-text script, when no line is found around the flagged ones (a silent render, the wrong script),
their slice would be the whole file, which the first pass already heard: it is skipped, and the output says
so. In a timed script, each flagged line keeps its own slice (its time ± margin + 2 s), skipped only when those
slices together cover the whole file: on a silent render with an intro or end credits, the second pass can take
almost as long as the first. There is no second pass with `--transcript` or `--no-second-pass`. If the
second pass fails (out of memory, for instance), the verdict of the first pass is printed and written, and the
exit code is 1.

## It points, it does not judge

A `!!` means "listen here", not "this is broken". Speech recognition mishears homophones and
proper nouns, which lowers a score without any real defect. Listen before you fix anything.

The same goes the other way, so the tool can prove it is able to fail:

```
$ voxcheck final.mp4 script.txt --mutation
MUTATION: line 002 replaced by a foreign sentence (it must come out as '!!')
...
mutation caught: the check can fail.
this run does not judge the file: run it again without --mutation for the verdict
```

`--mutation` replaces one line of your script with an unrelated sentence: the second line, or the first line
that is found if the second one is not. If that line still comes out `OK`, the check is not working on this
file and its green lights mean nothing. This run does not judge the file: exit code `0` means the mutation was
caught, `1` that it was not, that no line is found even without it ("mutation inconclusive"), or an error.

Extra speech (`??`) is reported but does not change the exit code.

## Second ear (optional)

Whisper hears words. It does not hear music covering the voice, a voice that changes, or a noise.
`--second-ear gemini` sends the audio (10 minutes at most) and the first 12,000 characters of the script to
Gemini, and prints the defects it hears. It needs a `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) environment
variable, checked before transcribing, and the audio and the script leave your machine. On a file longer
than 10 minutes, it only gets the lines said in the first 10.

Treat it as a second opinion. In our own use, the same model gave two opposite verdicts on the same
file (first "clear audio", then "18 blocking defects"): long silences between lines were taken for
cuts. The line-by-line check is what settled it. That is why the defects it hears only affect the exit
code if you add `--strict`: then a defect marked blocking, or a repetition, unintelligible speech, a
mispronunciation, a script mismatch, a voice change or a cut not marked minor (marked `*` on screen) gives 3.
If the second ear itself fails (network, quota, an answer it cannot use), the exit code is 1, even without
`--strict`; the line-by-line report is kept, and `--json` records the error. Without a key, it stops at once,
also with 1. The key never appears in a message.

## Measured

On 2026-11-28, on Windows 11 with Python 3.13, faster-whisper 1.2.1, model `small`, CPU:

| Case (French synthetic voice, 3 lines, 8 to 12 s) | Result |
|---|---|
| full voice-over | 3/3, exit 0 |
| second line cut after two words | line 002 at 25 %, exit 3 |
| a sentence added between two lines | 3/3 and one `extra speech` |
| `--mutation` | caught |
| video file with matching `.srt` | 3/3, exit 0 |
| same video, one subtitle moved 13 s later | that line at 0 %, exit 3 |
| video with no audio track | error, exit 1 |
| `--second-ear gemini` on the cut and on the full voice | defect reported / none |

About 13 seconds per file, model loading included.

Real videos (French narration over music, script taken from the production timeline):

| Case | Result |
|---|---|
| 30 s teaser, 6 lines, timed and untimed | 6/6, exit 0 |
| 5 min 50 tutorial, 24 lines, timed | 22/24 after the first pass, 24/24 after the second, exit 0 |
| same file, script as plain text | 24/24 after the second pass, exit 0 |
| 3 min 53 tutorial, 19 lines, timed | 19/19, exit 0 |
| 5 min 50 tutorial with one line muted on purpose | that line at 0 %, exit 3 |
| `--mutation` on the 5 min 50 tutorial | caught |

About 150 seconds for 5 min 50 of audio on a CPU.

English (two synthetic voices over a music bed, 16 lines, 90 s, two 9-second music-only stretches):

| Case | Result |
|---|---|
| male voice, plain-text script, then timed script | 16/16, exit 0 |
| female voice, plain-text script | 16/16, exit 0 |
| one line removed, plain-text script, then timed script | that line at 0 %, exit 3 |
| `--mutation` | caught |

The script said "2 hours", "24 deck screws", "120 dollars"; the transcript said "two hours",
"twenty four", "$120". All three were matched.

Recorded human voices (four different volunteer readers of the same public-domain speech, from
[LibriVox](https://librivox.org/), 1 min 55 to 2 min 41, 10 lines, plain-text script):

| Case | Result |
|---|---|
| reader 1, 2, 3 and 4 | 10/10 each, exit 0 |
| the readers' spoken introduction and closing credits | reported as `extra speech` |
| one sentence muted on purpose | that line at 0 %, exit 3 |
| `--mutation` | caught |

About 75 seconds per recording.

Human voice over music (reader 4 mixed with a music bed at three levels: 11 dB below the voice,
2 dB below it, and 6 dB above it):

| Case | Result |
|---|---|
| quiet, loud and very loud music | 10/10 each, exit 0 |
| loud music, one sentence muted on purpose | that line at 0 %, exit 3 |
| `--mutation` | caught |

On a GPU (RTX 2080 Ti, `--device cuda`):

| Case | Result | Time |
|---|---|---|
| 5 min 50 tutorial, 24 lines | 24/24 after the second pass, exit 0 | 23 s (150 s on the CPU) |
| same, one line muted on purpose | that line at 0 %, exit 3 | 21 s |
| human voice over very loud music | 10/10, exit 0 | 12 s |
| GPU libraries missing, default device | note printed, continues on the CPU | |
| GPU libraries missing, `--device cuda` | clear error, exit 1 | |

Long videos (French narration, plain-text script of about 3,000 words with `[pause]` marks, on the GPU):

| Case | Result | Time |
|---|---|---|
| episode of about 20 min, 83 paragraphs, model `small` | 82/83, exit 3 | 100 s |
| same, model `medium` | 83/83, exit 0 | 158 s |
| same, one paragraph muted on purpose | that paragraph at 0 %, exit 3 | 94 s |
| same, `--mutation` | caught | |
| episode of about 23 min, 93 paragraphs, model `small` | 93/93, exit 0 | 159 s |

With the original engine (`--engine whisper`, openai-whisper 20250625, CPU): full and cut synthetic
voice, 30 s teaser, 90 s English video with one line removed, human reader, 5 min 50 tutorial (24/24 in
143 s) and `--mutation` all gave the same verdicts as faster-whisper.

The one paragraph flagged by `small` is in English, inside the French narration. It is said correctly;
`small` cannot write it down, `medium` can.

On 2026-12-02, after a review of the code, 24 of these cases were run again with this version and with the
version before the review (GPU, a fresh transcript cache for each): same exit codes, same lines flagged. Two
visible changes: one paragraph of the 20-minute episode went from 90.9 % to 100 % ("18ème" is now read as
"dix-huitième"), and subtitle lines are now named by their own number ("3" instead of "003").
`--engine whisper` and `--second-ear gemini` gave the same verdicts again on the synthetic voice, full and cut.

The unit tests (`python -m unittest discover -s tests`)
need neither Whisper nor ffmpeg. Without num2words, the tests that need it are skipped.

## Limits

- Measured on French audio (synthetic voices, real productions) and on English audio (synthetic voices over
  music, recorded human readers), up to about 23 minutes. Other languages should work but were not measured.
- Languages written without spaces between words (Chinese, Japanese, Thai) are not handled.
- Untimed mode expects the lines in the order they are spoken.
- A line passes from 70 % of its words (`--threshold`): its last words can be cut, or a sentence can be missing
  or replaced inside a paragraph, and it still comes out `OK`. One sentence per line catches a missing sentence
  (0 %), not a clipped last word. A higher `--threshold` catches more, at the cost of more false alarms on
  names and homophones.
- A short line has a coarse score. One misheard word can bring it down to 50 %, or let it pass whatever the
  meaning, since letters are compared (see What it catches). With `--lang en`, "Hello there" heard as "hello
  where" gives 90 %, "Use 2 screws." heard as "use three screws" 76 %, and "It costs 13 euros." heard as "it
  costs thirty euros" 91 %.
- A line that is never said can pass on the words of its neighbours. In a timed script, a line is credited
  with every word heard within `--margin` of its time, its neighbours' words included, and passes if 70 % of
  its words are said there: "Thanks." written just before "Thanks for being here", or "And 250g of sugar."
  written just after "...you need 250g of flour." (with num2words, a number counts as the words that spell it:
  "250g" is five words, "two hundred and fifty g"). `--margin 0.4` avoids it for a line of several words, if
  the times match the audio. A line of one word is credited as soon as the neighbour that says it starts less
  than about 0.3 s after it (a heard word counts when its middle falls within the margin): with subtitles
  placed end to end, "Thanks." still passed with exact times and `--margin 0.4` or `0.2` in our test, and was
  caught only with `--margin 0.1` or less, which leaves no room for times a little off. A line of two words is
  credited only if the neighbour starts right at its end and says its first two words fast: "Thank you." never
  said, just before "Thank you for coming", was caught at 50 % even with subtitles placed end to end, with
  words of 0.3 s every 0.4 s. In a plain-text script too, a short line whose words open the next
  line ("Thanks." just before "Thanks for being here") can be credited with them and pass. Listen yourself to
  the short lines whose words open the next one.
- Extra speech of 3 words or fewer ("Subscribe now!"), or shorter than a second, is not reported, and neither
  is a line of 3 words or fewer said twice. Words are counted once numbers are spelled out: with num2words,
  "buy 120 now" said in English is 6 words ("buy one hundred and twenty now"), and is reported.
- In a `.txt` script, a spoken line that starts with `#` ("#1 tip...") is taken for a comment and skipped, even
  after a space; a note gives how many lines were skipped (compare it with the comments you wrote) and quotes
  one of them, a line where `#` touches a word or a number first. Write it otherwise ("Tip 1..."),
  or use a `.json` or `.srt` script.
- The second pass trusts the lines found by the first one. When two neighbouring lines are very much alike,
  the line flagged may be the neighbour of the one that is really missing: listen to its neighbours too.
- Units and abbreviations are compared as written: "h" and "heures", "g" and "grams", "kg" and "kilograms",
  "May 1" and "May first" are different words. On 2026-12-02 (synthetic voices, model `small`, a script that
  spells everything out), Whisper wrote "21h30", "50 %", "1er mai", "2e" or "2ème étage", "250 g", "5 km" and
  "18h" in French, and "5%", "May 1" or "May 1st", "10 kg" and "9.30" in English. Every line still passed (7/7
  and 5/5), but the lines with a unit, or with "May 1", lost 15 to 25 %.
- The first run needs a network connection, to download the Whisper model. Later runs use the copy on disk,
  without any network call.
- The GPU was measured on Windows only. If only cuDNN is missing, faster-whisper may stop the whole process
  instead of moving to the CPU (not measured).
- Word timings from Whisper can be wrong near long silences, and Whisper sometimes invents a few words over
  a silent ending (a subtitle credit, typically); `extra speech` is advisory for those reasons.
- A passage in another language than the narration (a foreign title, a quotation) may need `--model medium`.
- It checks words. It says nothing about tone, rhythm or pronunciation quality.

## License

MIT
