#!/usr/bin/env python3
"""Fundamentals MCP Server.

Fundamental data for programmatic analysis via MCP. A CN listing is served
first from LangAlpha Data (vendor Tushare). FMP serves the other listings
and any CN miss. Both sources return the same snake_case fields. A CN read that
failed, rather than came back empty, still falls back to FMP, but the answer
then says so (`fallback_from`), and an FMP miss after it is an error.
Insider trades and technical indicators come from FMP alone. The ownership tools read LangAlpha Data's SEC store when it is configured;
without it, 13F holders come from FMP, a manager's portfolio and Form 144
notices from EDGAR through edgar_engine (set EDGAR_IDENTITY to a name and an
email), and the mutual fund holders, insider roster and ownership breakdown
are unavailable. `source` names the vendor that answered, and the envelope
around `data` is the standard market-data contract (AGENT_CONTRACT.md).

Tools:
- get_financial_statements: Income/balance/cash flow (multi-year)
- get_financial_ratios: Ratios and key metrics (multi-year)
- get_growth_metrics: Growth rates (multi-year)
- get_analyst_ratings: Consensus target, rating counts, rating changes, price targets
- get_analyst_estimates: Consensus estimates by fiscal period
- get_earnings_surprises: Reported EPS and revenue against consensus
- get_insider_trades: Insider trading transactions and aggregate stats
- get_institutional_holders: 13F managers holding a US stock, a page at a time
- get_manager_holdings: One 13F manager's portfolio and its changes, a page at a time
- get_mutual_fund_holders: N-PORT funds holding a US-listed security, a page at a time
- get_insider_roster: Insiders of a US company and the shares each last reported
- get_ownership_breakdown: Insider and 13F institution shares as fractions of shares outstanding
- get_proposed_insider_sales: Form 144 notices of proposed insider sales, a page at a time
- get_dividends_and_splits: Dividend history and stock split history
- get_shares_float: Shares float, outstanding shares, and float percentage
- get_key_executives: Key executives with title and compensation
- get_technical_indicator: Technical indicators (RSI, EMA, SMA, etc.)
"""

# NOTE: Tool docstrings in this file are hand-tuned agent prompt surface (parsed
# into agent prompts and generated sandbox wrappers) and are content-pinned by
# tests/unit/mcp_servers/test_agent_contract.py. Read mcp_servers/AGENT_CONTRACT.md
# before editing; intentional changes must regenerate agent_docstring_lock.json.

from __future__ import annotations

try:
    import _bootstrap  # noqa: F401 - put the repository root on sys.path
except ModuleNotFoundError:  # imported as a package module (tests)
    from mcp_servers import _bootstrap  # noqa: F401

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone  # DALTON-HOOK(market-data-fallback)
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from data_client.fmp import close_fmp_client, get_fmp_client
from data_client.fmp.analyst import (
    estimate_rows,
    price_targets,
    rating_actions,
    rating_counts,
    surprise_rows,
    target_consensus,
)
from data_client.lifespan import closing_lifespan
from data_client.market_data_provider import symbol_market
from data_client.normalize import (
    listing_currency,
    minor_unit_places,
    populated,
    scale_price,
    series_labels,
)
from data_client.langalpha_data import close_langalpha_data_mcp_client, get_langalpha_data_mcp_client
from data_client.langalpha_data.cn_financial import LangAlphaDataCnFinancialSource
from mcp_servers._asset_class import price_places
from mcp_servers._envelope import (
    STOCK_INTERVALS,
    chronological,
    error_from_exception,
    limit_error,
    make_error,
    make_response,
    resolve_interval,
)
from mcp_servers._ownership_tools import (
    prune_hosted_only_tools,  # DALTON-HOOK(standalone-core)
    register as register_ownership_tools,
)
from mcp_servers._inputs import READ_ONLY, StockInterval, Ticker
from mcp_servers._market import NormalizedMarketServer
from mcp_servers._schemas import (
    BAR_LABELS,
    FALLBACK_FROM,
    INT,
    RECORDS,
    STR,
    described,
    market_envelope_schema,
    record_sections,
    output_model,
)
from market_protocol import InstrumentRef
from market_protocol.enums import AssetClass
from market_protocol.symbology import (
    is_family_index,
    to_canonical,
    to_display,
    to_legacy_api,
)

logger = logging.getLogger(__name__)

# DALTON-HOOK(market-data-fallback): FMP's free plan does not cover every
# listing the tool names in its docstring (e.g. some HK tickers); when a 402
# says so, yfinance statements answer instead so the agent gets data rather
# than an error it cannot fix by changing arguments.
try:
    import yfinance as _yf
except ImportError:  # an image without yfinance keeps returning the 402 error
    _yf = None  # type: ignore[assignment]

try:
    from _yf_common import boundary as _yf_boundary
except ModuleNotFoundError:  # imported as a package module (tests)
    from mcp_servers._yf_common import boundary as _yf_boundary


_lifespan = closing_lifespan(close_langalpha_data_mcp_client, close_fmp_client)


mcp = NormalizedMarketServer("FundamentalsMCP", lifespan=_lifespan)

_SOURCE = "fmp"
_SOURCE_TUSHARE = "tushare"
_CLIENT_UNAVAILABLE = "FMP client is unavailable"
_UPSTREAM_FAILED = "FMP request failed"
_CN_FAILED = "tushare failed"

_INDICATORS = ("rsi", "ema", "sma", "wma", "adx", "williams", "dema", "tema", "standardDeviation")

_tushare_financial = None

#: Echo key of the CN tools: set only when a failed tushare read left the answer to FMP.
_FALLBACK = {"fallback_from": FALLBACK_FROM}


def _canonical(symbol: str) -> str:
    """Canonical display spelling for an input ticker; echo input on failure."""
    try:
        return to_display(to_canonical(symbol))
    except Exception:  # noqa: BLE001
        return symbol


def _equity_ref(symbol: str) -> InstrumentRef | None:
    """*symbol* resolved as an equity, so a company ticker that collides with
    an index alias (COMP) stays the company; None when it does not resolve."""
    try:
        return to_canonical(symbol, asset_class=AssetClass.EQUITY)
    except Exception:  # noqa: BLE001
        return None


def _fmp_symbol(symbol: str) -> str:
    """FMP's spelling for an input ticker (``^GSPC``, ``AAPL``, ``600519.SH``).

    Not the display spelling: FMP reads an index as ``^GSPC``, never ``SPX``, and
    a canonical key (``AAPL.XNAS``) not at all. The FMP client respells
    ``.SH`` itself.
    """
    ref = _equity_ref(symbol)
    if ref is None:
        return symbol
    legacy = to_legacy_api(ref)
    return f"^{legacy}" if is_family_index(ref) else legacy


def _tushare_for(symbol: str) -> LangAlphaDataCnFinancialSource | None:
    """CN fundamentals (vendor: Tushare) served by LangAlpha Data, for CN symbols.

    Returns ``None`` otherwise, and :func:`_cn_first` goes straight to FMP.
    """
    if symbol_market(symbol) != "cn":
        return None
    global _tushare_financial
    if _tushare_financial is None:
        _tushare_financial = LangAlphaDataCnFinancialSource(get_langalpha_data_mcp_client())
    return _tushare_financial


def _http_miss(exc: httpx.HTTPError) -> str:
    """The error class, and the status when there was one; never the URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code}"
    return type(exc).__name__


# DALTON-HOOK(market-data-fallback): yfinance statements stand in when FMP's
# plan does not cover the symbol (402). Each table is converted to FMP-shaped
# period records (newest-first, camelCase keys, None for missing/unmapped
# FMP fields) so downstream skills can index records the same way as FMP.
_YF_FMP_STATEMENT_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "income": {
        "revenue": ("Total Revenue", "TotalRevenue", "Operating Revenue", "OperatingRevenue"),
        "costOfRevenue": ("Cost Of Revenue", "CostOfRevenue", "Reconciled Cost Of Revenue", "ReconciledCostOfRevenue"),
        "grossProfit": ("Gross Profit", "GrossProfit"),
        "grossProfitRatio": (),
        "researchAndDevelopmentExpenses": ("Research And Development", "ResearchAndDevelopment"),
        "generalAndAdministrativeExpenses": ("General And Administrative Expense", "GeneralAndAdministrativeExpense"),
        "sellingAndMarketingExpenses": ("Selling And Marketing Expense", "SellingAndMarketingExpense"),
        "sellingGeneralAndAdministrativeExpenses": ("Selling General And Administration", "SellingGeneralAndAdministration"),
        "otherExpenses": ("Other Operating Expenses", "OtherOperatingExpenses"),
        "operatingExpenses": ("Operating Expense", "OperatingExpense"),
        "costAndExpenses": ("Total Expenses", "TotalExpenses"),
        "interestIncome": ("Interest Income", "InterestIncome", "Interest Income Non Operating", "InterestIncomeNonOperating"),
        "interestExpense": ("Interest Expense", "InterestExpense", "Interest Expense Non Operating", "InterestExpenseNonOperating"),
        "depreciationAndAmortization": (
            "Reconciled Depreciation",
            "ReconciledDepreciation",
            "Depreciation And Amortization In Income Statement",
            "DepreciationAndAmortizationInIncomeStatement",
            "Depreciation Amortization Depletion Income Statement",
            "DepreciationAmortizationDepletionIncomeStatement",
        ),
        "ebitda": ("EBITDA", "Normalized EBITDA", "NormalizedEBITDA"),
        "ebitdaMargin": (),
        "operatingIncome": ("Operating Income", "OperatingIncome", "Total Operating Income As Reported", "TotalOperatingIncomeAsReported"),
        "operatingIncomeRatio": (),
        # DALTON-HOOK(market-data-fallback): EBIT stands on its own row only —
        # substituting Operating Income poses a number FMP readers treat as a
        # distinct line (it excludes non-operating items EBIT can include).
        "ebit": ("EBIT",),
        "nonOperatingIncomeExcludingInterest": ("Other Non Operating Income Expenses", "OtherNonOperatingIncomeExpenses"),
        "totalOtherIncomeExpensesNet": ("Other Income Expense", "OtherIncomeExpense"),
        "incomeBeforeTax": ("Pretax Income", "PretaxIncome"),
        "incomeBeforeTaxRatio": (),
        "incomeTaxExpense": ("Tax Provision", "TaxProvision"),
        "netIncomeFromContinuingOperations": (
            "Net Income Continuous Operations",
            "NetIncomeContinuousOperations",
            "Net Income From Continuing Operation Net Minority Interest",
            "NetIncomeFromContinuingOperationNetMinorityInterest",
        ),
        "netIncome": ("Net Income", "NetIncome", "Net Income Common Stockholders", "NetIncomeCommonStockholders"),
        "netIncomeRatio": (),
        "eps": ("Basic EPS", "BasicEPS"),
        "epsDiluted": ("Diluted EPS", "DilutedEPS"),
        "weightedAverageShsOut": ("Basic Average Shares", "BasicAverageShares"),
        "weightedAverageShsOutDil": ("Diluted Average Shares", "DilutedAverageShares"),
    },
    "balance": {
        "cashAndCashEquivalents": ("Cash And Cash Equivalents", "CashAndCashEquivalents", "Cash Financial", "CashFinancial"),
        "shortTermInvestments": ("Other Short Term Investments", "OtherShortTermInvestments"),
        # DALTON-HOOK(market-data-fallback): the combined line only — cash
        # alone must not pose as "cash + short-term investments". When Yahoo
        # has no combined row, the serializer sums cash and short-term
        # investments, but only when both exist (see _YF_COMPUTED below).
        "cashAndShortTermInvestments": (
            "Cash Cash Equivalents And Short Term Investments",
            "CashCashEquivalentsAndShortTermInvestments",
        ),
        "netReceivables": ("Accounts Receivable", "AccountsReceivable", "Receivables"),
        "accountsReceivables": ("Accounts Receivable", "AccountsReceivable"),
        "otherReceivables": ("Other Receivables", "OtherReceivables"),
        "inventory": ("Inventory",),
        "prepaids": ("Prepaid Assets", "PrepaidAssets"),
        "otherCurrentAssets": ("Other Current Assets", "OtherCurrentAssets"),
        "totalCurrentAssets": ("Current Assets", "CurrentAssets"),
        "propertyPlantEquipmentNet": ("Net PPE", "NetPPE"),
        "goodwill": ("Goodwill",),
        "intangibleAssets": ("Other Intangible Assets", "OtherIntangibleAssets"),
        "goodwillAndIntangibleAssets": ("Goodwill And Other Intangible Assets", "GoodwillAndOtherIntangibleAssets"),
        "longTermInvestments": ("Investments And Advances", "InvestmentsAndAdvances", "Long Term Equity Investment", "LongTermEquityInvestment"),
        "taxAssets": (
            "Non Current Deferred Taxes Assets",
            "NonCurrentDeferredTaxesAssets",
            "Current Deferred Taxes Assets",
            "CurrentDeferredTaxesAssets",
        ),
        "otherNonCurrentAssets": ("Other Non Current Assets", "OtherNonCurrentAssets"),
        "totalNonCurrentAssets": ("Total Non Current Assets", "TotalNonCurrentAssets"),
        "otherAssets": (),
        "totalAssets": ("Total Assets", "TotalAssets"),
        "totalPayables": ("Payables", "Payables And Accrued Expenses", "PayablesAndAccruedExpenses"),
        "accountPayables": ("Accounts Payable", "AccountsPayable"),
        "otherPayables": ("Other Payable", "OtherPayable"),
        "accruedExpenses": ("Current Accrued Expenses", "CurrentAccruedExpenses"),
        "shortTermDebt": ("Current Debt", "CurrentDebt", "Current Debt And Capital Lease Obligation", "CurrentDebtAndCapitalLeaseObligation"),
        "capitalLeaseObligationsCurrent": ("Current Capital Lease Obligation", "CurrentCapitalLeaseObligation"),
        "taxPayables": ("Income Tax Payable", "IncomeTaxPayable", "Total Tax Payable", "TotalTaxPayable"),
        "deferredRevenue": ("Current Deferred Revenue", "CurrentDeferredRevenue"),
        "otherCurrentLiabilities": ("Other Current Liabilities", "OtherCurrentLiabilities"),
        "totalCurrentLiabilities": ("Current Liabilities", "CurrentLiabilities"),
        "longTermDebt": ("Long Term Debt", "LongTermDebt", "Long Term Debt And Capital Lease Obligation", "LongTermDebtAndCapitalLeaseObligation"),
        "capitalLeaseObligationsNonCurrent": ("Long Term Capital Lease Obligation", "LongTermCapitalLeaseObligation"),
        "capitalLeaseObligations": ("Capital Lease Obligations", "CapitalLeaseObligations"),
        "deferredRevenueNonCurrent": ("Non Current Deferred Revenue", "NonCurrentDeferredRevenue"),
        "deferredTaxLiabilitiesNonCurrent": ("Non Current Deferred Taxes Liabilities", "NonCurrentDeferredTaxesLiabilities"),
        "otherNonCurrentLiabilities": ("Other Non Current Liabilities", "OtherNonCurrentLiabilities"),
        "totalNonCurrentLiabilities": ("Total Non Current Liabilities Net Minority Interest", "TotalNonCurrentLiabilitiesNetMinorityInterest"),
        "otherLiabilities": (),
        "totalLiabilities": ("Total Liabilities Net Minority Interest", "TotalLiabilitiesNetMinorityInterest"),
        "preferredStock": ("Preferred Stock", "PreferredStock", "Preferred Stock Equity", "PreferredStockEquity"),
        "commonStock": ("Common Stock", "CommonStock", "Capital Stock", "CapitalStock"),
        "additionalPaidInCapital": ("Additional Paid In Capital", "AdditionalPaidInCapital"),
        "retainedEarnings": ("Retained Earnings", "RetainedEarnings"),
        "accumulatedOtherComprehensiveIncomeLoss": (
            "Gains Losses Not Affecting Retained Earnings",
            "GainsLossesNotAffectingRetainedEarnings",
            "Other Equity Adjustments",
            "OtherEquityAdjustments",
        ),
        "treasuryStock": ("Treasury Stock", "TreasuryStock"),
        "otherTotalStockholdersEquity": ("Other Equity Interest", "OtherEquityInterest"),
        "totalStockholdersEquity": ("Stockholders Equity", "StockholdersEquity", "Common Stock Equity", "CommonStockEquity"),
        "totalEquity": ("Total Equity Gross Minority Interest", "TotalEquityGrossMinorityInterest", "Stockholders Equity", "StockholdersEquity"),
        "minorityInterest": ("Minority Interest", "MinorityInterest"),
        "totalLiabilitiesAndStockholdersEquity": (),
        "totalInvestments": ("Investments And Advances", "InvestmentsAndAdvances"),
        "totalDebt": ("Total Debt", "TotalDebt"),
        "netDebt": ("Net Debt", "NetDebt"),
    },
    "cash": {
        "netIncome": ("Net Income From Continuing Operations", "NetIncomeFromContinuingOperations"),
        "depreciationAndAmortization": (
            "Depreciation And Amortization",
            "DepreciationAndAmortization",
            "Depreciation Amortization Depletion",
            "DepreciationAmortizationDepletion",
            "Depreciation",
        ),
        "deferredIncomeTax": ("Deferred Income Tax", "DeferredIncomeTax", "Deferred Tax", "DeferredTax"),
        "stockBasedCompensation": ("Stock Based Compensation", "StockBasedCompensation"),
        "changeInWorkingCapital": ("Change In Working Capital", "ChangeInWorkingCapital"),
        "accountsReceivables": ("Changes In Account Receivables", "ChangesInAccountReceivables", "Change In Receivables", "ChangeInReceivables"),
        "inventory": ("Change In Inventory", "ChangeInInventory"),
        "accountsPayables": (
            "Change In Account Payable",
            "ChangeInAccountPayable",
            "Change In Payable",
            "ChangeInPayable",
            "Change In Payables And Accrued Expense",
            "ChangeInPayablesAndAccruedExpense",
        ),
        "otherWorkingCapital": ("Change In Other Working Capital", "ChangeInOtherWorkingCapital"),
        "otherNonCashItems": ("Other Non Cash Items", "OtherNonCashItems"),
        "netCashProvidedByOperatingActivities": (
            "Operating Cash Flow",
            "OperatingCashFlow",
            "Cash Flow From Continuing Operating Activities",
            "CashFlowFromContinuingOperatingActivities",
        ),
        "operatingCashFlow": (
            "Operating Cash Flow",
            "OperatingCashFlow",
            "Cash Flow From Continuing Operating Activities",
            "CashFlowFromContinuingOperatingActivities",
        ),
        "investmentsInPropertyPlantAndEquipment": (
            "Capital Expenditure",
            "CapitalExpenditure",
            "Purchase Of PPE",
            "PurchaseOfPPE",
            "Net PPE Purchase And Sale",
            "NetPPEPurchaseAndSale",
        ),
        "capitalExpenditure": (
            "Capital Expenditure",
            "CapitalExpenditure",
            "Capital Expenditure Reported",
            "CapitalExpenditureReported",
            "Purchase Of PPE",
            "PurchaseOfPPE",
        ),
        "acquisitionsNet": ("Net Business Purchase And Sale", "NetBusinessPurchaseAndSale", "Purchase Of Business", "PurchaseOfBusiness"),
        "purchasesOfInvestments": ("Purchase Of Investment", "PurchaseOfInvestment"),
        "salesMaturitiesOfInvestments": ("Sale Of Investment", "SaleOfInvestment"),
        "otherInvestingActivities": ("Net Other Investing Changes", "NetOtherInvestingChanges"),
        "netCashProvidedByInvestingActivities": (
            "Investing Cash Flow",
            "InvestingCashFlow",
            "Cash Flow From Continuing Investing Activities",
            "CashFlowFromContinuingInvestingActivities",
        ),
        "debtRepayment": ("Repayment Of Debt", "RepaymentOfDebt", "Long Term Debt Payments", "LongTermDebtPayments"),
        "netDebtIssuance": ("Net Issuance Payments Of Debt", "NetIssuancePaymentsOfDebt", "Issuance Of Debt", "IssuanceOfDebt"),
        "longTermNetDebtIssuance": ("Net Long Term Debt Issuance", "NetLongTermDebtIssuance", "Long Term Debt Issuance", "LongTermDebtIssuance"),
        "shortTermNetDebtIssuance": ("Net Short Term Debt Issuance", "NetShortTermDebtIssuance", "Short Term Debt Issuance", "ShortTermDebtIssuance"),
        "commonStockIssuance": ("Common Stock Issuance", "CommonStockIssuance", "Issuance Of Capital Stock", "IssuanceOfCapitalStock"),
        "commonStockRepurchased": ("Repurchase Of Capital Stock", "RepurchaseOfCapitalStock", "Common Stock Payments", "CommonStockPayments"),
        "dividendsPaid": ("Cash Dividends Paid", "CashDividendsPaid", "Common Stock Dividend Paid", "CommonStockDividendPaid"),
        "commonDividendsPaid": ("Common Stock Dividend Paid", "CommonStockDividendPaid", "Cash Dividends Paid", "CashDividendsPaid"),
        "preferredDividendsPaid": ("Preferred Stock Dividend Paid", "PreferredStockDividendPaid"),
        "otherFinancingActivities": ("Net Other Financing Charges", "NetOtherFinancingCharges"),
        "netCashProvidedByFinancingActivities": (
            "Financing Cash Flow",
            "FinancingCashFlow",
            "Cash Flow From Continuing Financing Activities",
            "CashFlowFromContinuingFinancingActivities",
        ),
        "effectOfForexChangesOnCash": ("Effect Of Exchange Rate Changes", "EffectOfExchangeRateChanges"),
        "netChangeInCash": ("Changes In Cash", "ChangesInCash"),
        "cashAtEndOfPeriod": ("End Cash Position", "EndCashPosition"),
        "cashAtBeginningOfPeriod": ("Beginning Cash Position", "BeginningCashPosition"),
        "freeCashFlow": ("Free Cash Flow", "FreeCashFlow"),
        "incomeTaxesPaid": ("Income Tax Paid Supplemental Data", "IncomeTaxPaidSupplementalData"),
        "interestPaid": ("Interest Paid Supplemental Data", "InterestPaidSupplementalData"),
    },
}


# DALTON-HOOK(market-data-fallback): FMP ships these as its own rows; yfinance
# gives only the inputs, so they are computed here — and only when every input
# exists, since a one-sided sum (cash alone posing as cash+investments) or a
# ratio over a missing denominator reads downstream as reported data.
_YF_COMPUTED_RATIOS: tuple[tuple[str, str], ...] = (
    ("ebitdaMargin", "ebitda"),
    ("grossProfitRatio", "grossProfit"),
    ("operatingIncomeRatio", "operatingIncome"),
    ("incomeBeforeTaxRatio", "incomeBeforeTax"),
    ("netIncomeRatio", "netIncome"),
)


def _yf_date_of(raw: Any) -> date | None:
    """Date of a Yahoo date field; None for anything unusable."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, str):
        try:
            return datetime.strptime(raw.strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _yf_month_end(d: date) -> bool:
    """Whether *d* is the last day of its calendar month."""
    return (d + timedelta(days=1)).day == 1


# DALTON-HOOK(market-data-fallback): the full date, not just its month — a
# 52/53-week calendar announces itself here (an end like 2026-01-30 never
# falls on a month-end), and month arithmetic would mislabel its quarters.
def _yf_fiscal_year_end(info: Any) -> date | None:
    """The issuer's fiscal-year end date, from Yahoo quote metadata.

    ``lastFiscalYearEnd`` is an epoch-seconds timestamp (there is no string
    month field in the live payload); its date is a fiscal year end of this
    issuer, stable in month across years. Unknown stays ``None`` rather than
    guessed as December.
    """
    if not isinstance(info, dict):
        return None
    for key in ("lastFiscalYearEnd", "fiscalYearEnd"):
        fye = _yf_date_of(info.get(key))
        if fye is not None:
            return fye
    return None


def _yf_fiscal_period(
    date_str: str, period: str, fy_end_date: date | None
) -> tuple[str | None, str | None]:
    """(period label, fiscalYear) for a statement column, on the issuer's fiscal calendar.

    Quarters are counted from the month after the fiscal year end (June-end
    MSFT: Jul-Sep is Q1) and the fiscal year is named for the calendar year it
    ends in (a 2025-09-30 column is FY2026). Without the fiscal year end date
    both are ``None`` — a calendar-year-shaped guess would silently misjoin
    against FMP rows, which carry true fiscal labels. A 52/53-week fiscal
    calendar is also ``None`` on both: its year end and quarter ends drift
    against the calendar months (a 2026-05-01 quarter reads as Q2 by month
    where the issuer calls it Q1), so the month arithmetic does not apply.
    """
    if fy_end_date is None:
        return None, None
    try:
        end = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
    except ValueError:
        return None, None
    if not _yf_month_end(fy_end_date) or not _yf_month_end(end):
        return None, None
    fy_end_month = fy_end_date.month
    if period != "quarter":
        return "FY", str(end.year)
    fiscal_year = end.year + 1 if end.month > fy_end_month else end.year
    quarter = (end.month - fy_end_month + 11) % 12 // 3 + 1
    return f"Q{quarter}", str(fiscal_year)


def _yf_column_date(col: Any) -> str:
    """A statement column's period-end date string (``2026-07-31``)."""
    return col.strftime("%Y-%m-%d") if hasattr(col, "strftime") else str(col)[:10]


def _yf_stmt_off_month_end(df: Any) -> bool:
    """Whether any period-end column of a statement DataFrame is off a month-end."""
    if df is None or getattr(df, "empty", True):
        return False
    for col in df.columns:
        try:
            end = date.fromisoformat(_yf_column_date(col))
        except ValueError:
            continue
        if not _yf_month_end(end):
            return True
    return False


def _yf_serialize_statement(
    df: Any,
    stmt_kind: str,
    *,
    symbol: str = "",
    currency: str | None = None,
    period: str = "annual",
    limit: int | None = None,
    fy_end_date: date | None = None,
) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    import pandas as pd

    field_map = _YF_FMP_STATEMENT_FIELDS.get(stmt_kind, {})
    col_pairs: list[tuple[str, Any]] = []
    for col in df.columns:
        col_pairs.append((_yf_column_date(col), col))
    col_pairs.sort(key=lambda pair: pair[0], reverse=True)
    if limit is not None and limit > 0:
        col_pairs = col_pairs[:limit]

    records: list[dict[str, Any]] = []
    for date_str, col in col_pairs:
        year_str = date_str[:4] if len(date_str) >= 4 else ""
        period_label, fiscal_year = _yf_fiscal_period(date_str, period, fy_end_date)
        rec: dict[str, Any] = {
            "date": date_str,
            "symbol": symbol,
            "reportedCurrency": currency,
            "cik": None,
            "fillingDate": None,
            "acceptedDate": None,
            "calendarYear": year_str,
            "fiscalYear": fiscal_year,
            "period": period_label,
        }
        for fmp_field, yf_labels in field_map.items():
            val_out: float | None = None
            for label in yf_labels:
                if label in df.index:
                    raw_val = df.loc[label, col]
                    if hasattr(raw_val, "iloc"):
                        raw_val = raw_val.iloc[0]
                    if raw_val is not None and not pd.isna(raw_val):
                        val_out = float(raw_val)
                        break
            rec[fmp_field] = val_out
        # DALTON-HOOK(market-data-fallback): computed fields — see
        # _YF_COMPUTED_RATIOS; each needs both sides, else None.
        if stmt_kind == "income":
            revenue = rec.get("revenue")
            for ratio_field, numer_field in _YF_COMPUTED_RATIOS:
                numerator = rec.get(numer_field)
                rec[ratio_field] = (
                    round(numerator / revenue, 6)
                    if isinstance(revenue, (int, float))
                    and revenue
                    and isinstance(numerator, (int, float))
                    else None
                )
        if stmt_kind == "balance" and rec.get("cashAndShortTermInvestments") is None:
            cash = rec.get("cashAndCashEquivalents")
            short_term = rec.get("shortTermInvestments")
            rec["cashAndShortTermInvestments"] = (
                cash + short_term
                if isinstance(cash, (int, float)) and isinstance(short_term, (int, float))
                else None
            )
        records.append(rec)
    return records


_YF_STATEMENT_ATTRS: dict[str, tuple[str, str]] = {
    "income": ("quarterly_income_stmt", "income_stmt"),
    "balance": ("quarterly_balance_sheet", "balance_sheet"),
    "cash": ("quarterly_cashflow", "cashflow"),
}
_YF_ALL_KEYS: dict[str, str] = {
    "income": "income_statement",
    "balance": "balance_sheet",
    "cash": "cash_flow",
}


def _yf_statements(
    symbol: str,
    statement_type: str,
    period: str,
    limit: int = 10,
) -> tuple[list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None, bool]:
    """Synchronous yfinance statements fetch; ``(None, False)`` when yfinance cannot serve.

    Raises nothing the caller cannot treat as a soft miss back to the 402
    error. Converts each statement DataFrame into FMP-compatible period records
    (newest-first) and slices to ``limit``. The second return says whether the
    issuer is on a 52/53-week fiscal calendar (fiscal year end or any period
    end off a calendar month-end), the reason its records carry no
    period/fiscalYear labels.
    """
    if _yf is None:
        return None, False
    disp, yf_symbol, _listing_currency = _yf_boundary(symbol)
    ticker = _yf.Ticker(yf_symbol)
    quarterly = period == "quarter"
    # DALTON-HOOK(market-data-fallback): the reporting currency is the
    # financial-currency of the statements (`financialCurrency` in Yahoo
    # metadata — the same source the main chain's `_stamp_reported_currency`
    # uses), not the listing currency a HK quote trades in; unknown stays None.
    try:
        info = ticker.info or {}
    except Exception:  # noqa: BLE001 — metadata is optional; statements may still serve
        info = {}
    if not isinstance(info, dict):
        info = {}
    financial_currency = info.get("financialCurrency")
    if not isinstance(financial_currency, str) or not financial_currency:
        financial_currency = None
    fy_end_date = _yf_fiscal_year_end(info)
    if statement_type in _YF_STATEMENT_ATTRS:
        stmt_kinds = [statement_type]
    else:  # "all"
        stmt_kinds = list(_YF_STATEMENT_ATTRS)

    try:
        fetched = [
            (
                kind,
                getattr(ticker, _YF_STATEMENT_ATTRS[kind][0 if quarterly else 1]),
            )
            for kind in stmt_kinds
        ]
        # DALTON-HOOK(market-data-fallback): a fiscal year end off a
        # month-end — or any period-end column off one, on any of the fetched
        # statements — is the 52/53-week signature. Judged on the raw
        # DataFrames before serialization and the ``limit`` slice, so no
        # column can carry a month-derived label its drifting calendar does
        # not support: a month-end year end alone is not acquittal, and the
        # serializer reaches it as unknown rather than half the columns
        # guessing.
        week_based = fy_end_date is not None and (
            not _yf_month_end(fy_end_date)
            or any(_yf_stmt_off_month_end(df) for _, df in fetched)
        )
        records = {
            kind: _yf_serialize_statement(
                df,
                kind,
                symbol=disp,
                currency=financial_currency,
                period=period,
                limit=limit,
                fy_end_date=None if week_based else fy_end_date,
            )
            for kind, df in fetched
        }
    except Exception:  # noqa: BLE001 — soft miss, the 402 error answers
        logger.warning("yfinance statements failed for %s", symbol, exc_info=True)
        return None, False
    if len(records) == 1:
        data: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] = next(
            iter(records.values())
        )
    else:
        data = {_YF_ALL_KEYS[kind]: records[kind] for kind in stmt_kinds}
    if not populated(data):
        return None, False
    return data, week_based


_YF_STATEMENTS_NOTE = (
    "FMP plan does not cover this request; statements served from yfinance "
    "(oldest-first snake_case period records; 口径与细分科目可能与 FMP 不同, "
    "unmapped fields are None). Computed from Yahoo lines, only when every "
    "input exists: ebitda_margin, gross_profit_ratio, operating_income_ratio, "
    "income_before_tax_ratio, net_income_ratio (numerator over revenue), and "
    "cash_and_short_term_investments (cash + short-term investments when no "
    "combined line)."
)
_YF_PERIODS_UNKNOWN_NOTE = (
    " period / fiscal_year 未知 (issuer fiscal-year end not available); "
    "calendar_year still carries the statement date's year."
)
# DALTON-HOOK(market-data-fallback): a 52/53-week fiscal calendar (year end or
# period ends off calendar month-ends) has quarters that drift against the
# months, so no month-derived label is published for its columns.
_YF_WEEK_BASED_NOTE = (
    " 财年为周制，period / fiscal_year 未知 (a 52/53-week fiscal calendar: the "
    "fiscal year end and period ends do not fall on calendar month-ends, so "
    "quarters cannot be counted by month); calendar_year still carries the "
    "statement date's year."
)


def _yf_periods_unknown(data: Any) -> bool:
    """Whether any served record lacks its fiscal period/fiscal-year labels."""
    groups = data.values() if isinstance(data, dict) else [data]
    for records in groups:
        if isinstance(records, list) and any(
            isinstance(r, dict) and r.get("period") is None for r in records
        ):
            return True
    return False


async def _fmp_read(disp: str, read) -> tuple[Any, dict | None]:
    """*read*'s answer from the FMP client, or the error envelope in its place.

    The one place an FMP read gets its client and its error, so a tool passes
    only what it reads.
    """
    try:
        client = await get_fmp_client()
    except Exception:  # noqa: BLE001
        return None, make_error("client_unavailable", _CLIENT_UNAVAILABLE, symbol=disp)
    try:
        return await read(client), None
    except Exception as e:  # noqa: BLE001
        return None, error_from_exception(e, _UPSTREAM_FAILED, symbol=disp)


async def _labels(read, what: str, disp: str) -> list:
    """A read that only labels an answer: its failure is logged and reads as no rows."""
    try:
        return await read or []
    except Exception as exc:  # noqa: BLE001 - the answer still stands without its labels
        logger.warning("FMP %s unavailable for %s: %s", what, disp, type(exc).__name__)
        return []


def _ordered(payload, data_type: str):
    """Apply the same order to both sources after selecting the latest periods."""
    if data_type == "key_executives":
        return payload
    if isinstance(payload, dict):
        return {section: chronological(rows) for section, rows in payload.items()}
    return chronological(payload)


async def _from_fmp(
    disp: str, read, *, data_type: str, yf_fallback=None, **extra
) -> dict:
    """Answer a tool from FMP: *read* takes the client and returns the payload."""
    payload, error = await _fmp_read(disp, read)
    if error:
        # DALTON-HOOK(market-data-fallback): a 402 is about the FMP plan, not
        # the request — no argument change fixes it, so yfinance answers
        # instead of returning an error the agent would retry blind.
        if yf_fallback is not None and error.get("error") == "plan_not_covered":
            yf_resp = await yf_fallback()
            if yf_resp is not None:
                return yf_resp
        return error
    return make_response(
        _ordered(payload or [], data_type), source=_SOURCE, symbol=disp, data_type=data_type, **extra
    )


async def _cn_first(
    disp: str, cn_read, fmp_read, *, data_type: str, yf_fallback=None, **extra
) -> dict:
    """Serve a tool from tushare for a CN listing, from FMP otherwise.

    The single definition of the cn-branch contract: gate on ``_tushare_for``
    and a configured LangAlpha Data, envelope a tushare hit with
    ``source="tushare"``, and let an empty payload fall through to FMP, read by
    *fmp_read*. A tushare error falls through too, but it is not a miss: FMP's
    rows then carry ``fallback_from``, an FMP error keeps its code with the
    tushare failure named, and an empty FMP answer becomes ``upstream_error``,
    since neither source answered. *disp* is the display spelling, so a
    canonical ``600519.XSHG`` still gates in as a CN listing.
    """
    # DALTON-HOOK(market-data-fallback): Forward yf_fallback into _from_fmp so
    # non-CN (or tushare-miss) reads still fall back to yfinance on FMP 402.
    def fmp():
        return _from_fmp(
            disp, fmp_read, data_type=data_type, yf_fallback=yf_fallback, **extra
        )

    ts = _tushare_for(disp)
    if ts is None or not await get_langalpha_data_mcp_client().ensure():
        return await fmp()
    try:
        data = await cn_read(ts)
    except httpx.HTTPError as exc:
        # An upstream miss (a 503, a 429, a dropped connection) is expected; the
        # FMP path answers instead, so one line is enough.
        failed = _http_miss(exc)
        logger.warning("LangAlpha Data %s unavailable for %s: %s", data_type, disp, failed)
    except Exception as exc:  # noqa: BLE001 — FMP answers instead
        failed = type(exc).__name__
        logger.warning("LangAlpha Data %s failed for %s", data_type, disp, exc_info=True)
    else:
        if populated(data):
            return make_response(
                _ordered(data, data_type), source=_SOURCE_TUSHARE, symbol=disp, data_type=data_type, **extra
            )
        return await fmp()
    answer = await fmp()
    if "error" in answer:
        return {**answer, "detail": f"{_CN_FAILED} ({failed}) and FMP did too: {answer['detail']}"}
    if not populated(answer["data"]):
        return make_error(
            "upstream_error",
            f"{_CN_FAILED} ({failed}) and FMP has no rows for this listing",
            symbol=disp,
        )
    return {**answer, "fallback_from": _SOURCE_TUSHARE}


_OUT_GET_FINANCIAL_STATEMENTS = output_model(
    "GetFinancialStatementsOut",
    market_envelope_schema(
        {"anyOf": [RECORDS, record_sections("income_statement", "balance_sheet", "cash_flow")]},
        frame=("symbol",),
        echo={"data_type": STR, "statement_type": STR, "period": STR, **_FALLBACK},
    ),
)


# DALTON-HOOK(market-data-fallback): route US statements to researchdata's
# SEC data first (primary-source, free); yfinance answers HK/A-share and any
# FMP plan gap.
@mcp.tool(annotations=READ_ONLY)
async def get_financial_statements(
    symbol: Ticker,
    statement_type: Literal["income", "balance", "cash", "all"] = "all",
    period: Literal["annual", "quarter"] = "annual",
    limit: int = 10,
) -> _OUT_GET_FINANCIAL_STATEMENTS:
    """Fetch raw historical financial statements for trend analysis or model
    building. statement_type="all" returns income, balance sheet, and cash flow.
    US: prefer SEC data finance(route="sec", operation="financials") (primary,
    free); HK/A-share: yfinance statement tools.

    Args:
        symbol: Ticker, e.g. "AAPL", "0700.HK", "600519.SH".
        statement_type: "income" | "balance" | "cash" | "all".
        period: "annual" | "quarter".
        limit: Number of periods (default 10).

    Returns:
        dict: {symbol, currency?, count, data, units, source, data_type, statement_type, period,
        fallback_from?}. One statement_type → a list of period records; "all" →
        {income_statement, balance_sheet, cash_flow} lists with count the total.
        Fields include date, revenue, net_income, eps, total_assets,
        operating_cash_flow. date is "YYYY-MM-DD"; records are oldest first.
        fallback_from: source that failed before FMP answered. On error:
        {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)

    async def _cn_statements(ts: LangAlphaDataCnFinancialSource):
        if statement_type == "income":
            return await ts.get_income_statements(disp, period=period, limit=limit)
        if statement_type == "balance":
            return await ts.get_balance_sheets(disp, period=period, limit=limit)
        if statement_type == "cash":
            return await ts.get_cash_flows(disp, period=period, limit=limit)
        income, balance, cash = await asyncio.gather(  # "all"
            ts.get_income_statements(disp, period=period, limit=limit),
            ts.get_balance_sheets(disp, period=period, limit=limit),
            ts.get_cash_flows(disp, period=period, limit=limit),
        )
        return {"income_statement": income, "balance_sheet": balance, "cash_flow": cash}

    async def _fmp_statements(client):
        if statement_type == "income":
            return await client.get_income_statement(api, period=period, limit=limit)
        if statement_type == "balance":
            return await client.get_balance_sheet(api, period=period, limit=limit)
        if statement_type == "cash":
            return await client.get_cash_flow(api, period=period, limit=limit)
        income = await client.get_income_statement(api, period=period, limit=limit)  # "all"
        balance = await client.get_balance_sheet(api, period=period, limit=limit)
        cash_flow = await client.get_cash_flow(api, period=period, limit=limit)
        return {
            "income_statement": income or [],
            "balance_sheet": balance or [],
            "cash_flow": cash_flow or [],
        }

    async def _yf_statements_mcp():
        yf_data, week_based = await asyncio.to_thread(
            _yf_statements, disp, statement_type, period, limit
        )
        if yf_data is None:
            return None
        note = _YF_STATEMENTS_NOTE
        # DALTON-HOOK(market-data-fallback): say so in the note rather
        # than guessing calendar-shaped period labels.
        if _yf_periods_unknown(yf_data):
            note += _YF_WEEK_BASED_NOTE if week_based else _YF_PERIODS_UNKNOWN_NOTE
        return make_response(
            _ordered(yf_data, "financial_statements"),
            source="yfinance",
            symbol=disp,
            data_type="financial_statements",
            statement_type=statement_type,
            period=period,
            note=note,
        )

    return await _cn_first(
        disp,
        _cn_statements,
        _fmp_statements,
        data_type="financial_statements",
        yf_fallback=_yf_statements_mcp,
        statement_type=statement_type,
        period=period,
    )


_OUT_GET_FINANCIAL_RATIOS = output_model(
    "GetFinancialRatiosOut",
    market_envelope_schema(
        record_sections("key_metrics", "ratios"),
        frame=("symbol",),
        echo={"data_type": STR, "period": STR, **_FALLBACK},
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_financial_ratios(
    symbol: Ticker,
    period: Literal["annual", "quarter"] = "annual",
    limit: int = 10,
) -> _OUT_GET_FINANCIAL_RATIOS:
    """Fetch raw historical key metrics and financial ratios.

    Args:
        symbol: Ticker, e.g. "AAPL", "0700.HK", "600519.SH".
        period: "annual" | "quarter".
        limit: Number of periods (default 10).

    Returns:
        dict: {symbol, count, data, units, source, data_type, period, fallback_from?}.
        data is {key_metrics, ratios}: period records, oldest first.
        key_metrics fields: market_cap, enterprise_value, ev_to_ebitda, ev_to_sales,
        free_cash_flow_yield. ratios fields: net_profit_margin, return_on_equity,
        current_ratio, debt_to_equity_ratio, price_to_earnings_ratio. source "tushare"
        rows lack both lists' price-based fields. date is "YYYY-MM-DD". A
        quarter row's flow-based fields cover that quarter alone; its P/E
        fields annualize the quarter's EPS (x4). fallback_from: source that
        failed before FMP answered. On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)

    async def _cn_ratios(ts: LangAlphaDataCnFinancialSource):
        key_metrics, ratios = await asyncio.gather(
            ts.get_key_metrics_periods(disp, period=period, limit=limit),
            ts.get_ratios_periods(disp, period=period, limit=limit),
        )
        return {"key_metrics": key_metrics, "ratios": ratios}

    async def _fmp_ratios(client):
        key_metrics = await client.get_key_metrics(api, period=period, limit=limit)
        ratios = await client.get_financial_ratios(api, period=period, limit=limit)
        return {"key_metrics": key_metrics or [], "ratios": ratios or []}

    # CN rows carry the accounting half only: LangAlpha Data prices no period, so
    # they have no marketCap, enterpriseValue or priceToEarningsRatio, and FMP's
    # are not mixed in to stand for them.
    return await _cn_first(
        disp, _cn_ratios, _fmp_ratios, data_type="financial_ratios", period=period
    )


_OUT_GET_GROWTH_METRICS = output_model(
    "GetGrowthMetricsOut",
    market_envelope_schema(
        record_sections("financial_growth", "income_statement_growth"),
        frame=("symbol",),
        echo={"data_type": STR, "period": STR, **_FALLBACK},
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_growth_metrics(
    symbol: Ticker,
    period: Literal["annual", "quarter"] = "annual",
    limit: int = 10,
) -> _OUT_GET_GROWTH_METRICS:
    """Fetch raw historical growth rates.

    Args:
        symbol: Ticker, e.g. "AAPL", "0700.HK", "600519.SH".
        period: "annual" | "quarter".
        limit: Number of periods (default 10).

    Returns:
        dict: {symbol, count, data, units, source, data_type, period, fallback_from?}.
        data is {financial_growth, income_statement_growth}, each a list, oldest
        first. Both include date ("YYYY-MM-DD"), revenue_growth, net_income_growth
        and eps_growth as fractions (0.1 = 10%). Quarterly growth compares consecutive
        quarters. count sums both lists. fallback_from identifies a failed source.
        On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)

    async def _fmp_growth(client):
        financial_growth = await client.get_financial_growth(api, period=period, limit=limit)
        income_growth = await client.get_income_statement_growth(api, period=period, limit=limit)
        return {
            "financial_growth": financial_growth or [],
            "income_statement_growth": income_growth or [],
        }

    return await _cn_first(
        disp,
        lambda ts: ts.get_growth_periods(disp, period=period, limit=limit),
        _fmp_growth,
        data_type="growth_metrics",
        period=period,
    )


_MAX_RATING_ROWS = 100
_OUT_GET_ANALYST_RATINGS = output_model(
    "GetAnalystRatingsOut",
    market_envelope_schema(
        record_sections("target_consensus", "rating_counts", "rating_actions", "price_targets"),
        frame=("symbol",),
        echo={
            "currency": described(
                STR,
                "ISO 4217 currency of the price targets; omitted when the"
                " listing's venue is unknown.",
            ),
            "data_type": STR,
        },
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_analyst_ratings(
    symbol: Ticker,
    limit: int = 50,
) -> _OUT_GET_ANALYST_RATINGS:
    """Fetch analyst views: consensus price target, monthly rating counts, and
    each firm's rating changes and price targets. Firm lists are mostly US
    listings.

    Args:
        symbol: Ticker, e.g. "AAPL", "TSM".
        limit: Rows per list, 1 to 100.

    Returns:
        dict: {symbol, currency?, count, data, units, source, data_type}. data is
        {target_consensus, rating_counts, rating_actions, price_targets}, lists
        oldest first; count sums them. target_consensus: at most one row
        {high, low, median, mean}. rating_counts, monthly: date, strong_buy,
        buy, hold, sell, strong_sell. rating_actions: date, grading_company,
        previous_grade, new_grade, action. price_targets: date, analyst_company,
        price_target, price_when_posted, news_title, news_url.
        Prices in currency, dates "YYYY-MM-DD". On error: {error: <code>,
        detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, _MAX_RATING_ROWS, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)
    places = minor_unit_places(symbol)
    ref = _equity_ref(symbol)

    def cut(rows):
        return (rows or [])[:limit]

    async def _views(client):
        consensus, counts, actions, targets = await asyncio.gather(
            client.get_price_target_consensus(api),
            client.get_grades_historical(api, limit=limit),
            client.get_stock_grades(api, limit=limit),
            client.get_price_target_news(api, limit=limit),
        )
        return {
            "target_consensus": target_consensus(consensus or [], places),
            # FMP answers every grade whatever limit asks for, so each list is cut here.
            "rating_counts": rating_counts(cut(counts)),
            "rating_actions": rating_actions(cut(actions)),
            "price_targets": price_targets(cut(targets), places, ref.tz if ref else None),
        }

    return await _from_fmp(
        disp,
        _views,
        data_type="analyst_ratings",
        currency=listing_currency(ref),
    )


_OUT_GET_ANALYST_ESTIMATES = output_model(
    "GetAnalystEstimatesOut",
    market_envelope_schema(
        RECORDS,
        frame=("symbol",),
        echo={
            "currency": described(
                STR,
                "ISO 4217 currency of every estimate: the issuer's reporting"
                " currency; omitted when no statement names it.",
            ),
            "data_type": STR,
            "period": STR,
        },
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_analyst_estimates(
    symbol: Ticker,
    period: Literal["annual", "quarter"] = "annual",
    limit: int = 10,
) -> _OUT_GET_ANALYST_ESTIMATES:
    """Fetch consensus analyst estimates by fiscal period for revenue, EBITDA,
    EBIT, net income, SG&A and EPS. Past periods keep their final consensus.

    Args:
        symbol: Ticker, e.g. "AAPL", "0700.HK", "600519.SH".
        period: "annual" | "quarter" (a half-yearly reporter's are half-years).
        limit: Periods back from the furthest one estimated, often years out
            (default 10).

    Returns:
        dict: {symbol, currency?, count, data, units, source, data_type, period}. data:
        list, earliest period end first, of date (period end, "YYYY-MM-DD"),
        revenue_avg, revenue_low, revenue_high, the same for ebitda, ebit,
        net_income, sga_expense and eps, num_analysts_revenue, num_analysts_eps.
        Figures are in currency (the filings') and EPS on the statements'
        per-share basis; null means no estimate. On error: {error: <code>,
        detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)
    answer, error = await _fmp_read(disp, lambda client: asyncio.gather(
        client.get_analyst_estimates(api, period=period, limit=limit),
        _labels(client.get_income_statement(api, period="annual", limit=1), "income statement", disp),
    ))
    if error:
        return error
    rows, statements = answer
    return make_response(
        chronological(estimate_rows(rows or [])),
        source=_SOURCE,
        symbol=disp,
        currency=(statements or [{}])[0].get("reportedCurrency"),
        data_type="analyst_estimates",
        period=period,
    )


_OUT_GET_EARNINGS_SURPRISES = output_model(
    "GetEarningsSurprisesOut",
    market_envelope_schema(
        RECORDS,
        frame=("symbol",),
        echo={
            "currency": described(
                STR,
                "ISO 4217 currency of the EPS and revenue figures; present"
                " only for a US listing that files in US dollars.",
            ),
            "data_type": STR,
        },
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_earnings_surprises(
    symbol: Ticker,
    limit: int = 12,
) -> _OUT_GET_EARNINGS_SURPRISES:
    """Fetch each report's EPS and revenue against the consensus estimate
    before it, and the next scheduled report.

    Args:
        symbol: Ticker, e.g. "AAPL", "0700.HK".
        limit: Reports, the next scheduled one included (default 12).

    Returns:
        dict: {symbol, currency?, count, data, units, source, data_type}. data: list,
        oldest first, of date (announcement day), fiscal_date_ending (end of
        the quarter or half-year reported; null if still to come or
        unmatched), eps_actual, eps_estimated, revenue_actual, revenue_estimated;
        actuals are null for a report to come. EPS is the consensus basis,
        which often leaves out one-time items, unlike statement eps_diluted.
        currency is present only for a US listing that files in US dollars.
        Dates are "YYYY-MM-DD". On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)
    answer, error = await _fmp_read(disp, lambda client: asyncio.gather(
        client.get_earnings_report(api, limit=limit),
        # Two periods past the oldest report, so each finds its period end.
        _labels(client.get_income_statement(api, period="quarter", limit=limit + 2), "income statement", disp),
    ))
    if error:
        return error
    reports, statements = answer
    # FMP gives a US listing's figures in US dollars only when it also files in
    # them: a foreign issuer's rows mix dollar estimates with home-currency actuals.
    files_in_usd = bool(statements) and statements[0].get("reportedCurrency") == "USD"
    return make_response(
        chronological(surprise_rows(reports or [], statements)),
        source=_SOURCE,
        symbol=disp,
        currency="USD" if symbol_market(disp) == "us" and files_in_usd else None,
        data_type="earnings_surprises",
    )


_OUT_GET_INSIDER_TRADES = output_model(
    "GetInsiderTradesOut",
    market_envelope_schema(
        record_sections("trades", "stats"),
        frame=("symbol",),
        echo={"data_type": STR},
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_insider_trades(
    symbol: Ticker,
    limit: int = 50,
) -> _OUT_GET_INSIDER_TRADES:
    """Fetch insider transactions from SEC Form 4 filings, with quarterly totals.
    HK and A-share listings return empty lists.

    Args:
        symbol: Ticker, e.g. "AAPL".
        limit: Number of recent transactions (default 50).

    Returns:
        dict: {symbol, count, data, units, source, data_type}. data is {trades, stats},
        oldest first by filing date and quarter. count sums both lists.
        trades: filing_date, transaction_date, reporting_name, transaction_type,
        securities_transacted, price (null when the filing states none). Only
        "P-Purchase" and "S-Sale" are open-market trades; others are awards,
        exercises or tax withholding.
        stats, one row per calendar quarter: year, quarter, total_purchases,
        total_sales (counts of P and S trades), total_acquired, total_disposed
        (shares, all transaction types).
        dates are "YYYY-MM-DD". On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    if refused := limit_error(limit, symbol=disp):
        return refused
    api = _fmp_symbol(symbol)
    try:
        client = await get_fmp_client()
    except Exception:  # noqa: BLE001
        return make_error("client_unavailable", _CLIENT_UNAVAILABLE, symbol=disp)

    try:
        trades = await client.get_insider_trades(api, limit=limit)
        stats = await client.get_insider_trade_stats(api)

        return make_response(
            {
                "trades": chronological(trades or [], "filingDate"),
                "stats": sorted(stats or [], key=lambda r: (str(r.get("year")), str(r.get("quarter")))),
            },
            source=_SOURCE,
            symbol=disp,
            data_type="insider_trades",
        )

    except Exception as e:  # noqa: BLE001
        return error_from_exception(e, _UPSTREAM_FAILED, symbol=disp)


register_ownership_tools(mcp)


_OUT_GET_DIVIDENDS_AND_SPLITS = output_model(
    "GetDividendsAndSplitsOut",
    market_envelope_schema(
        record_sections("dividends", "splits"),
        frame=("symbol",),
        echo={"data_type": STR, **_FALLBACK},
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_dividends_and_splits(
    symbol: Ticker,
) -> _OUT_GET_DIVIDENDS_AND_SPLITS:
    """Fetch historical dividend payments and stock splits.

    Args:
        symbol: Ticker — US "AAPL", HK "0700.HK", A-share "600519.SH".

    Returns:
        dict: {symbol, count, data, units, source, data_type, fallback_from?}. data is
        {dividends, splits}, each a list, oldest first; count is the total
        across both. dividends fields: date, record_date, payment_date,
        declaration_date, adj_dividend (split-adjusted), dividend (as paid), dividend_yield
        (0.0034 = 0.34%), frequency. splits fields: date, numerator,
        denominator.  date is "YYYY-MM-DD".
        fallback_from: source that failed before FMP answered. On error:
        {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    api = _fmp_symbol(symbol)

    async def _fmp_dividends(client):
        dividends = await client.get_dividends(api)
        splits = await client.get_splits(api)
        return {"dividends": dividends or [], "splits": splits or []}

    return await _cn_first(
        disp,
        lambda ts: ts.get_dividends(disp),
        _fmp_dividends,
        data_type="dividends_and_splits",
    )


_OUT_GET_SHARES_FLOAT = output_model(
    "GetSharesFloatOut",
    market_envelope_schema(
        RECORDS,
        frame=("symbol",),
        echo={"data_type": STR, **_FALLBACK},
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_shares_float(
    symbol: Ticker,
) -> _OUT_GET_SHARES_FLOAT:
    """Fetch shares float, outstanding shares, and float percentage.

    Args:
        symbol: Ticker — US "AAPL", HK "0700.HK", A-share "600519.SH".

    Returns:
        dict: {symbol, count, data, units, source, data_type, fallback_from?}. data is
        a list, oldest first. Fields: symbol, date, free_float_fraction
        (0.998 = 99.8%), float_shares, outstanding_shares; an ADR counts
        ADS units, not ordinary shares. date is "YYYY-MM-DD": the day FMP
        refreshed the record, not the as-of date of the counts, which can be
        months older; an A-share row's date is the trading day of its counts.
        fallback_from: source that failed
        before FMP answered. On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    api = _fmp_symbol(symbol)

    async def _fmp_float(client):
        # FMP stamps the row with its refresh time; the contract is a bare date.
        return [
            {**row, "date": str(row["date"])[:10]} if row.get("date") else row
            for row in await client.get_shares_float(api) or []
        ]

    return await _cn_first(
        disp,
        lambda ts: ts.get_shares_float(disp),
        _fmp_float,
        data_type="shares_float",
    )


_OUT_GET_KEY_EXECUTIVES = output_model(
    "GetKeyExecutivesOut",
    market_envelope_schema(
        RECORDS,
        frame=("symbol",),
        echo={"data_type": STR, **_FALLBACK},
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_key_executives(
    symbol: Ticker,
) -> _OUT_GET_KEY_EXECUTIVES:
    """Fetch key executives with title and compensation — identify the
    management team or compare executive pay across peers.

    Args:
        symbol: Ticker — US "AAPL", HK "0700.HK", A-share "600519.SH".

    Returns:
        dict: {symbol, count, data, units, source, data_type, fallback_from?}. data is
        a list of executive records; count is the record total. Fields: name,
        title, pay, currency_pay, gender, year_born, title_since. pay is an integer in currency_pay units; not
        time-ordered. fallback_from: source that failed before FMP answered.
        On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    api = _fmp_symbol(symbol)

    return await _cn_first(
        disp,
        lambda ts: ts.get_key_executives(disp),
        lambda client: client.get_key_executives(api),
        data_type="key_executives",
    )


_OUT_GET_TECHNICAL_INDICATOR = output_model(
    "GetTechnicalIndicatorOut",
    market_envelope_schema(
        RECORDS,
        frame=("symbol", "interval", "currency", "timezone"),
        echo={
            "data_type": STR,
            "asset_class": STR,
            "indicator": STR,
            "lookback": described(INT, "Indicator lookback in bars."),
            "period": described(INT, "Legacy echo of lookback."),
            "timeframe": described(STR, "Legacy echo of interval."),
            **BAR_LABELS,
        },
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def get_technical_indicator(
    symbol: Ticker,
    indicator: Annotated[str, Field(examples=["rsi"], json_schema_extra={"enum": list(_INDICATORS)})],
    lookback: int = 14,
    interval: StockInterval = "1day",
) -> _OUT_GET_TECHNICAL_INDICATOR:
    """Fetch a technical indicator over OHLCV bars.

    Args:
        symbol: Ticker, e.g. "AAPL", "0700.HK", "600519.SH".
        indicator: rsi, ema, sma, wma, adx, williams, dema, tema, standardDeviation.
        lookback: Number of bars per calculation.
        interval: 1min|5min|15min|30min|1hour|4hour|1day.

    Returns:
        dict: {symbol, interval, currency?, timezone?, count, data, units, source,
        data_type, indicator, lookback, price_treatment, in_progress?}. data:
        {date, open, high, low, close, volume, <indicator>} rows, oldest first.
        Index prices in points, others in major currency units.
        Exchange-local date "YYYY-MM-DD[THH:MM:SS]".
        price_treatment:
        raw|split_adjusted|dividend_adjusted. in_progress: date of a forming
        bar. On error: {error: <code>, detail, symbol}.
    """
    disp = _canonical(symbol)
    canonical, err = resolve_interval(interval, STOCK_INTERVALS, symbol=disp)
    if err is not None:
        return err
    key = indicator.strip().lower()
    indicator = "standardDeviation" if key in {"standarddeviation", "standard_deviation"} else key
    if indicator not in _INDICATORS:
        return make_error(
            "invalid_argument", f"indicator must be one of {', '.join(_INDICATORS)}.",
            symbol=disp, supported=list(_INDICATORS),
        )
    if lookback < 1:
        return make_error("invalid_argument", "lookback must be at least 1.", symbol=disp)
    api = _fmp_symbol(symbol)
    try:
        client = await get_fmp_client()
    except Exception:  # noqa: BLE001
        return make_error("client_unavailable", _CLIENT_UNAVAILABLE, symbol=disp)

    ref = _equity_ref(symbol)
    try:
        data = await client.get_technical_indicator(
            api, indicator=indicator, period=lookback, timeframe=canonical
        )
        rows = data or []
        if canonical == "1day":
            # FMP stamps a daily row with a midnight time; the contract is a bare date.
            rows = [
                {**row, "date": str(row["date"])[:10]}
                if isinstance(row, dict) and row.get("date") else row
                for row in rows
            ]
        places = minor_unit_places(symbol) or price_places(api, "commodity")
        if places:
            fields = ["open", "high", "low", "close"]
            if indicator not in {"rsi", "williams", "adx"}:
                fields.append(indicator)
            rows = [
                {**row, **{k: scale_price(row[k], places) for k in fields if k in row}}
                for row in rows
            ]
        rows = chronological(rows)
        newest = rows[-1].get("date") if rows else None

        return make_response(
            rows,
            source=_SOURCE,
            symbol=disp,
            data_type="technical_indicator",
            indicator=indicator,
            interval=canonical,
            lookback=lookback,
            currency=listing_currency(ref),
            timezone=ref.tz if ref else None,
            period=lookback,
            timeframe=canonical,
            **({"asset_class": "index"} if ref and ref.asset_class == AssetClass.INDEX else {}),
            **series_labels(_SOURCE, ref, canonical, newest),
        )

    except Exception as e:  # noqa: BLE001
        return error_from_exception(e, _UPSTREAM_FAILED, symbol=disp)


if __name__ == "__main__":
    # DALTON-HOOK(standalone-core): hide hosted-SEC-store-only ownership tools unless hosted access is completely configured
    prune_hosted_only_tools(mcp)
    mcp.run(transport="stdio")
