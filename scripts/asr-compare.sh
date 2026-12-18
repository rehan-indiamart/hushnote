#!/bin/bash
# Compare Whisper settings on the same clip of a recording, to pick the best for your meetings.
#   scripts/asr-compare.sh meeting.mp3 [START_SECONDS=600] [LENGTH_SECONDS=90]
# Tries: auto-detect, Hindi, English, and Hindi/English with the Hinglish prompt. Uses WHISPER_MODEL
# from .hushnoterc. Needs a clip with speech in it; the first minutes of a call are often small talk.
set -euo pipefail
AUDIO="${1:?usage: $0 AUDIO [START_SECONDS] [LENGTH_SECONDS]}"
START="${2:-600}"
LEN="${3:-90}"
DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
[ -f "$DIR/.hushnoterc" ] && { set -a; source "$DIR/.hushnoterc"; set +a; }
MODEL="${WHISPER_MODEL:-small}"
PY="$DIR/venv/bin/python3"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

ffmpeg -v error -y -ss "$START" -t "$LEN" -i "$AUDIO" -ar 16000 -ac 1 "$TMP/clip.wav"
echo "Clip: ${LEN}s from ${START}s of $(basename "$AUDIO"), model $MODEL"

run() {  # run LABEL LANGUAGE PROMPT
    local label="$1" lang="$2" prompt="$3" args=() t0=$SECONDS
    [ -n "$lang" ] && args=(-l "$lang")
    WHISPER_PROMPT="$prompt" WHISPER_PROMPT_EXTRA="${3:+$WHISPER_PROMPT_EXTRA}" "$PY" "$DIR/transcribe.py" "$TMP/clip.wav" -m "$MODEL" "${args[@]}" -o "$TMP/out.txt" >/dev/null 2>&1 || true
    echo; echo "=== $label  ($(( SECONDS - t0 ))s) ==="
    head -c 900 "$TMP/out.txt" 2>/dev/null || echo "(failed)"; echo
    rm -f "$TMP/out.txt"
}
run "auto-detect language"          ""   ""
run "Hindi"                         "hi" ""
run "English"                       "en" ""
run "Hindi + Hinglish prompt"       "hi" "hinglish"
run "English + Hinglish prompt"     "en" "hinglish"
