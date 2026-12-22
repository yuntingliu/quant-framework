"""Pydantic request models for the workstation API."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class SignalRequest(BaseModel):
    strategy_id: str
    as_of_date: str | None = None
    persist: bool = True
    profile: Literal["runtime"] = "runtime"


class PaperAllocation(BaseModel):
    project_id: str = Field(min_length=1)
    strategy_key: str = Field(min_length=1)
    capital: float = Field(gt=0, allow_inf_nan=False)


class PaperAccountRequest(BaseModel):
    account_id: str = Field(min_length=1)
    initial_cash: float = Field(gt=0, allow_inf_nan=False)
    allocations: list[PaperAllocation] = Field(default_factory=list)


class PaperSignalRequest(BaseModel):
    project_id: str = Field(min_length=1)
    strategy_key: str = "main"
    as_of_date: date
    revision: int | None = Field(default=None, ge=1)
    confirm_python_execution: bool = False


class PaperOrderRequest(BaseModel):
    symbol: str
    action: str
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    quantity: float = Field(gt=0, allow_inf_nan=False)
    price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    signal_id: str | None = None
    profile: Literal["runtime"] = "runtime"
    account_id: str = "paper"

    @field_validator("action")
    @classmethod
    def validate_action(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"buy", "sell"}:
            raise ValueError("action must be buy or sell")
        return normalized

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("symbol is required")
        return normalized

    @field_validator("quantity")
    @classmethod
    def validate_board_lot(cls, value: float) -> float:
        if abs(value / 100 - round(value / 100)) > 1e-9:
            raise ValueError("quantity must use 100-share board lots")
        return value

    @field_validator("account_id")
    @classmethod
    def validate_account(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("account_id is required")
        return normalized


class PaperRebalanceRequest(BaseModel):
    strategy_id: str | None = None
    signal_id: str | None = None
    signal_ids: list[str] = Field(default_factory=list, max_length=50)
    profile: Literal["runtime"] = "runtime"
    account_id: str = "paper"
    confirm: bool = False
    project_id: str | None = None
    strategy_key: str | None = None
    preview_id: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    capital_levels: list[float] = Field(default_factory=list, max_length=20)

    @field_validator("account_id")
    @classmethod
    def validate_account(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("account_id is required")
        return normalized
