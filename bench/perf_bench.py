#!/usr/bin/env python3
"""personal-model-relay end-to-end benchmark (reproducible).

Measures the relay against a same-machine local baseline:
  S1  5x short stream            -> median TTFB / total
  S2  long output (700 tokens)   -> output tok/s, relay vs local
  S3  ~6K-token cold prefix      -> TTFT, relay vs local (different random texts)
  S4  2 concurrent short streams -> queue behaviour

Usage:
  RELAY_TOKEN=<hex> python bench/perf_bench.py \
      --relay http://SERVER:8080/v1/chat/completions \
      --local http://127.0.0.1:1235/v1/chat/completions \
      --model basalt-35b-abliterated

If --token is omitted and RELAY_TOKEN is not set, the token is read over SSH
from the relay server (maintenance-machine default).
"""
import argparse
import json
import os
import random
import re
import statistics
import subprocess
import threading
import time
import urllib.request

WORDS = ["alpha", "bravo", "delta", "echo", "forest", "river", "mountain", "crystal",
         "harbor", "lantern", "meadow", "signal", "thunder", "velvet", "winter",
         "zephyr", "anchor", "breeze", "candle", "driftwood", "ember", "falcon",
         "glacier", "horizon", "island"]


def get_token(args):
    if args.token:
        return args.token.strip()
    env = os.environ.get("RELAY_TOKEN", "").strip()
    if env:
        return env
    out = subprocess.check_output(["ssh", args.token_host, args.token_cmd],
                                  text=True, stderr=subprocess.DEVNULL)
    m = re.search(r"[0-9a-f]{48}", out)
    if not m:
        raise SystemExit("could not obtain token (set RELAY_TOKEN)")
    return m.group(0)


def stream(url, token, payload, timeout=900):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    t0 = time.time()
    ttfb = None
    chunks = 0
    text = []
    usage = None
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        buf = b""
        while True:
            block = resp.read1(65536)
            if not block:
                break
            if ttfb is None:
                ttfb = time.time() - t0
            buf += block
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line.startswith(b"data: "):
                    continue
                body = line[6:].strip()
                if body == b"[DONE]":
                    continue
                try:
                    j = json.loads(body)
                except Exception:
                    continue
                chunks += 1
                if j.get("usage"):
                    usage = j["usage"]
                for c in j.get("choices") or []:
                    d = c.get("delta") or {}
                    if d.get("content"):
                        text.append(d["content"])
    total = time.time() - t0
    return ttfb, total, chunks, "".join(text), usage


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--relay", default=os.environ.get("RELAY_URL", "http://127.0.0.1:8080/v1/chat/completions"))
    p.add_argument("--local", default=os.environ.get("LOCAL_URL", ""))
    p.add_argument("--model", default=os.environ.get("RELAY_MODEL", "basalt-35b-abliterated"))
    p.add_argument("--token", default="")
    p.add_argument("--token-host", default=os.environ.get("RELAY_TOKEN_HOST", "a101"))
    p.add_argument("--token-cmd", default="grep -oE '[0-9a-f]{48}' /etc/nginx/.relay-token.conf")
    p.add_argument("--short-runs", type=int, default=5)
    p.add_argument("--long-tokens", type=int, default=700)
    p.add_argument("--prefix-words", type=int, default=5200)
    args = p.parse_args()
    token = get_token(args)

    def payload(prompt, max_tokens):
        return {"model": args.model, "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens, "stream": True, "reasoning_effort": "none"}

    print("== S1: %dx short stream via %s (max_tokens=40, effort none)" % (args.short_runs, args.relay))
    rows = []
    for i in range(args.short_runs):
        ttfb, total, chunks, _, _ = stream(args.relay, token, payload("Say ok.", 40))
        rows.append((ttfb, total))
        print("  #%d ttfb=%.3fs total=%.3fs chunks=%d" % (i + 1, ttfb, total, chunks))
    print("  MEDIAN ttfb=%.3fs total=%.3fs" % (
        statistics.median(r[0] for r in rows), statistics.median(r[1] for r in rows)))

    print("== S2: long output (%d tokens)" % args.long_tokens)
    long_prompt = "List 40 short numbered facts about the ocean, one per line, no extra text."
    targets = [("relay", args.relay)] + ([("local", args.local)] if args.local else [])
    for label, url in targets:
        ttfb, total, chunks, _, usage = stream(url, token, payload(long_prompt, args.long_tokens))
        ct = (usage or {}).get("completion_tokens")
        speed = (ct / (total - ttfb)) if ct else 0
        print("  %-5s ttfb=%.3fs total=%.2fs chunks=%d tokens=%s speed=%.1f tok/s" % (
            label, ttfb, total, chunks, ct, speed))

    if args.local:
        print("== S3: ~6K-token cold prefix, TTFT relay vs local (different random texts)")
        seed = int(time.time())
        rnd = random.Random(seed)
        print("  (seed=%d)" % seed)
        for label, url in (("relay", args.relay), ("local", args.local)):
            body = " ".join(rnd.choice(WORDS) for _ in range(args.prefix_words))
            prompt = body + "\n\nIgnore the noise above. Reply with exactly one word: ready."
            ttfb, total, chunks, text, usage = stream(url, token, payload(prompt, 16))
            print("  %-5s prompt_tokens=%s ttfb=%.3fs total=%.3fs reply=%r" % (
                label, (usage or {}).get("prompt_tokens"), ttfb, total, text[:24]))

    print("== S4: 2 concurrent short streams via relay")
    res = {}

    def worker(k):
        res[k] = stream(args.relay, token, payload("Say ok.", 40))

    threads = [threading.Thread(target=worker, args=(k,)) for k in (1, 2)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for k in (1, 2):
        ttfb, total, chunks, text, _ = res[k]
        print("  worker%d ttfb=%.3fs total=%.3fs ok=%s" % (k, ttfb, total, bool(text)))
    print("  wall=%.2fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
