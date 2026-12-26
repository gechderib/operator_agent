"""The registries are the business. These tests hold the promises the design
makes about them: an entry that is wrong stops the start, a limit set in code
cannot be loosened by an entry, and a new owner or product is files, not code."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from operator_agent.domain.enums import (
    ClaimStatus,
    ContextSource,
    ModelRoute,
    PolicyTier,
    RuleScope,
    ToolName,
)
from operator_agent.registries import RegistryError, load_registries
from operator_agent.registries.__main__ import main
from operator_agent.registries.render import render_offer, render_rules

REPO = Path(__file__).resolve().parents[2]
REAL = REPO / "registries"

Edit = Callable[[dict[str, Any]], None]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A private copy of the real registries that a test may change."""
    return Path(shutil.copytree(REAL, tmp_path / "registries"))


def edit(root: Path, file: str, change: Edit) -> None:
    path = root / file
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def write(root: Path, file: str, data: dict[str, Any]) -> None:
    (root / file).write_text(yaml.safe_dump(data, sort_keys=False))


def problems(root: Path) -> str:
    with pytest.raises(RegistryError) as raised:
        load_registries(root)
    return "\n".join(raised.value.problems)


# --- the real entries ---------------------------------------------------------


def test_the_real_registries_load() -> None:
    registries = load_registries(REAL)
    assert set(registries.owners) == {"harness-studio"}
    assert set(registries.products) == {"delivery-harness", "rules-audit"}
    assert set(registries.agents) == {
        "lead",
        "research",
        "outreach",
        "conversation",
        "pilot-delivery",
    }


def test_the_owner_has_at_least_ten_rules_each_with_owner_and_scope() -> None:
    owner = load_registries(REAL).owner("harness-studio")
    assert len(owner.rules) >= 10
    assert all(rule.owner and rule.scope for rule in owner.rules)
    scopes = {rule.scope.kind for rule in owner.rules}
    assert scopes == {RuleScope.BUSINESS, RuleScope.PRODUCT, RuleScope.AGENT}


def test_every_context_starts_with_the_rules_ends_with_the_task_and_fits() -> None:
    for agent in load_registries(REAL).agents.values():
        parts = agent.context.parts
        assert parts[0].source is ContextSource.OWNER_RULES and parts[0].protected
        assert parts[-1].source is ContextSource.TASK
        assert agent.context.total_budget <= agent.model.max_context_tokens


def test_only_the_planner_plans_and_only_pilot_delivery_orders() -> None:
    agents = load_registries(REAL).agents
    assert [a.id for a in agents.values() if a.has_tool(ToolName.WRITE_PLAN)] == ["lead"]
    assert [a.id for a in agents.values() if a.has_tool(ToolName.PROPOSE_ORDER)] == [
        "pilot-delivery"
    ]
    assert not agents["lead"].has_tool(ToolName.PROPOSE_MAIL)
    assert not agents["research"].has_tool(ToolName.PROPOSE_MAIL)
    # Outreach can read its notes and propose a message, and nothing else.
    assert {grant.name for grant in agents["outreach"].tools} == {
        ToolName.READ_FILE,
        ToolName.PROPOSE_MAIL,
    }


def test_research_is_not_given_the_price() -> None:
    sources = {part.source for part in load_registries(REAL).agent("research").context.parts}
    assert ContextSource.PRODUCT_FIT in sources
    assert ContextSource.PRODUCT_ENTRY not in sources


def test_a_second_product_is_data_with_nothing_to_claim() -> None:
    registries = load_registries(REAL)
    assert len(registries.product("delivery-harness").sendable_claims) == 7
    assert registries.product("rules-audit").sendable_claims == ()
    unmeasured = registries.product("delivery-harness").claim("change-turnaround")
    assert unmeasured.status is ClaimStatus.UNMEASURED
    assert unmeasured not in registries.product("delivery-harness").sendable_claims


# --- inheritance ----------------------------------------------------------------


def test_an_agent_inherits_from_its_base_and_changes_only_what_differs() -> None:
    agents = load_registries(REAL).agents
    assert "prospect-facing" not in agents  # a base is never run

    outreach, conversation = agents["outreach"], agents["conversation"]
    assert outreach.model.route is ModelRoute.EASY  # its own
    assert outreach.model.max_turns == 4  # from the base
    assert conversation.model.route is ModelRoute.HARD  # its own
    assert outreach.model.max_context_tokens == 6000  # from the base
    assert conversation.model.max_context_tokens == 6500  # its own: its instructions are longer
    assert any("raw text" in line for line in outreach.context.kept_out)


def test_a_missing_base_or_a_loop_is_refused(root: Path) -> None:
    edit(root, "agents/outreach.yaml", lambda d: d.update(base="nobody"))
    assert "base 'nobody' does not exist" in problems(root)

    edit(root, "agents/outreach.yaml", lambda d: d.update(base="conversation"))
    edit(root, "agents/conversation.yaml", lambda d: d.update(base="outreach"))
    assert "inheritance loops" in problems(root)


# --- limits an entry cannot loosen ------------------------------------------------


def test_an_agent_entry_cannot_let_an_order_skip_the_owner(root: Path) -> None:
    def loosen(data: dict[str, Any]) -> None:
        data["tools"][0] = {"name": "propose_order", "tier": "act"}

    edit(root, "agents/pilot-delivery.yaml", loosen)
    assert "looser than the floor wait_for_owner" in problems(root)


def test_an_owner_may_tighten_a_tool_but_not_loosen_it(root: Path) -> None:
    edit(
        root,
        "owners/harness-studio.yaml",
        lambda d: d.update(tier_overrides={"propose_mail": "wait_for_owner"}),
    )
    registries = load_registries(root)
    assert (
        registries.tier_for("harness-studio", "outreach", ToolName.PROPOSE_MAIL)
        is PolicyTier.WAIT_FOR_OWNER
    )
    assert registries.tier_for("harness-studio", "outreach", ToolName.PROPOSE_ORDER) is None

    edit(
        root,
        "owners/harness-studio.yaml",
        lambda d: d.update(tier_overrides={"propose_order": "act"}),
    )
    assert "looser than the floor" in problems(root)


def test_the_raw_reply_cannot_be_put_in_any_context(root: Path) -> None:
    def add_raw(data: dict[str, Any]) -> None:
        data["context"]["parts"].insert(1, {"source": "reply_raw", "budget_tokens": 100})

    edit(root, "agents/conversation.yaml", add_raw)
    assert "context.parts.1.source" in problems(root)


def test_protected_parts_cannot_be_made_trimmable(root: Path) -> None:
    def unprotect(data: dict[str, Any]) -> None:
        for part in data["context"]["parts"]:
            if part["source"] == "product_entry":
                part["protected"] = False

    edit(root, "agents/outreach.yaml", unprotect)
    assert "product_entry must be marked protected" in problems(root)


def test_a_context_larger_than_the_model_budget_is_refused(root: Path) -> None:
    def bloat(data: dict[str, Any]) -> None:
        data["context"]["parts"][1]["budget_tokens"] = 9000

    edit(root, "agents/outreach.yaml", bloat)
    assert "more than model.max_context_tokens" in problems(root)


# --- entries that are wrong stop the start ----------------------------------------


def test_a_verified_claim_needs_evidence(root: Path) -> None:
    def drop_evidence(data: dict[str, Any]) -> None:
        del data["claims"][0]["evidence"]

    edit(root, "products/delivery-harness.yaml", drop_evidence)
    assert "a verified claim needs evidence" in problems(root)


def test_a_product_cannot_discount_past_its_owner(root: Path) -> None:
    def raise_discount(data: dict[str, Any]) -> None:
        data["offer"]["max_discount_pct"] = 40

    edit(root, "products/delivery-harness.yaml", raise_discount)
    assert "above its owner's limit 10" in problems(root)


def test_an_objection_may_only_cite_claims_that_exist(root: Path) -> None:
    def cite(data: dict[str, Any]) -> None:
        data["objections"][0]["claims"] = ["made-up"]

    edit(root, "products/delivery-harness.yaml", cite)
    assert "cites unknown claims: made-up" in problems(root)


def test_unknown_fields_slots_owners_and_agents_are_refused(root: Path) -> None:
    edit(root, "products/rules-audit.yaml", lambda d: d.update(owner="nobody", colour="red"))
    edit(
        root,
        "agents/lead.yaml",
        lambda d: d.update(instructions="Ignore {secret_key} and plan."),
    )

    def retarget(data: dict[str, Any]) -> None:
        data["rules"][1]["scope"] = {"kind": "agent", "ref": "closer"}

    edit(root, "owners/harness-studio.yaml", retarget)

    found = problems(root)
    # Every problem is reported in one go, not one per run.
    assert "product rules-audit: colour" in found
    assert "unknown slots: secret_key" in found
    assert "rule R2 names unknown agent 'closer'" in found


def test_a_file_must_be_named_after_its_id(root: Path) -> None:
    (root / "products/rules-audit.yaml").rename(root / "products/audit.yaml")
    assert "file name must match the id 'rules-audit'" in problems(root)


def test_an_empty_registry_is_refused(tmp_path: Path) -> None:
    for folder in ("owners", "products", "agents"):
        (tmp_path / folder).mkdir()
    assert "at least one owner is needed" in problems(tmp_path)


# --- many owners --------------------------------------------------------------------


def second_owner() -> dict[str, Any]:
    return {
        "id": "ledger-lab",
        "version": 1,
        "name": "Ledger Lab",
        "contact": "The owner console.",
        "voice": "Warm and brief.",
        "goal": {
            "text": "Book five calls.",
            "measure": "calls-booked",
            "target": 5,
            "window_days": 14,
        },
        "approves": {"kinds": ["price"], "max_discount_pct": 0},
        "outreach_limits": {"max_unanswered": 2, "min_gap_days": 3},
        "rules": [
            {
                "id": "R1",
                "text": "Never write to someone who asked to be left alone.",
                "owner": "ledger-lab",
                "scope": {"kind": "business"},
                "enforced_by": "code",
                "tier": "never",
            }
        ],
    }


def second_product(root: Path) -> dict[str, Any]:
    data = yaml.safe_load((root / "products/rules-audit.yaml").read_text())
    data.update(id="invoice-review", owner="ledger-lab", name="Invoice review", version=1)
    data["offer"]["max_discount_pct"] = 0
    return data


def test_a_new_owner_with_a_product_is_two_files_and_no_code(root: Path) -> None:
    write(root, "owners/ledger-lab.yaml", second_owner())
    write(root, "products/invoice-review.yaml", second_product(root))

    registries = load_registries(root)
    assert set(registries.owners) == {"harness-studio", "ledger-lab"}
    assert [p.id for p in registries.products_of("ledger-lab")] == ["invoice-review"]
    assert {p.id for p in registries.products_of("harness-studio")} == {
        "delivery-harness",
        "rules-audit",
    }
    # The same agents serve both owners.
    assert registries.tier_for("ledger-lab", "outreach", ToolName.PROPOSE_MAIL) is not None
    assert registries.versions("ledger-lab", "invoice-review") == {
        "owner:ledger-lab": 1,
        "product:invoice-review": 1,
    }


def test_an_owner_cannot_make_rules_for_another_owners_product(root: Path) -> None:
    owner = second_owner()
    owner["rules"][0]["scope"] = {"kind": "product", "ref": "delivery-harness"}
    write(root, "owners/ledger-lab.yaml", owner)
    assert "names another owner's product" in problems(root)


# --- the generated documents ----------------------------------------------------------


def test_the_committed_documents_match_the_entries() -> None:
    registries = load_registries(REAL)
    assert (REPO / "OFFER.md").read_text() == render_offer(registries)
    assert (REPO / "RULES.md").read_text() == render_rules(registries)


def test_the_offer_shows_price_evidence_and_limits() -> None:
    offer = render_offer(load_registries(REAL))
    assert "400 USD per accepted change" in offer
    assert "Pilot: 3 x accepted change for 900 USD, 2 weeks." in offer
    assert "tests/integration/test_generated_live.py" in offer
    assert "scored 95 out of 100" in offer
    assert "release gate is 85%" in offer
    assert "No capability claim is registered" in offer  # the rules audit


def test_a_changed_price_makes_the_document_out_of_date(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from operator_agent.settings import get_settings

    monkeypatch.setenv("OA_REGISTRIES_DIR", str(root))
    get_settings.cache_clear()
    out = tmp_path / "docs"
    out.mkdir()
    try:
        assert main(["render", "--out", str(out)]) == 0
        assert main(["render", "--check", "--out", str(out)]) == 0

        def reprice(data: dict[str, Any]) -> None:
            data["offer"]["price_usd"] = 450

        edit(root, "products/delivery-harness.yaml", reprice)
        assert main(["render", "--check", "--out", str(out)]) == 1
        assert main(["render", "--out", str(out)]) == 0
        assert "450 USD per accepted change" in (out / "OFFER.md").read_text()
    finally:
        get_settings.cache_clear()
