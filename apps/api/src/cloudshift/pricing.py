"""Synthetic unit prices shared by the kind installer and the reconciliation code."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

GIB = 1024**3


class RateCard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    version: str
    currency: Literal["USD"] = "USD"
    source: Literal["synthetic"] = "synthetic"
    per_core_hour: Decimal = Field(gt=0)
    per_gib_hour: Decimal = Field(gt=0)


LOCAL_RATES = RateCard(
    version="kind-usd-v1",
    per_core_hour=Decimal("0.031"),
    per_gib_hour=Decimal("0.004"),
)


class Charges(BaseModel):
    """USD for the stated period. OpenCost rounds each component independently."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    cpu: Decimal = Field(ge=0)
    memory: Decimal = Field(ge=0)
    total: Decimal = Field(ge=0)


def price(core_hours: Decimal, byte_hours: Decimal, rates: RateCard = LOCAL_RATES) -> Charges:
    """Model CPU and RAM only. Preserve sub-cent precision for short observations."""
    cpu = core_hours * rates.per_core_hour
    memory = byte_hours / GIB * rates.per_gib_hour
    return Charges(cpu=cpu, memory=memory, total=cpu + memory)


def prorate(hourly: Charges, seconds: int) -> Charges:
    """Scale totals before division so recurring fractions do not create a false delta."""

    def amount(value: Decimal) -> Decimal:
        return (value * seconds / 3600).quantize(Decimal("0.000000000001")).normalize()

    return Charges(cpu=amount(hourly.cpu), memory=amount(hourly.memory), total=amount(hourly.total))
