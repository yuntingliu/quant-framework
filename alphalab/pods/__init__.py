"""Pod Shop: many AlphaLab strategies run as one fund, with a central desk and one trading book.

The desk's rules are chosen on simulated funds whose true skill is known, locked, and then
tested on real pods. See ``docs/guides/pod-shop.md``.
"""

from .contracts import CostModel, DeskRules
from .library import FOUNDING_PODS, PodSpec

__all__ = ["CostModel", "DeskRules", "FOUNDING_PODS", "PodSpec"]
