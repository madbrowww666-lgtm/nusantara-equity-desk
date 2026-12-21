#!/usr/bin/env python3
"""Entrypoint: copy PREDICTED.json manifest to /output and ./output.

Searches (in order): $PREDICTED_JSON, cwd, this script's directory, its
parent. Missing manifest is logged, not fatal. With --live (or env
RUN_BOT=1) it then starts the trading loop in bot.py.
"""
import os
import shutil
import sys


def find_manifest():
    candidates = []
    if os.environ.get("PREDICTED_JSON"):
        candidates.append(os.environ["PREDICTED_JSON"])
    here = os.path.dirname(os.path.abspath(__file__))
    candidates += [os.path.join(os.getcwd(), "PREDICTED.json"),
                   os.path.join(here, "PREDICTED.json"),
                   os.path.join(os.path.dirname(here), "PREDICTED.json")]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def main():
    src = find_manifest()
    if src:
        for dest_dir in ("/output", os.path.join(os.getcwd(), "output")):
            try:
                os.makedirs(dest_dir, exist_ok=True)
                shutil.copyfile(src, os.path.join(dest_dir, "PREDICTED.json"))
                print(f"copied {src} -> {dest_dir}/PREDICTED.json", flush=True)
            except Exception as e:
                print(f"could not copy manifest to {dest_dir}: {e}",
                      flush=True)
    else:
        print("PREDICTED.json not found in cwd/script dir/parent; "
              "nothing copied", flush=True)
    if "--live" in sys.argv or os.environ.get("RUN_BOT") == "1":
        sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--live"]
        import bot
        bot.main()


if __name__ == "__main__":
    main()
