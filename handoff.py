"""Build the public event marker read by the ChatGPT analysis task."""
import argparse
import json
import re
from pathlib import Path


def build_marker(state, previous, commit, test_id=None):
    if re.fullmatch(r"[a-f0-9]{40}", commit) is None:
        raise ValueError("Invalid Git revision")
    if previous.get("schema") != 1:
        raise ValueError("Unsupported handoff schema")

    previous_ids = set(previous["signals"])
    signal_ids = list(dict.fromkeys(signal["id"] for signal in state["signals"]))
    if any(re.fullmatch(r"[a-f0-9]{64}", signal_id) is None for signal_id in signal_ids):
        raise ValueError("Invalid radar signal ID")
    if test_id is not None:
        if re.fullmatch(r"[0-9]+-[0-9]+", test_id) is None:
            raise ValueError("Invalid test run ID")
        return {
            "schema": 1,
            "kind": "transport_test",
            "state_commit": commit,
            "signals": previous["signals"],
            "test_id": test_id,
        }
    if not set(signal_ids) - previous_ids:
        return None
    return {"schema": 1, "kind": "signals", "state_commit": commit, "signals": signal_ids}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("marker", type=Path)
    parser.add_argument("commit")
    parser.add_argument("--test-id")
    args = parser.parse_args()
    state = json.loads(args.state.read_text(encoding="utf-8"))
    previous = json.loads(args.marker.read_text(encoding="utf-8"))
    marker = build_marker(state, previous, args.commit, args.test_id)
    if marker is not None:
        args.marker.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
