"""tests/test_selectors/test_us_financial_selector.py

P1B 美股财报事实版本选择器测试。
"""
from __future__ import annotations

from datetime import date

import pytest

pytestmark = pytest.mark.us_integration

from core.selectors.us_financial import USFactSelector


def _fact(
    fact_version_id: int,
    stock_code: str = "TEST",
    standard_field: str = "revenues",
    period_kind: str = "duration",
    period_start: date | str = date(2024, 1, 1),
    report_date: date | str = date(2024, 12, 31),
    unit: str = "USD",
    value_hash: str = "h1",
    value_numeric: float = 100.0,
    accession_no: str = "accn-1",
    form: str = "10-K",
    filed_date: date | str = date(2025, 2, 20),
    statement: str = "income",
    sec_tag: str = "RevenueFromContractWithCustomerExcludingAssessedTax",
) -> dict:
    return {
        "fact_version_id": fact_version_id,
        "stock_code": stock_code,
        "statement": statement,
        "standard_field": standard_field,
        "period_kind": period_kind,
        "period_start": period_start if isinstance(period_start, date) else date.fromisoformat(period_start),
        "report_date": report_date if isinstance(report_date, date) else date.fromisoformat(report_date),
        "unit": unit,
        "value_hash": value_hash,
        "value_numeric": value_numeric,
        "value_text": None,
        "accession_no": accession_no,
        "form": form,
        "filed_date": filed_date if isinstance(filed_date, date) else date.fromisoformat(filed_date),
        "sec_tag": sec_tag,
    }


def test_first_reported_selects_earliest_filed_date():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-08-10", value_numeric=110),
        _fact(2, filed_date="2025-02-20", value_numeric=100),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="first-reported")
    assert len(selected) == 1
    assert selected[0].fact_version_id == 2
    assert selected[0].filed_date == date(2025, 2, 20)


def test_latest_restated_preserves_first_filed_date_on_repeat():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="same"),
        _fact(2, filed_date="2025-08-10", value_hash="same"),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")
    assert selected[0].fact_version_id == 1
    assert "first filed date preserved" in selected[0].selection_reason


def test_latest_restated_does_not_reopen_reviewed_rejection(monkeypatch):
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="old", value_numeric=100),
        _fact(
            2,
            filed_date="2026-02-20",
            value_hash="new",
            value_numeric=90,
            accession_no="accn-2",
            sec_tag="Revenues",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    monkeypatch.setattr(
        selector, "_load_restatement_reviews", lambda fact_ids: {2: "rejected"}
    )

    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")

    assert selected[0].fact_version_id == 1
    assert "REVIEW_REJECTED_COUNT_1" in selected[0].quality_flags
    assert "PENDING_REVIEW" not in " ".join(selected[0].quality_flags)


def test_latest_restated_accepts_same_tag_official_annual_amendment():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="old", value_numeric=100, form="10-K"),
        _fact(2, filed_date="2025-08-10", value_hash="new", value_numeric=90, form="10-K/A"),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")
    assert selected[0].fact_version_id == 2
    assert "AUTO_RESTATED_SAME_TAG_ANNUAL" in selected[0].quality_flags


def test_latest_observed_selects_amendment():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="old", value_numeric=100, form="10-K"),
        _fact(2, filed_date="2025-08-10", value_hash="new", value_numeric=90, form="10-K/A"),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="latest-observed")
    assert selected[0].fact_version_id == 2
    assert "AMENDMENT_CANDIDATE" in selected[0].quality_flags


def test_as_of_skips_future_filing():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_numeric=100),
        _fact(2, filed_date="2025-08-10", value_numeric=90),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(
        stock_codes=["TEST"], basis="as-of", as_of_date="2025-06-01"
    )
    assert len(selected) == 1
    assert selected[0].fact_version_id == 1
    assert selected[0].value_numeric == 100


def test_as_of_ignores_group_with_no_candidate():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-08-10", value_numeric=100),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(
        stock_codes=["TEST"], basis="as-of", as_of_date="2025-06-01"
    )
    assert len(selected) == 0


def test_latest_restated_accepts_same_tag_later_annual_value():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="old", value_numeric=100, form="10-K"),
        _fact(2, filed_date="2026-02-20", value_hash="new", value_numeric=88, form="10-K"),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")
    assert selected[0].fact_version_id == 2
    assert "AUTO_RESTATED_SAME_TAG_ANNUAL" in selected[0].quality_flags


def test_latest_restated_requires_review_for_cross_tag_change():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="old", value_numeric=100),
        _fact(
            2,
            filed_date="2026-02-20",
            value_hash="new",
            value_numeric=88,
            accession_no="accn-2",
            sec_tag="Revenues",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")
    assert selected[0].fact_version_id == 1
    assert "LATEST_RESTATED_APPROVED_ONLY" in selected[0].quality_flags


def test_latest_restated_requires_review_for_non_annual_change():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2025-02-20", value_hash="old", value_numeric=100),
        _fact(
            2,
            filed_date="2025-05-10",
            value_hash="new",
            value_numeric=88,
            form="10-Q",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")
    assert selected[0].fact_version_id == 1
    assert "LATEST_RESTATED_APPROVED_ONLY" in selected[0].quality_flags


def test_as_of_switches_to_same_tag_restatement_only_after_filed_date():
    selector = USFactSelector()
    facts = [
        _fact(1, filed_date="2017-03-06", value_hash="old", value_numeric=179_632_000),
        _fact(2, filed_date="2019-03-08", value_hash="new", value_numeric=323_000_000),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    before = selector.select(
        stock_codes=["TEST"], basis="as-of", as_of_date="2019-03-07"
    )
    after = selector.select(
        stock_codes=["TEST"], basis="as-of", as_of_date="2019-03-08"
    )

    assert before[0].fact_version_id == 1
    assert after[0].fact_version_id == 2


def test_same_accession_uses_canonical_revenue_tag():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            value_hash="generic",
            value_numeric=800_000,
            sec_tag="Revenues",
        ),
        _fact(
            2,
            value_hash="sales",
            value_numeric=3_539_800_000,
            sec_tag="SalesRevenueNet",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].fact_version_id == 2


def test_same_accession_uses_canonical_redeemable_nci_tag():
    facts = [
        {
            "fact_version_id": 1,
            "standard_field": "redeemable_noncontrolling_interest",
            "accession_no": "accn-1",
            "sec_tag": "RedeemableNoncontrollingInterestEquityOtherCarryingAmount",
        },
        {
            "fact_version_id": 2,
            "standard_field": "redeemable_noncontrolling_interest",
            "accession_no": "accn-1",
            "sec_tag": "RedeemableNoncontrollingInterestEquityCarryingAmount",
        },
    ]

    selected = USFactSelector._filter_canonical_tag_candidates(facts)

    assert [fact["fact_version_id"] for fact in selected] == [2]


def test_same_accession_revenue_uses_consolidated_value_not_static_tag_order():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            value_hash="total",
            value_numeric=936_407_000,
            sec_tag="Revenues",
        ),
        _fact(
            2,
            value_hash="subline",
            value_numeric=611_000,
            sec_tag="RevenueFromContractWithCustomerExcludingAssessedTax",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")

    assert len(selected) == 1
    assert selected[0].fact_version_id == 1


def test_latest_restated_accepts_preferred_total_ocf_tag_migration():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="net_cash_from_operations",
            value_hash="continuing",
            value_numeric=-100,
            sec_tag="NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            filed_date="2017-01-13",
        ),
        _fact(
            2,
            standard_field="net_cash_from_operations",
            value_hash="total",
            value_numeric=493_800_000,
            sec_tag="NetCashProvidedByUsedInOperatingActivities",
            accession_no="accn-2",
            filed_date="2018-04-02",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")

    assert selected[0].fact_version_id == 2
    assert "AUTO_RESTATED_SAME_TAG_ANNUAL" in selected[0].quality_flags


def test_ocf_same_value_tag_migration_allows_later_official_restatement():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="net_cash_from_operations",
            value_hash="old",
            value_numeric=65_824_000_000,
            sec_tag="NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            filed_date="2016-10-26",
        ),
        _fact(
            2,
            standard_field="net_cash_from_operations",
            value_hash="old",
            value_numeric=65_824_000_000,
            sec_tag="NetCashProvidedByUsedInOperatingActivities",
            accession_no="accn-2",
            filed_date="2017-11-03",
        ),
        _fact(
            3,
            standard_field="net_cash_from_operations",
            value_hash="restated",
            value_numeric=66_231_000_000,
            sec_tag="NetCashProvidedByUsedInOperatingActivities",
            accession_no="accn-3",
            filed_date="2018-11-05",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    before = selector.select(
        stock_codes=["TEST"], basis="as-of", as_of_date="2018-11-04"
    )
    after = selector.select(
        stock_codes=["TEST"], basis="as-of", as_of_date="2018-11-05"
    )

    assert before[0].fact_version_id == 1
    assert after[0].fact_version_id == 3


def test_later_trusted_annual_version_clears_superseded_pending_candidate():
    selector = USFactSelector()
    facts = [
        _fact(1, value_hash="old", value_numeric=100),
        _fact(
            2,
            value_hash="ambiguous",
            value_numeric=90,
            accession_no="accn-2",
            sec_tag="Revenues",
            filed_date="2026-02-01",
        ),
        _fact(
            3,
            value_hash="trusted",
            value_numeric=110,
            accession_no="accn-3",
            filed_date="2027-02-01",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")

    assert selected[0].fact_version_id == 3
    assert "LATEST_RESTATED_APPROVED_ONLY" not in selected[0].quality_flags


def test_later_annual_repeat_clears_interim_quarterly_candidate():
    selector = USFactSelector()
    facts = [
        _fact(1, value_hash="annual", value_numeric=5_375_600_000),
        _fact(
            2,
            value_hash="quarterly-anomaly",
            value_numeric=179_000_000,
            accession_no="accn-2",
            form="10-Q",
            filed_date="2025-04-01",
        ),
        _fact(
            3,
            value_hash="annual",
            value_numeric=5_375_600_000,
            accession_no="accn-3",
            filed_date="2026-02-01",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="latest-restated")

    assert selected[0].fact_version_id == 1
    assert "LATEST_RESTATED_APPROVED_ONLY" not in selected[0].quality_flags


def test_unpaid_capex_tag_is_not_selectable():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="capital_expenditures",
            value_hash="unpaid",
            value_numeric=116_194,
            sec_tag="CapitalExpendituresIncurredButNotYetPaid",
        ),
        _fact(
            2,
            standard_field="capital_expenditures",
            value_hash="cash",
            value_numeric=1_137_089_000,
            sec_tag="PaymentsToAcquireProductiveAssets",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].fact_version_id == 2


def test_oil_and_gas_mineral_interest_tag_is_not_selectable():
    """PaymentsToAcquireOilAndGasProperty 指矿产权益收购，不是 cash capex。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="capital_expenditures",
            value_hash="mineral_interest",
            value_numeric=5_938_000_000,
            sec_tag="PaymentsToAcquireOilAndGasProperty",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="first-reported")

    assert len(selected) == 0


def test_pr_other_property_ppe_subline_is_not_selectable():
    """PR 的 OtherPropertyPlantAndEquipment 只是组成子项（主 capex 为自定义/带维度
    披露），对 PR 按股票禁用，selector 应返回空而不是子项值。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            stock_code="PR",
            standard_field="capital_expenditures",
            value_hash="subline",
            value_numeric=13_682_000,
            sec_tag="PaymentsToAcquireOtherPropertyPlantAndEquipment",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["PR"], basis="first-reported")

    assert len(selected) == 0


def test_other_property_ppe_still_selectable_for_other_stocks():
    """同一 tag 对其他股票仍是合法 cash capex（如 MAT/VNO/WEC），不受 per-stock
    禁用影响。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            stock_code="MAT",
            standard_field="capital_expenditures",
            value_hash="cash",
            value_numeric=110_618_000,
            sec_tag="PaymentsToAcquireOtherPropertyPlantAndEquipment",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["MAT"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].value_numeric == 110_618_000


# ── #7 批次 1: COGS 合并行 per-stock 禁用 ─────────────────────

@pytest.mark.parametrize("stock,disallowed,consolidated", [
    # CAT: 子项=COGSAS(methodology 调节行),合并行=CostOfRevenue
    ("CAT", "CostOfGoodsAndServicesSold", "CostOfRevenue"),
    # CCI: 子项=COGSAS(services 组成行),合并行=CostOfRevenue
    ("CCI", "CostOfGoodsAndServicesSold", "CostOfRevenue"),
    # ITW: 子项=CostOfRevenue(分部附注行),合并行=COGSAS —— 与 CAT 相反
    ("ITW", "CostOfRevenue", "CostOfGoodsAndServicesSold"),
])
def test_cogs_per_stock_disallow(stock, disallowed, consolidated):
    """per-stock 禁用后,子项 tag 不可选,合并行 tag 仍可选。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            stock_code=stock,
            standard_field="cost_of_goods_sold",
            value_hash="subline",
            value_numeric=49_000_000,
            sec_tag=disallowed,
        ),
        _fact(
            2,
            stock_code=stock,
            standard_field="cost_of_goods_sold",
            value_hash="consolidated",
            value_numeric=44_752_000_000,
            sec_tag=consolidated,
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=[stock], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].sec_tag == consolidated
    assert selected[0].value_numeric == 44_752_000_000


def test_cogs_disallow_does_not_leak_across_stocks():
    """CAT 的合并行 tag(CostOfRevenue)恰是 ITW 的禁用 tag,但只对本股票生效:
    其他股票(如 CAT)的 CostOfRevenue 不受影响。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            stock_code="CAT",
            standard_field="cost_of_goods_sold",
            value_hash="consolidated",
            value_numeric=44_752_000_000,
            sec_tag="CostOfRevenue",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["CAT"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].value_numeric == 44_752_000_000


def test_other_productive_assets_capex_tag_is_selectable():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="capital_expenditures",
            value_hash="cash",
            value_numeric=17_011_000_000,
            sec_tag="PaymentsToAcquireOtherProductiveAssets",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["VZ"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].value_numeric == 17_011_000_000


@pytest.mark.parametrize("tag", [
    "PaymentsForCapitalImprovements",
    "PaymentsToAcquireBuildings",
    "PaymentsToAcquireWasteWaterSystems",
    "PaymentsToAcquireOilAndGasPropertyAndEquipment",
    "PaymentsToAcquireOtherPropertyPlantAndEquipment",
])
def test_industry_specific_cash_capex_tags_are_selectable(tag):
    """Phase A CapEx 映射修复：新增行业特定现金 CapEx tag 可被 selector 选择。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="capital_expenditures",
            value_hash="cash",
            value_numeric=123_456_000,
            sec_tag=tag,
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].value_numeric == 123_456_000
    assert selected[0].sec_tag == tag


def test_payments_for_capital_improvements_wins_over_unpaid_capex_in_selector():
    """GLW 型：selector canonical 优先级应让现金 CapEx 击败应计 CapEx。"""
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            standard_field="capital_expenditures",
            value_hash="unpaid",
            value_numeric=241_000_000,
            sec_tag="CapitalExpendituresIncurredButNotYetPaid",
        ),
        _fact(
            2,
            standard_field="capital_expenditures",
            value_hash="cash",
            value_numeric=1_282_000_000,
            sec_tag="PaymentsForCapitalImprovements",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["GLW"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].fact_version_id == 2
    assert selected[0].value_numeric == 1_282_000_000


def test_tag_priority_does_not_discard_cross_accession_migration():
    selector = USFactSelector()
    facts = [
        _fact(
            1,
            accession_no="old",
            filed_date="2025-02-20",
            value_hash="same",
            sec_tag="SalesRevenueNet",
        ),
        _fact(
            2,
            accession_no="new",
            filed_date="2026-02-20",
            value_hash="same",
            sec_tag="RevenueFromContractWithCustomerExcludingAssessedTax",
        ),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    selected = selector.select(stock_codes=["TEST"], basis="first-reported")

    assert len(selected) == 1
    assert selected[0].candidate_count == 2


def test_checksum_is_stable():
    selector = USFactSelector()
    f1 = _fact(1, filed_date="2025-02-20")
    selected = [selector._to_selected_fact(f1, "latest-restated", "reason", [], 2)]
    checksum1 = selector._compute_checksum(selected)
    checksum2 = selector._compute_checksum(selected)
    assert checksum1 == checksum2
    assert len(checksum1) == 64


# ── ADT COGS 仅无维度限制(US_ADT_CONSOLIDATED_COGS_IMPLEMENTATION §4.2/§5)──

_ADT_TAG = "CostofRevenueExcludingDepreciationDepletionandAmortization"


def _adt_cogs(fid, dimensions, filed_date="2026-03-02", accession_no="0001703056-26-000022",
              value_numeric=982972000.0, report_date="2025-12-31"):
    f = _fact(fid, stock_code="ADT", standard_field="cost_of_goods_sold",
              sec_tag=_ADT_TAG, accession_no=accession_no, filed_date=filed_date,
              value_numeric=value_numeric, report_date=report_date)
    f["dimensions"] = dimensions
    return f


def test_adt_cogs_only_dimensionless_selected():
    """有维度子项不得作为独立 economic key 进入选择结果。"""
    selector = USFactSelector()
    facts = [
        _adt_cogs(1, {}),
        _adt_cogs(2, {"srt:ProductOrServiceAxis": "adt:MonitoringAndRelatedServicesMember"},
                  value_numeric=642270000.0),
        _adt_cogs(3, {"srt:ProductOrServiceAxis": "adt:SecurityInstallationProductAndOtherMember"},
                  value_numeric=340702000.0),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["ADT"], basis="latest-restated",
                               fields=["cost_of_goods_sold"])
    assert len(selected) == 1
    assert selected[0].fact_version_id == 1
    assert selected[0].dimensions == {}


def test_adt_cogs_no_dimensionless_means_no_selection():
    """无维度总额缺失时不得以子项/最大值/求和补齐。"""
    selector = USFactSelector()
    facts = [
        _adt_cogs(1, {"srt:ProductOrServiceAxis": "adt:MonitoringAndRelatedServicesMember"},
                  value_numeric=642270000.0),
        _adt_cogs(2, {"srt:ProductOrServiceAxis": "adt:SecurityInstallationProductAndOtherMember"},
                  value_numeric=340702000.0),
    ]
    selector._load_facts = lambda *args, **kwargs: facts
    selected = selector.select(stock_codes=["ADT"], basis="latest-restated",
                               fields=["cost_of_goods_sold"])
    assert selected == []


def test_adt_restriction_does_not_touch_other_stocks_or_tags():
    """其他股票的 COGS 维度事实、ADT 其他字段不受影响。"""
    selector = USFactSelector()
    other = _fact(1, stock_code="CAT", standard_field="cost_of_goods_sold",
                  sec_tag="CostOfRevenue")
    other["dimensions"] = {"srt:ProductOrServiceAxis": "x"}
    adt_other_field = _fact(2, stock_code="ADT", standard_field="revenues",
                            sec_tag="Revenues")
    adt_other_field["dimensions"] = {"srt:ProductOrServiceAxis": "x"}
    selector._load_facts = lambda *args, **kwargs: [other, adt_other_field]
    selected = selector.select(basis="latest-restated")
    assert len(selected) == 2


def test_adt_cogs_as_of_amendment_visibility():
    """FY2022:10-K 在其披露日至 10-K/A 披露日前对 as-of 可见;之后只见修正案。"""
    selector = USFactSelector()
    facts = [
        _adt_cogs(1, {}, filed_date="2023-02-28", accession_no="0001703056-23-000046",
                  report_date="2022-12-31", value_numeric=2039848000.0),
        _adt_cogs(2, {}, filed_date="2023-07-27", accession_no="0001703056-23-000146",
                  report_date="2022-12-31", value_numeric=2039848000.0),
    ]
    selector._load_facts = lambda *args, **kwargs: facts

    early = selector.select(stock_codes=["ADT"], basis="as-of", as_of_date="2023-05-01",
                            fields=["cost_of_goods_sold"])
    assert len(early) == 1
    assert early[0].accession_no == "0001703056-23-000046"

    late = selector.select(stock_codes=["ADT"], basis="as-of", as_of_date="2023-08-01",
                           fields=["cost_of_goods_sold"])
    assert len(late) == 1
    # 10-K 与 10-K/A 披露值一致(2,039,848,000):既有 latest-restated 语义对
    # 同值 repeat 保留 first-filed 版本行,数值不变,仅版本归属不同(溯源可接受)
    assert late[0].value_numeric == 2039848000.0
    assert late[0].accession_no == "0001703056-23-000046"
    assert "first filed date preserved" in late[0].selection_reason

    # 修正案值不同时,as-of 过修订日后切换到修正案版本
    selector2 = USFactSelector()
    facts2 = [
        _adt_cogs(1, {}, filed_date="2023-02-28", accession_no="0001703056-23-000046",
                  report_date="2022-12-31", value_numeric=2000000000.0),
        _adt_cogs(2, {}, filed_date="2023-07-27", accession_no="0001703056-23-000146",
                  report_date="2022-12-31", value_numeric=2039848000.0),
    ]
    facts2[1]["value_hash"] = "h2"
    selector2._load_facts = lambda *args, **kwargs: facts2
    switched = selector2.select(stock_codes=["ADT"], basis="as-of", as_of_date="2023-08-01",
                                fields=["cost_of_goods_sold"])
    assert switched[0].accession_no == "0001703056-23-000146"

    before = selector.select(stock_codes=["ADT"], basis="as-of", as_of_date="2023-02-27",
                             fields=["cost_of_goods_sold"])
    assert before == []
