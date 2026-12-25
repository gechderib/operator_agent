"""The product registry: what an owner sells, and the evidence behind every claim."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Self

from pydantic import Field, model_validator

from operator_agent.domain.enums import ClaimStatus, DeliveryChannel, ProductStatus
from operator_agent.registries.common import Entry, EntryId, LongText, ShortText, Versioned


class Delivers(Entry):
    outcome: ShortText
    for_whom: ShortText
    fit_signals: tuple[ShortText, ...] = Field(min_length=1)


class Pilot(Entry):
    units: int = Field(ge=1)
    price_usd: Decimal = Field(ge=0)
    weeks: int = Field(ge=1, le=26)
    terms: ShortText


class Offer(Entry):
    unit: ShortText
    price_usd: Decimal = Field(ge=0)
    pilot: Pilot | None = None
    max_discount_pct: int = Field(ge=0, le=100)
    # always: every pilot order waits for the owner. exceptions: an order at the
    # price in force goes ahead and the owner is told; a discount still waits.
    order_approval: Literal["always", "exceptions"] = "always"


class Evidence(Entry):
    """Where a claim is shown. A file in a repository, at a commit."""

    repo: ShortText
    file: ShortText
    commit: ShortText


class Claim(Entry):
    id: EntryId
    text: ShortText
    evidence: Evidence | None = None
    measured_on: date | None = None
    status: ClaimStatus

    @model_validator(mode="after")
    def _verified_needs_evidence(self) -> Self:
        if self.status is ClaimStatus.VERIFIED and (
            self.evidence is None or self.measured_on is None
        ):
            raise ValueError(f"claim {self.id}: a verified claim needs evidence and measured_on")
        return self


class Channel(Entry):
    kind: DeliveryChannel
    note: ShortText | None = None


class Capacity(Entry):
    pilots_at_once: int = Field(ge=1)
    lead_time_days: int = Field(ge=0)


class Objection(Entry):
    """A question prospects ask, and an answer that rests only on listed claims."""

    topic: EntryId
    question: ShortText
    answer: LongText
    claims: tuple[EntryId, ...] = ()


class Product(Versioned):
    status: ProductStatus
    owner: EntryId
    name: ShortText
    delivers: Delivers
    offer: Offer
    claims: tuple[Claim, ...] = ()
    limits: tuple[ShortText, ...] = Field(min_length=1)  # what it does not do
    delivery_channel: Channel
    capacity: Capacity
    objections: tuple[Objection, ...] = ()

    @model_validator(mode="after")
    def _ids_are_unique_and_known(self) -> Self:
        claim_ids = [claim.id for claim in self.claims]
        if len(set(claim_ids)) != len(claim_ids):
            raise ValueError("claim ids must be unique")
        topics = [objection.topic for objection in self.objections]
        if len(set(topics)) != len(topics):
            raise ValueError("objection topics must be unique")
        for objection in self.objections:
            unknown = sorted(set(objection.claims) - set(claim_ids))
            if unknown:
                raise ValueError(
                    f"objection {objection.topic} cites unknown claims: {', '.join(unknown)}"
                )
        return self

    def claim(self, claim_id: str) -> Claim:
        for claim in self.claims:
            if claim.id == claim_id:
                return claim
        raise KeyError(claim_id)

    @property
    def sendable_claims(self) -> tuple[Claim, ...]:
        """The claims that may be made to a prospect today."""
        return tuple(claim for claim in self.claims if claim.status is ClaimStatus.VERIFIED)
