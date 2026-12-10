"""Supported faster-whisper model profiles and their Hugging Face cache paths."""
import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class ModelProfile:
    key: str
    model_id: str
    cache_repo: str
    label: str
    pros: tuple[str, ...]
    cons: tuple[str, ...]


FAST = ModelProfile(
    key="fast",
    model_id="distil-large-v3",
    cache_repo="Systran/faster-distil-whisper-large-v3",
    label="Fast — Distil Large v3",
    pros=("Fastest supported option", "Lower disk, RAM, and CPU cost"),
    cons=("May be less reliable on difficult, overlapping, or distant speech",),
)
ACCURATE = ModelProfile(
    key="accurate",
    model_id="large-v3",
    cache_repo="Systran/faster-whisper-large-v3",
    label="Accurate — Whisper Large v3",
    pros=("Best supported accuracy-oriented option", "More robust on difficult audio"),
    cons=("Substantially slower on CPU", "Uses about 2.9 GiB of cache"),
)
TURBO = ModelProfile(
    key="turbo",
    model_id="large-v3-turbo",
    cache_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    label="Turbo — Whisper Large v3 Turbo",
    pros=("Close to the accurate model's quality at several times its speed",
          "Understands many languages, unlike the English-only fast model"),
    cons=("Slower than the fast model", "Uses about 1.6 GiB of cache",
          "Does not translate into English"),
)
ALL_PROFILES = (FAST, TURBO, ACCURATE)
PROFILES = {profile.key: profile for profile in ALL_PROFILES}
PROFILE_CHOICES = ("fast", "turbo", "accurate", "both")


def profiles_for(selection):
    """Resolve fast, turbo, accurate, or both into ordered model profiles.
    "both" is the A/B comparison of fast and accurate; "all" names every
    supported model, for cache housekeeping."""
    normalized = selection.strip().lower()
    if normalized == "both":
        return (FAST, ACCURATE)
    if normalized == "all":
        return ALL_PROFILES
    try:
        return (PROFILES[normalized],)
    except KeyError as exc:
        raise ValueError("model profile must be fast, turbo, accurate, or both") from exc


def profiles_for_config(config):
    """Resolve the profile setting while preserving legacy custom model IDs."""
    selection = config.get("WHISPER_MODEL_PROFILE", "").strip()
    if selection:
        return profiles_for(selection)
    model_id = config.get("WHISPER_MODEL", FAST.model_id).strip() or FAST.model_id
    for profile in PROFILES.values():
        if profile.model_id == model_id:
            return (profile,)
    return (ModelProfile(
        key="custom",
        model_id=model_id,
        cache_repo=f"Systran/faster-whisper-{model_id}",
        label=f"Custom — {model_id}",
        pros=("Preserves the legacy WHISPER_MODEL setting",),
        cons=("Performance and accuracy depend on the selected model",),
    ),)


def artifact_path(audio, profile, suffix, comparison=False):
    """Name artifacts without losing the source extension or profile."""
    audio = Path(audio)
    if comparison:
        return audio.with_name(f"{audio.name}.{profile.key}{suffix}")
    return audio.with_name(f"{audio.name}{suffix}")


def completed_layout(audio, profile, comparison=False):
    """The naming layout under which this recording is finished: the current
    setting's first, then the other one (a recording transcribed before the model
    profile was switched to or from "both"). None when it is not finished.

    The value is the `comparison` flag to pass to artifact_path() for it.
    """
    for flag in (bool(comparison), not comparison):
        if all(artifact_path(audio, profile, suffix, flag).is_file()
               for suffix in (".json", ".txt", ".complete.json")):
            return flag
    return None


def artifacts_complete(audio, profile, comparison=False):
    """Return whether sidecars and the final completion marker exist, under the
    current layout or the one the other profile setting would have used."""
    return completed_layout(audio, profile, comparison) is not None


# A recording whose transcription keeps failing (a truncated file, a codec the
# decoder rejects) is counted in "<audio>.failed.json". After MAX_ATTEMPTS it is
# set aside: skipped for RETRY_AFTER_SECONDS, then tried once more, so a problem
# that gets fixed (an update, a freed disk) heals by itself within a day.
MAX_ATTEMPTS = 3
RETRY_AFTER_SECONDS = 24 * 60 * 60


def failure_path(audio):
    audio = Path(audio)
    return audio.with_name(f"{audio.name}.failed.json")


def read_failure(audio):
    """The failure record of a recording ({"attempts", "error", "at"}), or None."""
    try:
        record = json.loads(failure_path(audio).read_text(encoding="utf-8"))
        record["attempts"] = int(record.get("attempts", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return record


def gave_up(audio):
    """The failure record once a recording has failed MAX_ATTEMPTS times, else None."""
    record = read_failure(audio)
    return record if record and record["attempts"] >= MAX_ATTEMPTS else None


def set_aside(audio, now=None):
    """Whether a recording that failed MAX_ATTEMPTS times is still waiting for
    its next daily attempt."""
    record = gave_up(audio)
    if record is None:
        return False
    try:
        last = datetime.fromisoformat(record.get("at", ""))
    except (TypeError, ValueError):
        return False
    age = ((now or datetime.now()) - last).total_seconds()
    return 0 <= age < RETRY_AFTER_SECONDS


def directory_size(path):
    """Measure unique file data without counting Hugging Face symlinks twice."""
    total = 0
    seen = set()
    for item in Path(path).rglob("*"):
        if not item.is_file():
            continue
        stat = item.stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity not in seen:
            seen.add(identity)
            total += stat.st_size
    return total


def hub_cache_root(environ=None, home=None):
    """Resolve the Hugging Face Hub cache using its environment precedence."""
    environ = os.environ if environ is None else environ
    if environ.get("HF_HUB_CACHE"):
        return Path(environ["HF_HUB_CACHE"]).expanduser()
    if environ.get("HUGGINGFACE_HUB_CACHE"):  # the older name, still honoured by the hub
        return Path(environ["HUGGINGFACE_HUB_CACHE"]).expanduser()
    if environ.get("HF_HOME"):
        return Path(environ["HF_HOME"]).expanduser() / "hub"
    if environ.get("XDG_CACHE_HOME"):
        return Path(environ["XDG_CACHE_HOME"]).expanduser() / "huggingface" / "hub"
    home = Path.home() if home is None else Path(home)
    return home / ".cache" / "huggingface" / "hub"


def cache_path_for(profile, cache_root=None):
    """Return the exact Hugging Face cache directory for a profile."""
    if cache_root is None:
        cache_root = hub_cache_root()
    return Path(cache_root) / f"models--{profile.cache_repo.replace('/', '--')}"


def decoding_options(profile):
    """Options a model needs beyond the ones every model gets.

    A distilled model is told not to read each 30-second window in the light
    of the text before it. With that conditioning left on, distil-large-v3
    repeated whole phrases on long recordings and one run took five times as
    long; measured on an hour of long-form speech, word errors fell from 4.1%
    to 2.5% and from 3.2% to 2.5% with it off, and the repeats went away. It
    is also what faster-whisper's own instructions use for these models. The
    full-size models gained too little to change what they have always done."""
    if "distil" in profile.model_id.lower():
        return {"condition_on_previous_text": False}
    return {}


# The language codes Whisper accepts (faster_whisper.tokenizer._LANGUAGE_CODES).
# Kept here so the doctor and the panel can refuse a wrong one without loading
# the transcription libraries; a test compares the two lists.
LANGUAGE_CODES = frozenset("""
af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu ha haw he hi
hr ht hu hy id is it ja jw ka kk km kn ko la lb ln lo lt lv mg mi mk ml mn mr ms mt my ne nl nn no
oc pa pl ps pt ro ru sa sd si sk sl sn so sq sr su sv sw ta te tg th tk tl tr tt uk ur uz vi yi yo
zh yue
""".split())


def language_problem(value):
    """Why a WHISPER_LANG cannot be used, or None. Empty means "detect it"."""
    code = (value or "").strip().lower()
    if not code or code in LANGUAGE_CODES:
        return None
    return (f"WHISPER_LANG={value.strip()!r} is not a language code Whisper knows: write a "
            "two-letter code such as en, es or de, or leave it empty to detect the language")
