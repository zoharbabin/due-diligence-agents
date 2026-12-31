"""Finance specialist: quality-of-earnings guidance and how its findings are reported."""

from __future__ import annotations

from pathlib import Path

import pytest

from dd_agents.agents.prompt_builder import PromptBuilder
from dd_agents.agents.prompts import loader
from dd_agents.agents.severity_thresholds import (
    CUSTOMER_CONCENTRATION_P0_PCT,
    CUSTOMER_CONCENTRATION_P1_PCT,
    TOP3_CONCENTRATION_P0_PCT,
    UNSUPPORTED_ADDBACK_P1_PCT,
)
from dd_agents.reporting.computed_metrics import _normalize_category
from dd_agents.reporting.recommendation_templates import match_recommendation
from dd_agents.tools.validate_finding import VALID_CATEGORIES


def _finance_prompt() -> str:
    builder = PromptBuilder(project_dir=Path("/tmp/p"), run_dir=Path("/tmp/r"), run_id="t")
    return builder.build_specialist_prompt(
        "finance",
        ["Subject A"],
        deal_config={
            "config_version": "1.0.0",
            "buyer": {"name": "B"},
            "target": {"name": "T"},
            "deal": {"type": "acquisition", "focus_areas": ["finance"]},
        },
    )


def test_thresholds_render_into_finance_prompt() -> None:
    prompt = _finance_prompt()
    assert f"Single customer >{CUSTOMER_CONCENTRATION_P1_PCT}% of revenue = P1" in prompt
    assert f">{CUSTOMER_CONCENTRATION_P0_PCT}%, or top 3 customers >{TOP3_CONCENTRATION_P0_PCT}% = P0" in prompt
    assert f"Unsupported add-backs >{UNSUPPORTED_ADDBACK_P1_PCT}% of adjusted EBITDA = P1" in prompt


def test_thresholds_are_placeholders_in_the_markdown() -> None:
    raw = (loader.PROMPTS_DIR / "specialists" / "finance.md").read_text(encoding="utf-8")
    for name in (
        "CUSTOMER_CONCENTRATION_P1_PCT",
        "CUSTOMER_CONCENTRATION_P0_PCT",
        "TOP3_CONCENTRATION_P0_PCT",
        "UNSUPPORTED_ADDBACK_P1_PCT",
    ):
        assert "{" + name + "}" in raw


def test_red_flag_rule_and_finance_calibration_agree() -> None:
    """The P0 concentration limits come from the same constants in both places."""
    prompt = _finance_prompt()
    assert (
        f"single customer >{CUSTOMER_CONCENTRATION_P0_PCT}% of revenue, "
        f"or top 3 customers >{TOP3_CONCENTRATION_P0_PCT}% of revenue" in prompt
    )


def test_prompt_categories_pass_finding_validation() -> None:
    guidance = loader.load_builtin_specialist("finance").domain_guidance
    for category in ("quality_of_earnings", "revenue_composition", "customer_concentration"):
        assert f"'{category}'" in guidance
        assert category in VALID_CATEGORIES


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("quality_of_earnings", "Quality of Earnings"),
        ("ebitda_add_backs", "Quality of Earnings"),
        ("Adjusted EBITDA", "Quality of Earnings"),
        ("ebitda_margin", "Profitability & Margins"),
        ("customer_concentration", "Concentration Risk"),
        ("revenue_composition", "Revenue Composition"),
    ],
)
def test_report_groups_findings_by_category(category: str, expected: str) -> None:
    assert _normalize_category(category, "finance") == expected


def test_add_back_finding_gets_a_recommendation() -> None:
    rec = match_recommendation(
        {
            "title": "Owner compensation add-back has no support",
            "description": "The adjusted EBITDA schedule adds back the full salary.",
            "severity": "P1",
            "agent": "finance",
        }
    )
    assert rec is not None
    assert rec.pattern_key == "finance_quality_of_earnings"
