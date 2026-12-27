"""Optional server-side road-surface classifier. OFF unless RW_CLASSIFIER is set AND it passed eval/run_eval.py.

Default design: the service does NOT classify. MCP clients (Grok, Claude) receive the frames as images and judge
them themselves, so there is no extra model bill and no unvetted model deciding safety. Enable a provider only
after `uv run eval/run_eval.py --provider <p>` prints PASS (0 dangerous understatements).

RW_CLASSIFIER = workers-ai | openai | anthropic | xai   (+ the provider's credentials in the environment)
  workers-ai: CLOUDFLARE_ACCOUNT_ID + RW_WORKERS_AI_TOKEN (a token with ONLY Workers AI permission);
              model RW_CLASSIFIER_MODEL, default @cf/mistralai/mistral-small-3.1-24b-instruct (the one that passed).
RW_CLASSIFIER_MAX_PER_H (default 120) caps model calls per hour; over the cap, frames are simply not classified.
Low-priority frames (interstate-corridor watches) stop at half the cap, so trip-route cameras always get classified.
The classifier is ADVISORY: official chain controls/closures always override it, and it may only raise concern.
Returns (surface, confidence, classifier, reason) or None.

Eval history (eval/results_*.json):
  2026-12-03 grok-cli (Grok Build CLI): FAIL - 4 dangerous understatements (snow_covered -> wet/dry), 56% accepted.
  2026-12-03 openai gpt-5-mini: not run (account out of credits).
  2026-12-03 workers-ai llama-4-scout-17b: FAIL - 1 dangerous (snowy Hwy 267 at dusk -> wet), 85% accepted.
  2026-12-03 workers-ai mistral-small-3.1-24b: PASS - 0 gate errors, 0 dangerous, 85% accepted (23/27).
             Caveat: 27 frames is a small set and 85% is exactly the bar; it calls some wet roads dry.
"""
from __future__ import annotations

import base64
import json
import os
import urllib.request

PROMPT = (
    "You are checking a highway traffic-camera image for winter driving conditions. Look ONLY at the travel lanes "
    "of the road surface (ignore snow on shoulders, trees and hills). Answer with JSON only: "
    '{"surface": one of ["dry","wet","slush","snow_covered","unknown"], "confidence": 0-1, "reason": "<12 words"}. '
    'Use "unknown" if the lanes are not clearly visible (night glare, fog, obstructed lens, placeholder card). '
    "When unsure between two, pick the MORE hazardous one.")
VALID = {"dry", "wet", "slush", "snow_covered", "unknown"}


def _post(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})
    return json.loads(urllib.request.urlopen(req, timeout=60).read())


def _parse(txt, who):
    try:
        d = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
        s = d.get("surface")
        out = (s if s in VALID else "unknown", float(d.get("confidence") or 0), who, str(d.get("reason", ""))[:120])
    except Exception:  # noqa: BLE001
        out = ("unknown", 0.0, who, "unparseable")
    try:
        import telemetry
        telemetry.capture("classified", {"classifier": who, "surface": out[0], "confidence": out[1], "parse_ok": out[3] != "unparseable"})
    except Exception:  # noqa: BLE001
        pass
    return out


_calls = []


def classify(img: bytes, cam: dict, low_priority: bool = False):
    import time
    p = os.environ.get("RW_CLASSIFIER", "").lower()
    if not p or not img:
        return None
    now = time.time()
    _calls[:] = [t for t in _calls if t > now - 3600]
    cap = int(os.environ.get("RW_CLASSIFIER_MAX_PER_H", "120"))
    if len(_calls) >= (cap // 2 if low_priority else cap):  # interstate-corridor cameras only get the trip routes' leftovers
        return None
    _calls.append(now)
    b64 = base64.b64encode(img).decode()
    try:
        if p == "workers-ai":
            model = os.environ.get("RW_CLASSIFIER_MODEL", "@cf/mistralai/mistral-small-3.1-24b-instruct")
            d = _post(f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CLOUDFLARE_ACCOUNT_ID']}/ai/run/{model}",
                      {"messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT},
                                                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}],
                       "max_tokens": 200}, {"Authorization": f"Bearer {os.environ['RW_WORKERS_AI_TOKEN']}"})
            r = d["result"]["response"]
            return _parse(r if isinstance(r, str) else json.dumps(r), f"workers-ai:{model.split('/')[-1]}")
        if p in ("openai", "xai"):
            url = "https://api.openai.com/v1/chat/completions" if p == "openai" else "https://api.x.ai/v1/chat/completions"
            key = os.environ["OPENAI_API_KEY" if p == "openai" else "XAI_API_KEY"]
            model = os.environ.get("RW_CLASSIFIER_MODEL", "gpt-5-mini" if p == "openai" else "grok-4-fast")
            d = _post(url, {"model": model, "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT}, {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}]},
                {"Authorization": f"Bearer {key}"})
            return _parse(d["choices"][0]["message"]["content"], f"{p}:{model}")
        if p == "anthropic":
            model = os.environ.get("RW_CLASSIFIER_MODEL", "claude-haiku-5-5")
            d = _post("https://api.anthropic.com/v1/messages", {"model": model, "max_tokens": 200, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}}, {"type": "text", "text": PROMPT}]}]},
                {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"})
            return _parse(d["content"][0]["text"], f"anthropic:{model}")
    except Exception as e:  # noqa: BLE001  (a classifier outage must never stop collection)
        try:
            import telemetry
            telemetry.capture("classifier_error", {"classifier": p, "error": str(e)[:160]})
        except Exception:  # noqa: BLE001
            pass
        return ("unknown", 0.0, p, f"error: {e}"[:120])
    return None
