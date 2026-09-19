"""OpenAI-compatible client and text parsing shared by the dreaming subsystem
(explore / dream).

Keeps the same endpoint conventions as agent.py's older client (config.api) but
is implemented independently, so the original weight-upgrade line stays
untouched. The fence regex covers python/py/lean/lean4 (the old line's regex
choked on lean fences; that bug is not carried over here).
"""
import os, re, time

import requests

FENCE = re.compile(r"```(?:python|py|lean|lean4)?\s*\n(.*?)```", re.S)


def chat(cfg, system, user, temperature, max_tokens=2048):
    """One chat completion; 3 attempts total (5s/20s backoff between failures), then raises."""
    api = cfg["api"]
    key = os.environ.get(api.get("key_env", "DREAMLOOP_API_KEY"), "")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    last = None
    for i, backoff in enumerate((5, 20, 0)):
        if i:
            time.sleep(backoff)
        try:
            r = requests.post(
                f"{api['base_url'].rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": api["model"], "messages": messages,
                      "temperature": temperature, "max_tokens": max_tokens},
                timeout=api.get("timeout", 120),
            )
            if r.status_code in (401, 403):
                # retrying auth errors is pointless; fail fast with a readable message
                raise SystemExit(f"API authentication failed (HTTP {r.status_code}): check the "
                                 f"{api.get('key_env', 'DREAMLOOP_API_KEY')} environment variable")
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        except (requests.RequestException, KeyError) as e:
            last = e
            print(f"  api attempt {i + 1}/3 failed: {e}")
    raise last


def extract_fence(text, fallback_raw=True):
    """Extract the first code fence (language-agnostic); optionally fall back to raw text."""
    m = FENCE.search(text or "")
    if m:
        return m.group(1).strip()
    return (text or "").strip() if fallback_raw else ""


def extract_python(text):
    """Policy-developer agent reply -> complete policy source; None if unrecognized."""
    m = re.search(r"```python\s*\n(.*?)```", text or "", re.S)
    if m:
        return m.group(1).strip()
    m = re.search(r"```\s*\n(.*?)```", text or "", re.S)
    if m and "class OptimalPolicy" in m.group(1):
        return m.group(1).strip()
    if "class OptimalPolicy" in (text or ""):
        return (text or "").strip()
    return None
