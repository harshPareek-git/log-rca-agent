from datetime import datetime

from pydantic import BaseModel, Field, model_validator


class RCARequest(BaseModel):
    """Body of POST /rca: the time window to investigate."""

    start: datetime
    end: datetime

    @model_validator(mode="after")
    def check_window(self):
        if self.start.tzinfo or self.end.tzinfo:
            raise ValueError("use local times without a timezone, like the log, e.g. 2026-12-07T14:30:00")
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class LLMVerdict(BaseModel):
    """What the model must return. Untrusted until this validates."""

    root_cause: str = Field(min_length=1)
    evidence_line_numbers: list[int] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


class EvidenceLine(BaseModel):
    line_no: int
    text: str


class RCAResponse(BaseModel):
    """What POST /rca returns to the caller."""

    root_cause: str
    evidence_lines: list[EvidenceLine]
    confidence: float
