"""Loading and deployment of the policy file.

Contract from the paper's Appendix B.2: the policy is a class
OptimalPolicy(LLMDesignedMethod) implementing solve(self, question, budget=None);
across the whole RSI loop this {method_file} is the only artifact that gets
rewritten. On load, the base class and config are injected into the namespace,
so the policy file needs no imports and cannot reach any other module of the
repo (one of the architectural guarantees of prefix visibility).
"""
import os

from .question import LLMDesignedMethod

BUILTIN_POLICY = os.path.join(os.path.dirname(__file__), "policy", "user_policy.py")


def load_policy_source(policy_file):
    """The deployed policy takes priority; the first cycle (no dream yet) falls
    back to the built-in hand-written policy."""
    path = policy_file if os.path.exists(policy_file) else BUILTIN_POLICY
    with open(path, encoding="utf-8") as f:
        return f.read()


def instantiate(source, origin, config):
    """exec-load the policy source and return an OptimalPolicy instance.

    Note: this executes LLM-rewritten code; callers should wrap it in
    guard.run_with_timeout.
    """
    g = {"__name__": "dreamloop_user_policy", "LLMDesignedMethod": LLMDesignedMethod}
    exec(compile(source, origin or "<policy>", "exec"), g)
    cls = g.get("OptimalPolicy")
    if cls is None:
        raise ValueError("policy file must define class OptimalPolicy")
    return cls(config=dict(config or {}))
