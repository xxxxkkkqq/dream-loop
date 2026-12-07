"""Minimal self-check for the replay simulator (no pytest): python3 tests/test_replay.py

Covers the key Stage 2 semantics of the paper:
- picking the root reveals the "earliest-created unrevealed child"; picking a
  non-root reveals its only recorded child;
- already-revealed content is never revealed twice; picking a node with no
  successor yields nothing;
- prefix visibility: legal_actions / observed contain only revealed content;
- equation 1 distinguishes exploration orders (the average-attempts-per-round
  reward for parallel batches);
- same policy + same world => deterministic replay (identical trail and V).
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.discovery import DiscoveryTree
from dreamloop.policy_loader import BUILTIN_POLICY, instantiate
from dreamloop.question import Question


class FakeTask:
    id = "demo/0"
    domain = "code"
    prompt = "P"
    meta = {}


def build_tree():
    """r -> {a(0.5), b(1.0)};  a -> c(0.7);  c -> d(0.9)  (b and d are childless leaves)"""
    t = DiscoveryTree.new("w1", FakeTask(), baseline_score=0.0)
    t.add_child("r", "", "a1", "", 0.5, False, "assert")
    t.add_child("r", "", "a2", "", 1.0, True, "")
    t.add_child("n1", "", "a3", "", 0.7, False, "assert")
    t.add_child("n3", "", "a4", "", 0.9, False, "")
    return t


def build_fixed_tree():
    t = DiscoveryTree.new("fixed", FakeTask(), baseline_score=0.0)
    t.scaffold_grid(branches=2, refine=1)
    t.mark_evaluated("b0_a0", "p", "a0", "", 0.5, False, "wrong")
    t.mark_evaluated("b1_a0", "p", "b0", "", 1.0, True, "")
    t.mark_evaluated("b0_a1", "p", "a1", "", 0.7, False, "wrong")
    return t


def replay(tree, batches, W=4, K2=10, beta1=0.01, beta2=0.05):
    q = Question(tree, mode="replay", workers=W, round_limit=K2)
    for b in batches:
        q.probe_batch(b)
    return q


def main():
    t = build_tree()

    # prefix visibility: only the root is visible at the start
    q0 = Question(t, mode="replay", workers=2, round_limit=10)
    assert q0.legal_actions() == ["r"] and q0.observed() == [] and q0.meta("n1") is None

    # the policy gets the facade: tree/revealed set/trail are unreachable by
    # construction (prefix visibility is a hard constraint)
    view = q0.view
    for hidden in ("_tree", "revealed", "trail", "mode", "executor", "rounds", "observed_attr"):
        assert not hasattr(view, hidden)
    assert view.legal_actions() == ["r"] and view.max_parallelism() == 2

    # picking the root reveals in creation order: first -> a, then -> b
    q = replay(t, [["r"], ["r"]])
    assert [o.branch for o in q.observed()] == ["n1", "n2"]
    assert q.observed()[1].score == 1.0 and q.observed()[1].valid is True

    # picking a non-root reveals its only child; a childless leaf picked yields nothing
    q = replay(t, [["r"], ["n1"], ["n3"], ["n4"]])
    assert [o.branch for o in q.observed()] == ["n1", "n3", "n4"]
    assert q.trail[-1]["revealed"] == [] and q.trail[-1]["batch"] == ["n4"]

    # a node that already has a revealed child is no longer a legal action (only
    # leaves within the prefix count); the batch is filtered to empty
    q2 = replay(t, [["r"], ["n1"], ["n1"]])
    assert q2.trail[-1]["batch"] == [] and q2.trail[-1]["revealed"] == []

    # revealed content is never revealed twice (picking the root again after all its
    # children are out also yields nothing)
    q = replay(t, [["r"], ["r"], ["r"], ["r"]])
    assert len(q.observed()) == 2 and q.trail[-1]["revealed"] == []

    # equation 1 distinguishes exploration orders: deep, economical parallel batches
    # (higher average attempts per round) score higher
    beta1, beta2 = 0.01, 0.05
    q1 = replay(t, [["r"], ["r"], ["n1"], ["n3"]])                       # sequential chains: N=4, k=4
    q4 = replay(t, [["r"], ["r", "n1"], ["n3"]], W=2)                    # parallel batches: N=4, k=3
    v1, p1 = q1.equation1(beta1, beta2)
    v4, p4 = q4.equation1(beta1, beta2)
    assert (p1["N"], p1["k"], p1["best"]) == (4, 4, 1.0)
    assert (p4["N"], p4["k"], p4["best"]) == (4, 3, 1.0)
    assert v4 > v1 > 0

    # determinism: same policy + same world => identical trail and V
    qa = replay(t, [["r"], ["r", "n1"], ["n3"]], W=2)
    qb = replay(t, [["r"], ["r", "n1"], ["n3"]], W=2)
    assert qa.trail == qb.trail and qa.equation1(beta1, beta2)[0] == qb.equation1(beta1, beta2)[0]

    # round cap: probe_batch returns [] once K2 is exhausted
    qk = Question(t, mode="replay", workers=2, round_limit=2)
    assert qk.probe_batch(["r"])
    assert qk.probe_batch(["r"])
    assert qk.probe_batch(["r"]) == []

    # the built-in hand-written policy runs on replay worlds, deterministically
    policy = instantiate(open(BUILTIN_POLICY, encoding="utf-8").read(), BUILTIN_POLICY, {})
    qs = []
    for _ in range(2):
        q = Question(t, mode="replay", workers=4, round_limit=10)
        policy.solve(q)
        qs.append(q)
    assert qs[0].trail == qs[1].trail
    assert len(qs[0].observed()) == 4  # all 4 non-root nodes of the tree get revealed

    # Official fixed-grid semantics: roots are concrete cells, not a synthetic
    # root action, and unevaluated scaffold tails are absent from replay.
    fixed = build_fixed_tree()
    fq = Question(fixed, mode="replay", workers=2, round_limit=2)
    assert fq.legal_actions() == ["b0_a0", "b1_a0"]
    fq.probe_batch(["b0_a0", "b1_a0"])
    assert fq.legal_actions() == ["b0_a1"]
    fq.probe("b0_a1")
    assert "b1_a1" not in fq.legal_actions()

    print("replay self-test OK")


if __name__ == "__main__":
    main()
