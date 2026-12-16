"""
transformers/us_gaap.py — 美股 US-GAAP 数据转换器

将 SEC Company Facts 提取的宽表 DataFrame 转换为标准数据库记录。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from typing import Any, Optional

import numpy as np
import pandas as pd

from core.fetchers.us_financial import USFinancialFetcher

# 数据库列名常量（用于 all_keys 补全）
_INCOME_DB_COLS = {
    "stock_code", "cik", "report_date", "report_type", "filed_date",
    "accession_no", "currency", "revenues", "cost_of_goods_sold", "gross_profit",
    "operating_expenses", "selling_general_admin", "research_and_development",
    "depreciation_amortization",
    "operating_income", "interest_expense", "interest_income",
    "other_income_expense", "income_before_tax", "income_tax_expense",
    "net_income", "net_income_common", "preferred_dividends",
    "eps_basic", "eps_diluted", "weighted_avg_shares_basic",
    "weighted_avg_shares_diluted", "other_comprehensive_income",
    "comprehensive_income",
    # Standalone (single-quarter) columns
    "revenues_standalone", "cost_of_goods_sold_standalone",
    "gross_profit_standalone", "operating_expenses_standalone",
    "selling_general_admin_standalone", "research_and_development_standalone",
    "depreciation_amortization_standalone", "operating_income_standalone",
    "interest_expense_standalone", "interest_income_standalone",
    "other_income_expense_standalone", "income_before_tax_standalone",
    "income_tax_expense_standalone", "net_income_standalone",
    "net_income_common_standalone", "preferred_dividends_standalone",
    "eps_basic_standalone", "eps_diluted_standalone",
    "weighted_avg_shares_basic_standalone",
    "weighted_avg_shares_diluted_standalone",
    "other_comprehensive_income_standalone",
    "comprehensive_income_standalone",
    "frame", "edgar_tags", "extra_items", "updated_at",
}
_BALANCE_DB_COLS = {
    "stock_code", "cik", "report_date", "report_type", "filed_date",
    "accession_no", "currency", "cash_and_equivalents", "short_term_investments",
    "total_current_assets", "total_assets", "total_current_liabilities",
    "total_liabilities", "total_equity", "retained_earnings",
    "long_term_debt", "short_term_debt",
    "goodwill", "intangible_assets_net", "frame", "edgar_tags", "extra_items", "updated_at",
}
_CASHFLOW_DB_COLS = {
    "stock_code", "cik", "report_date", "report_type", "filed_date",
    "accession_no", "currency", "net_cash_from_operations", "depreciation_amortization",
    "stock_based_compensation",
    "capital_expenditures", "free_cash_flow", "acquisitions",
    "net_cash_from_investing", "dividends_paid", "share_buyback",
    "debt_issued", "debt_repaid", "net_cash_from_financing",
    "net_change_in_cash", "equity_issued",
    # Standalone (single-quarter) columns
    # Excludes: cash_beginning, cash_ending (point-in-time),
    # net_change_in_cash, free_cash_flow (derived from standalone components)
    "net_income_cf_standalone", "depreciation_amortization_standalone",
    "stock_based_compensation_standalone", "deferred_income_tax_standalone",
    "changes_in_working_capital_standalone",
    "net_cash_from_operations_standalone", "capital_expenditures_standalone",
    "acquisitions_standalone", "investment_purchases_standalone",
    "investment_maturities_standalone", "other_investing_activities_standalone",
    "net_cash_from_investing_standalone", "debt_issued_standalone",
    "debt_repaid_standalone", "equity_issued_standalone",
    "share_buyback_standalone", "dividends_paid_standalone",
    "other_financing_activities_standalone",
    "net_cash_from_financing_standalone", "effect_of_exchange_rate_standalone",
    "frame", "edgar_tags", "extra_items", "updated_at",
}

from .base import BaseTransformer, parse_report_date

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════
# SEC fp → 标准 report_type 映射
# ═══════════════════════════════════════════════════════════
SEC_FP_MAP: dict[str, str] = {
    "FY": "annual",
    "Q4": "quarterly",  # Q4 通常和 FY 相同，后面去重
    "Q3": "quarterly",
    "Q2": "quarterly",
    "Q1": "quarterly",
    "H1": "semi",
}

# SEC form → report_type 推断（fp 未知时的 fallback）
ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}
QUARTERLY_FORMS = {"10-Q", "10-Q/A"}


def _infer_report_type_from_form(form: str, fp: str) -> str | None:
    """当 fp 不在 SEC_FP_MAP 中时，尝试通过 SEC form 类型推断 report_type。"""
    form_clean = str(form).strip().upper() if form else ""
    if form_clean in ANNUAL_FORMS:
        return "annual"
    if form_clean in QUARTERLY_FORMS:
        return "quarterly"
    return None

# ═══════════════════════════════════════════════════════════
# 标签优先级映射（TAG_PRIORITY）
# 同一字段可能有多个 US-GAAP 标签名，按优先级依次尝试
# ═══════════════════════════════════════════════════════════

# 利润表
INCOME_TAG_PRIORITY: dict[str, list[str]] = {
    "revenues": ["RevenueFromContractWithCustomerExcludingAssessedTax",
                 "SalesRevenueNet", "Revenues"],
    "cost_of_goods_sold": ["CostOfGoodsAndServicesSold", "CostOfRevenue", "CostOfGoodsSold"],
    "gross_profit": ["GrossProfit"],
    "operating_expenses": ["OperatingExpenses"],
    "operating_income": ["OperatingIncomeLoss",
                          # 注(2026-08-13):ProfitLoss 对多数发行人是税后净利润。
                          # 自 Phase C1 起本 transformer 只被 legacy 脚本使用;
                          # 生产链路的发行人受限 override 在
                          # core/us_financial_field_overrides.py(如 JD ProfitLoss→net_income)。
                          # 此处保持不动,避免与 legacy 宽表历史口径分叉。
                          "ProfitLoss"],
    "selling_general_admin": ["SellingGeneralAndAdministrativeExpenses",
                               "SellingGeneralAndAdministrativeExpense"],
    "research_and_development": ["ResearchAndDevelopmentExpense"],
    "depreciation_amortization": ["DepreciationAndAmortization",
                                   "DepreciationDepletionAndAmortization",
                                   "Depreciation"],
    "amortization_of_intangibles": ["AmortizationOfIntangibleAssets"],
    "interest_expense": ["InterestExpense", "InterestExpenseDebt", "InterestExpenseOnDebt"],
    "interest_income": ["InterestIncome", "InvestmentIncomeInterest"],
    "other_income_expense": ["OtherIncomeExpense", "OtherNonOperatingIncomeExpense"],
    "income_before_tax": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeBeforeTax",
    ],
    "income_tax_expense": ["IncomeTaxExpenseBenefit"],
    "net_income": ["NetIncomeLoss"],
    "net_income_common": ["NetIncomeLossAvailableToCommonStockholdersBasic", "NetIncomeAvailableToCommonStockholdersBasic"],
    "preferred_dividends": ["PreferredStockDividendsAndOtherAdjustments"],
    "eps_basic": ["EarningsPerShareBasic"],
    "eps_diluted": ["EarningsPerShareDiluted"],
    "weighted_avg_shares_basic": ["WeightedAverageNumberOfSharesOutstandingBasic"],
    "weighted_avg_shares_diluted": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
    "other_comprehensive_income": ["OtherComprehensiveIncomeLossNetOfTax"],
    "comprehensive_income": ["ComprehensiveIncomeNetOfTax"],
}

# 资产负债表
BALANCE_TAG_PRIORITY: dict[str, list[str]] = {
    "cash_and_equivalents": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsAndShortTermInvestments",
        "CashAndCashEquivalents",
    ],
    "short_term_investments": ["ShortTermInvestments"],
    "accounts_receivable_net": ["AccountsReceivableNetCurrent", "ReceivablesNetCurrent"],
    "inventory_net": ["InventoryNet"],
    "prepaid_assets": ["PrepaidAssetsCurrent"],
    "other_current_assets": ["OtherAssetsCurrent"],
    "total_current_assets": ["AssetsCurrent"],
    "long_term_investments": ["Investments", "LongTermInvestments"],
    "property_plant_equipment": ["PropertyPlantAndEquipmentNet"],
    "goodwill": ["Goodwill"],
    "intangible_assets_net": ["IntangibleAssetsNet"],
    "operating_right_of_use": ["OperatingLeaseRightOfUseAsset"],
    "deferred_tax_assets": ["DeferredTaxAssetsNet"],
    "other_non_current_assets": ["OtherNonCurrentAssets"],
    "total_non_current_assets": ["AssetsNoncurrent"],
    "total_assets": ["Assets"],
    "accounts_payable": ["AccountsPayableCurrent"],
    "accrued_liabilities": ["AccruedLiabilitiesCurrent"],
    "short_term_debt": ["ShortTermBorrowings", "CommercialPaper"],
    "current_operating_lease": ["CurrentOperatingLeaseLiability"],
    "other_current_liabilities": ["OtherLiabilitiesCurrent"],
    "total_current_liabilities": ["LiabilitiesCurrent"],
    "long_term_debt": ["LongTermDebtNoncurrent", "LongTermDebt", "DebtNoncurrent"],
    "non_current_operating_lease": ["NoncurrentOperatingLeaseLiability"],
    "deferred_tax_liabilities": ["DeferredTaxLiabilitiesNet"],
    "other_non_current_liabilities": ["OtherLiabilitiesNoncurrent"],
    "total_non_current_liabilities": ["LiabilitiesNoncurrent"],
    "total_liabilities": ["Liabilities"],
    "preferred_stock": ["PreferredStockValue"],
    "common_stock": ["CommonStockValue", "CommonStocksIncludingAdditionalPaidInCapital"],
    "additional_paid_in_capital": ["AdditionalPaidInCapital"],
    "retained_earnings": ["RetainedEarningsAccumulatedDeficit"],
    "accumulated_other_ci": ["AccumulatedOtherComprehensiveIncomeLossNetOfTax"],
    "treasury_stock": ["TreasuryStockValue"],
    "noncontrolling_interest": ["NoncontrollingInterest"],
    "redeemable_noncontrolling_interest": [
        "RedeemableNoncontrollingInterestEquityCarryingAmount",
        "RedeemableNoncontrollingInterestEquityOtherCarryingAmount",
    ],
    "total_equity": ["StockholdersEquity",
                      "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
    "total_equity_including_nci": [
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
}

# 现金流量表
CASHFLOW_TAG_PRIORITY: dict[str, list[str]] = {
    "net_income_cf": ["NetIncomeLoss"],
    "depreciation_amortization": ["DepreciationAndAmortization",
                                   "DepreciationDepletionAndAmortization",
                                   "Depreciation"],
    "amortization_of_intangibles": ["AmortizationOfIntangibleAssets"],
    "stock_based_compensation": ["ShareBasedCompensation"],
    "deferred_income_tax": ["DeferredIncomeTaxExpenseBenefit"],
    "changes_in_working_capital": ["ChangesInWorkingCapital"],
    # Operating cash flow - multiple aliases (in priority order)
    "net_cash_from_operations": [
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "CashFlowFromContinuingOperatingActivities",
        "OperatingCashFlow",
    ],
    # Capital expenditures - multiple aliases (SEC most commonly uses PaymentsToAcquirePropertyPlantAndEquipment)
    "capital_expenditures": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquirePropertyPlantAndEquipmentNetOfAccumulatedDepreciationAndAmortization",
        "PaymentsToAcquireOtherProductiveAssets",
        "PaymentsToAcquireProductiveAssets",
        "CapitalExpenditures",
        # Cash CapEx tags disclosed by industry-specific issuers (e.g. REITs, utilities, oil & gas)
        "PaymentsForCapitalImprovements",
        "PaymentsToAcquireBuildings",
        "PaymentsToAcquireWasteWaterSystems",
        "PaymentsToAcquireOilAndGasPropertyAndEquipment",
        "PaymentsToAcquireOilAndGasProperty",
        "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    ],
    "acquisitions": ["PaymentsToAcquireBusinessesNetOfCashAcquired"],
    "investment_purchases": [
        "PurchaseOfInvestments",
        "PaymentsToAcquireAvailableForSaleSecurities",
        "PaymentsToAcquireOtherInvestments",
    ],
    "investment_maturities": [
        "ProceedsFromMaturitiesOfInvestments",
        "ProceedsFromSaleAndMaturityOfOtherInvestments",
        "ProceedsFromMaturitiesPrepaymentsAndCallsOfAvailableForSaleSecurities",
    ],
    "other_investing_activities": [
        "OtherCashPaymentsFromInvestingActivities",
        "PaymentsForProceedsFromOtherInvestingActivities",
    ],
    # Investing cash flow - multiple aliases
    "net_cash_from_investing": [
        "NetCashProvidedByUsedInInvestingActivities",
        "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
        "NetCashUsedInInvestingActivities",
    ],
    "debt_issued": ["ProceedsFromIssuanceOfDebt"],
    # Debt repayments - multiple aliases
    "debt_repaid": [
        "RepaymentsOfDebt",
        "RepaymentsOfLongTermDebt",
        "ProceedsFromRepaymentsOfLongTermDebtAndCapitalSecurities",
        "RepaymentsOfLongTermDebtAndCapitalSecurities",
    ],
    "equity_issued": ["PaymentsForRepurchaseOfCommonStock"],
    # Share buyback - multiple aliases
    "share_buyback": [
        "PaymentsForRepurchaseOfCommonStock",
        "PaymentsForRepurchaseOfCommonStockNetOfTreasurySharesAcquired",
    ],
    # Dividends paid - multiple aliases
    "dividends_paid": [
        "PaymentsOfDividends",
        "PaymentsOfDividendsCommonStock",
        "DividendsPaid",
        "DividendsDeclaredCash",
        "PaymentsOfOrdinaryDividends",
    ],
    "other_financing_activities": [
        "OtherCashPaymentsFromFinancingActivities",
        "ProceedsFromPaymentsForOtherFinancingActivities",
    ],
    # Financing cash flow - multiple aliases
    "net_cash_from_financing": [
        "NetCashProvidedByUsedInFinancingActivities",
        "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
    ],
    # Exchange rate effects
    "effect_of_exchange_rate": [
        "EffectOfExchangeRateOnCashAndCashEquivalents",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
    ],
    # Net change in cash
    "net_change_in_cash": [
        "IncreaseDecreaseInCashAndCashEquivalents",
        "CashAndCashEquivalentsPeriodIncreaseDecrease",
    ],
    # Beginning cash
    "cash_beginning": [
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsBeginningOfPeriod",
    ],
    # Ending cash
    "cash_ending": [
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "CashAndCashEquivalentsAtCarryingValue",
    ],
    # Free cash flow (rarely reported by SEC, usually calculated)
    "free_cash_flow": ["FreeCashFlow"],
}


# ═══════════════════════════════════════════════════════════
# USGAAPTransformer
# ═══════════════════════════════════════════════════════════
class USGAAPTransformer(BaseTransformer):
    """美股 US-GAAP 数据转换器。

    将 fetcher 层提取的宽表 DataFrame 转换为标准化的数据库记录列表。
    """

    def __init__(self) -> None:
        # 构建 SEC 标签名 → 标准字段名的反向索引
        # 用于收集 edgar_tags
        self._sec_to_standard_income: dict[str, str] = {}
        for std_field, tags in INCOME_TAG_PRIORITY.items():
            for tag in tags:
                self._sec_to_standard_income[tag] = std_field

        self._sec_to_standard_balance: dict[str, str] = {}
        for std_field, tags in BALANCE_TAG_PRIORITY.items():
            for tag in tags:
                self._sec_to_standard_balance[tag] = std_field

        self._sec_to_standard_cashflow: dict[str, str] = {}
        for std_field, tags in CASHFLOW_TAG_PRIORITY.items():
            for tag in tags:
                self._sec_to_standard_cashflow[tag] = std_field

    def transform(self, raw_df: pd.DataFrame, market: str = "US") -> list[dict[str, Any]]:
        """通用转换入口（由 BaseTransformer 要求）。"""
        return []

    def transform_income(self, raw_df: pd.DataFrame, stock_code: str = "",
                         cik: str = "") -> list[dict[str, Any]]:
        """转换利润表宽表为数据库记录。"""
        if raw_df.empty:
            return []

        records = []
        for _, row in raw_df.iterrows():
            record = self._build_record(row, stock_code, cik)
            if record is None:
                continue
            records.append(record)

        # 确保所有记录有相同的 key（补 None）
        # 加入 tag_map 所有 key，避免某些公司缺少 tag 导致 upsert KeyError
        if records:
            all_keys = set()
            for r in records:
                all_keys.update(r.keys())
            all_keys.update(_INCOME_DB_COLS)
            records = [{k: r.get(k) for k in all_keys} for r in records]

        # net_income / net_income_common 互相 fallback
        for r in records:
            # Forward: net_income_common = net_income - preferred_dividends
            if r.get("net_income_common") is None and r.get("net_income") is not None:
                pref = r.get("preferred_dividends")
                r["net_income_common"] = r["net_income"] - pref if pref else r["net_income"]
            # Reverse: net_income = net_income_common (when NetIncomeLoss tag missing)
            if r.get("net_income") is None and r.get("net_income_common") is not None:
                r["net_income"] = r["net_income_common"]
            # Same fallbacks for standalone
            if r.get("net_income_common_standalone") is None and r.get("net_income_standalone") is not None:
                pref = r.get("preferred_dividends_standalone")
                r["net_income_common_standalone"] = r["net_income_standalone"] - (pref if pref else 0)
            if r.get("net_income_standalone") is None and r.get("net_income_common_standalone") is not None:
                r["net_income_standalone"] = r["net_income_common_standalone"]

        logger.debug("利润表转换: %s, %d 条记录", stock_code, len(records))
        records = self._filter_unknown_records(records, stock_code, "income")
        return records

    def transform_balance(self, raw_df: pd.DataFrame, stock_code: str = "",
                         cik: str = "") -> list[dict[str, Any]]:
        """转换资产负债表宽表为数据库记录。"""
        if raw_df.empty:
            return []

        records = []
        for _, row in raw_df.iterrows():
            record = self._build_record(row, stock_code, cik)
            if record is None:
                continue
            records.append(record)

        if records:
            all_keys = set()
            for r in records:
                all_keys.update(r.keys())
            all_keys.update(_BALANCE_DB_COLS)
            records = [{k: r.get(k) for k in all_keys} for r in records]

        # total_equity fallback chain:
        #   1. StockholdersEquity (priority tag)
        #   2. StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest
        #   3. total_assets - total_liabilities (calculated)
        for r in records:
            if r.get("total_equity") is None:
                if r.get("total_equity_including_nci") is not None:
                    r["total_equity"] = r["total_equity_including_nci"]
                elif r.get("total_assets") is not None and r.get("total_liabilities") is not None:
                    r["total_equity"] = r["total_assets"] - r["total_liabilities"]

        logger.debug("资产负债表转换: %s, %d 条记录", stock_code, len(records))
        records = self._filter_unknown_records(records, stock_code, "balance")
        return records

    def transform_cashflow(self, raw_df: pd.DataFrame, stock_code: str = "",
                          cik: str = "") -> list[dict[str, Any]]:
        """转换现金流量表宽表为数据库记录。"""
        if raw_df.empty:
            return []

        records = []
        for _, row in raw_df.iterrows():
            record = self._build_record(row, stock_code, cik)
            if record is None:
                continue
            records.append(record)

        if records:
            all_keys = set()
            for r in records:
                all_keys.update(r.keys())
            all_keys.update(_CASHFLOW_DB_COLS)
            records = [{k: r.get(k) for k in all_keys} for r in records]

        logger.debug("现金流量表转换: %s, %d 条记录", stock_code, len(records))
        records = self._filter_unknown_records(records, stock_code, "cashflow")
        return records

    # ── 内部方法 ──────────────────────────────────────────

    @staticmethod
    def _filter_unknown_records(records: list[dict[str, Any]], stock_code: str,
                                statement: str) -> list[dict[str, Any]]:
        """过滤 report_type=unknown 的记录，禁止进入正式宽表。

        unknown 记录待 us_financial_fact_version 表就绪后迁入 staging，
        在此之前仅记录警告日志，不写入 us_*_statement 正式表。
        """
        valid = []
        unknown_count = 0
        for r in records:
            if r.get("report_type") == "unknown":
                unknown_count += 1
                logger.warning(
                    "UNKNOWN_FORM_FP 过滤: stock=%s statement=%s end=%s accn=%s",
                    stock_code, statement, r.get("report_date"), r.get("accession_no", ""),
                )
            else:
                valid.append(r)
        if unknown_count > 0:
            logger.warning(
                "%s %s: %d 条 unknown 记录已过滤，未写入正式宽表",
                stock_code, statement, unknown_count,
            )
        return valid

    def _build_record(self, row: pd.Series, stock_code: str,
                      cik: str) -> Optional[dict[str, Any]]:
        """从宽表的一行构建一条标准记录。

        Args:
            row: 宽表的一行数据
            stock_code: 股票代码
            cik: SEC CIK 号

        Returns:
            标准化字典，或 None（跳过无效行）
        """
        # 解析报告日期
        report_date = parse_report_date(row.get("end"))
        if report_date is None:
            return None

        # 解析 report_type：优先 fp，未知时用 form 推断
        fp = str(row.get("fp", "")).strip()
        period_kind = str(row.get("_period_kind", "")).strip()
        report_type = SEC_FP_MAP.get(fp)
        if report_type is None:
            form = str(row.get("form", "")).strip()
            # form fallback 的安全性取决于 period kind：
            #   instant（资产负债表时点）：10-K → annual 是安全的，
            #       因为资产负债表快照天然是年度末时点。
            #   duration（利润表/现金流期间）：10-K 可能包含 Q4 standalone
            #       和历史比较期间，不能仅凭 form=10-K 判为 annual。
            if period_kind == "instant":
                report_type = _infer_report_type_from_form(form, fp)
            else:
                # duration 或未知 period_kind：不允许 form-only fallback
                logger.warning(
                    "duration/unknown period_kind 不适用 form fallback: "
                    "stock=%s fp=%s form=%s period_kind=%s",
                    stock_code, fp, form, period_kind or "missing",
                )
                report_type = None
        if report_type is None:
            # 不静默丢弃：记录为 unknown 并标记 UNKNOWN_FORM_FP
            # 这些记录不进入正式 current statement 宽表，待 fact version 表就绪后迁入
            report_type = "unknown"
            logger.warning(
                "无法判定 report_type: stock=%s end=%s fp=%s form=%s",
                stock_code, row.get("end"), fp, row.get("form", ""),
            )

        # 解析 filed_date
        filed_date = parse_report_date(row.get("filed"))

        # 解析 accession_no
        accn = row.get("accn", "")
        if accn:
            accn = str(accn).strip()

        # 构建记录
        record: dict[str, Any] = {
            "stock_code": stock_code,
            "cik": cik,
            "report_date": report_date,
            "report_type": report_type,
            "filed_date": filed_date,
            "accession_no": accn,
            "currency": "USD",
            "updated_at": datetime.now(),
        }

        # 解析 frame（SEC 报告周期标识，如 CY2025Q1）
        frame_val = row.get("frame", "")
        if frame_val and isinstance(frame_val, str) and frame_val.strip():
            record["frame"] = frame_val.strip()

        # 收集数值字段和 edgar_tags
        edgar_tags: dict[str, str] = {}
        extra_items: dict[str, Any] = {}

        # 标准字段列表（排除元数据列）
        meta_cols = {"end", "fp", "filed", "accn", "_date", "_fp_order", "frame",
                     "_period_kind", "_quality_flag", "_frame_has_q", "_frame_is_instant", "form"}
        for col in row.index:
            if col in meta_cols:
                continue
            val = row.get(col)
            if val is None or (isinstance(val, float) and np.isnan(val)):
                continue

            # 如果列名是标准字段名，直接映射
            col_str = str(col)
            if col_str in record:
                # 跳过已在 record 中的字段名
                continue

            # 尝试转为 float
            try:
                val = float(val)
            except (ValueError, TypeError):
                extra_items[col_str] = val
                continue

            # Clamp DECIMAL(10,4) fields to avoid numeric overflow
            if col_str in ("eps_basic", "eps_diluted", "eps_basic_standalone", "eps_diluted_standalone"):
                max_val = 999999.9999
                if val > max_val:
                    val = max_val
                elif val < -max_val:
                    val = -max_val

            record[col_str] = val
            # 收集 edgar_tags
            edgar_tags[col_str] = col_str

        record["edgar_tags"] = json.dumps(edgar_tags) if edgar_tags else None
        if extra_items:
            record["extra_items"] = json.dumps(extra_items)
        else:
            record["extra_items"] = None

        return record


def json_safe(obj: Any) -> Any:
    """确保对象可 JSON 序列化。"""
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    elif isinstance(obj, (int, float, str, bool, type(None))):
        return obj
    elif isinstance(obj, (date, datetime)):
        return obj.isoformat()
    return str(obj)
