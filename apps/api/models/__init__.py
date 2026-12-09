"""Durable dashboard request contracts."""

from apps.api.models.api import (
    PaperOrderRequest,
    PaperRebalanceRequest,
    PaperResumeRequest,
    PaperRiskAnalysisRequest,
    PaperRiskPolicyCompareRequest,
    PaperRiskPolicyRequest,
    SignalRequest,
)

__all__ = [
    "PaperOrderRequest",
    "PaperRebalanceRequest",
    "PaperResumeRequest",
    "PaperRiskAnalysisRequest",
    "PaperRiskPolicyCompareRequest",
    "PaperRiskPolicyRequest",
    "SignalRequest",
]
