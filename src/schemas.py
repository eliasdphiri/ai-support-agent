"""
API Schemas
===========

Pydantic models for request validation on the ticket endpoints.
Field limits follow the column sizes in scripts/init_db.py.
"""

from typing import Literal

from pydantic import BaseModel, Field


class TicketCreate(BaseModel):
    """Payload accepted by POST /api/v1/tickets"""

    customer_id: str = Field(min_length=1, max_length=100)
    subject: str = Field(min_length=1, max_length=500)
    description: str = Field(min_length=1, max_length=10000)
    priority: Literal["low", "medium", "high"] = "medium"
    channel: str = Field(default="api", min_length=1, max_length=20)
