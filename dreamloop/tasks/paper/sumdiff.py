"""Paper task domain: the Sum–Difference Problem (mathematical optimization,
Dream-RSI paper / arXiv 2609.14858).

Paper definition (appendix experiments section): construct a finite set A ⊂ ℤ
maximizing
    Γ(A) := log(|A+A| / |A|) / log(|A−A| / |A|),
where A+A = {a+a′} and A−A = {a−a′}. Γ > 1 ⇔ |A+A| > |A−A| (the MSTD phenomenon).
Dream-RSI reports the optimum 1.145427 (higher is better).

Source verification status:
- the paper body gives the Γ definition above and the Dream-RSI value 1.145427
  (arXiv 2609.14858 HTML full text, https://arxiv.org/html/2609.14858v1,
  checked during this implementation);
- SimpleTES (arXiv 2604.19341, https://github.com/wq-will/SimpleTES) reports the
  evolution 1.121936 → 1.143975 on the same problem, cross-confirming the Γ form;
- the same problem family appears in AlphaEvolve / OpenEvolve as "sums and
  differences of finite sets"
  (https://github.com/algorithmicsuperintelligence/openevolve
  examples/alphaevolve_math_problems/sums_diffs_finite_sets/), but its evaluator
  uses the C6-constant form 1 + log(|U−U|/|U+U|)/log(2·max U + 1), different from
  the paper's Γ form adopted here; the paper's element range / size constraints
  on A are not given in any accessible text.

DEFINITION: the Γ(A) objective follows the paper verbatim (checked); the size
guardrails (|A| ≤ 2000, element span ≤ 1e6) are the verifier's anti-resource-
abuse guardrails, not given by the paper, UNVERIFIED against the paper
(sources: https://arxiv.org/html/2609.14858v1 ,
https://github.com/algorithmicsuperintelligence/openevolve).

mock_artifact is a hand-made small set (Γ ≈ 1.0468, weak but legal) for the
pipeline self-check.
"""
from ..base import Task, save_cache, load_cache

TASK_ID = "paper/sumdiff"

# Anti-resource-abuse guardrails (not mathematical constraints): bounds the |A|² set computations
MAX_SET_SIZE = 2000
MAX_SPREAD = 10 ** 6   # upper bound on max(A) − min(A)

TASK_PROMPT = """\
Construct a finite set of integers A ⊂ ℤ maximizing
    Γ(A) = log(|A+A| / |A|) / log(|A−A| / |A|),
where A+A = {a+a′ : a,a′ ∈ A} and A−A = {a−a′ : a,a′ ∈ A}.
(Γ > 1 iff |A+A| > |A−A|, the more-sums-than-differences phenomenon.)

Implement build_set(), returning a list of distinct integers (≥ 2 elements,
negatives allowed). Only the standard library / numpy may be imported; no file or
network I/O. The verifier recomputes |A+A|, |A−A| and Γ itself and never reads
(never trusts) values you report.

Scoring (Dream-RSI paper): score = Γ(A), higher is better. The paper's known
optimum is 1.145427, for reference only. The element span must not exceed 1e6 and
the set must not exceed 2000 elements (anti-resource-abuse guardrails).
"""

# Pipeline self-check (DREAMLOOP_MOCK=1): an MSTD set with |A+A|=39 > |A−A|=37, Γ≈1.0468, weak but legal
MOCK_ARTIFACT = '''\
def build_set():
    return [0, 1, 2, 5, 8, 9, 10, 11, 15, 16, 18, 19]
'''


def task():
    return Task(
        id=TASK_ID,
        domain="sumdiff",
        prompt=TASK_PROMPT,
        meta={
            "entry_point": "build_set",
            "max_set_size": MAX_SET_SIZE,
            "max_spread": MAX_SPREAD,
            "mock_artifact": MOCK_ARTIFACT,
        },
    )


def load(cache_dir):
    cached = load_cache(cache_dir, "sumdiff")
    if cached is not None:
        return cached
    tasks = [task()]
    save_cache(tasks, cache_dir, "sumdiff")
    return tasks
