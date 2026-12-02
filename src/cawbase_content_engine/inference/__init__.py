"""Inference contract, strict output validation, result models, the deterministic mock (A03) and the
llama-server adapter (A09-2).

Imported lazily: ``import cawbase_content_engine`` does not load this package.
"""

from __future__ import annotations

from .adapter import (
    ANALYSIS_CONTRACT_VERSION,
    INFERENCE_CONTRACT_VERSION,
    AdapterDescriptor,
    AdapterState,
    ElementDefinition,
    InferenceAdapter,
    InferenceLimits,
    InferenceRequest,
    InferenceSetup,
    InferenceStatus,
    definitions_digest,
)
from .llama_server import (
    LlamaServerAdapter,
    LlamaServerAuthenticationError,
    LlamaServerConfig,
    LlamaServerProtocolError,
)
from .mock import MockFixture, MockInferenceAdapter, full_coverage, locate, request_key
from .prepared import build_request, prepare, request_for
from .prompting import OUTPUT_SCHEMA_VERSION, PROMPT_VERSION
from .results import (
    AnalysisResult,
    CapabilityNotRun,
    ClassificationResult,
    Coverage,
    CoverageGroup,
    DetectionResult,
    FindingLocation,
    InputInfo,
    ModelRef,
    ProfileRef,
    Provenance,
    RankedCategory,
    Region,
    Resolution,
    Scale,
)

__all__ = [
    "ANALYSIS_CONTRACT_VERSION",
    "AdapterDescriptor",
    "AdapterState",
    "AnalysisResult",
    "CapabilityNotRun",
    "ClassificationResult",
    "Coverage",
    "CoverageGroup",
    "DetectionResult",
    "ElementDefinition",
    "FindingLocation",
    "INFERENCE_CONTRACT_VERSION",
    "InferenceAdapter",
    "InferenceLimits",
    "InferenceRequest",
    "InferenceSetup",
    "InferenceStatus",
    "InputInfo",
    "LlamaServerAdapter",
    "LlamaServerAuthenticationError",
    "LlamaServerConfig",
    "LlamaServerProtocolError",
    "MockFixture",
    "MockInferenceAdapter",
    "ModelRef",
    "OUTPUT_SCHEMA_VERSION",
    "PROMPT_VERSION",
    "ProfileRef",
    "Provenance",
    "RankedCategory",
    "Region",
    "Resolution",
    "Scale",
    "build_request",
    "definitions_digest",
    "full_coverage",
    "locate",
    "prepare",
    "request_for",
    "request_key",
]
