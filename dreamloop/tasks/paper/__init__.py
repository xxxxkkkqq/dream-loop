"""Dream-RSI paper task domains (lasso / packing / sumdiff / autocorr / kernels).

Each module exposes load(cache_dir) -> list[Task], same contract as the existing
humaneval / minif2f.
"""

from . import autocorr, kernels, lasso, packing, sumdiff

__all__ = ["lasso", "packing", "sumdiff", "autocorr", "kernels"]
