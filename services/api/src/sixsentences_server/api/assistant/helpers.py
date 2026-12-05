"""Assistant service: helpers helpers."""

import secrets
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from sixsentences_server.chat.service import (
    canonical_public_web_query,
    validate_public_web_notice_version,
)


class ChatSelection(BaseModel):
    """A passage the user marked in the paper reader to discuss."""

    document_id: int
    page: int = Field(ge=1, le=2000)
    quote: str = Field(min_length=3, max_length=1200)


class ChatRequest(BaseModel):
    turn_id: str = Field(
        default_factory=lambda: secrets.token_urlsafe(18),
        min_length=8,
        max_length=64,
        pattern="^[A-Za-z0-9][A-Za-z0-9_-]+$",
    )
    question: str = Field(max_length=4000)
    context_size: int | None = Field(default=None, ge=1, le=100)
    selection: ChatSelection | None = None
    model: str | None = Field(default=None, max_length=60)
    web_search_public_data_confirmed: bool = False
    web_search_query: str | None = Field(default=None, max_length=400)
    web_search_notice_version: str | None = Field(default=None, max_length=64, strict=True)

    @field_validator("web_search_notice_version", mode="before")
    @classmethod
    def validate_web_search_notice_version(cls, value: Any) -> str | None:
        """Reject unsupported receipts before chat admission or charging."""
        return validate_public_web_notice_version(value)

    @model_validator(mode="after")
    def require_exact_query_notice_scope(self) -> "ChatRequest":
        """Bind this notice receipt to a separately confirmed exact query."""
        if self.web_search_notice_version is not None and (
            not self.web_search_public_data_confirmed or self.web_search_query is None
        ):
            raise ValueError("Confirm the exact public search terms before declaring a notice.")
        return self

    @field_validator("web_search_query", mode="before")
    @classmethod
    def validate_public_web_query(cls, value: Any) -> Any:
        """Keep the approved one-line terms exact apart from outer whitespace."""
        return canonical_public_web_query(value) if isinstance(value, str) else value
