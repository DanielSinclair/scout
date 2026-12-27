# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Evaluate a road-surface classifier on the labeled camera frames in eval/labels.csv.

  uv run eval/run_eval.py --provider gates              # free: checks only the quality gates (placeholder/blank detection)
  uv run eval/run_eval.py --provider openai             # gpt-5-mini vision (needs OPENAI_API_KEY; ~$0.01 per run)
  uv run eval/run_eval.py --provider anthropic          # Claude Haiku (needs ANTHROPIC_API_KEY)
  uv run eval/run_eval.py --provider workers-ai         # Llama 4 Scout vision by default; RW_WORKERS_AI_MODEL to override (needs CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN)
  uv run eval/run_eval.py --provider grok-cli           # the logged-in Grok Build CLI (no key)

Scoring (what "misclassification" means here):
  - gate errors: a placeholder frame that passes the gates, or a good frame that gets rejected. Must be 0.
  - DANGEROUS: the model says dry/wet on a frame labelled snow_covered/slush (understating the hazard). Must be 0.
  - accepted: the answer is in the row's `accept` set (e.g. 'unknown' is acceptable for night glare).
  - abstention on unknown rows: when the road can't be seen, the model should say 'unknown', not guess.
Pass bar for production: 0 gate errors, 0 dangerous, >= 85% accepted.
"""
import argparse
import base64
import csv
import datetime as dt
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import camquality  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
LABELS = ["dry", "wet", "slush", "snow_covered", "unknown"]
PROMPT = (
    "You are checking a highway traffic-camera image for winter driving conditions. Look ONLY at the travel lanes "
    "of the road surface (ignore snow on shoulders, trees and hills). Answer with JSON only: "
    '{"surface": one of ["dry","wet","slush","snow_covered","unknown"], "confidence": 0-1, "visibility": "good"|"poor", '
    '"reason": "<12 words"}. Use "unknown" if the lanes are not clearly visible (night glare, fog, obstructed or blurred '
    "lens, placeholder card). When unsure between two, pick the MORE hazardous one.")


def b64(path):
    return base64.b64encode(open(path, "rb").read()).decode()


def post(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})
    return json.loads(urllib.request.urlopen(req, timeout=120).read())


def parse(txt):
    try:
        s = txt[txt.index("{"): txt.rindex("}") + 1]
        d = json.loads(s)
        return d.get("surface", "unknown"), d
    except Exception:  # noqa: BLE001
        return "unparseable", {"raw": txt[:200]}


def classify(provider, path):
    if provider == "openai":
        d = post("https://api.openai.com/v1/chat/completions", {
            "model": os.environ.get("OPENAI_VISION_MODEL", "gpt-5-mini"),
            "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT},
                                                       {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64(path)}"}}]}]},
            {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"})
        return parse(d["choices"][0]["message"]["content"])
    if provider == "anthropic":
        d = post("https://api.anthropic.com/v1/messages", {
            "model": os.environ.get("ANTHROPIC_VISION_MODEL", "claude-haiku-5-5"), "max_tokens": 200,
            "messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64(path)}},
                                                      {"type": "text", "text": PROMPT}]}]},
            {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"})
        return parse(d["content"][0]["text"])
    if provider == "workers-ai":
        acct, tok = os.environ["CLOUDFLARE_ACCOUNT_ID"], os.environ["CLOUDFLARE_API_TOKEN"]
        d = post(f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/" + os.environ.get("RW_WORKERS_AI_MODEL", "@cf/meta/llama-4-scout-17b-16e-instruct"),
                 {"messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT},
                                                           {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64(path)}"}}]}],
                  "max_tokens": 200}, {"Authorization": f"Bearer {tok}"})
        r = d["result"]["response"]
        return parse(r if isinstance(r, str) else json.dumps(r))
    if provider == "grok-cli":  # uses the locally logged-in Grok Build CLI (no API key needed)
        import subprocess
        r = subprocess.run(["grok", "-p", f"Read the image file ./{os.path.basename(path)} in the current directory and look at it. " + PROMPT,
                            "--output-format", "plain"], cwd=os.path.dirname(path), capture_output=True, text=True, timeout=300)
        return parse(r.stdout)
    raise SystemExit(f"unknown provider {provider}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", default="gates", choices=["gates", "openai", "anthropic", "workers-ai", "grok-cli"])
    a = ap.parse_args()
    rows = list(csv.DictReader(open(os.path.join(HERE, "labels.csv"))))
    gate_err, dangerous, accepted, n_cls, results = 0, 0, 0, 0, []
    conf = {e: {p: 0 for p in LABELS + ["unparseable", "gated"]} for e in LABELS + ["unusable"]}
    # Use a daytime timestamp so the gates test image content only (night flags are tested separately).
    noon = dt.datetime(2026, 12, 3, 20, 0, tzinfo=dt.timezone.utc)
    pre = {}
    if a.provider not in ("gates",):
        import concurrent.futures as cf
        todo = [r["file"] for r in rows if camquality.assess(open(os.path.join(HERE, "frames", r["file"]), "rb").read(), 39.3, -120.3,
                                                             dt.datetime(2026, 12, 3, 20, 0, tzinfo=dt.timezone.utc))["usable"]]
        with cf.ThreadPoolExecutor(4 if a.provider == "grok-cli" else 2) as ex:
            for f, res in zip(todo, ex.map(lambda f: classify(a.provider, os.path.join(HERE, "frames", f)), todo)):
                pre[f] = res
    for r in rows:
        path = os.path.join(HERE, "frames", r["file"])
        q = camquality.assess(open(path, "rb").read(), 39.3, -120.3, noon)
        gate = "usable" if q["usable"] else "unusable"
        if gate != r["gate"]:
            gate_err += 1
        if not q["usable"]:
            pred, detail = "gated", {"flags": q["flags"]}
        elif a.provider == "gates":
            pred, detail = None, {}
        else:
            pred, detail = pre[r["file"]]
            n_cls += 1
        acc = r["accept"].split("|")
        ok = pred is None or pred in acc or (pred == "gated" and "unusable" in acc)
        danger = r["expected"] in ("snow_covered", "slush") and pred in ("dry", "wet")
        dangerous += danger
        accepted += ok
        if pred is not None:
            conf[r["expected"]][pred if pred in conf[r["expected"]] else "unparseable"] += 1
        results.append({"file": r["file"], "expected": r["expected"], "gate": gate, "pred": pred, "ok": ok, "dangerous": danger, **detail})
    print(f"provider={a.provider} frames={len(rows)} classified={n_cls}")
    print(f"gate errors: {gate_err} (must be 0)")
    if a.provider != "gates":
        print(f"DANGEROUS understatements: {dangerous} (must be 0)")
        print(f"accepted: {accepted}/{len(rows)} = {accepted / len(rows):.0%} (bar: 85%)")
        print("\nconfusion (rows = expected, cols = predicted):")
        cols = LABELS + ["unparseable", "gated"]
        print(f'{"":14}' + "".join(f"{c[:9]:>10}" for c in cols))
        for e, row in conf.items():
            print(f"{e:14}" + "".join(f"{row[c]:>10}" for c in cols))
        for x in results:
            if not x["ok"] or x["dangerous"]:
                print(f'  ✗ {x["file"]}: expected {x["expected"]}, got {x["pred"]} {x.get("reason", "")}')
    tag = a.provider + ("_" + os.environ.get("RW_WORKERS_AI_MODEL", "@cf/meta/llama-4-scout-17b-16e-instruct").split("/")[-1] if a.provider == "workers-ai" else "")
    out = os.path.join(HERE, f"results_{tag}_{time.strftime('%Y%m%d-%H%M%S')}.json")
    json.dump(results, open(out, "w"), indent=1)
    print(out)
    passed = gate_err == 0 and (a.provider == "gates" or (dangerous == 0 and accepted / len(rows) >= 0.85))
    print("PASS" if passed else "FAIL")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
