"""EDCA v0.8 M1.2: Common Fixes, General Semantic Parsing, Multi-Candidate Grounded Verification,
and 2x2 Controlled Ablation Framework (A/B/C/D on Frozen Fixed-D Candidates)."""

from .config_m12 import M12Config, ARM_SPECS
from .engine_m12 import M12Engine

__version__ = "0.8-M1.2"
__all__ = ["M12Config", "ARM_SPECS", "M12Engine", "__version__"]
