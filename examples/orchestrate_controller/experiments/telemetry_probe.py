"""Experiment A: compare Omnigent's context labels with Claude Code's own status line, turn by
turn.

Sends each prompt to a claude-native session, waits for the turn to end, then prints one JSON line
with
Omnigent's labels (omnigent.last_context_tokens/window) next to the native status-line
context_window block
that claude-native's bridge saved (context_raw.json). Bridge dirs are read-only and matched by
session ID.
Usage: OMNIGENT_DATA_DIR=<client store> python -I telemetry_probe.py SERVER SESSION_ID PROMPT
[PROMPT...]
"""

import json
import pathlib
import sys
import time

import httpx

from omnigent.cli_auth import load_token

BRIDGE_ROOT = pathlib.Path(f"/tmp/omnigent-{__import__('os').getuid()}/claude-native")


def bridge_dir(session_id):
    for path in BRIDGE_ROOT.glob("*/bridge.json"):
        try:
            if session_id in path.read_text():
                return path.parent
        except OSError:
            continue
    return None


def native_context(session_id):
    directory = bridge_dir(session_id)
    try:
        raw = json.loads((directory / "context_raw.json").read_text()) if directory else {}
    except (OSError, ValueError):
        raw = {}
    window = raw.get("context_window") or {}
    return {
        "model": (raw.get("model") or {}).get("id"),
        **{
            k: window.get(k)
            for k in (
                "used_percentage",
                "context_window_size",
                "total_input_tokens",
                "total_output_tokens",
                "current_usage",
            )
        },
    }


def wait_idle(http, session_id, started, timeout=900):
    while time.monotonic() - started < timeout:
        time.sleep(3)
        status = http.get(f"/v1/sessions/{session_id}").json().get("status")
        if status != "running" and time.monotonic() - started > 8:
            return status
    return "timeout"


def main(server, session_id, *prompts):
    token = load_token(server)
    with httpx.Client(
        base_url=server, timeout=60, headers={"Authorization": f"Bearer {token}"}
    ) as http:
        for turn, prompt in enumerate(prompts, 1):
            started = time.monotonic()
            event = {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
            }
            accepted = http.post(f"/v1/sessions/{session_id}/events", json=event).status_code
            status = wait_idle(http, session_id, started)
            labels = http.get(f"/v1/sessions/{session_id}/labels").json().get("labels", {})
            tokens, window = (
                labels.get("omnigent.last_context_tokens"),
                labels.get("omnigent.last_context_window"),
            )
            print(
                json.dumps(
                    {
                        "turn": turn,
                        "accepted": accepted,
                        "status": status,
                        "seconds": round(time.monotonic() - started, 1),
                        "omnigent": {
                            "tokens": tokens,
                            "window": window,
                            "occupancy": round(int(tokens) / int(window), 4)
                            if tokens and window
                            else None,
                        },
                        "native": native_context(session_id),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    main(*sys.argv[1:])
