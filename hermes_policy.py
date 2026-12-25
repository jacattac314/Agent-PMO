"""Reference policy and evidence gate; no command execution."""
from dataclasses import dataclass
from enum import Enum

class State(str, Enum):
    QUEUED = "queued"
    APPROVAL = "approval_required"
    READY = "ready"
    RUNNING = "running"
    FAILED = "failed"
    VERIFIED = "verified"

@dataclass
class Job:
    project: str
    device: str
    sensitive: bool = True
    state: State = State.QUEUED

    def route(self, *, online: bool, allowed: bool):
        if self.state != State.QUEUED:
            raise ValueError("Job already routed")
        if not allowed:
            self.state = State.FAILED
        elif online:
            self.state = State.APPROVAL if self.sensitive else State.READY

    def approve(self):
        if self.state != State.APPROVAL:
            raise ValueError("No pending approval")
        self.state = State.READY

    def start(self, *, online: bool, allowed: bool):
        if self.state != State.READY or not online or not allowed:
            raise ValueError("Dispatch blocked")
        self.state = State.RUNNING

    def finish(self, *, exit_code: int, evidence: str, checks_passed: bool):
        if self.state != State.RUNNING:
            raise ValueError("Job not running")
        self.state = (State.VERIFIED if exit_code == 0 and evidence.strip()
                      and checks_passed else State.FAILED)
