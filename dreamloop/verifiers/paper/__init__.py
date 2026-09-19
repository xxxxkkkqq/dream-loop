"""Verifiers for the Dream-RSI paper task domains (lasso / packing / sumdiff /
autocorr / kernels).

Uniform contract: each verifier.run(artifact, task, cfg) -> (score, verdict, log),
verdict ∈ {pass, fail, error}, score continuous (the paper's s_v, higher is
better). All agent artifacts run inside restricted subprocesses (see _sandbox),
never in the main process.
"""

from . import lasso_verify, packing_verify, sumdiff_verify, autocorr_verify, kernels_verify

__all__ = ["lasso_verify", "packing_verify", "sumdiff_verify", "autocorr_verify",
           "kernels_verify"]
