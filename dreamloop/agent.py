"""Agent: client for OpenAI-compatible endpoints.

With DREAMLOOP_MOCK=1 it enters mock mode: HumanEval tasks carrying a
canonical_solution get the correct answer back (for pipeline self-checks);
everything else gets a placeholder destined to fail.
"""
import os, re, time

import requests

from .prompts import CODE_SYSTEM, LEAN_SYSTEM

SYSTEM = {"code": CODE_SYSTEM, "lean": LEAN_SYSTEM}
FENCE = re.compile(r"```(?:python|py|lean|lean4)?\s*\n(.*?)```", re.S)


def _chat(cfg, messages, temperature):
    api = cfg["api"]
    key = os.environ.get(api.get("key_env", "DREAMLOOP_API_KEY"), "")
    r = requests.post(
        f"{api['base_url'].rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"model": api["model"], "messages": messages,
              "temperature": temperature, "max_tokens": 2048},
        timeout=api.get("timeout", 120),
    )
    if r.status_code in (401, 403):
        # retrying auth errors is pointless; fail fast with a readable message
        raise SystemExit(f"API authentication failed (HTTP {r.status_code}): check the "
                         f"{api.get('key_env', 'DREAMLOOP_API_KEY')} environment variable")
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _mock_solve(task, temperature):
    canon = task.meta.get("canonical_solution")
    if canon:  # pipeline self-check: hand back a correct solution the verifier accepts
        if task.domain == "code":
            body = task.prompt.rstrip() + "\n" + canon + "\n"
            return f"```python\n{task.prompt.split('def ')[0]}```", task.prompt.rstrip() + "\n" + canon
        return f"```lean\n{canon}\n```", canon
    if task.domain == "code":
        entry = task.meta.get("entry_point", "f")
        code = f"def {entry}(*args, **kwargs):\n    raise NotImplementedError\n"
        return f"```python\n{code}```", code
    return "```lean\nsorry\n```", "sorry"


def solve(cfg, task, n_attempts: int, temperature: float):
    """Returns [{"raw":..., "code":..., "temperature":...}, ...]; code is the extracted,
    verifiable artifact.

    temperature is the value actually used for that sample (in-task temperature
    ladder capped at 1.2), recorded faithfully in the hippocampus.
    """
    if os.environ.get("DREAMLOOP_MOCK") == "1":
        out = []
        for i in range(n_attempts):
            raw, code = _mock_solve(task, temperature)
            out.append({"raw": raw, "code": code,
                        "temperature": min(1.2, temperature + 0.05 * i)})
        return out

    key_env = cfg["api"].get("key_env", "DREAMLOOP_API_KEY")
    if not os.environ.get(key_env):
        raise SystemExit(f"environment variable {key_env} has no API key "
                         "(use DREAMLOOP_MOCK=1 for self-checks)")

    messages = [{"role": "system", "content": SYSTEM[task.domain]},
                {"role": "user", "content": task.prompt}]
    out = []
    for i in range(n_attempts):
        # mild within-task temperature ramp to manufacture diversity for DPO contrast pairs
        temp = min(1.2, temperature + 0.05 * i)
        for backoff in (2, 8, 30):  # simple backoff for 429/5xx
            try:
                raw = _chat(cfg, messages, temp)
                break
            except (requests.RequestException, KeyError) as e:
                print(f"  api retry after {backoff}s: {e}")
                time.sleep(backoff)
                raw = None
        if raw is None:
            continue
        m = FENCE.search(raw)
        code_text = m.group(1).strip() if m else raw.strip()
        out.append({"raw": raw, "code": code_text, "temperature": temp})
    return out
