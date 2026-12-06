# Whisper model profiles

## Recommendation

Use `fast` for routine English recordings. Use `turbo` when `fast` makes too many mistakes or the speech is not English: it is close to `accurate` in quality and several times quicker. Use `accurate` only when difficult speech justifies a much longer run. Use `both` for an explicit comparison, not as the everyday default.

| Profile | faster-whisper model | Typical reason to use it | Trade-off |
| --- | --- | --- | --- |
| `fast` | `distil-large-v3` | Routine transcription with strong English accuracy | May be less robust on distant, overlapping, or difficult speech |
| `turbo` | `large-v3-turbo` | Better accuracy than `fast` without the wait of `accurate`; many languages | Slower than `fast`; does not translate into English |
| `accurate` | `large-v3` | A difficult recording where maximum supported accuracy matters | Substantially slower and uses a larger disk cache |
| `both` | both, sequentially | Compare outputs from exactly the same recording | Combined runtime and storage |

## Measured example

A real 57 minute 45 second recording on the original CPU-based deployment — a GEEKOM X16 laptop (NX16AM) with an Intel Core Ultra 9 185H (16 cores / 22 threads), 32 GB RAM, and integrated graphics, running Ubuntu 26.04 LTS with GNOME — produced:

| Model | Elapsed time | Throughput |
| --- | ---: | ---: |
| `distil-large-v3` | 16m 56s | 3.41x real time |
| `large-v3` | 89m 57s | 0.64x real time |

On that machine and recording, `large-v3` was 5.31 times slower. The transcripts had 74.2% word-sequence similarity, but similarity is not an accuracy score. A human-reviewed reference transcript is required to establish which wording is correct. Performance varies by hardware, audio, language, and compute configuration.

## Disk and RAM behavior

Observed Hugging Face cache sizes were approximately:

- `distil-large-v3`: 1.41 GiB
- `large-v3`: 2.88 GiB
- `large-v3-turbo`: 1.51 GiB

`turbo` has not been timed on that machine. It has been run end to end with this program (download, transcription, removal); measure it on your own recordings with `benchmark-models.py --profile all` before relying on a speed figure.

Downloaded weights occupy disk so they can be reused and used offline. They are not permanently loaded in RAM. The pipeline loads one profile at a time and releases it before loading the next.

## Select a profile

Edit the installed `config.env`:

```ini
WHISPER_MODEL_PROFILE="fast"
```

Accepted values are `fast`, `turbo`, `accurate`, and `both` (`both` compares `fast` with `accurate`).

## Names and terms

`WHISPER_VOCABULARY` takes the names and terms you say often, separated by commas:

```ini
WHISPER_VOCABULARY="Marisol Okafor, Elm Street, escrow, HVAC"
```

They are given to the model as a hint for every part of a recording, so it spells them your way instead of guessing. The model reads only about 200 words of hints: list what it gets wrong, not everything you might say. A hint raises the odds of a spelling; it does not guarantee it, and the `fast` model follows hints less closely than `turbo` and `accurate`.

## Processor use

Transcription uses every processor thread by default, which is quickest and can make the machine sluggish while it runs. `WHISPER_THREADS` caps it:

```ini
WHISPER_THREADS="8"
```

Half of the processor's threads is a good first value: the machine stays responsive and, on processors that mix fast and slow cores, transcription often loses little speed.

To preserve a custom legacy model ID, leave the profile empty:

```ini
WHISPER_MODEL_PROFILE=""
WHISPER_MODEL="medium.en"
```

Custom models do not have the curated performance and cache metadata of the built-in profiles.

## Benchmark responsibly

A comparison should use the same source audio, device, compute type, language, VAD settings, and beam size. Compare known difficult passages against human listening rather than choosing whichever transcript is longer or more fluent.
