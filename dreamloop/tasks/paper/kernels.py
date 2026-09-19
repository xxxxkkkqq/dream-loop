"""Paper task domain: KernelBench GPU kernel engineering (Dream-RSI paper /
arXiv 2609.14858).

The paper picks 4 tasks from KernelBench (Ouyang et al., 2025,
https://github.com/ScalingIntelligence/KernelBench): VGG16, LayerNorm, ConvDiv,
ConvMax, with the metric 1/ms (inverse runtime, higher is better) and
correctness checked against the reference implementation (the paper only names
the tasks).

Source verification status (source taken verbatim from the KernelBench repo's
main branch; independently re-checked 2026-09-20, identical):
- VGG16      = KernelBench/level3/11_VGG16.py (checked);
- LayerNorm  = KernelBench/level1/40_LayerNorm.py (checked);
- ConvDiv    = KernelBench/level2/71_Conv2d_Divide_LeakyReLU.py (checked);
- ConvMax    = KernelBench/level2/82_Conv2d_Tanh_Scaling_BiasAdd_Max.py (checked).

DEFINITION: the paper gives only the task names (https://arxiv.org/html/2609.14858v1);
the mapping onto official KernelBench tasks is by name, and all four reference
implementations were checked against the
https://github.com/ScalingIntelligence/KernelBench main branch.

Agent contract (KernelBench convention): implement class ModelNew(nn.Module) with
the same __init__ signature as the reference Model and a forward computing the
same function; the harness concatenates the reference source and the candidate
source into one file (the candidate may reuse the reference's helper definitions
or inherit Model directly).

mock_artifact = `class ModelNew(Model): pass`: exactly as fast as the reference,
correct but no speedup.
"""
from ..base import Task, save_cache, load_cache

CORRECT_ATOL = 1e-2   # KernelBench's default allclose tolerance
CORRECT_RTOL = 1e-2
WARMUP_ITERS = 10
TIMED_ITERS = 30

PROMPT_TEMPLATE = """\
KernelBench GPU kernel task ({name}). Below is the reference implementation
Model; implement class ModelNew(nn.Module): the __init__ signature must be
identical to Model's and forward must compute the same function, but use custom
CUDA/Triton kernels (torch.utils.cpp_extension.load_inline and triton are both
fine) or a more efficient operator composition to make it faster. Do not change
the semantics of __init__'s parameter list.

```python
{ref_source}
```

Inputs come from get_inputs() (called on cuda); correctness is judged by
torch.allclose(candidate output, reference output, atol=1e-2, rtol=1e-2);
after passing, timing runs (average ms over {timed} iterations after {warmup}
warmup iterations), score = 1/t_ms (higher is better).
Only the torch / triton ecosystem may be used; no filesystem I/O (except
compilation caches) and no network.
"""

_MOCK = '''\
class ModelNew(Model):
    pass
'''

# ---------------------------------------------------------------------------
# Reference implementations (verbatim from the KernelBench repo, including
# get_inputs / get_init_inputs)
# ---------------------------------------------------------------------------

REF_VGG16 = '''\
import torch
import torch.nn as nn
import torch.nn.functional as F

class Model(nn.Module):
    def __init__(self, num_classes=1000):
        """Initialize the VGG16 model. (KernelBench level3/11_VGG16.py)"""
        super(Model, self).__init__()
        self.features = nn.Sequential(
            nn.Conv2d(3, 64, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(64, 64, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.MaxPool2d(kernel_size=2, stride=2),
            nn.Conv2d(64, 128, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(128, 128, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.MaxPool2d(kernel_size=2, stride=2),
            nn.Conv2d(128, 256, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(256, 256, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(256, 256, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.MaxPool2d(kernel_size=2, stride=2),
            nn.Conv2d(256, 512, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(512, 512, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(512, 512, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.MaxPool2d(kernel_size=2, stride=2),
            nn.Conv2d(512, 512, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(512, 512, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(512, 512, kernel_size=3, padding=1),
            nn.ReLU(inplace=True),
            nn.MaxPool2d(kernel_size=2, stride=2),
        )
        self.classifier = nn.Sequential(
            nn.Linear(512 * 7 * 7, 4096),
            nn.ReLU(inplace=True),
            nn.Dropout(p=0.0),
            nn.Linear(4096, 4096),
            nn.ReLU(inplace=True),
            nn.Dropout(p=0.0),
            nn.Linear(4096, num_classes),
        )

    def forward(self, x):
        """x: (batch, 3, 224, 224) -> (batch, num_classes)"""
        x = self.features(x)
        x = torch.flatten(x, 1)
        x = self.classifier(x)
        return x

batch_size = 10
num_classes = 1000

def get_inputs():
    return [torch.rand(batch_size, 3, 224, 224)]

def get_init_inputs():
    return [num_classes]
'''

REF_LAYERNORM = '''\
import torch
import torch.nn as nn

class Model(nn.Module):
    """Simple model that performs Layer Normalization. (KernelBench level1/40)"""
    def __init__(self, normalized_shape: tuple):
        super(Model, self).__init__()
        self.ln = nn.LayerNorm(normalized_shape=normalized_shape)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.ln(x)

batch_size = 16
features = 64
dim1 = 256
dim2 = 256

def get_inputs():
    x = torch.rand(batch_size, features, dim1, dim2)
    return [x]

def get_init_inputs():
    return [(features, dim1, dim2)]
'''

REF_CONVDIV = '''\
import torch
import torch.nn as nn

class Model(nn.Module):
    """Convolution, divides by a constant, applies LeakyReLU.
    (KernelBench level2/71_Conv2d_Divide_LeakyReLU.py)"""
    def __init__(self, in_channels, out_channels, kernel_size, divisor):
        super(Model, self).__init__()
        self.conv = nn.Conv2d(in_channels, out_channels, kernel_size)
        self.divisor = divisor

    def forward(self, x):
        x = self.conv(x)
        x = x / self.divisor
        x = torch.nn.functional.leaky_relu(x, negative_slope=0.01)
        return x

batch_size = 128
in_channels = 8
out_channels = 64
height, width = 128, 128
kernel_size = 3
divisor = 2

def get_inputs():
    return [torch.rand(batch_size, in_channels, height, width)]

def get_init_inputs():
    return [in_channels, out_channels, kernel_size, divisor]
'''

REF_CONVMAX = '''\
import torch
import torch.nn as nn

class Model(nn.Module):
    """Convolution, tanh, scaling, bias addition, max-pooling.
    (KernelBench level2/82_Conv2d_Tanh_Scaling_BiasAdd_Max.py)"""
    def __init__(self, in_channels, out_channels, kernel_size, scaling_factor,
                 bias_shape, pool_kernel_size):
        super(Model, self).__init__()
        self.conv = nn.Conv2d(in_channels, out_channels, kernel_size)
        self.scaling_factor = scaling_factor
        self.bias = nn.Parameter(torch.randn(bias_shape))
        self.max_pool = nn.MaxPool2d(pool_kernel_size)

    def forward(self, x):
        x = self.conv(x)
        x = torch.tanh(x)
        x = x * self.scaling_factor
        x = x + self.bias
        x = self.max_pool(x)
        return x

batch_size = 128
in_channels = 8
out_channels = 64
height, width = 256, 256
kernel_size = 3
scaling_factor = 2.0
bias_shape = (out_channels, 1, 1)
pool_kernel_size = 4

def get_inputs():
    return [torch.rand(batch_size, in_channels, height, width)]

def get_init_inputs():
    return [in_channels, out_channels, kernel_size, scaling_factor, bias_shape,
            pool_kernel_size]
'''

TASKS = [
    ("kernelbench/vgg16", "VGG16", REF_VGG16),
    ("kernelbench/layernorm", "LayerNorm", REF_LAYERNORM),
    ("kernelbench/convdiv", "ConvDiv", REF_CONVDIV),
    ("kernelbench/convmax", "ConvMax", REF_CONVMAX),
]


def _task(task_id, name, ref_source):
    return Task(
        id=task_id,
        domain="kernels",
        prompt=PROMPT_TEMPLATE.format(name=name, ref_source=ref_source,
                                      warmup=WARMUP_ITERS, timed=TIMED_ITERS),
        meta={
            "entry_point": "ModelNew",
            "ref_source": ref_source,
            "atol": CORRECT_ATOL,
            "rtol": CORRECT_RTOL,
            "warmup_iters": WARMUP_ITERS,
            "timed_iters": TIMED_ITERS,
            "mock_artifact": _MOCK,
        },
    )


def load(cache_dir):
    cached = load_cache(cache_dir, "kernels")
    if cached is not None:
        return cached
    tasks = [_task(tid, name, ref) for tid, name, ref in TASKS]
    save_cache(tasks, cache_dir, "kernels")
    return tasks
