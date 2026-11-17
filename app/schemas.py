"""Pydantic request/response models."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Status = Literal["fault", "recover"]


class ServiceIn(BaseModel):
    name: str = Field(..., min_length=1, description="Unique service name")
    dependencies: list[str] = Field(
        default_factory=list,
        description="Names of upstream services this service depends on",
    )


class GraphPayload(BaseModel):
    version: Optional[str] = Field(
        default=None, description="Optional caller-supplied graph version label"
    )
    services: list[ServiceIn] = Field(
        ..., min_length=1, description="Full dependency graph (whole-version replace)"
    )


class ReportPayload(BaseModel):
    service: str = Field(..., min_length=1)
    seq: int = Field(..., gt=0, description="Strictly positive, increasing per service")
    status: Status


class RootCause(BaseModel):
    service: str
    paths: list[list[str]]


class ActionableFault(BaseModel):
    service: str
    last_seq: int


class SuppressedFault(BaseModel):
    service: str
    last_seq: int
    root_causes: list[str]
    paths: list[list[str]]


class AlertsResponse(BaseModel):
    graph_revision: int
    graph_version: Optional[str]
    services: list[str]
    actionable_faults: list[ActionableFault]
    suppressed_faults: list[SuppressedFault]
    down_services: list[str]
    unreported_services: list[str]
    healthy_services: list[str]


class GraphResponse(BaseModel):
    revision: int
    version: Optional[str]
    committed_at: Optional[str]
    services: list[ServiceIn]


class ReportResponse(BaseModel):
    applied: bool
    duplicate: bool
    service: str
    seq: int
    status: Status
    current_status: Literal["up", "down"]
    last_seq: int
    change_count: int = Field(
        default=0,
        description="Number of attribution change records appended by this request",
    )


class ReplaceResponse(BaseModel):
    accepted: bool
    revision: int
    version: Optional[str]
    service_count: int
    edge_count: int
    preserved_state: list[str]
    change_count: int = Field(
        default=0,
        description="Number of attribution change records appended by this revision",
    )


Classification = Literal["actionable", "suppressed", "recovered", "removed"]
TriggerType = Literal["report", "graph_revision"]


class AttributionChange(BaseModel):
    id: int = Field(..., description="Monotonic history id, also the global ordering")
    service: str
    trigger_type: TriggerType
    trigger_ref: int = Field(
        ...,
        description="Report seq (trigger_type=report) or graph revision (graph_revision)",
    )
    graph_revision: int = Field(
        ..., description="Committed graph revision this classification belongs to"
    )
    before_classification: Optional[Classification] = Field(
        default=None, description="Null only when this is the service's first record"
    )
    after_classification: Classification
    before_root_causes: Optional[list[str]]
    after_root_causes: list[str]
    recorded_at: str


class AttributionHistoryResponse(BaseModel):
    service: str
    count: int
    changes: list[AttributionChange]
