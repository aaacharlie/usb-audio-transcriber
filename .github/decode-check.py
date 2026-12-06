#!/usr/bin/env python3
"""Run the doctor's decoding self-test inside an installed package.

CI runs this with the interpreter of the pipx environment the wheel was just
installed into, where every dependency is at its newest allowed version. A
dependency release that breaks decoding (PyAV 19 did, in September 2026) then
turns CI red, on the weekly schedule too, instead of being found by a user.
"""
import sys
from pathlib import Path

import faster_whisper  # noqa: F401  (a missing library must fail here, not pass silently)
import usb_audio_transcriber

sys.path.insert(0, str(Path(usb_audio_transcriber.__file__).resolve().parent / "bin"))
import doctor  # noqa: E402

failure = doctor.decoder_failure()
print(f"FAIL {failure}" if failure else "OK  audio decoding")
sys.exit(1 if failure else 0)
