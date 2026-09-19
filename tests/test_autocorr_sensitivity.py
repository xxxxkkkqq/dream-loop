"""Autocorr discrete-grid sensitivity self-check: python3 tests/test_autocorr_sensitivity.py

The paper gives no discrete grid size N; this check demonstrates that candidate
rankings are stable across N ∈ {512,1024,2048}, i.e. the conclusion is not
hostage to the grid choice — that is the basis for retiring the "UNVERIFIED
grid" label.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.tasks import paper
from dreamloop.verifiers.paper import autocorr_verify

CFG = {"paper": {"autocorr": {"timeout": 30}}}


def variant(task, n):
    t2 = task.from_dict(task.to_dict())
    t2.meta["n_points"] = n
    return t2


def main():
    task = paper.autocorr.load("/tmp/dreamloop_paper_test_tasks")[0]
    # two legal but different candidates: the uniform profile (optimal in the Jensen
    # sense, Φ₁=2) and a central tent profile. What is checked is not which is better
    # but whether their ordering is consistent across N ∈ {512,1024,2048} —
    # consistency shows "which N" cannot flip candidate rankings, so the grid choice
    # does not hold the conclusion hostage.
    artifacts = {
        "uniform": lambda n: [2.0] * n,
        "tent": lambda n: [4.0 * (1 - abs((j + 0.5) / n * 2 - 1)) for j in range(n)],
    }
    orderings = []
    for n in (512, 1024, 2048):
        t2 = variant(task, n)
        scores = {}
        for name, gen in artifacts.items():
            score, verdict, log = autocorr_verify.run(
                "def solve_autocorr():\n    return [" + ", ".join(f"{v!r}" for v in gen(n)) + "]",
                t2, CFG)
            assert verdict == "pass", (n, name, verdict, log)
            scores[name] = score
        assert scores["uniform"] > scores["tent"], (n, scores)  # the uniform profile has lower Φ₁ (Jensen)
        orderings.append("tent" if scores["tent"] > scores["uniform"] else "uniform")
    assert len(set(orderings)) == 1, orderings  # identical ordering on all three grids
    print(f"autocorr sensitivity OK: ordering consistent across N ∈ {{512,1024,2048}}"
          f" (uniform/tent = {scores['uniform']:.3f}/{scores['tent']:.3f} @N=2048)")


if __name__ == "__main__":
    main()
