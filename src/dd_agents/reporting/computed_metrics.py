"""Pre-computed report metrics engine (Issue #101, #113).

Single-pass computation of ALL report metrics from merged subject outputs.
Every renderer consumes ``ReportComputedData`` — no renderer computes its own metrics.

Deterministic — no LLM calls. Pure data aggregation.
"""

from __future__ import annotations

import contextlib
import logging
import math
import re
from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field

from dd_agents.reporting.recommendation_templates import generate_recommendations
from dd_agents.reporting.severity_resolver import recalibration_cap
from dd_agents.reporting.verdict import (
    VerdictRubric,
    compute_verdict,
    generate_executive_takeaways,
)
from dd_agents.utils.constants import (
    SEVERITY_ORDER,
    SEVERITY_P0,
    SEVERITY_P1,
    SEVERITY_P2,
    SEVERITY_P3,
    SEVERITY_RISK_SCORE_WEIGHTS,
    SEVERITY_WEIGHTS,
    _sev_count_init,
    is_synthetic_subject,
)

logger = logging.getLogger(__name__)

_SEVERITY_WEIGHTS = SEVERITY_WEIGHTS

# Regex for extracting dollar amounts from finding text (D3)
_DOLLAR_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*([KMBkmb])?")

# Pattern for detecting data-room folder names used as categories
_DATAROOM_FOLDER_RE = re.compile(r"^\d+[\._]\d*[\._]?\s*")

# ---------------------------------------------------------------------------
# Noise detection — extraction failure vs material DD findings
# ---------------------------------------------------------------------------

_NOISE_PATTERNS: list[str] = [
    "cannot assess: extraction",
    "cannot assess file",
    "file not available",
    "content not available",
    "document not available",
    "inaccessible",
    "binary file",
    "binary format",
    "no extractable",
    "unable to extract",
    "no data available",
    "could not extract",
    "extraction fail",
    "unreadable",
    "no documents",
    "file format not supported",
]

# ---------------------------------------------------------------------------
# Post-hoc severity recalibration — deterministic rules for known false-positive patterns
# ---------------------------------------------------------------------------

# Recalibration rules now live in reporting.severity_resolver (single home,
# audit AD-3). Re-exported here so this module's read-path guard and any
# existing importers keep working unchanged.

# Pattern for stripping leading data-room folder numeric prefixes from safe names
_DISPLAY_NAME_PREFIX_RE = re.compile(r"^\d+_\d+_")


def _is_noise_finding(finding: dict[str, Any]) -> bool:
    """Return True if the finding is extraction/pipeline noise, not material DD content."""
    title = str(finding.get("title", ""))
    desc = str(finding.get("description", ""))
    combined = f"{title} {desc}".lower()
    return any(pattern in combined for pattern in _NOISE_PATTERNS)


# ---------------------------------------------------------------------------
# Data quality detection — findings about missing/unavailable data (not noise)
# ---------------------------------------------------------------------------

_DATA_QUALITY_PATTERNS: list[str] = [
    "data unavailable",
    "data unreadable",
    "data not provided",
    "data gap",
    "analysis limitation",
    "insufficient data",
    "records unavailable",
    "waterfall unavailable",
    "documentation insufficient",
    "files unreadable",
    "file unreadable",
    "document unreadable",
    "cannot verify ar quality",
    "cannot verify revenue data",
    "cannot validate revenue data",
    "cannot validate financial data",
    "cannot assess financial data",
]

_DATA_QUALITY_CATEGORIES: set[str] = {
    "missing_document",
    "data_gap",
    "documentation_gap",
}


def _is_data_quality_finding(finding: dict[str, Any]) -> bool:
    """Return True if finding is about data availability, not an actual DD issue."""
    if _is_noise_finding(finding):
        return False  # Noise is separate
    cat = str(finding.get("category", "")).lower().replace(" ", "_")
    if any(dqc in cat for dqc in _DATA_QUALITY_CATEGORIES):
        return True
    combined = f"{finding.get('title', '')} {finding.get('description', '')}".lower()
    return any(p in combined for p in _DATA_QUALITY_PATTERNS)


def _is_noise_gap(gap: dict[str, Any]) -> bool:
    """Return True if the gap is extraction noise rather than a material documentation gap."""
    item = str(gap.get("missing_item", ""))
    risk = str(gap.get("risk_if_missing", ""))
    combined = f"{item} {risk}".lower()
    return any(pattern in combined for pattern in _NOISE_PATTERNS)


def _clean_display_name(safe_name: str) -> str:
    """Convert a subject safe name to a human-readable display name.

    Examples:
        "1_5_customer_contracts" → "Customer Contracts"
        "acme_app" → "Acme App"
        "3_9_mapping" → "Mapping"
    """
    name = _DISPLAY_NAME_PREFIX_RE.sub("", safe_name)
    name = name.replace("_", " ").strip()
    return name.title() if name else safe_name.title()


# ---------------------------------------------------------------------------
# Canonical category mapping (per domain)
# ---------------------------------------------------------------------------
# Maps freeform agent-produced category strings to ~12 canonical categories
# per domain using keyword matching.  If no keyword matches, falls through
# as-is (no data loss).

CANONICAL_CATEGORIES: dict[str, dict[str, list[str]]] = {
    "legal": {
        "Change of Control": [
            "change_of_control",
            "change_in_control",
            "coc_",
            "transfer_of_control",
            "acquisition_trigger",
        ],
        "Assignment & Consent": [
            "assignment_restriction",
            "assignment_clause",
            "consent_to_assign",
            "consent_required",
            "novation",
            "successor",
            "anti_assignment",
        ],
        "Termination & Exit": [
            "terminat",
            "exit_",
            "expir",
            "wind_down",
            "cancellat",
            "cure_period",
            "early_termination",
            "termination_for_cause",
            "termination_cause",
        ],
        "Contract Portfolio": [
            "notice_period",
            "auto_renew",
            "renewal",
            "convenience_termination",
            "termination_for_convenience",
            "termination_convenience",
            "tfc",
            "revenue_quality",
            "contract_timeline",
        ],
        "IP & Ownership": [
            "intellectual_property",
            "ip_ownership",
            "ip_rights",
            "ip_assign",
            "patent",
            "copyright",
            "trade_secret",
            "trademark",
            "work_for_hire",
            "license_grant",
            "invention_assign",
            "open_source_licens",
        ],
        "Liability & Indemnification": [
            "liabil",
            "indemnif",
            "limitation_of",
            "cap_on",
            "consequential_damage",
            "limitation_of_liability",
            "damages_cap",
            "mutual_indemnif",
            "hold_harmless",
        ],
        "Data Privacy & Security": [
            "data_priv",
            "gdpr",
            "ccpa",
            "data_protection",
            "dpa_",
            "breach_notif",
            "pii",
            "personal_data",
            "confidential",
            "nda_",
            "non_disclosure",
            "data_processing",
        ],
        "Regulatory & Compliance": [
            "regulat",
            "compliance",
            "anti_",
            "sanction",
            "export_control",
            "governing_law",
            "jurisdict",
            "arbitrat",
            "dispute_resolution",
            "applicable_law",
            "choice_of_law",
        ],
        "Governance & Structure": [
            "governance",
            "corporate_struct",
            "board_",
            "voting",
            "shareholder",
            "entity_structure",
            "subsidiary",
            "legal_entity",
        ],
        "Contract Terms": [
            "payment_term",
            "pricing_term",
            "fee_schedule",
            "rate_",
            "billing",
            "invoice",
            "sla_term",
            "service_level",
            "scope_of_service",
            "contract_value",
        ],
        "Non-Compete & Restrictive": [
            "non_compete",
            "non_solicit",
            "restrictive_covenant",
            "exclusiv",
            "non_circumvent",
            "geographic_restrict",
            "competitor_restrict",
        ],
        "Warranty & Representation": [
            "warrant",
            "representat",
            "covenant",
            "guarantee",
            "rep_and_warrant",
            "material_misrepresent",
        ],
        "Insurance & Risk Transfer": [
            "insurance",
            "risk_transfer",
            "force_majeure",
            "business_continuity",
            "disaster_recovery",
            "unforeseeable",
        ],
        "Employment & Benefits": [
            "employ",
            "benefit",
            "compensation",
            "equity_plan",
            "stock_option",
            "key_person",
            "key_employee",
            "retention_bonus",
            "non_compete_employ",
            "severance",
        ],
    },
    "finance": {
        "Revenue Recognition": [
            "revenue",
            "arr_",
            "mrr_",
            "booking",
            "deferred_revenue",
            "recurring_revenue",
            "subscription_revenue",
            "annual_recurring",
            "contract_value",
            "total_contract",
        ],
        "Profitability & Margins": [
            "profit",
            "margin",
            "ebitda",
            "cost_struct",
            "gross_margin",
            "operating_margin",
            "unit_econom",
            "cost_of_good",
        ],
        "Quality of Earnings": [
            "quality_of_earnings",
            "qoe",
            "add_back",
            "add-back",
            "addback",
            "adjusted_ebitda",
            "ebitda_adjust",
            "normalized_ebitda",
            "owner_compensation",
        ],
        "Cash Flow & Liquidity": [
            "cash_flow",
            "liquidity",
            "working_capital",
            "burn_rate",
            "free_cash_flow",
            "operating_cash",
        ],
        "Debt & Obligations": [
            "debt_",
            "loan_",
            "credit_facil",
            "obligation",
            "covenant",
            "promissory",
            "credit_line",
            "outstanding_balance",
        ],
        "Tax": [
            "tax_",
            "transfer_pricing",
            "nexus",
            "vat_",
            "sales_tax",
            "tax_liability",
            "tax_risk",
            "withholding",
        ],
        "Audit & Controls": [
            "audit",
            "internal_control",
            "sox_",
            "material_weakness",
            "financial_control",
            "accounting_control",
        ],
        "Financial Reporting": [
            "financial_report",
            "restatement",
            "accounting_polic",
            "gaap",
            "ifrs",
            "financial_statement",
        ],
        "Customer Economics": [
            "customer_econom",
            "ltv",
            "cac_",
            "churn_rate",
            "retention_rate",
            "customer_acquisition",
            "lifetime_value",
            "payback_period",
            "net_revenue_retention",
            "gross_retention",
            "nrr_",
            "grr_",
        ],
        "Concentration Risk": [
            "concentrat",
            "customer_concentrat",
            "revenue_concentrat",
            "single_customer",
            "top_subject_risk",
            "dependency_risk",
        ],
        "Pricing & Discounts": [
            "discount",
            "pricing_risk",
            "rate_card",
            "pricing_variance",
            "price_escalat",
            "below_market",
            "price_compression",
        ],
        "Projections & Forecasts": [
            "project",
            "forecast",
            "budget",
            "plan_",
            "pipeline_",
            "growth_rate",
            "forward_looking",
        ],
        "Revenue Composition": [
            "revenue_composition",
            "revenue_mix",
            "subscription_vs_services",
            "product_revenue",
            "services_revenue",
        ],
        "Cost Structure": [
            "cost_struct",
            "cost_of_revenue",
            "operating_expens",
            "headcount_cost",
        ],
    },
    "commercial": {
        "Customer Concentration": [
            "concentrat",
            "top_customer",
            "key_account",
            "revenue_concentrat",
            "single_customer",
            "customer_depend",
            "whale_customer",
        ],
        "Market Position": [
            "market_",
            "competitive",
            "positioning",
            "market_share",
            "total_addressable",
            "competitive_landscape",
            "moat_",
        ],
        "Sales Pipeline": [
            "pipeline",
            "sales_",
            "bookings",
            "quota",
            "win_rate",
            "sales_cycle",
            "conversion",
        ],
        "Pricing & Packaging": [
            "pricing",
            "discount",
            "packaging",
            "rate_card",
            "price_point",
            "monetiz",
            "tier_",
            "upsell",
            "pricing_model",
            "per_user",
            "per_seat",
            "consumption_based",
            "tiered_pricing",
        ],
        "Customer Satisfaction": [
            "satisfact",
            "nps_",
            "churn",
            "retention",
            "renewal",
            "customer_health",
            "net_promoter",
            "customer_success",
        ],
        "Channel & Partnerships": [
            "channel",
            "partner",
            "reseller",
            "distributor",
            "alliance",
            "integration_partner",
            "referral",
        ],
        "Go-to-Market": [
            "go_to_market",
            "gtm",
            "expansion",
            "upsell",
            "cross_sell",
            "land_and_expand",
            "market_entry",
        ],
        "Contract Portfolio": [
            "contract_portf",
            "backlog",
            "committed",
            "renewal_risk",
            "contract_mix",
            "multi_year",
            "evergreen",
        ],
        "Customer Segmentation": [
            "customer_segment",
            "cohort",
            "size_tier",
            "geographic_distribut",
            "industry_mix",
        ],
        "Expansion & Contraction": [
            "expansion_",
            "contraction_",
            "nrr_decompos",
            "downsell",
            "downgrade",
        ],
        "Competitive Position": [
            "competitive_position",
            "preferred_vendor",
            "switching_cost",
        ],
    },
    "producttech": {
        "Architecture & Scalability": [
            "architect",
            "scal",
            "infrastructure",
            "cloud",
            "microservice",
            "monolith",
            "platform_",
        ],
        "Technical Debt": [
            "technical_debt",
            "legacy",
            "deprecat",
            "end_of_life",
            "tech_debt",
            "migration_risk",
            "upgrade_",
        ],
        "Security": [
            "security",
            "vulnerab",
            "penetrat",
            "access_control",
            "encrypt",
            "authentication",
            "authorization",
            "soc2",
            "iso_27001",
            "zero_trust",
        ],
        "Data & Analytics": [
            "data_platform",
            "analytics",
            "ml_",
            "ai_",
            "database",
            "data_warehouse",
            "data_pipeline",
        ],
        "Development Process": [
            "dev_process",
            "ci_cd",
            "agile",
            "sprint",
            "sdlc",
            "devops",
            "deployment",
            "release_",
        ],
        "Performance": [
            "performance",
            "latency",
            "uptime",
            "sla_",
            "reliability",
            "availability",
            "response_time",
            "throughput",
        ],
        "IP & Innovation": [
            "ip_portfolio",
            "patent_",
            "open_source",
            "licens",
            "proprietary",
            "trade_secret",
            "invention",
        ],
        "Product Adoption": [
            "adoption",
            "usage",
            "activation",
            "engagement",
            "product_usage",
            "feature_adoption",
            "dau_",
            "mau_",
        ],
        "Team & Capabilities": [
            "team_",
            "hiring",
            "talent",
            "skill_gap",
            "key_person",
            "engineering_team",
            "headcount",
            "attrition",
        ],
        "Integration & APIs": [
            "integrat",
            "api_",
            "webhook",
            "connector",
            "third_party",
            "ecosystem",
            "interoperab",
        ],
    },
}


def _normalize_category(category: str, domain: str) -> str:
    """Map a freeform category string to its canonical name for the given domain.

    Uses keyword matching against ``CANONICAL_CATEGORIES``.  When multiple
    keywords match, the **longest** keyword wins (most specific match).

    Data-room folder names (e.g. "1.1. Engineering", "2_3_insurance") are
    detected via a leading digit pattern and mapped to "Other" if no
    keyword match is found.

    Falls through unchanged if no keyword matches and the category does
    not look like a data-room folder.
    """
    cat_lower = category.lower().replace(" ", "_")
    domain_map = CANONICAL_CATEGORIES.get(domain, {})
    best_canonical: str | None = None
    best_keyword_len = 0
    for canonical, keywords in domain_map.items():
        for kw in keywords:
            if kw in cat_lower and len(kw) > best_keyword_len:
                best_canonical = canonical
                best_keyword_len = len(kw)
    if best_canonical is not None:
        return best_canonical
    # Detect data-room folder names and map to "Other"
    if _DATAROOM_FOLDER_RE.match(cat_lower):
        return "Other"
    return category


def _extract_dollar_amounts(text: str) -> list[float]:
    """Extract dollar amounts from text. Returns list of amounts in dollars."""
    amounts: list[float] = []
    for match in _DOLLAR_RE.finditer(text):
        raw = match.group(1).replace(",", "")
        try:
            value = float(raw)
        except ValueError:
            continue
        suffix = match.group(2)
        if suffix:
            suffix = suffix.upper()
            if suffix == "K":
                value *= 1_000
            elif suffix == "M":
                value *= 1_000_000
            elif suffix == "B":
                value *= 1_000_000_000
        amounts.append(value)
    return amounts


def _topic_matches(text: str, keywords: list[str]) -> bool:
    """Check if any keyword appears in text."""
    text_lower = text.lower()
    return any(kw in text_lower for kw in keywords)


def _infer_domains_from_category(category: str) -> list[str]:
    """Infer which domains contribute to a risk category."""
    mapping: dict[str, list[str]] = {
        "change_of_control": ["Legal", "Commercial"],
        "termination_for_convenience": ["Legal", "Finance"],
        "customer_concentration": ["Commercial", "Finance"],
        "pricing_risk": ["Commercial", "Finance"],
    }
    return mapping.get(category, ["Legal"])


class ReportComputedData(BaseModel):
    """All pre-computed metrics for the HTML report.

    Computed once by ``ReportDataComputer.compute()``, consumed by every renderer.
    """

    # Deal-level counts
    total_findings: int = Field(default=0, description="Total number of findings across all agents")
    total_gaps: int = Field(default=0, description="Total number of coverage gaps identified")
    total_subjects: int = Field(default=0, description="Total number of subjects in the deal")
    subjects_analyzed: int = Field(default=0, description="Number of subjects with at least one finding")

    # Severity breakdown
    findings_by_severity: dict[str, int] = Field(default_factory=_sev_count_init)

    # Domain breakdown
    findings_by_domain: dict[str, int] = Field(default_factory=dict)

    # Category breakdown: category -> list of enriched finding dicts
    findings_by_category: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)

    # Domain -> category -> list of enriched finding dicts
    category_groups: dict[str, dict[str, list[dict[str, Any]]]] = Field(default_factory=dict)

    # Risk scoring
    deal_risk_score: float = Field(default=0.0, description="Composite deal risk score (0-100)")
    deal_risk_label: str = Field(default="Clean", description="Risk label: Clean, Low, Moderate, High, or Critical")
    domain_risk_scores: dict[str, float] = Field(default_factory=dict)
    domain_risk_labels: dict[str, str] = Field(default_factory=dict)
    subject_risk_scores: dict[str, float] = Field(default_factory=dict)
    top_subjects_by_risk: list[str] = Field(default_factory=list)

    # Domain severity matrix: domain -> severity -> count
    domain_severity: dict[str, dict[str, int]] = Field(default_factory=dict)

    # Concentration
    concentration_hhi: float = Field(default=0.0, description="Herfindahl-Hirschman Index for revenue concentration")

    # Gaps
    gaps_by_priority: dict[str, int] = Field(default_factory=dict)
    gaps_by_type: dict[str, int] = Field(default_factory=dict)

    # Cross-reference
    total_cross_refs: int = Field(default=0, description="Total cross-reference checks performed")
    cross_ref_matches: int = Field(default=0, description="Cross-references that matched across agents")
    cross_ref_mismatches: int = Field(default=0, description="Cross-references with conflicting values")
    match_rate: float = Field(default=0.0, description="Cross-reference match rate (0.0-1.0)")

    # Governance
    avg_governance_pct: float = Field(
        default=0.0, description="Average governance compliance percentage across subjects"
    )
    governance_scores: dict[str, float] = Field(default_factory=dict)
    unresolved_governance_count: int = Field(default=0, description="Number of unresolved governance issues")

    # Wolf pack (P0+P1 findings, sorted)
    wolf_pack: list[dict[str, Any]] = Field(default_factory=list)

    # Wolf pack P0 only (capped at 15, for Deal Breakers section)
    wolf_pack_p0: list[dict[str, Any]] = Field(default_factory=list)

    # All findings enriched with _subject_safe_name and _subject
    all_findings: list[dict[str, Any]] = Field(default_factory=list)

    # Category-domain matrices (for heat map)
    category_domain_matrix: dict[str, dict[str, int]] = Field(default_factory=dict)
    severity_domain_matrix: dict[str, dict[str, int]] = Field(default_factory=dict)

    # Pre-merge / quality (optional, set externally)
    pre_merge_passed: bool | None = Field(default=None, description="Whether pre-merge validation passed")
    qa_scores: dict[str, float] | None = Field(default=None, description="QA audit scores by check name")
    numerical_audit_passed: bool | None = Field(default=None, description="Whether numerical audit passed")

    # Buyer context (optional, set externally)
    buyer_strategy: dict[str, Any] | None = Field(default=None, description="Buyer strategy from deal config")
    acquirer_intelligence: dict[str, Any] | None = Field(default=None, description="Acquirer intelligence agent output")

    # Executive synthesis (optional, set externally or via compute())
    executive_synthesis: dict[str, Any] | None = Field(default=None, description="Executive synthesis agent output")

    # Narrative generation (optional, set externally)
    narrative: dict[str, Any] | None = Field(default=None, description="LLM-generated narrative content")

    # --- Issue #113: Business-oriented analysis ---

    # Topic-specific finding groups (derived from canonical categories)
    coc_findings: list[dict[str, Any]] = Field(default_factory=list)
    ip_findings: list[dict[str, Any]] = Field(default_factory=list)
    termination_findings: list[dict[str, Any]] = Field(default_factory=list)
    privacy_findings: list[dict[str, Any]] = Field(default_factory=list)
    employment_findings: list[dict[str, Any]] = Field(default_factory=list)
    concentration_findings: list[dict[str, Any]] = Field(default_factory=list)
    pricing_findings: list[dict[str, Any]] = Field(default_factory=list)
    tech_debt_findings: list[dict[str, Any]] = Field(default_factory=list)
    security_findings: list[dict[str, Any]] = Field(default_factory=list)

    # TfC analysis (valuation concern, separate from termination)
    tfc_findings: list[dict[str, Any]] = Field(default_factory=list)
    tfc_subjects_affected: int = Field(
        default=0, description="Number of subjects with termination-for-convenience clauses"
    )

    # CoC analysis
    coc_subjects_affected: int = Field(default=0, description="Number of subjects with change-of-control provisions")
    consent_required_subjects: int = Field(default=0, description="Subjects requiring consent upon change of control")

    # Subject health tiers
    tier1_subjects: list[str] = Field(default_factory=list, description="P0 findings — immediate attention")
    tier2_subjects: list[str] = Field(default_factory=list, description="P1 findings — medium risk")
    tier3_subjects: list[str] = Field(default_factory=list, description="P2/P3 only — lower risk")

    # Financial extraction (best-effort regex from finding text)
    extracted_amounts: list[dict[str, Any]] = Field(default_factory=list)
    total_arr_mentioned: float = Field(default=0.0, description="Sum of ARR figures extracted from finding text")

    # Generated recommendations (deterministic from data patterns)
    recommendations: list[dict[str, str]] = Field(default_factory=list)

    # Section RAG status (red/amber/green per section)
    section_rag: dict[str, str] = Field(default_factory=dict)

    # Per-subject P0/P1 summary for subject-level tables
    subject_p0_summary: list[dict[str, Any]] = Field(default_factory=list)
    subject_p1_summary: list[dict[str, Any]] = Field(default_factory=list)

    # --- Rendering overhaul: material vs noise separation ---

    # Material findings (noise filtered out)
    material_findings: list[dict[str, Any]] = Field(default_factory=list)
    noise_findings: list[dict[str, Any]] = Field(default_factory=list)
    material_count: int = Field(default=0, description="Number of material (non-noise) findings")
    noise_count: int = Field(default=0, description="Number of findings classified as noise")
    data_quality_findings: list[dict[str, Any]] = Field(default_factory=list)
    data_quality_count: int = Field(default=0, description="Number of findings classified as data quality issues")
    material_by_severity: dict[str, int] = Field(default_factory=_sev_count_init)

    # Material wolf pack (noise filtered)
    material_wolf_pack: list[dict[str, Any]] = Field(default_factory=list)
    material_wolf_pack_p0: list[dict[str, Any]] = Field(default_factory=list)

    # Display names: safe_name → cleaned human-readable name
    display_names: dict[str, str] = Field(default_factory=dict)

    # Top 10 material findings per domain (sorted by severity weight)
    top_findings_by_domain: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)

    # Material vs noise gaps
    material_gaps: list[dict[str, Any]] = Field(default_factory=list)
    noise_gaps: list[dict[str, Any]] = Field(default_factory=list)

    # --- Issue #143: Confidence Calibration ---
    confidence_distribution: dict[str, int] = Field(
        default_factory=lambda: {"high": 0, "medium": 0, "low": 0},
        description="Count of findings by confidence level",
    )
    low_confidence_count: int = Field(default=0, description="Number of low-confidence findings requiring review")

    # --- Issue #115: SaaS Health Metrics ---
    saas_metrics: dict[str, Any] = Field(
        default_factory=dict,
        description="SaaS health metrics: total_subjects, avg_contract_value, tier_distribution, etc.",
    )

    # --- Issue #125: Red Flag Scan (quick-scan mode) ---
    red_flag_scan: dict[str, Any] | None = Field(
        default=None, description="Red flag scanner output for quick-scan mode"
    )

    # --- Issue #102: Revenue-at-Risk & Financial Impact ---
    revenue_by_subject: dict[str, float] = Field(default_factory=dict, description="ARR by subject safe name")
    total_contracted_arr: float = Field(default=0.0, description="Total contracted annual recurring revenue")
    risk_adjusted_arr: float = Field(default=0.0, description="ARR after risk deductions")
    revenue_data_coverage: float = Field(default=0.0, description="Fraction of subjects with revenue data (0.0-1.0)")
    risk_waterfall: dict[str, dict[str, Any]] = Field(default_factory=dict, description="Risk waterfall by category")
    concentration_treemap: list[dict[str, Any]] = Field(
        default_factory=list, description="Treemap data for entity revenue concentration"
    )

    # --- Issue #145: Audit Trail & Finding Provenance ---
    provenance_stats: dict[str, Any] = Field(
        default_factory=lambda: {
            "total_findings": 0,
            "high_confidence_pct": 0.0,
            "agent_contribution": {},
            "recalibrated_count": 0,
            "domains_covered": [],
        },
        description="Provenance statistics: agent contribution, confidence, recalibration audit trail",
    )

    # --- Issue #135: Discount & Pricing Analysis ---
    discount_analysis: dict[str, Any] = Field(
        default_factory=lambda: {
            "subjects_with_discounts": 0,
            "total_pricing_findings": 0,
            "distribution": {},
            "findings": [],
        },
        description="Discount and pricing analysis: distribution, top discounted subjects",
    )

    # --- Issue #136: Renewal & Contract Expiry Analysis ---
    renewal_analysis: dict[str, Any] = Field(
        default_factory=lambda: {
            "total_renewal_findings": 0,
            "auto_renew_count": 0,
            "manual_renew_count": 0,
            "escalation_cap_count": 0,
            "findings": [],
        },
        description="Renewal analysis: type distribution, escalation caps, expiry timeline",
    )

    # --- Issue #121: Regulatory & Compliance Risk ---
    compliance_analysis: dict[str, Any] = Field(
        default_factory=lambda: {
            "dpa_findings_count": 0,
            "jurisdiction_findings_count": 0,
            "regulatory_findings_count": 0,
            "total_compliance_findings": 0,
            "findings": [],
        },
        description="Compliance analysis: DPA coverage, jurisdiction distribution, regulatory risk",
    )

    # --- Issue #137: Legal Entity Distribution ---
    entity_distribution: dict[str, Any] = Field(
        default_factory=lambda: {
            "total_entities_mentioned": 0,
            "entity_findings_count": 0,
            "findings": [],
        },
        description="Legal entity distribution and migration risk analysis",
    )

    # --- Issue #147: Contract Date Timeline ---
    contract_timeline: dict[str, Any] = Field(
        default_factory=lambda: {
            "date_mentions_count": 0,
            "expiry_findings_count": 0,
            "findings": [],
        },
        description="Contract date timeline: expiry calendar, renewal waterfall",
    )

    # --- Issue #156: Insurance & Liability ---
    liability_analysis: dict[str, Any] = Field(
        default_factory=lambda: {
            "total_liability_findings": 0,
            "insurance_count": 0,
            "liability_cap_count": 0,
            "uncapped_count": 0,
            "indemnification_count": 0,
            "findings": [],
        },
        description="Insurance, liability cap, and indemnification analysis",
    )

    # --- Issue #158: IP & License Risk ---
    ip_risk_analysis: dict[str, Any] = Field(
        default_factory=lambda: {
            "total_ip_findings": 0,
            "ip_ownership_gaps": 0,
            "open_source_count": 0,
            "license_risk_count": 0,
            "findings": [],
        },
        description="IP ownership, open source, and license risk analysis",
    )

    # --- Issue #103: Cross-Domain Risk Correlation ---
    cross_domain_risks: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Compound risk cards for entities with findings across 2+ domains",
    )

    # --- Issue #189: Cross-Domain Trigger Analysis ---
    cross_domain_triggers: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Cross-domain triggers fired during pass-2 neurosymbolic analysis",
    )

    # --- Issue #117: Post-Close Integration Playbook ---
    integration_playbook: dict[str, Any] = Field(
        default_factory=dict,
        description="Post-close integration playbook: churn risk score, risk factors, milestones",
    )

    # --- Issue #116: Valuation Impact Bridge ---
    valuation_bridge: dict[str, Any] = Field(default_factory=dict, description="Valuation impact bridge data")

    # --- Issue #119: Clause Library ---
    clause_analysis: dict[str, Any] = Field(
        default_factory=dict,
        description="Clause taxonomy analysis: clause_counts, clause_findings, total_classified",
    )

    # --- Issue #131: Key Employee & Organizational Risk ---
    key_employee_analysis: dict[str, Any] = Field(
        default_factory=dict,
        description="Key employee risk: retention, non-compete, organizational findings",
    )

    # --- Issue #132: Technology Stack Assessment ---
    tech_stack_analysis: dict[str, Any] = Field(
        default_factory=dict,
        description="Tech stack: security gaps, technical debt, migration risk",
    )

    # --- Issue #138: Product Adoption Matrix ---
    product_adoption: dict[str, Any] = Field(
        default_factory=dict,
        description="Product adoption: products, subject-product matrix, single-product risk",
    )

    # --- Issue #144: Language Distribution ---
    language_distribution: dict[str, int] = Field(
        default_factory=dict,
        description="Count of findings by source document language",
    )

    # --- Issue #195: Deterministic Verdict ---
    verdict: dict[str, Any] = Field(
        default_factory=dict,
        description="Deterministic Go/No-Go verdict: signal, rationale, contributing_factors",
    )
    executive_takeaways: list[dict[str, str]] = Field(
        default_factory=list,
        description="3-5 cross-domain synthesis bullets for executive summary",
    )
    financial_exposure_summary: list[dict[str, Any]] = Field(
        default_factory=list,
        description="De-duplicated financial exposure by risk category with ranges",
    )

    # --- Issue #197: Domain Summaries & Priority Scores ---
    domain_summaries: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Per-domain summary: rag_status, top_categories, finding_count",
    )
    dashboard_findings: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Top-5 material findings by priority score for dashboard layer",
    )
    dashboard_kpis: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Layer-1 KPI strip: 3-5 headline metrics (label, value, intent) "
        "reusing already-resolved severity/exposure/entity counts",
    )

    # --- Issue #200: Actionable Recommendations ---
    actionable_recommendations: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Structured recommendations matched from templates with owner/timeline/effort",
    )


class ReportDataComputer:
    """Single-pass computation of all report metrics.

    Usage::

        computer = ReportDataComputer()
        data = computer.compute(merged_data)
        # data is a ReportComputedData instance consumed by all renderers
    """

    def __init__(self, active_agents: list[str] | None = None) -> None:
        from dd_agents.agents.registry import AgentRegistry

        self._active_agents: list[str] = (
            active_agents if active_agents is not None else AgentRegistry.all_specialist_names()
        )

    def _agent_to_domain(self, agent: str) -> str:
        """Map agent name to one of the registered specialist domains."""
        agent = agent.lower().strip()
        if agent in self._active_agents:
            return agent
        if "legal" in agent:
            return "legal"
        if "financ" in agent:
            return "finance"
        if "commerc" in agent:
            return "commercial"
        if "cyber" in agent or "security" in agent:
            return "cybersecurity"
        if "product" in agent or "tech" in agent:
            return "producttech"
        if "screening" in agent and "regulatory" in self._active_agents:
            return "regulatory"
        return self._active_agents[0] if self._active_agents else "legal"

    @staticmethod
    def _recalibrate_severity(finding: dict[str, Any]) -> dict[str, Any]:
        """Apply deterministic severity recalibration to a finding (read-path guard).

        Authority for severity is the merge-time resolver
        (:func:`reporting.severity_resolver.resolve_severity`, audit AD-3). When
        a finding already carries ``metadata.provenance.severity_source`` it was
        resolved there and this method MUST NOT touch it again (prevents the old
        double-downgrade). For legacy/unresolved findings it falls back to the
        same shared matcher so behaviour is unchanged.
        """
        provenance = finding.get("metadata", {})
        if isinstance(provenance, dict):
            prov = provenance.get("provenance", {})
            if isinstance(prov, dict) and prov.get("severity_source"):
                return finding  # already authoritative — read-only guard

        current_sev = str(finding.get("severity", SEVERITY_P3))
        if current_sev not in SEVERITY_ORDER:
            return finding

        best_cap, best_reason = recalibration_cap(
            str(finding.get("title", "")),
            str(finding.get("description", "")),
            str(finding.get("category", "")),
        )

        if best_cap is None:
            return finding

        # Only downgrade (higher P-number = less severe)
        if SEVERITY_ORDER.get(current_sev, 3) < SEVERITY_ORDER.get(best_cap, 3):
            recalibrated = {**finding, "severity": best_cap}
            recalibrated["_recalibrated_from"] = current_sev
            recalibrated["_recalibration_reason"] = best_reason
            return recalibrated

        return finding

    @staticmethod
    def _compute_risk_label(severity_counts: dict[str, int]) -> str:
        """Compute risk label from severity distribution.

        Thresholds:
        - P0 >= 3 → Critical
        - P0 1-2 → High
        - P1 >= 3 → High
        - P1 > 0 or P2 >= 5 → Medium
        - P2 > 0 or P3 > 0 → Low
        - Otherwise → Clean
        """
        p0_count = severity_counts.get(SEVERITY_P0, 0)
        if p0_count >= 3:
            return "Critical"
        if p0_count > 0:
            return "High"
        if severity_counts.get(SEVERITY_P1, 0) >= 3:
            return "High"
        if severity_counts.get(SEVERITY_P1, 0) > 0 or severity_counts.get(SEVERITY_P2, 0) >= 5:
            return "Medium"
        if severity_counts.get(SEVERITY_P2, 0) > 0 or severity_counts.get(SEVERITY_P3, 0) > 0:
            return "Low"
        return "Clean"

    @staticmethod
    def _compute_risk_score(severity_counts: dict[str, int]) -> float:
        """Compute numeric risk score (0-100) from severity counts.

        Uses logarithmic scaling to prevent saturation: even a large deal
        with hundreds of P2/P3 findings will not hit 100 unless there are
        genuine P0 deal-breakers.
        """
        raw = (
            25 * math.log1p(severity_counts.get(SEVERITY_P0, 0))
            + 8 * math.log1p(severity_counts.get(SEVERITY_P1, 0))
            + 3 * math.log1p(severity_counts.get(SEVERITY_P2, 0))
            + 1 * math.log1p(severity_counts.get(SEVERITY_P3, 0))
        )
        return min(round(raw, 1), 100.0)

    @staticmethod
    def _compute_hhi(subject_finding_counts: dict[str, int]) -> float:
        """Compute Herfindahl-Hirschman Index from finding distribution.

        HHI = sum((share_i * 100)^2) where share_i = count_i / total.
        Range: 10000/N (equal) to 10000 (single subject).
        """
        total = sum(subject_finding_counts.values())
        if total == 0:
            return 0.0
        return sum(((count / total) * 100) ** 2 for count in subject_finding_counts.values())

    def compute(
        self,
        merged_data: dict[str, Any],
        executive_synthesis: dict[str, Any] | None = None,
        rubric: VerdictRubric | None = None,
    ) -> ReportComputedData:
        """Compute all metrics in one pass from merged subject output dicts."""
        total_findings = 0
        total_gaps = 0
        severity_counts: dict[str, int] = _sev_count_init()
        domain_findings_count: dict[str, int] = defaultdict(int)
        domain_severity: dict[str, dict[str, int]] = {d: _sev_count_init() for d in self._active_agents}
        category_groups: dict[str, dict[str, list[dict[str, Any]]]] = {
            d: defaultdict(list) for d in self._active_agents
        }
        findings_by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
        wolf_pack: list[dict[str, Any]] = []
        all_findings: list[dict[str, Any]] = []
        gap_priority_counts: dict[str, int] = defaultdict(int)
        gap_type_counts: dict[str, int] = defaultdict(int)
        governance_scores: dict[str, float] = {}
        subject_finding_counts: dict[str, int] = defaultdict(int)
        subject_risk_raw: dict[str, dict[str, int]] = defaultdict(_sev_count_init)

        # Cross-reference tracking
        total_xrefs = 0
        xref_matches = 0
        xref_mismatches = 0

        # Category-domain matrices
        category_domain_matrix: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        severity_domain_matrix: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

        for csn, data in merged_data.items():
            if not isinstance(data, dict):
                continue

            findings = data.get("findings", [])
            gaps = data.get("gaps", [])
            if not isinstance(findings, list):
                findings = []
            if not isinstance(gaps, list):
                gaps = []

            # Count only material findings — exclude "domain_reviewed_no_issues"
            # placeholders so the headline total matches the severity breakdown
            # (which skips them at the severity loop below). The numerical
            # manifest (N003) remains the authoritative cross-check.
            counted_findings = [
                f
                for f in findings
                if isinstance(f, dict) and str(f.get("category", "")).lower() != "domain_reviewed_no_issues"
            ]
            total_findings += len(counted_findings)
            total_gaps += len(gaps)
            subject_finding_counts[csn] = len(counted_findings)

            # Governance
            gov = data.get("governance_resolution_pct")
            if gov is not None:
                with contextlib.suppress(ValueError, TypeError):
                    governance_scores[csn] = float(gov)

            # Cross-references
            xrefs = data.get("cross_references", [])
            if isinstance(xrefs, list):
                for xr in xrefs:
                    if not isinstance(xr, dict):
                        continue
                    total_xrefs += 1
                    status = str(xr.get("match_status", xr.get("match", ""))).lower()
                    if status in ("match", "true", "yes"):
                        xref_matches += 1
                    elif status in ("mismatch", "false", "no"):
                        xref_mismatches += 1

            # Findings
            for f in findings:
                if not isinstance(f, dict):
                    continue
                # Skip placeholder "no issues" findings (consistent with excel.py)
                if str(f.get("category", "")).lower() == "domain_reviewed_no_issues":
                    continue
                f = self._recalibrate_severity(f)
                sev = str(f.get("severity", SEVERITY_P3))
                if sev in severity_counts:
                    severity_counts[sev] += 1
                if sev in subject_risk_raw[csn]:
                    subject_risk_raw[csn][sev] += 1

                agent = str(f.get("agent", "")).lower()
                domain = self._agent_to_domain(agent)
                enriched = {**f, "_subject_safe_name": csn, "_subject": data.get("subject", csn)}
                domain_findings_count[domain] += 1
                if domain in domain_severity and sev in domain_severity[domain]:
                    domain_severity[domain][sev] += 1

                raw_cat = str(f.get("category", "uncategorized")).lower()
                cat = _normalize_category(raw_cat, domain)
                if domain in category_groups:
                    category_groups[domain][cat].append(enriched)
                findings_by_category[cat].append(enriched)

                category_domain_matrix[cat][domain] += 1
                severity_domain_matrix[sev][domain] += 1

                if sev in (SEVERITY_P0, SEVERITY_P1):
                    wolf_pack.append(enriched)

                all_findings.append(enriched)

            # Gaps
            for g in gaps:
                if not isinstance(g, dict):
                    continue
                gap_priority_counts[str(g.get("priority", "unknown"))] += 1
                gap_type_counts[str(g.get("gap_type", "unknown"))] += 1

        # Sort wolf pack: P0 first, then by severity weight (highest impact first)
        wolf_pack.sort(
            key=lambda f: (
                0 if f.get("severity") == SEVERITY_P0 else 1,
                -_SEVERITY_WEIGHTS.get(str(f.get("severity", SEVERITY_P3)), 0),
                str(f.get("title", "")),
            )
        )

        # Wolf pack P0 only, capped at 15
        all_p0 = [f for f in wolf_pack if f.get("severity") == SEVERITY_P0]
        wolf_pack_p0 = all_p0[:15]
        if len(all_p0) > 15:
            logger.warning(
                "P0 deal breakers capped at 15 (total: %d). Review the full findings list for complete P0 coverage.",
                len(all_p0),
            )

        # Compute derived metrics
        deal_risk_label = self._compute_risk_label(severity_counts)
        deal_risk_score = self._compute_risk_score(severity_counts)

        domain_risk_scores: dict[str, float] = {}
        domain_risk_labels: dict[str, str] = {}
        for d in self._active_agents:
            domain_risk_scores[d] = self._compute_risk_score(domain_severity.get(d, {}))
            domain_risk_labels[d] = self._compute_risk_label(domain_severity.get(d, {}))

        subject_risk_scores: dict[str, float] = {}
        for csn, sev_dict in subject_risk_raw.items():
            subject_risk_scores[csn] = self._compute_risk_score(sev_dict)

        top_subjects = sorted(subject_risk_scores.keys(), key=lambda c: subject_risk_scores[c], reverse=True)

        avg_gov = sum(governance_scores.values()) / len(governance_scores) if governance_scores else 0.0
        unresolved = sum(1 for v in governance_scores.values() if v < 100.0)

        concentration_hhi = self._compute_hhi(subject_finding_counts)

        match_rate = xref_matches / total_xrefs if total_xrefs > 0 else 0.0

        # --- Rendering overhaul: material/noise/data-quality three-way split ---
        material_findings: list[dict[str, Any]] = []
        noise_findings_list: list[dict[str, Any]] = []
        data_quality_findings_list: list[dict[str, Any]] = []
        material_by_severity: dict[str, int] = _sev_count_init()
        for f in all_findings:
            if _is_noise_finding(f):
                noise_findings_list.append(f)
            elif _is_data_quality_finding(f):
                data_quality_findings_list.append(f)
            else:
                material_findings.append(f)
                sev = str(f.get("severity", SEVERITY_P3))
                if sev in material_by_severity:
                    material_by_severity[sev] += 1

        material_wolf = [f for f in wolf_pack if not _is_noise_finding(f) and not _is_data_quality_finding(f)]
        material_wolf_p0 = [f for f in material_wolf if f.get("severity") == SEVERITY_P0][:15]

        # Display names
        display_names: dict[str, str] = {}
        for csn in merged_data:
            display_names[csn] = _clean_display_name(csn)

        # Top 10 material findings per domain (sorted by severity weight desc)
        top_by_domain: dict[str, list[dict[str, Any]]] = {}
        for d in self._active_agents:
            domain_material = [f for f in material_findings if self._agent_to_domain(str(f.get("agent", ""))) == d]
            domain_material.sort(key=lambda f: -_SEVERITY_WEIGHTS.get(str(f.get("severity", SEVERITY_P3)), 0))
            top_by_domain[d] = domain_material[:10]

        # Material vs noise gaps
        all_gaps_flat: list[dict[str, Any]] = []
        for csn, data in merged_data.items():
            if not isinstance(data, dict):
                continue
            for g in data.get("gaps", []):
                if isinstance(g, dict):
                    all_gaps_flat.append({**g, "_subject": data.get("subject", csn), "_subject_safe_name": csn})
        material_gaps_list = [g for g in all_gaps_flat if not _is_noise_gap(g)]
        noise_gaps_list = [g for g in all_gaps_flat if _is_noise_gap(g)]

        # --- Issue #102: Revenue-at-Risk ---
        revenue_by_subject = self._extract_revenue_from_cross_refs(merged_data)
        total_contracted_arr = sum(revenue_by_subject.values())

        # --- Issue #113: Topic classification, health tiers, recommendations ---
        topic_findings = self._classify_by_topic(all_findings)
        # Real-entity count: exclude synthetic deal-wide subjects (_request_list,
        # _model_integrity) so per-entity denominators + the "Entities Analyzed"
        # headline reflect actual entities, not auto-generated finding buckets
        # (Issues #192/#245). Their findings/gaps still count in totals above.
        entity_count = sum(1 for csn in merged_data if not is_synthetic_subject(str(csn)))

        extracted_amounts, total_arr = self._extract_financials(all_findings)
        tier1, tier2, tier3 = self._compute_health_tiers(subject_risk_raw, merged_data)
        subject_p0_summary, subject_p1_summary = self._build_subject_severity_tables(merged_data, subject_risk_raw)
        recommendations = self._generate_recommendations(
            severity_counts,
            topic_findings,
            total_gaps,
            total_findings,
            governance_scores,
            concentration_hhi,
            entity_count,
        )
        section_rag = self._compute_section_rag(
            severity_counts,
            domain_risk_labels,
            match_rate,
            avg_gov,
            total_gaps,
            topic_findings,
        )

        # --- Issue #102: Waterfall and treemap ---
        risk_waterfall = self._compute_risk_waterfall(revenue_by_subject, topic_findings)
        # Total exposure = union of unique subjects across ALL categories to avoid
        # double-counting when one subject has findings in multiple categories.
        all_at_risk_csns: set[str] = set()
        for cat_data in risk_waterfall.values():
            all_at_risk_csns.update(cat_data.get("subjects", []))
        total_risk_exposure = sum(revenue_by_subject.get(csn, 0.0) for csn in all_at_risk_csns)
        risk_adjusted_arr = max(0.0, total_contracted_arr - total_risk_exposure)
        subjects_with_revenue = len(revenue_by_subject)
        revenue_data_coverage = subjects_with_revenue / entity_count if entity_count else 0.0
        concentration_treemap = self._build_concentration_treemap(
            revenue_by_subject,
            subject_risk_raw,
            display_names,
        )

        # --- Issue #143: Confidence distribution ---
        conf_dist: dict[str, int] = {"high": 0, "medium": 0, "low": 0}
        low_conf_count = 0
        for f in all_findings:
            conf = str(f.get("confidence", "medium")).lower()
            if conf not in conf_dist:
                conf = "medium"
            conf_dist[conf] += 1
            if conf == "low":
                low_conf_count += 1

        # --- Issue #115: SaaS health metrics ---
        saas_metrics = self._compute_saas_metrics(revenue_by_subject, merged_data)

        # --- Wave 1 analyses ---
        # Count recalibrated findings for provenance audit trail
        recalibrated_count = sum(1 for f in all_findings if f.get("_recalibrated_from"))
        provenance_stats = self._compute_provenance_stats(all_findings, recalibrated_count)
        discount_analysis = self._compute_discount_analysis(all_findings)
        renewal_analysis = self._compute_renewal_analysis(all_findings)
        compliance_analysis = self._compute_compliance_analysis(all_findings)
        entity_distribution = self._compute_entity_distribution(all_findings)
        contract_timeline = self._compute_contract_timeline(all_findings)

        # RAG indicators for new analysis sections
        _discount_count = discount_analysis.get("total_pricing_findings", 0)
        section_rag["discount"] = "red" if _discount_count > 10 else ("amber" if _discount_count > 0 else "green")
        _renewal_count = renewal_analysis.get("total_renewal_findings", 0)
        section_rag["renewal"] = "red" if _renewal_count > 10 else ("amber" if _renewal_count > 0 else "green")
        _compliance_count = compliance_analysis.get("total_compliance_findings", 0)
        section_rag["compliance"] = "red" if _compliance_count > 5 else ("amber" if _compliance_count > 0 else "green")
        _entity_count = entity_distribution.get("total_entities_mentioned", 0)
        section_rag["entity"] = "red" if _entity_count > 5 else ("amber" if _entity_count > 0 else "green")
        _timeline_count = contract_timeline.get("expiry_findings_count", 0)
        section_rag["timeline"] = "red" if _timeline_count > 10 else ("amber" if _timeline_count > 0 else "green")

        # --- Issue #156: Liability analysis ---
        liability_analysis = self._compute_liability_analysis(material_findings)
        # --- Issue #158: IP risk analysis ---
        ip_risk_analysis = self._compute_ip_risk_analysis(material_findings)

        # --- Issue #103: Cross-domain risk correlation ---
        entity_domains: dict[str, set[str]] = defaultdict(set)
        entity_sevs: dict[str, list[str]] = defaultdict(list)
        for f in material_findings:
            csn = f.get("_subject_safe_name", "")
            dom = self._agent_to_domain(f.get("agent", ""))
            if csn and dom:
                entity_domains[csn].add(dom)
                entity_sevs[csn].append(f.get("severity", SEVERITY_P3))
        cross_domain_risks: list[dict[str, Any]] = []
        for csn, domains in entity_domains.items():
            if len(domains) >= 2:
                sevs = entity_sevs[csn]
                score = sum(_SEVERITY_WEIGHTS.get(s, 1.0) for s in sevs)
                cross_domain_risks.append(
                    {
                        "entity": csn,
                        "domains": sorted(domains),
                        "domain_count": len(domains),
                        "finding_count": len(sevs),
                        "risk_score": round(score, 1),
                        "has_p0": SEVERITY_P0 in sevs,
                    }
                )
        cross_domain_risks.sort(key=lambda x: x["risk_score"], reverse=True)

        # --- Issue #117: Post-Close Integration Playbook ---
        integration_playbook = self._compute_integration_playbook(
            material_findings,
            topic_findings,
            total_contracted_arr,
            risk_waterfall,
        )

        # --- Issue #116: Valuation bridge ---
        valuation_bridge = self._compute_valuation_bridge(
            total_contracted_arr,
            risk_adjusted_arr,
            risk_waterfall,
        )

        # RAG indicators for new sections
        _liability_count = liability_analysis.get("total_liability_findings", 0)
        _uncapped = liability_analysis.get("uncapped_count", 0)
        section_rag["liability"] = "red" if _uncapped > 0 else ("amber" if _liability_count > 0 else "green")

        _ip_count = ip_risk_analysis.get("total_ip_findings", 0)
        _ip_gaps = ip_risk_analysis.get("ip_ownership_gaps", 0)
        section_rag["ip_risk"] = "red" if _ip_gaps > 3 else ("amber" if _ip_count > 0 else "green")

        section_rag["cross_domain"] = (
            "red" if any(r.get("has_p0") for r in cross_domain_risks) else ("amber" if cross_domain_risks else "green")
        )
        section_rag["valuation"] = (
            "red"
            if valuation_bridge.get("exposure_pct", 0) > 20
            else ("amber" if valuation_bridge.get("exposure_pct", 0) > 5 else "green")
        )

        # --- Issue #195: Deterministic verdict ---

        exposure_pct = valuation_bridge.get("exposure_pct", 0.0)
        cross_domain_critical = sum(1 for r in cross_domain_risks if r.get("has_p0"))
        verdict_result = compute_verdict(
            p0_count=severity_counts.get(SEVERITY_P0, 0),
            p1_count=severity_counts.get(SEVERITY_P1, 0),
            exposure_pct=float(exposure_pct),
            cross_domain_critical_count=cross_domain_critical,
            rubric=rubric,
            risk_score=deal_risk_score,
        )
        verdict_dict: dict[str, Any] = {
            "signal": verdict_result.signal,
            "rationale": verdict_result.rationale,
            "contributing_factors": verdict_result.contributing_factors,
        }

        exec_takeaways = generate_executive_takeaways(
            cross_domain_risks=cross_domain_risks,
            material_findings=material_findings,
            display_names=display_names,
            total_contracted_arr=total_contracted_arr,
            revenue_by_subject=revenue_by_subject,
        )

        # --- Issue #195: De-duplicated financial exposure summary ---
        financial_exposure = self._compute_financial_exposure_summary(risk_waterfall, revenue_by_subject, display_names)

        # --- Issue #197: Domain summaries for drill-down ---
        filtered_category_groups = {
            d: {
                cat: [f for f in findings if not _is_noise_finding(f) and not _is_data_quality_finding(f)]
                for cat, findings in cats.items()
                if any(not _is_noise_finding(f) and not _is_data_quality_finding(f) for f in findings)
            }
            for d, cats in category_groups.items()
        }
        domain_summaries_data = self._compute_domain_summaries(
            domain_severity, domain_risk_labels, filtered_category_groups, top_by_domain, display_names
        )

        # --- Issue #197: Dashboard top findings (by priority score) ---
        dashboard_findings_list = self._compute_dashboard_findings(material_findings, cross_domain_risks)

        # --- Issue #197: Layer-1 KPI strip (reuses already-resolved counts) ---
        dashboard_kpis_list = self._compute_dashboard_kpis(
            len(material_findings),
            material_by_severity,
            domain_summaries_data,
            total_risk_exposure,
            entity_count,
        )

        # --- Issue #200: Actionable recommendations (template-matched) ---

        matched_recs = generate_recommendations(material_findings, max_items=30)
        actionable_recs = [
            {
                "action": r.action,
                "owner": r.owner,
                "timeline": r.timeline,
                "effort": r.effort,
                "escalation": r.escalation,
                "finding_title": r.finding_title,
                "finding_severity": r.finding_severity,
                "domain": r.domain,
                "pattern_key": r.pattern_key,
            }
            for r in matched_recs
        ]

        return ReportComputedData(
            total_findings=total_findings,
            total_gaps=total_gaps,
            total_subjects=entity_count,
            subjects_analyzed=entity_count,
            findings_by_severity=severity_counts,
            findings_by_domain=dict(domain_findings_count),
            findings_by_category={k: v for k, v in findings_by_category.items()},
            category_groups={
                d: {
                    cat: [f for f in findings if not _is_noise_finding(f) and not _is_data_quality_finding(f)]
                    for cat, findings in cats.items()
                    if any(not _is_noise_finding(f) and not _is_data_quality_finding(f) for f in findings)
                }
                for d, cats in category_groups.items()
            },
            deal_risk_score=deal_risk_score,
            deal_risk_label=deal_risk_label,
            domain_risk_scores=domain_risk_scores,
            domain_risk_labels=domain_risk_labels,
            subject_risk_scores=subject_risk_scores,
            top_subjects_by_risk=top_subjects,
            domain_severity=domain_severity,
            concentration_hhi=concentration_hhi,
            gaps_by_priority=dict(gap_priority_counts),
            gaps_by_type=dict(gap_type_counts),
            total_cross_refs=total_xrefs,
            cross_ref_matches=xref_matches,
            cross_ref_mismatches=xref_mismatches,
            match_rate=match_rate,
            avg_governance_pct=avg_gov,
            governance_scores=governance_scores,
            unresolved_governance_count=unresolved,
            wolf_pack=wolf_pack,
            wolf_pack_p0=wolf_pack_p0,
            all_findings=all_findings,
            category_domain_matrix={k: dict(v) for k, v in category_domain_matrix.items()},
            severity_domain_matrix={k: dict(v) for k, v in severity_domain_matrix.items()},
            # Issue #113 fields
            coc_findings=topic_findings.get("coc", []),
            ip_findings=topic_findings.get("ip", []),
            termination_findings=topic_findings.get("termination", []),
            privacy_findings=topic_findings.get("privacy", []),
            employment_findings=topic_findings.get("employment", []),
            concentration_findings=topic_findings.get("concentration", []),
            pricing_findings=topic_findings.get("pricing", []),
            tech_debt_findings=topic_findings.get("tech_debt", []),
            security_findings=topic_findings.get("security", []),
            tfc_findings=topic_findings.get("tfc", []),
            tfc_subjects_affected=len({f.get("_subject_safe_name") for f in topic_findings.get("tfc", [])}),
            coc_subjects_affected=len({f.get("_subject_safe_name") for f in topic_findings.get("coc", [])}),
            consent_required_subjects=len(
                {
                    f.get("_subject_safe_name")
                    for f in topic_findings.get("coc", [])
                    if "consent" in str(f.get("title", "")).lower()
                    or "consent" in str(f.get("description", "")).lower()
                }
            ),
            tier1_subjects=tier1,
            tier2_subjects=tier2,
            tier3_subjects=tier3,
            extracted_amounts=extracted_amounts,
            total_arr_mentioned=total_arr,
            recommendations=recommendations,
            section_rag=section_rag,
            subject_p0_summary=subject_p0_summary,
            subject_p1_summary=subject_p1_summary,
            # Rendering overhaul fields
            material_findings=material_findings,
            noise_findings=noise_findings_list,
            material_count=len(material_findings),
            noise_count=len(noise_findings_list),
            data_quality_findings=data_quality_findings_list,
            data_quality_count=len(data_quality_findings_list),
            material_by_severity=material_by_severity,
            material_wolf_pack=material_wolf,
            material_wolf_pack_p0=material_wolf_p0,
            display_names=display_names,
            top_findings_by_domain=top_by_domain,
            material_gaps=material_gaps_list,
            noise_gaps=noise_gaps_list,
            executive_synthesis=executive_synthesis,
            # Issue #102: Revenue-at-Risk
            revenue_by_subject=revenue_by_subject,
            total_contracted_arr=total_contracted_arr,
            risk_adjusted_arr=risk_adjusted_arr,
            revenue_data_coverage=revenue_data_coverage,
            risk_waterfall=risk_waterfall,
            concentration_treemap=concentration_treemap,
            # Issue #143: Confidence Calibration
            confidence_distribution=conf_dist,
            low_confidence_count=low_conf_count,
            # Issue #115: SaaS Health Metrics
            saas_metrics=saas_metrics,
            # Wave 1 analyses
            provenance_stats=provenance_stats,
            discount_analysis=discount_analysis,
            renewal_analysis=renewal_analysis,
            compliance_analysis=compliance_analysis,
            entity_distribution=entity_distribution,
            contract_timeline=contract_timeline,
            # Wave 2 analyses
            liability_analysis=liability_analysis,
            ip_risk_analysis=ip_risk_analysis,
            cross_domain_risks=cross_domain_risks,
            valuation_bridge=valuation_bridge,
            # Issue #117: Integration Playbook
            integration_playbook=integration_playbook,
            # Wave 3 analyses
            clause_analysis=self._compute_clause_analysis(material_findings),
            key_employee_analysis=self._compute_key_employee_analysis(all_findings),
            tech_stack_analysis=self._compute_tech_stack_analysis(all_findings),
            product_adoption=self._compute_product_adoption(all_findings, merged_data),
            language_distribution=self._compute_language_distribution(all_findings),
            # Issue #195: Deterministic Verdict
            verdict=verdict_dict,
            executive_takeaways=exec_takeaways,
            financial_exposure_summary=financial_exposure,
            # Issue #197: Domain Summaries
            domain_summaries=domain_summaries_data,
            dashboard_findings=dashboard_findings_list,
            dashboard_kpis=dashboard_kpis_list,
            # Issue #200: Actionable Recommendations
            actionable_recommendations=actionable_recs,
        )

    # --- Issue #113: Helper methods for business-oriented analysis ---

    @staticmethod
    def _classify_by_topic(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]]:
        """Classify findings into business topic buckets using title/description keywords."""
        topics: dict[str, list[str]] = {
            "coc": [
                "change of control",
                "assignment consent",
                "consent required",
                "consent to assign",
                "assignment restrict",
                "novation",
                "successor",
                "transfer of control",
                "coc ",
            ],
            "tfc": [
                "termination for convenience",
                "terminate without cause",
                "terminate at will",
                "tfc ",
                "convenience termination",
                "non-committed",
                "at-risk arr",
            ],
            "ip": ["intellectual property", "ip ", "patent", "copyright", "trade secret", "trademark", "open source"],
            "termination": ["terminat", "expir", "renewal", "auto-renew", "notice period", "cancellat"],
            "privacy": ["privacy", "gdpr", "ccpa", "dpa", "data protection", "personal data", "breach"],
            "employment": ["employ", "key person", "key employee", "retention", "severance", "compensation"],
            "concentration": ["concentrat", "single customer", "top customer", "dependency", "whale"],
            "pricing": ["discount", "pricing", "rate card", "price", "below market"],
            "tech_debt": ["technical debt", "legacy", "deprecated", "end of life", "migration"],
            "security": ["security", "vulnerab", "penetrat", "access control", "encrypt", "soc2", "iso 27001"],
        }
        result: dict[str, list[dict[str, Any]]] = {k: [] for k in topics}
        for f in all_findings:
            title = str(f.get("title", "")).lower()
            desc = str(f.get("description", "")).lower()
            combined = f"{title} {desc}"
            for topic, keywords in topics.items():
                if _topic_matches(combined, keywords):
                    result[topic].append(f)
                    break  # Each finding classified to first matching topic
        return result

    @staticmethod
    def _extract_financials(
        all_findings: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], float]:
        """Extract dollar amounts from finding descriptions (best-effort D3)."""
        extracted: list[dict[str, Any]] = []
        total = 0.0
        for f in all_findings:
            text = f"{f.get('title', '')} {f.get('description', '')}"
            amounts = _extract_dollar_amounts(text)
            for amt in amounts:
                extracted.append(
                    {
                        "subject": f.get("_subject", ""),
                        "subject_safe_name": f.get("_subject_safe_name", ""),
                        "amount": amt,
                        "source_finding": f.get("title", ""),
                        "severity": f.get("severity", SEVERITY_P3),
                    }
                )
                total += amt
        return extracted, total

    # --- Issue #102: Revenue-at-Risk helpers ---

    _REVENUE_KEYWORDS: frozenset[str] = frozenset(
        {
            "arr",
            "acv",
            "contract_value",
            "annual_value",
            "revenue",
            "mrr",
            "annual_recurring",
            "total_contract",
            "committed_value",
        }
    )

    @staticmethod
    def _extract_revenue_from_cross_refs(
        merged_data: dict[str, Any],
    ) -> dict[str, float]:
        """Extract per-subject revenue from cross-reference data points.

        Looks for data_point fields containing revenue keywords.
        Prefers reference_value (authoritative) over contract_value.
        Returns ``{subject_safe_name: best_revenue_estimate}``.
        """
        revenue: dict[str, float] = {}
        for csn, data in merged_data.items():
            if not isinstance(data, dict):
                continue
            best = 0.0
            for xr in data.get("cross_references", []):
                if not isinstance(xr, dict):
                    continue
                dp = str(xr.get("data_point", "")).lower().replace(" ", "_")
                if not any(kw in dp for kw in ReportDataComputer._REVENUE_KEYWORDS):
                    continue
                # Prefer reference_value (source of truth) then contract_value
                for field in ("reference_value", "contract_value"):
                    raw = str(xr.get(field, ""))
                    amounts = _extract_dollar_amounts(raw)
                    if amounts:
                        candidate = max(amounts)
                        if candidate > best:
                            best = candidate
                        break  # found a value from this field, stop
            if best > 0:
                revenue[csn] = best
        return revenue

    @staticmethod
    def _compute_risk_waterfall(
        revenue_by_subject: dict[str, float],
        topic_findings: dict[str, list[dict[str, Any]]],
    ) -> dict[str, dict[str, Any]]:
        """Compute revenue-at-risk waterfall by risk category.

        Each category maps affected subjects (via findings) to their revenue.
        Returns ``{category: {"amount": float, "contracts": int, "subjects": [str]}}``.
        """
        waterfall: dict[str, dict[str, Any]] = {}

        category_map: dict[str, str] = {
            "coc": "change_of_control",
            "tfc": "termination_for_convenience",
            "concentration": "customer_concentration",
            "pricing": "pricing_risk",
        }

        for topic_key, waterfall_key in category_map.items():
            findings = topic_findings.get(topic_key, [])
            affected_csns: set[str] = set()
            for f in findings:
                csn = f.get("_subject_safe_name", "")
                if csn:
                    affected_csns.add(csn)

            amount = sum(revenue_by_subject.get(csn, 0.0) for csn in affected_csns)
            if amount > 0 or affected_csns:
                waterfall[waterfall_key] = {
                    "amount": amount,
                    "contracts": len(affected_csns),
                    "subjects": sorted(affected_csns),
                }

        return waterfall

    @staticmethod
    def _build_concentration_treemap(
        revenue_by_subject: dict[str, float],
        subject_risk_raw: dict[str, dict[str, int]],
        display_names: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Build treemap data sorted by revenue descending.

        Each entry: ``{subject_safe_name, display_name, revenue, pct, risk_level}``.
        """
        total = sum(revenue_by_subject.values())
        if total <= 0:
            return []

        treemap: list[dict[str, Any]] = []
        for csn, rev in revenue_by_subject.items():
            sev = subject_risk_raw.get(csn, {})
            if sev.get(SEVERITY_P0, 0) > 0:
                risk = "critical"
            elif sev.get(SEVERITY_P1, 0) > 0:
                risk = "high"
            elif sev.get(SEVERITY_P2, 0) > 0:
                risk = "medium"
            else:
                risk = "low"
            treemap.append(
                {
                    "subject_safe_name": csn,
                    "display_name": display_names.get(csn, csn),
                    "revenue": rev,
                    "pct": round(rev / total * 100, 1),
                    "risk_level": risk,
                }
            )

        treemap.sort(key=lambda x: -x["revenue"])
        return treemap

    @staticmethod
    def _compute_saas_metrics(
        revenue_by_subject: dict[str, float],
        merged_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Compute SaaS health metrics from revenue and subject data.

        Returns a dict with: total_subjects, subjects_with_revenue,
        avg_contract_value, top_customer_pct, tier_distribution,
        nrr_estimate, grr_estimate, expansion_signals, contraction_signals, benchmarks.
        """
        total_subjects = len(merged_data)
        subjects_with_revenue = len(revenue_by_subject)
        total_arr = sum(revenue_by_subject.values())

        avg_cv = total_arr / subjects_with_revenue if subjects_with_revenue > 0 else 0.0

        # Top customer concentration
        sorted_rev = sorted(revenue_by_subject.values(), reverse=True)
        top_pct = (sorted_rev[0] / total_arr * 100) if sorted_rev and total_arr > 0 else 0.0

        # Tier distribution: Enterprise (>$100K), Mid-Market ($25K-$100K), SMB (<$25K)
        tiers: dict[str, int] = {"Enterprise": 0, "Mid-Market": 0, "SMB": 0}
        for rev in revenue_by_subject.values():
            if rev >= 100_000:
                tiers["Enterprise"] += 1
            elif rev >= 25_000:
                tiers["Mid-Market"] += 1
            else:
                tiers["SMB"] += 1

        # --- Issue #115: NRR/GRR estimation from expansion/contraction signals ---
        expansion_keywords = ["upsell", "expansion", "cross-sell", "upgrade"]
        contraction_keywords = [
            "downsell",
            "downgrade",
            "contraction",
            "churn",
            "cancellation",
        ]
        expansion_count = 0
        contraction_count = 0
        for _csn, data in merged_data.items():
            if not isinstance(data, dict):
                continue
            for f in data.get("findings", []):
                if not isinstance(f, dict):
                    continue
                combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
                if any(kw in combined for kw in expansion_keywords):
                    expansion_count += 1
                if any(kw in combined for kw in contraction_keywords):
                    contraction_count += 1

        # Heuristic NRR: 100 + (expansion - contraction) * 5, capped 70-150
        nrr_raw = 100.0 + (expansion_count - contraction_count) * 5.0
        nrr_estimate = max(70.0, min(150.0, nrr_raw))

        # Heuristic GRR: 100 - contraction_count/total_subjects * 20, capped 50-100
        grr_raw = 100.0 - contraction_count / total_subjects * 20.0 if total_subjects > 0 else 100.0
        grr_estimate = max(50.0, min(100.0, grr_raw))

        # --- Issue #115: Logo retention (heuristic) ---
        # Estimate from churn signals: each churn signal represents ~1 lost logo
        churn_rate = contraction_count / total_subjects if total_subjects > 0 else 0.0
        logo_retention_pct = max(50.0, min(100.0, round((1.0 - churn_rate) * 100, 1)))

        # --- Issue #115: CLV estimate ---
        # CLV = ACV / (1 - GRR/100), capped to avoid infinity when GRR~100
        annual_churn_rate = 1.0 - grr_estimate / 100.0
        clv_estimate = round(avg_cv / max(annual_churn_rate, 0.05), 0) if avg_cv > 0 else 0.0

        # --- Issue #115: Rule of 40 ---
        # Rule of 40 = Revenue Growth % + EBITDA Margin %
        # Heuristic: growth = NRR - 100 (expansion-driven), margin unknown → assume 0
        # This gives a conservative lower-bound score
        implied_growth_pct = nrr_estimate - 100.0
        rule_of_40_score = round(implied_growth_pct, 1)  # margin assumed 0 (unknown)

        benchmarks: dict[str, dict[str, float]] = {
            "top_quartile": {"nrr": 130.0, "grr": 95.0},
            "median": {"nrr": 110.0, "grr": 85.0},
            "concerning": {"nrr": 90.0, "grr": 70.0},
        }

        return {
            "total_subjects": total_subjects,
            "subjects_with_revenue": subjects_with_revenue,
            "avg_contract_value": avg_cv,
            "top_customer_pct": round(top_pct, 1),
            "tier_distribution": tiers,
            "nrr_estimate": round(nrr_estimate, 1),
            "grr_estimate": round(grr_estimate, 1),
            "expansion_signals": expansion_count,
            "contraction_signals": contraction_count,
            "logo_retention_pct": logo_retention_pct,
            "clv_estimate": clv_estimate,
            "rule_of_40_score": rule_of_40_score,
            "benchmarks": benchmarks,
        }

    @staticmethod
    def _compute_health_tiers(
        subject_risk_raw: dict[str, dict[str, int]],
        merged_data: dict[str, Any],
    ) -> tuple[list[str], list[str], list[str]]:
        """Classify subjects into Tier 1/2/3 health tiers."""
        tier1: list[str] = []
        tier2: list[str] = []
        tier3: list[str] = []
        for csn, sev_dict in subject_risk_raw.items():
            display = _clean_display_name(csn)
            if sev_dict.get(SEVERITY_P0, 0) > 0:
                tier1.append(display)
            elif sev_dict.get(SEVERITY_P1, 0) > 0:
                tier2.append(display)
            else:
                tier3.append(display)
        return sorted(tier1), sorted(tier2), sorted(tier3)

    @staticmethod
    def _build_subject_severity_tables(
        merged_data: dict[str, Any],
        subject_risk_raw: dict[str, dict[str, int]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Build subject-level P0/P1 summary tables for executive view."""
        p0_rows: list[dict[str, Any]] = []
        p1_rows: list[dict[str, Any]] = []
        for csn, sev_dict in subject_risk_raw.items():
            data = merged_data.get(csn, {})
            if not isinstance(data, dict):
                continue
            display = data.get("subject", csn)
            findings = data.get("findings", [])
            if not isinstance(findings, list):
                findings = []
            p0_count = sev_dict.get(SEVERITY_P0, 0)
            p1_count = sev_dict.get(SEVERITY_P1, 0)
            total = sum(sev_dict.values())
            # Collect first P0/P1 finding title as representative issue.
            # Apply recalibration so titles match the recalibrated counts in
            # subject_risk_raw (which was built from recalibrated findings).
            first_p0 = ""
            first_p1 = ""
            for f in findings:
                if not isinstance(f, dict):
                    continue
                rf = ReportDataComputer._recalibrate_severity(f)
                if rf.get("severity") == SEVERITY_P0 and not first_p0:
                    first_p0 = str(rf.get("title", ""))
                if rf.get("severity") == SEVERITY_P1 and not first_p1:
                    first_p1 = str(rf.get("title", ""))
            if p0_count > 0:
                p0_rows.append(
                    {
                        "subject": display,
                        "subject_safe_name": csn,
                        "p0_count": p0_count,
                        "total_findings": total,
                        "primary_issue": first_p0,
                    }
                )
            if p1_count > 0:
                p1_rows.append(
                    {
                        "subject": display,
                        "subject_safe_name": csn,
                        "p1_count": p1_count,
                        "total_findings": total,
                        "primary_issue": first_p1,
                    }
                )
        p0_rows.sort(key=lambda r: r["p0_count"], reverse=True)
        p1_rows.sort(key=lambda r: r["p1_count"], reverse=True)
        return p0_rows, p1_rows

    @staticmethod
    def _generate_recommendations(
        severity_counts: dict[str, int],
        topic_findings: dict[str, list[dict[str, Any]]],
        total_gaps: int,
        total_findings: int,
        governance_scores: dict[str, float],
        concentration_hhi: float,
        total_subjects: int,
    ) -> list[dict[str, str]]:
        """Generate prioritized recommendations from data patterns."""
        recs: list[dict[str, str]] = []

        p0_count = severity_counts.get(SEVERITY_P0, 0)
        coc_count = len(topic_findings.get("coc", []))
        privacy_count = len(topic_findings.get("privacy", []))
        security_count = len(topic_findings.get("security", []))
        low_gov = [c for c, v in governance_scores.items() if v < 70]

        if p0_count > 0:
            recs.append(
                {
                    "timeline": "Immediate",
                    "priority": "Critical",
                    "title": f"Resolve {p0_count} P0 Critical Findings Before Closing",
                    "description": (
                        f"{p0_count} critical findings require immediate resolution. "
                        "These represent potential deal-breakers that must be addressed "
                        "or mitigated with appropriate deal structure protections."
                    ),
                }
            )

        if coc_count > 0:
            coc_findings_list = topic_findings.get("coc", [])
            coc_subjects = len({f.get("_subject_safe_name") for f in coc_findings_list})
            consent_count = sum(
                1
                for f in coc_findings_list
                if "consent" in str(f.get("title", "")).lower() or "consent" in str(f.get("description", "")).lower()
            )
            notification_count = sum(
                1
                for f in coc_findings_list
                if "notification" in str(f.get("title", "")).lower()
                or "notify" in str(f.get("description", "")).lower()
            )
            desc_parts = [f"{coc_count} change-of-control findings across {coc_subjects} entities."]
            if consent_count > 0:
                desc_parts.append(
                    f"{consent_count} require consent — initiate outreach to key customers. "
                    "Consider escrow holdback for consent-dependent revenue."
                )
            if notification_count > 0:
                desc_parts.append(f"{notification_count} are notification-only (routine administrative step).")
            if consent_count == 0 and notification_count == 0:
                desc_parts.append("Assess consent requirements and initiate outreach to key customers.")
            recs.append(
                {
                    "timeline": "Pre-Close",
                    "priority": "High",
                    "title": f"Obtain Assignment Consent from {coc_subjects} Entities",
                    "description": " ".join(desc_parts),
                }
            )

        # TfC recommendation — valuation concern, not deal-blocker
        tfc_count = len(topic_findings.get("tfc", []))
        if tfc_count > 0:
            tfc_subjects = len({f.get("_subject_safe_name") for f in topic_findings.get("tfc", [])})
            recs.append(
                {
                    "timeline": "Valuation",
                    "priority": "Medium",
                    "title": f"Model TfC Revenue Exposure for {tfc_subjects} Entities",
                    "description": (
                        "Revenue from TfC contracts is non-committed. Model as at-risk ARR in valuation analysis."
                    ),
                }
            )

        if concentration_hhi > 2500:
            recs.append(
                {
                    "timeline": "Pre-Close",
                    "priority": "High",
                    "title": "Negotiate Customer Concentration Protection",
                    "description": (
                        f"HHI concentration index of {concentration_hhi:.0f} indicates high customer concentration. "
                        "Consider earn-out tied to customer retention (10-30% of consideration) "
                        "or escrow holdback for 12-24 months."
                    ),
                }
            )

        if privacy_count > 0:
            recs.append(
                {
                    "timeline": "Pre-Close",
                    "priority": "Medium",
                    "title": f"Remediate {privacy_count} Data Privacy & Security Gaps",
                    "description": (
                        f"{privacy_count} data privacy findings identified. "
                        "Assess GDPR/CCPA compliance status and DPA coverage. "
                        "Typical remediation cost: $200K-$2M depending on gap severity."
                    ),
                }
            )

        if security_count > 0:
            recs.append(
                {
                    "timeline": "Pre-Close",
                    "priority": "Medium",
                    "title": f"Address {security_count} Security Findings",
                    "description": (
                        f"{security_count} security-related findings. "
                        "Evaluate penetration test results, SOC2 compliance status, "
                        "and encryption standards. Include remediation timeline in closing conditions."
                    ),
                }
            )

        if low_gov:
            recs.append(
                {
                    "timeline": "Post-Close",
                    "priority": "Medium",
                    "title": f"Improve Governance for {len(low_gov)} Low-Resolution Entities",
                    "description": (
                        f"{len(low_gov)} entities have governance resolution below 70%. "
                        "Post-close priority: complete governance resolution and "
                        "standardize contract terms across the portfolio."
                    ),
                }
            )

        if total_gaps > 0:
            recs.append(
                {
                    "timeline": "Pre-Close",
                    "priority": "Medium",
                    "title": f"Close {total_gaps} Documentation Gaps",
                    "description": (
                        f"{total_gaps} documentation gaps identified. "
                        "Request missing documents from the target company. "
                        "Prioritize gaps affecting P0/P1 findings."
                    ),
                }
            )

        # Positive finding
        clean_subjects = total_subjects - len(
            {
                f.get("_subject_safe_name")
                for findings in topic_findings.values()
                for f in findings
                if f.get("severity") in (SEVERITY_P0, SEVERITY_P1)
            }
        )
        if clean_subjects > 0:
            recs.append(
                {
                    "timeline": "Positive",
                    "priority": "Good",
                    "title": f"{clean_subjects} Entities Have No Critical/High Findings",
                    "description": (
                        f"{clean_subjects} of {total_subjects} entities analyzed "
                        "have no P0 or P1 findings, indicating a healthy base "
                        "of low-risk contracts."
                    ),
                }
            )

        return recs

    @staticmethod
    def _compute_section_rag(
        severity_counts: dict[str, int],
        domain_risk_labels: dict[str, str],
        match_rate: float,
        avg_gov: float,
        total_gaps: int,
        topic_findings: dict[str, list[dict[str, Any]]],
    ) -> dict[str, str]:
        """Compute Red/Amber/Green status for each report section."""
        rag: dict[str, str] = {}

        # Executive summary — softened thresholds (Issue #113)
        p0_count = severity_counts.get(SEVERITY_P0, 0)
        if p0_count >= 3:
            rag["executive"] = "red"
        elif p0_count > 0 or severity_counts.get(SEVERITY_P1, 0) >= 3:
            rag["executive"] = "amber"
        else:
            rag["executive"] = "green"

        # Domain sections
        for domain, label in domain_risk_labels.items():
            if label in ("Critical",):
                rag[f"domain-{domain}"] = "red"
            elif label in ("High", "Medium"):
                rag[f"domain-{domain}"] = "amber"
            else:
                rag[f"domain-{domain}"] = "green"

        # Cross-reference
        if match_rate < 0.7:
            rag["xref"] = "red"
        elif match_rate < 0.9:
            rag["xref"] = "amber"
        else:
            rag["xref"] = "green"

        # Governance
        if avg_gov < 70:
            rag["governance"] = "red"
        elif avg_gov < 90:
            rag["governance"] = "amber"
        else:
            rag["governance"] = "green"

        # Gaps
        if total_gaps > 20:
            rag["gaps"] = "red"
        elif total_gaps > 5:
            rag["gaps"] = "amber"
        else:
            rag["gaps"] = "green"

        # CoC — severity-aware: any P0 CoC finding is red
        coc = topic_findings.get("coc", [])
        coc_has_p0 = any(f.get("severity") == SEVERITY_P0 for f in coc)
        if coc_has_p0 or len(coc) > 10:
            rag["coc"] = "red"
        elif len(coc) > 0:
            rag["coc"] = "amber"
        else:
            rag["coc"] = "green"

        # Privacy — severity-aware: any P0 privacy finding is red
        privacy = topic_findings.get("privacy", [])
        privacy_has_p0 = any(f.get("severity") == SEVERITY_P0 for f in privacy)
        if privacy_has_p0 or len(privacy) > 5:
            rag["privacy"] = "red"
        elif len(privacy) > 0:
            rag["privacy"] = "amber"
        else:
            rag["privacy"] = "green"

        # TfC — valuation concern: amber if present, never red
        tfc = topic_findings.get("tfc", [])
        rag["tfc"] = "amber" if tfc else "green"

        return rag

    # --- Issue #145: Provenance statistics ---

    def _compute_provenance_stats(
        self,
        all_findings: list[dict[str, Any]],
        recalibrated_count: int,
    ) -> dict[str, Any]:
        """Compute finding provenance statistics for audit trail."""
        total = len(all_findings)
        if total == 0:
            return {
                "total_findings": 0,
                "high_confidence_pct": 0.0,
                "agent_contribution": {},
                "recalibrated_count": 0,
                "domains_covered": [],
            }
        agent_counts: dict[str, int] = defaultdict(int)
        high_conf = 0
        domains: set[str] = set()
        for f in all_findings:
            agent = str(f.get("agent", "unknown")).lower()
            agent_counts[agent] += 1
            domain = self._agent_to_domain(agent)
            domains.add(domain)
            if str(f.get("confidence", "medium")).lower() == "high":
                high_conf += 1
        return {
            "total_findings": total,
            "high_confidence_pct": round(high_conf / total * 100, 1) if total else 0.0,
            "agent_contribution": dict(agent_counts),
            "recalibrated_count": recalibrated_count,
            "domains_covered": sorted(domains),
        }

    # --- Issue #135: Discount & Pricing Analysis ---

    _DISCOUNT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)%\s*(?:discount|off|reduction|below)", re.IGNORECASE)

    @staticmethod
    def _compute_discount_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Extract discount and pricing analysis from findings."""
        pricing_findings: list[dict[str, Any]] = []
        subjects_with_discounts: set[str] = set()
        distribution: dict[str, int] = {"0-10%": 0, "10-25%": 0, "25-50%": 0, ">50%": 0}
        all_discount_pcts: list[float] = []
        entity_discounts: dict[str, float] = {}  # csn -> max discount pct

        pricing_keywords = [
            "discount",
            "pricing",
            "rate card",
            "price",
            "below market",
            "list price",
            "rebate",
            "markdown",
            "promotional",
            "volume discount",
        ]
        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            if any(kw in combined for kw in pricing_keywords):
                pricing_findings.append(f)
                # Try to extract discount percentage
                matches = ReportDataComputer._DISCOUNT_RE.findall(combined)
                for m in matches:
                    try:
                        pct = float(m)
                    except (ValueError, TypeError):
                        continue
                    all_discount_pcts.append(pct)
                    csn = f.get("_subject_safe_name", "")
                    if csn:
                        subjects_with_discounts.add(csn)
                        if pct > entity_discounts.get(csn, 0.0):
                            entity_discounts[csn] = pct
                    if pct <= 10:
                        distribution["0-10%"] += 1
                    elif pct <= 25:
                        distribution["10-25%"] += 1
                    elif pct <= 50:
                        distribution["25-50%"] += 1
                    else:
                        distribution[">50%"] += 1

        avg_discount = sum(all_discount_pcts) / len(all_discount_pcts) if all_discount_pcts else 0.0
        max_discount = max(all_discount_pcts) if all_discount_pcts else 0.0

        # Top 5 entities by discount %
        _disc_list: list[dict[str, Any]] = [
            {"entity": csn, "discount_pct": pct} for csn, pct in entity_discounts.items()
        ]
        _disc_list.sort(key=lambda x: entity_discounts.get(str(x.get("entity", "")), 0.0), reverse=True)
        top_discounted: list[dict[str, Any]] = _disc_list[:5]

        return {
            "subjects_with_discounts": len(subjects_with_discounts),
            "total_pricing_findings": len(pricing_findings),
            "distribution": distribution,
            "findings": pricing_findings[:20],
            "avg_discount_pct": round(avg_discount, 1),
            "max_discount_pct": round(max_discount, 1),
            "top_discounted": top_discounted,
        }

    # --- Issue #136: Renewal & Contract Expiry Analysis ---

    @staticmethod
    def _compute_renewal_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Analyze renewal patterns and contract expiry timing."""
        renewal_findings: list[dict[str, Any]] = []
        auto_count = 0
        manual_count = 0
        escalation_count = 0
        evergreen_count = 0
        expiry_distribution: dict[str, int] = {"0-6mo": 0, "6-12mo": 0, "12-24mo": 0, ">24mo": 0}

        renewal_keywords = [
            "renewal",
            "renew",
            "auto-renew",
            "auto_renew",
            "evergreen",
            "expir",
            "term end",
            "contract end",
            "notice period",
        ]
        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            if any(kw in combined for kw in renewal_keywords):
                renewal_findings.append(f)
                if "auto" in combined and "renew" in combined:
                    auto_count += 1
                elif "manual" in combined and "renew" in combined:
                    manual_count += 1
                if "escalat" in combined or "price increase" in combined or " cap " in combined or "capped" in combined:
                    escalation_count += 1
                if "evergreen" in combined:
                    evergreen_count += 1
                # Parse months-to-expiry from finding text
                month_match = re.search(r"(\d+)\s*months?", combined)
                if month_match:
                    months = int(month_match.group(1))
                    if months <= 6:
                        expiry_distribution["0-6mo"] += 1
                    elif months <= 12:
                        expiry_distribution["6-12mo"] += 1
                    elif months <= 24:
                        expiry_distribution["12-24mo"] += 1
                    else:
                        expiry_distribution[">24mo"] += 1

        return {
            "total_renewal_findings": len(renewal_findings),
            "auto_renew_count": auto_count,
            "manual_renew_count": manual_count,
            "escalation_cap_count": escalation_count,
            "evergreen_count": evergreen_count,
            "expiry_distribution": expiry_distribution,
            "findings": renewal_findings[:20],
        }

    # --- Issue #121: Regulatory & Compliance Risk Assessment ---

    @staticmethod
    def _compute_compliance_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute regulatory and compliance risk metrics."""
        dpa_keywords = ["dpa", "data processing", "data protection agreement"]
        jurisdiction_keywords = [
            "governing law",
            "jurisdiction",
            "governed by",
            "choice of law",
            "applicable law",
        ]
        regulatory_keywords = [
            "regulatory",
            "compliance",
            "gdpr",
            "ccpa",
            "hipaa",
            "sox",
            "pci",
            "fedramp",
            "sanctions",
            "export control",
            "antitrust",
            "fcpa",
            "ofac",
            "itar",
            "aml",
            "kyc",
        ]

        dpa_findings: list[dict[str, Any]] = []
        jurisdiction_findings: list[dict[str, Any]] = []
        regulatory_findings: list[dict[str, Any]] = []
        all_compliance: list[dict[str, Any]] = []

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            cat = str(f.get("category", "")).lower()
            matched = False
            if any(kw in combined for kw in dpa_keywords) or cat in ("dpa",):
                dpa_findings.append(f)
                matched = True
            if any(kw in combined for kw in jurisdiction_keywords) or cat in ("governing_law",):
                jurisdiction_findings.append(f)
                matched = True
            if any(kw in combined for kw in regulatory_keywords) or cat in ("regulatory",):
                regulatory_findings.append(f)
                matched = True
            if matched:
                all_compliance.append(f)

        # DPA coverage: unique entities with DPA findings vs total entities in findings
        dpa_entities: set[str] = set()
        total_entities: set[str] = set()
        for f in dpa_findings:
            csn = f.get("_subject_safe_name", "")
            if csn:
                dpa_entities.add(csn)
        for f in all_findings:
            csn = f.get("_subject_safe_name", "")
            if csn:
                total_entities.add(csn)
        dpa_coverage_pct = len(dpa_entities) / len(total_entities) * 100.0 if total_entities else 0.0

        # Extract jurisdiction names from jurisdiction findings
        _us_states = [
            "alabama",
            "alaska",
            "arizona",
            "arkansas",
            "california",
            "colorado",
            "connecticut",
            "delaware",
            "florida",
            "georgia",
            "hawaii",
            "idaho",
            "illinois",
            "indiana",
            "iowa",
            "kansas",
            "kentucky",
            "louisiana",
            "maine",
            "maryland",
            "massachusetts",
            "michigan",
            "minnesota",
            "mississippi",
            "missouri",
            "montana",
            "nebraska",
            "nevada",
            "new hampshire",
            "new jersey",
            "new mexico",
            "new york",
            "north carolina",
            "north dakota",
            "ohio",
            "oklahoma",
            "oregon",
            "pennsylvania",
            "rhode island",
            "south carolina",
            "south dakota",
            "tennessee",
            "texas",
            "utah",
            "vermont",
            "virginia",
            "washington",
            "west virginia",
            "wisconsin",
            "wyoming",
        ]
        _countries = [
            "united states",
            "united kingdom",
            "canada",
            "australia",
            "germany",
            "france",
            "japan",
            "singapore",
            "ireland",
            "netherlands",
            "switzerland",
            "sweden",
            "india",
            "brazil",
            "china",
            "israel",
            "south korea",
            "spain",
            "italy",
            "mexico",
        ]
        jurisdiction_re = re.compile(
            r"\b(" + "|".join(re.escape(j) for j in _us_states + _countries) + r")\b",
            re.IGNORECASE,
        )
        jurisdiction_counts: dict[str, int] = defaultdict(int)
        for f in jurisdiction_findings:
            combined_text = f"{f.get('title', '')} {f.get('description', '')}"
            for jm in jurisdiction_re.finditer(combined_text):
                jurisdiction_counts[jm.group(0).title()] += 1
        _jur_list: list[dict[str, Any]] = [{"jurisdiction": j, "count": c} for j, c in jurisdiction_counts.items()]
        _jur_list.sort(key=lambda x: jurisdiction_counts.get(str(x["jurisdiction"]), 0), reverse=True)
        top_jurisdictions: list[dict[str, Any]] = _jur_list[:5]

        # --- Compliance risk score (0-100, severity-weighted) ---
        score_weights = SEVERITY_RISK_SCORE_WEIGHTS
        raw_score = sum(score_weights.get(str(f.get("severity", SEVERITY_P3)), 3) for f in all_compliance)
        compliance_risk_score = min(100, raw_score)
        if compliance_risk_score >= 60:
            compliance_risk_label = "critical"
        elif compliance_risk_score >= 30:
            compliance_risk_label = "high"
        elif compliance_risk_score >= 10:
            compliance_risk_label = "medium"
        else:
            compliance_risk_label = "low"

        # --- Filing checklist (based on detected regulatory frameworks) ---
        _framework_map: dict[str, str] = {
            "gdpr": "GDPR: Data Protection Impact Assessment (DPIA)",
            "ccpa": "CCPA: Consumer privacy notice & opt-out mechanisms",
            "hipaa": "HIPAA: Business Associate Agreement (BAA) audit",
            "sox": "SOX: Internal controls over financial reporting",
            "pci": "PCI-DSS: Cardholder data environment scope review",
            "fedramp": "FedRAMP: Authorization package & continuous monitoring",
            "fcpa": "FCPA: Anti-bribery compliance program review",
            "ofac": "OFAC: Sanctions screening for all counterparties",
            "itar": "ITAR: Export control classification & license review",
            "aml": "AML/KYC: Customer due diligence procedures",
        }
        detected_frameworks: set[str] = set()
        for f in all_compliance:
            combined_check = f"{f.get('title', '')} {f.get('description', '')}".lower()
            for fw_key in _framework_map:
                if fw_key in combined_check:
                    detected_frameworks.add(fw_key)
        filing_checklist: list[str] = [_framework_map[fw] for fw in sorted(detected_frameworks) if fw in _framework_map]

        return {
            "dpa_findings_count": len(dpa_findings),
            "jurisdiction_findings_count": len(jurisdiction_findings),
            "regulatory_findings_count": len(regulatory_findings),
            "total_compliance_findings": len(all_compliance),
            "findings": all_compliance[:20],
            "dpa_coverage_pct": round(dpa_coverage_pct, 1),
            "top_jurisdictions": top_jurisdictions,
            "compliance_risk_score": compliance_risk_score,
            "compliance_risk_label": compliance_risk_label,
            "filing_checklist": filing_checklist,
        }

    # --- Issue #137: Legal Entity Distribution ---

    @staticmethod
    def _compute_entity_distribution(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Analyze legal entity distribution from findings."""
        entity_keywords = [
            "legal entity",
            "signing entity",
            "contracting entity",
            "subsidiary",
            "affiliate",
            "parent company",
            "holding company",
            "legacy entity",
            "entity migration",
            "entity consolidation",
            "corporate structure",
            "legal name",
        ]
        entity_findings: list[dict[str, Any]] = []
        entities_mentioned: set[str] = set()

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            cat = str(f.get("category", "")).lower()
            if (
                any(kw in combined for kw in entity_keywords)
                or "governance" in cat
                or "entity" in cat
                or "corporate_struct" in cat
            ):
                entity_findings.append(f)
                csn = f.get("_subject_safe_name", "")
                if csn:
                    entities_mentioned.add(csn)

        # Extract entity names from finding subject names
        entity_names: list[str] = sorted(entities_mentioned)

        # Migration risk scoring
        entity_count = len(entities_mentioned)
        if entity_count >= 6:
            migration_risk_score = "critical"
        elif entity_count >= 4:
            migration_risk_score = "high"
        elif entity_count >= 2:
            migration_risk_score = "medium"
        else:
            migration_risk_score = "low"

        return {
            "total_entities_mentioned": len(entities_mentioned),
            "entity_findings_count": len(entity_findings),
            "findings": entity_findings[:20],
            "entity_names": entity_names,
            "migration_risk_score": migration_risk_score,
        }

    # --- Issue #147: Contract Date Timeline ---

    _DATE_RE = re.compile(
        r"\b(\d{4}[-/]\d{1,2}[-/]\d{1,2})\b"
        r"|\b(\d{1,2}[-/]\d{1,2}[-/]\d{4})\b"
        r"|\b(?:january|february|march|april|may|june|july|august|september|"
        r"october|november|december)\s+\d{1,2},?\s+\d{4}\b"
        r"|\b\d{1,2}\s+(?:january|february|march|april|may|june|july|august|september|"
        r"october|november|december)\s+\d{4}\b"
        r"|\b(?:january|february|march|april|may|june|july|august|september|"
        r"october|november|december)\s+\d{4}\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _compute_contract_timeline(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Extract contract date mentions for timeline visualization."""
        timeline_keywords = [
            "expir",
            "expire",
            "renewal",
            "term end",
            "contract end",
            "effective date",
            "start date",
            "end date",
            "notice period",
            "termination date",
        ]
        timeline_findings: list[dict[str, Any]] = []
        date_count = 0

        # For cliff risk: track quarter strings per finding
        quarter_counts: dict[str, int] = defaultdict(int)
        all_dates: list[str] = []
        _iso_date_re = re.compile(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b")

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            if any(kw in combined for kw in timeline_keywords):
                timeline_findings.append(f)
                # Count date mentions
                full_text = f"{f.get('title', '')} {f.get('description', '')}"
                matches = ReportDataComputer._DATE_RE.findall(full_text)
                date_count += len(matches)
                # Extract ISO dates for cliff risk and earliest/latest
                for dm in _iso_date_re.finditer(full_text):
                    year_str, month_str = dm.group(1), dm.group(2)
                    day_str = dm.group(3)
                    date_str = f"{year_str}-{month_str.zfill(2)}-{day_str.zfill(2)}"
                    all_dates.append(date_str)
                    with contextlib.suppress(ValueError):
                        month_val = int(month_str)
                        q = (month_val - 1) // 3 + 1
                        quarter_key = f"{year_str}-Q{q}"
                        quarter_counts[quarter_key] += 1

        # Cliff risk: >3 expiry findings in same quarter
        cliff_risk = any(c > 3 for c in quarter_counts.values())

        # Earliest and latest dates
        sorted_dates = sorted(all_dates) if all_dates else []
        earliest_expiry = sorted_dates[0] if sorted_dates else ""
        latest_expiry = sorted_dates[-1] if sorted_dates else ""

        return {
            "date_mentions_count": date_count,
            "expiry_findings_count": len(timeline_findings),
            "findings": timeline_findings[:20],
            "cliff_risk": cliff_risk,
            "earliest_expiry": earliest_expiry,
            "latest_expiry": latest_expiry,
        }

    # --- Issue #156: Insurance & Liability Analysis ---

    _LIABILITY_CAP_RE = re.compile(r"\$[\d,.]+\s*(?:million|M|thousand|K)?", re.IGNORECASE)

    @staticmethod
    def _compute_liability_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Analyze insurance, liability caps, and indemnification provisions."""
        liability_keywords = [
            "insurance",
            "liability",
            "indemnif",
            "indemnity",
            "warranty",
            "limitation of liability",
            "cap on liability",
            "uncapped",
            "unlimited liability",
        ]
        insurance_findings: list[dict[str, Any]] = []
        liability_findings: list[dict[str, Any]] = []
        indemnification_findings: list[dict[str, Any]] = []
        all_liability: list[dict[str, Any]] = []
        liability_cap_count = 0
        uncapped_count = 0

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            if not any(kw in combined for kw in liability_keywords):
                continue
            all_liability.append(f)
            if "insurance" in combined:
                insurance_findings.append(f)
            if "liability" in combined or "limitation of liability" in combined or "cap on liability" in combined:
                liability_findings.append(f)
                # Check for liability caps
                full_text = f"{f.get('title', '')} {f.get('description', '')}"
                if ReportDataComputer._LIABILITY_CAP_RE.search(full_text):
                    liability_cap_count += 1
            if "indemnif" in combined or "indemnity" in combined:
                indemnification_findings.append(f)
            if "uncapped" in combined or "unlimited" in combined:
                uncapped_count += 1

        return {
            "total_liability_findings": len(all_liability),
            "insurance_count": len(insurance_findings),
            "liability_cap_count": liability_cap_count,
            "uncapped_count": uncapped_count,
            "indemnification_count": len(indemnification_findings),
            "findings": all_liability[:20],
        }

    # --- Issue #158: IP & License Risk Analysis ---

    @staticmethod
    def _compute_ip_risk_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Analyze IP ownership, open source, and license risks."""
        ip_keywords = [
            "intellectual property",
            " ip ",
            "patent",
            "copyright",
            "trademark",
            "trade secret",
            "open source",
            "gpl",
            "mit license",
            "apache license",
            "bsd license",
            "lgpl",
            "agpl",
            "source code",
            "license",
            "proprietary",
        ]
        ip_findings: list[dict[str, Any]] = []
        open_source_findings: list[dict[str, Any]] = []
        license_findings: list[dict[str, Any]] = []
        ip_ownership_gaps = 0

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')}".lower()
            if not any(kw in combined for kw in ip_keywords):
                continue
            ip_findings.append(f)
            if any(
                kw in combined
                for kw in ["open source", "gpl", "lgpl", "agpl", "mit license", "apache license", "bsd license"]
            ):
                open_source_findings.append(f)
            if "license" in combined:
                license_findings.append(f)
            if ("gap" in combined or "missing" in combined) and any(
                kw in combined
                for kw in [
                    "intellectual property",
                    " ip ",
                    "patent",
                    "copyright",
                    "trademark",
                    "trade secret",
                    "proprietary",
                ]
            ):
                ip_ownership_gaps += 1

        return {
            "total_ip_findings": len(ip_findings),
            "ip_ownership_gaps": ip_ownership_gaps,
            "open_source_count": len(open_source_findings),
            "license_risk_count": len(license_findings),
            "findings": ip_findings[:20],
        }

    # --- Issue #116: Valuation Impact Bridge ---

    @staticmethod
    def _compute_valuation_bridge(
        total_arr: float,
        risk_adjusted_arr: float,
        risk_waterfall: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute valuation impact bridge from ARR and risk exposure."""
        if total_arr <= 0:
            return {}
        exposure = total_arr - risk_adjusted_arr
        exposure_pct = exposure / total_arr * 100
        # Estimated valuation impact at typical SaaS multiples
        multiples = {"conservative": 5.0, "base": 8.0, "premium": 12.0}
        impact = {k: round(exposure * v, 0) for k, v in multiples.items()}
        # Build risk_categories as a list of dicts for renderer iteration
        risk_categories: list[dict[str, Any]] = [
            {"category": k.replace("_", " ").title(), "exposure": v.get("amount", 0.0)}
            for k, v in risk_waterfall.items()
            if v.get("amount", 0) > 0
        ]
        risk_categories.sort(key=lambda x: x.get("exposure", 0.0), reverse=True)

        return {
            "total_arr": total_arr,
            "risk_adjusted_arr": risk_adjusted_arr,
            "total_exposure": exposure,
            "exposure_pct": round(exposure_pct, 1),
            "valuation_impact": impact,
            "risk_categories": risk_categories,
        }

    # --- Issue #117: Post-Close Integration Playbook ---

    @staticmethod
    def _compute_integration_playbook(
        material_findings: list[dict[str, Any]],
        topic_findings: dict[str, list[dict[str, Any]]],
        total_arr: float,
        risk_waterfall: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute post-close integration playbook with churn risk model."""
        if total_arr <= 0 and not material_findings:
            return {}

        # Churn risk scoring: weighted severity + contract risk factors
        score_weights = SEVERITY_RISK_SCORE_WEIGHTS
        coc_findings = topic_findings.get("coc", [])
        tfc_findings = topic_findings.get("tfc", [])
        concentration = topic_findings.get("concentration", [])

        # Base score from high-impact findings
        coc_score = sum(score_weights.get(str(f.get("severity", SEVERITY_P3)), 3) for f in coc_findings)
        tfc_score = sum(score_weights.get(str(f.get("severity", SEVERITY_P3)), 3) for f in tfc_findings)
        concentration_score = sum(score_weights.get(str(f.get("severity", SEVERITY_P3)), 3) for f in concentration)

        raw_score = coc_score + tfc_score + concentration_score
        churn_risk_score = min(100, raw_score)

        if churn_risk_score >= 75:
            churn_risk_label = "Critical"
        elif churn_risk_score >= 50:
            churn_risk_label = "High"
        elif churn_risk_score >= 25:
            churn_risk_label = "Medium"
        else:
            churn_risk_label = "Low"

        # Integration complexity
        domain_count = len({str(f.get("agent", "")).lower() for f in material_findings if f.get("agent")})
        if domain_count >= 4 and churn_risk_score >= 50:
            complexity = "High"
        elif domain_count >= 3 or churn_risk_score >= 25:
            complexity = "Medium"
        else:
            complexity = "Low"

        # Risk factors
        risk_factors: list[dict[str, Any]] = []
        coc_amount = risk_waterfall.get("change_of_control", {}).get("amount", 0.0)
        if coc_amount > 0:
            risk_factors.append({"factor": "Change of Control exposure", "impact": "high", "arr_at_risk": coc_amount})
        tfc_amount = risk_waterfall.get("termination_for_convenience", {}).get("amount", 0.0)
        if tfc_amount > 0:
            risk_factors.append(
                {"factor": "Termination for Convenience clauses", "impact": "high", "arr_at_risk": tfc_amount}
            )
        conc_amount = risk_waterfall.get("customer_concentration", {}).get("amount", 0.0)
        if conc_amount > 0:
            risk_factors.append(
                {"factor": "Customer concentration risk", "impact": "medium", "arr_at_risk": conc_amount}
            )

        # Milestones (standard integration timeline)
        milestones: list[dict[str, Any]] = []
        pre_close_items: list[str] = []
        if coc_findings:
            pre_close_items.append(f"Identify {len(coc_findings)} contracts requiring consent/notice for CoC")
        if tfc_findings:
            pre_close_items.append(f"Assess {len(tfc_findings)} contracts with TfC risk for retention strategy")
        if pre_close_items:
            milestones.append({"phase": "Pre-Close", "items": pre_close_items})

        day1_items: list[str] = ["Communicate acquisition to key accounts"]
        if coc_findings:
            day1_items.append("Send consent/notice letters for CoC-triggered contracts")
        milestones.append({"phase": "Day 1", "items": day1_items})

        day30_items = ["Complete customer outreach for top revenue accounts"]
        if risk_factors:
            day30_items.append("Implement retention plans for at-risk contracts")
        milestones.append({"phase": "Day 30-90", "items": day30_items})

        milestones.append(
            {
                "phase": "Day 90-180",
                "items": [
                    "Monitor churn signals and contract renewals",
                    "Execute pricing/contract harmonization where needed",
                ],
            }
        )

        return {
            "churn_risk_score": churn_risk_score,
            "churn_risk_label": churn_risk_label,
            "integration_complexity": complexity,
            "risk_factors": risk_factors,
            "milestones": milestones,
        }

    # --- Issue #119: Clause Library ---

    @staticmethod
    def _compute_clause_analysis(
        material_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Classify material findings into canonical clause types."""
        from dd_agents.reporting.html_clause_library import ClauseLibraryRenderer

        return ClauseLibraryRenderer.compute_clause_analysis(material_findings)

    # --- Issue #131: Key Employee & Organizational Risk ---

    @staticmethod
    def _compute_key_employee_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute key employee and organizational risk analysis."""
        ke_keywords: list[str] = [
            "key person",
            "key employee",
            "key man",
            "retention risk",
            "employment agreement",
            "non-compete",
            "noncompete",
            "non compete",
            "organizational risk",
            "succession",
            "vesting cliff",
            "severance",
            "single point of failure",
            "key executive",
            "founder dependency",
        ]
        ret_kw = ["retention", "vesting", "flight risk", "severance", "acceleration"]
        nc_kw = ["non-compete", "noncompete", "non compete", "non-solicit"]

        findings: list[dict[str, Any]] = []
        retention_count = 0
        noncompete_count = 0

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')} {f.get('category', '')}".lower()
            if any(kw in combined for kw in ke_keywords):
                findings.append(f)
                if any(kw in combined for kw in ret_kw):
                    retention_count += 1
                if any(kw in combined for kw in nc_kw):
                    noncompete_count += 1

        if not findings:
            return {}

        return {
            "total_findings": len(findings),
            "retention_risk_count": retention_count,
            "noncompete_gap_count": noncompete_count,
            "findings": findings,
        }

    # --- Issue #132: Technology Stack Assessment ---

    @staticmethod
    def _compute_tech_stack_analysis(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute technology stack and technical debt analysis."""
        tech_kw: list[str] = [
            "technical debt",
            "tech debt",
            "technology stack",
            "tech stack",
            "deprecated",
            "end of life",
            "end-of-life",
            "migration complexity",
            "vendor lock",
            "lock-in",
            "scalability",
            "architecture risk",
            "security posture",
            "soc2",
            "soc 2",
            "penetration test",
            "vulnerability",
            "legacy system",
            "unsupported version",
        ]
        sec_kw = ["security", "soc2", "soc 2", "penetration", "vulnerability", "encryption", "access control"]
        debt_kw = ["technical debt", "tech debt", "deprecated", "end of life", "legacy"]
        mig_kw = ["migration", "vendor lock", "lock-in", "proprietary api"]

        findings: list[dict[str, Any]] = []
        security_count = 0
        debt_count = 0
        migration_count = 0

        for f in all_findings:
            combined = f"{f.get('title', '')} {f.get('description', '')} {f.get('category', '')}".lower()
            if any(kw in combined for kw in tech_kw):
                # Classify sub-category
                if any(kw in combined for kw in sec_kw):
                    f = {**f, "_tech_subcategory": "Security Posture"}
                    security_count += 1
                elif any(kw in combined for kw in debt_kw):
                    f = {**f, "_tech_subcategory": "Technical Debt"}
                    debt_count += 1
                elif any(kw in combined for kw in mig_kw):
                    f = {**f, "_tech_subcategory": "Migration Complexity"}
                    migration_count += 1
                else:
                    f = {**f, "_tech_subcategory": "Technology Stack"}
                findings.append(f)

        if not findings:
            return {}

        return {
            "total_findings": len(findings),
            "security_gap_count": security_count,
            "tech_debt_count": debt_count,
            "migration_risk_count": migration_count,
            "findings": findings,
        }

    # --- Issue #138: Product Adoption Matrix ---

    @staticmethod
    def _compute_product_adoption(
        all_findings: list[dict[str, Any]],
        merged_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Compute product adoption matrix from findings and merged data."""
        prod_kw = ["product_scope", "platform", "module", "sku", "product_line", "product"]
        products_seen: set[str] = set()
        subject_products: dict[str, set[str]] = {}

        for f in all_findings:
            cat = str(f.get("category", "")).lower()
            title = str(f.get("title", "")).lower()
            combined = f"{cat} {title}"

            if not any(kw in combined for kw in prod_kw):
                continue

            csn = str(f.get("_subject_safe_name", ""))
            if not csn:
                continue

            # Extract product name from title — best-effort heuristic
            product_name = str(f.get("title", "Unknown Product"))
            # Clean up: use the part after common separators
            for sep in [" — ", " - ", ": "]:
                if sep in product_name:
                    product_name = product_name.split(sep)[-1].strip()
                    break

            products_seen.add(product_name)
            if csn not in subject_products:
                subject_products[csn] = set()
            subject_products[csn].add(product_name)

        if not products_seen or not subject_products:
            return {}

        sorted_products = sorted(products_seen)
        matrix = {csn: sorted(prods) for csn, prods in subject_products.items()}

        return {
            "products": sorted_products,
            "matrix": matrix,
        }

    # --- Issue #144: Language Distribution ---

    @staticmethod
    def _compute_language_distribution(
        all_findings: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Aggregate source language from finding citations."""
        dist: dict[str, int] = {}
        for f in all_findings:
            citations = f.get("citations", [])
            if not isinstance(citations, list):
                continue
            for cit in citations:
                if isinstance(cit, dict):
                    lang = cit.get("source_language")
                    if lang and isinstance(lang, str):
                        dist[lang] = dist.get(lang, 0) + 1
        return dist

    # --- Issue #195: Financial Exposure Summary ---

    @staticmethod
    def _compute_financial_exposure_summary(
        risk_waterfall: dict[str, dict[str, Any]],
        revenue_by_subject: dict[str, float],
        display_names: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Compute de-duplicated financial exposure by risk category.

        Avoids double-counting by tracking which subjects contribute to each
        category and not summing the same subject across overlapping categories.
        """
        summary: list[dict[str, Any]] = []
        seen_subjects: set[str] = set()

        for category, data in sorted(risk_waterfall.items(), key=lambda x: -x[1].get("amount", 0)):
            subjects = data.get("subjects", [])
            amount = data.get("amount", 0.0)
            new_subjects = [s for s in subjects if s not in seen_subjects]
            unique_amount = sum(revenue_by_subject.get(s, 0.0) for s in new_subjects)
            seen_subjects.update(subjects)

            if amount <= 0 and not subjects:
                continue

            summary.append(
                {
                    "category": category.replace("_", " ").title(),
                    "estimated_impact": amount,
                    "unique_impact": unique_amount,
                    "confidence": "Medium" if len(subjects) > 1 else "Low",
                    "contract_count": len(subjects),
                    "source_domains": _infer_domains_from_category(category),
                }
            )

        return summary

    # --- Issue #197: Domain Summaries ---

    def _compute_domain_summaries(
        self,
        domain_severity: dict[str, dict[str, int]],
        domain_risk_labels: dict[str, str],
        category_groups: dict[str, dict[str, list[dict[str, Any]]]],
        top_by_domain: dict[str, list[dict[str, Any]]],
        display_names: dict[str, str],
    ) -> dict[str, dict[str, Any]]:
        """Compute per-domain summary for Layer 2 drill-down."""
        summaries: dict[str, dict[str, Any]] = {}

        for domain in self._active_agents:
            sev = domain_severity.get(domain, {})
            risk_label = domain_risk_labels.get(domain, "Clean")
            finding_count = sum(sev.values())

            # RAG status
            if sev.get(SEVERITY_P0, 0) > 0 or (sev.get(SEVERITY_P1, 0) >= 3):
                rag = "red"
            elif sev.get(SEVERITY_P1, 0) > 0 or finding_count > 0:
                rag = "amber"
            else:
                rag = "green"

            # Top categories (by finding count)
            cats = category_groups.get(domain, {})
            top_cats = sorted(cats.items(), key=lambda x: -len(x[1]))[:3]
            top_categories = [{"name": cat, "count": len(findings)} for cat, findings in top_cats]

            # Top findings preview
            top_findings = top_by_domain.get(domain, [])[:3]
            preview = [
                {
                    "title": str(f.get("title", "")),
                    "severity": str(f.get("severity", SEVERITY_P3)),
                    "entity": display_names.get(str(f.get("_subject_safe_name", "")), ""),
                }
                for f in top_findings
            ]

            summaries[domain] = {
                "rag_status": rag,
                "risk_label": risk_label,
                "finding_count": finding_count,
                "severity_counts": dict(sev),
                "top_categories": top_categories,
                "top_findings_preview": preview,
            }

        return summaries

    # --- Issue #197: Dashboard Findings (Priority Score) ---

    def _compute_dashboard_findings(
        self,
        material_findings: list[dict[str, Any]],
        cross_domain_risks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Compute top-5 findings ranked by priority score for dashboard.

        Priority = severity(50%) + cross_domain_connections(30%) + financial_signal(20%).
        """
        cross_domain_entities: set[str] = set()
        for risk in cross_domain_risks:
            entity = risk.get("entity", "")
            if entity:
                cross_domain_entities.add(entity)

        scored: list[tuple[float, dict[str, Any]]] = []
        for f in material_findings:
            sev = str(f.get("severity", SEVERITY_P3))
            sev_weight = {SEVERITY_P0: 1.0, SEVERITY_P1: 0.7, SEVERITY_P2: 0.4, SEVERITY_P3: 0.1}.get(sev, 0.1)

            csn = f.get("_subject_safe_name", "")
            cross_domain_bonus = 0.3 if csn in cross_domain_entities else 0.0

            text = f"{f.get('title', '')} {f.get('description', '')}".lower()
            financial_signal = 0.2 if "$" in text or "revenue" in text or "arr" in text else 0.0

            priority = sev_weight * 0.5 + cross_domain_bonus + financial_signal
            scored.append((priority, f))

        scored.sort(key=lambda x: -x[0])
        return [f for _, f in scored[:5]]

    @staticmethod
    def _compute_dashboard_kpis(
        material_count: int,
        material_by_severity: dict[str, int],
        domain_summaries: dict[str, dict[str, Any]],
        total_risk_exposure: float,
        total_subjects: int,
    ) -> list[dict[str, Any]]:
        """Build the Layer-1 KPI strip (Issue #197).

        Reuses already-resolved counts only — no severity is re-derived here
        (rule 12). ``intent`` is purely presentational (neutral/critical/good)
        so the renderer can colorize without touching the severity authority.
        ``total_risk_exposure`` is the de-duplicated at-risk dollars (union of
        unique at-risk subjects), NOT the full contracted ARR base.
        """
        from dd_agents.reporting.html_base import fmt_currency

        p0 = material_by_severity.get(SEVERITY_P0, 0)
        p1 = material_by_severity.get(SEVERITY_P1, 0)
        domains_at_risk = sum(1 for s in domain_summaries.values() if s.get("rag_status") in ("red", "amber"))
        return [
            {"label": "Findings", "value": str(material_count), "intent": "neutral"},
            {
                "label": "Critical (P0/P1)",
                "value": f"{p0} / {p1}",
                "intent": "critical" if p0 > 0 else "neutral",
            },
            {
                "label": "Domains at Risk",
                "value": str(domains_at_risk),
                "intent": "critical" if domains_at_risk > 0 else "good",
            },
            {
                "label": "Revenue at Risk",
                "value": fmt_currency(total_risk_exposure),
                "intent": "critical" if total_risk_exposure > 0 else "neutral",
            },
            {"label": "Entities", "value": str(total_subjects), "intent": "neutral"},
        ]
