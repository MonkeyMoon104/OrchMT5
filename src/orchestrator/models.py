from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class TerminalRole(str, Enum):
    terminal = "terminal"
    editor = "editor"


class JobStatus(str, Enum):
    queued = "queued"
    reserved = "reserved"
    running = "running"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


class WorkKind(str, Enum):
    any = "any"
    test = "test"
    backtest = "backtest"
    optimize = "optimize"
    compile = "compile"
    compile_and_test = "compile_and_test"


class MetaEditorSpec(BaseModel):
    """Paired MetaEditor MCP for a terminal install folder (strongly recommended)."""

    id: str = ""
    label: str = ""
    url: str
    token_env: str = ""
    token: str = ""
    path: str = ""
    exe: str = "metaeditor64.exe"
    mcp_name: str = ""
    capabilities: list[str] = Field(default_factory=lambda: ["compile", "syntax"])

    @field_validator("url")
    @classmethod
    def _url_required(cls, v: str) -> str:
        if not str(v or "").strip():
            raise ValueError("metaeditor.url is required when metaeditor is set")
        return str(v).strip()


class TerminalSpec(BaseModel):
    id: str
    role: TerminalRole = TerminalRole.terminal
    label: str = ""
    url: str
    path: str
    token_env: str = ""
    token: str = ""
    capabilities: list[str] = Field(default_factory=list)
    official: bool = False
    terminal_exe: str = "terminal64.exe"
    mcp_name: str = ""
    metaeditor: Optional[MetaEditorSpec] = None

    @field_validator("path")
    @classmethod
    def _path_required(cls, v: str) -> str:
        p = str(v or "").strip()
        if not p:
            raise ValueError("path is mandatory for every terminal (install folder with terminal64.exe)")
        return p

    @field_validator("url")
    @classmethod
    def _url_required(cls, v: str) -> str:
        if not str(v or "").strip():
            raise ValueError("url is required")
        return str(v).strip()

    @model_validator(mode="after")
    def _defaults(self) -> TerminalSpec:
        if not self.label:
            self.label = self.id
        if not self.mcp_name:
            if self.id == "official":
                self.mcp_name = "metatrader-terminal-official"
            else:
                self.mcp_name = f"metatrader-{self.id}"
        if self.metaeditor is not None:
            me = self.metaeditor
            if not me.path:
                me.path = self.path
            if not me.id:
                me.id = f"metaeditor-{self.id}"
            if not me.label:
                me.label = f"MetaEditor {self.label}"
            if not me.mcp_name:
                if self.id == "official":
                    me.mcp_name = "metaeditor-terminal-official"
                else:
                    me.mcp_name = f"metaeditor-{self.id}"
            if not me.exe:
                me.exe = "metaeditor64.exe"
        return self


class TerminalHealth(BaseModel):
    id: str
    online: bool
    latency_ms: Optional[float] = None
    detail: str = ""
    checked_at: float = 0.0
    path_ok: Optional[bool] = None
    metaeditor_id: str = ""
    metaeditor_online: Optional[bool] = None
    metaeditor_latency_ms: Optional[float] = None
    metaeditor_detail: str = ""
    metaeditor_path_ok: Optional[bool] = None


class Lease(BaseModel):
    terminal_id: str
    agent_id: str
    purpose: str = ""
    bot_id: str = ""
    created_at: float
    expires_at: float
    heartbeat_at: float
    lease_id: str
    session: bool = True
    work_kind: str = "any"
    queue_seq: int = 0


class Job(BaseModel):
    job_id: str
    agent_id: str
    bot_id: str = ""
    kind: str = "backtest"
    priority: int = 100
    payload: dict[str, Any] = Field(default_factory=dict)
    status: JobStatus = JobStatus.queued
    created_at: float
    updated_at: float
    terminal_id: Optional[str] = None
    lease_id: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    notes: str = ""
    work_kind: str = ""
    allow_official: bool = False
    fallback_official: bool = True


class WaitRequest(BaseModel):
    wait_id: str
    agent_id: str
    bot_id: str = ""
    purpose: str = ""
    work_kind: str = "any"
    role: str = "terminal"
    session: bool = True
    allow_official: bool = False
    fallback_official: bool = True
    capabilities: list[str] = Field(default_factory=list)
    created_at: float
    seq: int = 0
    notified_ready: bool = False


class DialogueMessage(BaseModel):
    msg_id: str
    agent_id: str
    to_agent_id: str = ""
    topic: str = "coord"
    body: str
    created_at: float
    acked_by: list[str] = Field(default_factory=list)


class MaintenanceInfo(BaseModel):
    active: bool = False
    reason: str = ""
    started_at: float = 0.0
    started_by: str = ""
    generation: int = 0
    ended_at: float = 0.0


class HoldDownInfo(BaseModel):
    """Explicit keep-closed mark. Auto-start skips these until cleared by start/restart."""

    terminal_id: str
    component: str
    reason: str = ""
    by: str = ""
    at: float = 0.0


class OrchestratorState(BaseModel):
    leases: dict[str, Lease] = Field(default_factory=dict)
    jobs: dict[str, Job] = Field(default_factory=dict)
    health: dict[str, TerminalHealth] = Field(default_factory=dict)
    cooldowns: dict[str, float] = Field(default_factory=dict)
    wait_queue: list[WaitRequest] = Field(default_factory=list)
    dialogue: list[DialogueMessage] = Field(default_factory=list)
    maintenance: MaintenanceInfo = Field(default_factory=MaintenanceInfo)
    hold_downs: dict[str, HoldDownInfo] = Field(default_factory=dict)
    queue_seq: int = 0
    started_at: float = 0.0
    last_reconcile_at: float = 0.0
    last_autostart_at: float = 0.0
