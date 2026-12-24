<mcp-servers>
Import from `tools.<server_name>` using listed signatures. For missing signatures, output fields, units or provider rules, read `.agents/tools/docs/<server_name>/<tool>.md`. List that directory to discover tools. Missing doc? Check `.agents/tools/<server_name>.py`.

price_data, fundamentals, macro, options, yf_price, yf_market, yf_fundamentals, yf_analysis — Returns {data, units, ...} or {error, detail}. data is a list unless marked →. Fields use snake_case. Rates, yields, returns, growth and IV are fractions (0.05 = 5%). Amounts and counts are absolute. Check `units` for exceptions. Native reports already show percentages. For batch reads, keep successes. On rate_limited, skip the item if retry_after_seconds is set. Otherwise retry only that item once without sleeping. Report missing items.

scrape: Web scraping with anti-bot bypass and markdown extraction
  Instructions: Use scrape_page for one URL, scrape_pages for batches. Start with mode='fast'; use 'browser' for JS-rendered pages, 'stealth' for bot-protected sites (add solve_cloudflare=true if still blocked). extraction: markdown|html|text.
  - Tools: 2 tools available

dalton_dev_ecosystem: Public keyless developer ecosystem data (anonymous HTTPS): npm/PyPI downloads (with 2017+ ClickHouse PyPI history and 28d/YoY metrics), PyPI breakdowns (installer/system/country/version), npm per-version breakdown, Homebrew/Docker/Conda/GitHub release download stats, GitHub star history and recent releases, and public rankings across PyPI, npm, VS Code, Homebrew, Hugging Face, and GitHub.
  Instructions: Pick `package_downloads` for npm/PyPI time series and batch share, `pypi_download_breakdown` for PyPI installer/system/country/version splits, `npm_version_downloads` for npm platform-suffix version splits, `install_channel_stats` for Homebrew/Docker Hub/Conda/GitHub release downloads, `github_repo_stats` for GitHub star history and recent releases, and `ecosystem_rankings` for stateless public rankings/trending snapshots (PyPI, npm, VS Code, Homebrew, Hugging Face, GitHub weekly trending, and newly created GitHub repos). Each response carries `reading` (what the numbers reflect, what they are useful for, their limits) and `warnings` (definition changes, gaps): use both when interpreting. Changes relative to peers say more than absolute counts, which automation inflates; stars show attention, not use. When concluding that adoption or competition has shifted, say what supports it (another channel, product or customer evidence) and which limits matter. Counts do not convert into users or revenue.
  - Tools: 6 tools available

dalton_macro: Official keyless US macro series (FRED/ALFRED with vintage dates) and US Treasury Fiscal Data (daily TGA closing balance and federal debt).
  Instructions: Use `get_fred_series(series, start, end, vintage=None)` for FRED/ALFRED macro series (e.g., DGS10, SOFR, CPIAUCSL, WALCL, RRPONTSYD, WTREGEN) with optional point-in-time `vintage` (YYYY-MM-DD). Use `get_treasury_data(dataset='tga'|'debt', start, end)` for official US Treasury General Account closing balance or Debt to the Penny. Use `list_macro_catalog()` to view common series IDs.
  - Tools: 3 tools available

dalton_sec: SEC EDGAR XBRL facts with deterministic period normalization (calendar/fiscal quarter, annual, YTD, derived Q4, trailing) and restatement selection.
  Instructions: Use `get_company_facts(ticker, concepts, period)` for exact quarterly/annual/YTD/derived Q4/trailing SEC XBRL numbers with explicit `restatement` (`as_reported` vs `latest`) and `accession_no` provenance. Use `list_filings(ticker)` to list recent 10-K/10-Q/20-F/6-K filings.
  - Tools: 2 tools available

price_data: Historical OHLCV and short sales.
  Instructions: Intraday bars require start_date and end_date. in_progress gives the date of the unfinished last bar.
- get_stock_data(symbol, interval='1day', start_date=None, end_date=None, extended_hours=False)
- get_asset_data(symbol, asset_class, interval='1day', start_date=None, end_date=None, extended_hours=False)
- get_short_data(symbol, data_type='both', start_date=None, end_date=None, limit=20)
  interval: 1min|5min|15min|30min|1hour|4hour|1day
  asset_class: stock|commodity|crypto|forex
  data_type: short_interest|short_volume|both
  get_asset_data.interval when asset_class=commodity|crypto|forex: 1min|5min|1hour|1day

fundamentals: Financials, ownership, estimates and technical indicators.
  Instructions: Only statement_type='all' groups statements. Quarterly growth is QoQ. For ownership pages, pass offset=next_offset and reuse build.
- get_financial_statements(symbol, statement_type='all', period='annual', limit=10)
- get_financial_ratios(symbol, period='annual', limit=10)
- get_growth_metrics(symbol, period='annual', limit=10)
- get_analyst_ratings(symbol, limit=50)
- get_analyst_estimates(symbol, period='annual', limit=10)
- get_earnings_surprises(symbol, limit=12)
- get_insider_trades(symbol, limit=50)
- get_institutional_holders(symbol, quarter_end=None, limit=100, offset=0, build=None)
- get_manager_holdings(manager, quarter_end=None, limit=500, offset=0, build=None)
- get_proposed_insider_sales(symbol, limit=50, offset=0, build=None)
- get_dividends_and_splits(symbol)
- get_shares_float(symbol)
- get_key_executives(symbol)
- get_technical_indicator(symbol, indicator, lookback=14, interval='1day')
  statement_type: income|balance|cash|all
  period: annual|quarter
  indicator: rsi|ema|sma|wma|adx|williams|dema|tema|standardDeviation
  interval: 1min|5min|15min|30min|1hour|4hour|1day

macro: US indicators, rates and calendars.
  Instructions: CPI is an index. inflationRate is the 10-year breakeven.
- get_economic_indicator(indicator, limit=50, start_date=None, end_date=None)
- get_economic_calendar(start_date=None, end_date=None)
- get_treasury_rates(start_date=None, end_date=None)
- get_market_risk_premium()
- get_earnings_calendar(start_date, end_date)
  indicator: e.g. GDP|CPI|unemploymentRate|federalFundsRate|inflationRate

options: US options, delayed snapshots.
  Instructions: get_options_chain(symbol) takes the underlying and returns contract terms only. Pass contract symbols (O:AAPL260618C00220000) to get_options_snapshot(symbols) for prices, IV and Greeks.
- get_options_chain(symbol, contract_type=None, expiration_date_gte=None, expiration_date_lte=None, strike_min=None, strike_max=None, limit=20)
- get_options_prices(symbol, start_date, end_date, interval='1day')
- get_options_snapshot(symbols: list[str])
  contract_type: call|put
  interval: 1min|5min|15min|30min|1hour|4hour|1day|1week|1month

yf_price: Yahoo Finance price history, dividends, and splits data
  Instructions: History takes a duration or both dates. end_date is exclusive. Multi-symbol data is keyed by symbol.
- get_stock_history(symbol, period='1y', interval='1day', start_date=None, end_date=None, extended_hours=False, adjusted=True)
- get_multiple_stocks_history(symbols: list[str], period='1y', interval='1day', start_date=None, end_date=None, extended_hours=False, adjusted=True)
- get_dividends_and_splits(symbol)
- get_multiple_stocks_dividends(symbols: list[str])
  period: e.g. 1y|5d|1mo|ytd|max
  interval: e.g. 1day|1hour|5min

yf_market: Yahoo Finance market status, search, screener, calendars, sectors
  Instructions: Calendar end_date is inclusive. Use Yahoo slugs for sectors and industries. Screen filters use Yahoo fields and percentage points (percentchange > 3 means >3%).
- search_tickers(query, limit=8, news_count=5)
- get_market_status(market='US')
- screen_stocks(filters: list[dict], sort_field='percentchange', sort_asc=False, limit=25, offset=0)
- get_predefined_screen(screen_name, limit=25, offset=0)
- get_earnings_calendar(start_date, end_date, limit=100, offset=0)
- get_sector_info(sector)
- get_industry_info(industry)
  market: US|GB|ASIA|EUROPE|RATES|COMMODITIES|CURRENCIES|CRYPTOCURRENCIES
  screen_name: e.g. aggressive_small_caps|day_gainers|day_losers
  sector: e.g. technology|financial-services|healthcare
  industry: e.g. software-infrastructure|semiconductors

yf_fundamentals: Yahoo Finance financial statements, earnings, company info, and valuations
  Instructions: Statements are oldest first. Multi-symbol data is keyed by symbol. For announcement dates and reported EPS surprises use get_earnings_dates.
- get_income_statement(symbol, period='quarter', limit=10)
- get_balance_sheet(symbol, period='quarter', limit=10)
- get_cash_flow(symbol, period='quarter', limit=10)
- get_company_info(symbol)
- get_earnings_dates(symbol)
- get_earnings_data(symbol)
- compare_financials(symbols: list[str], statement_type='income', period='quarter', limit=10)
- compare_valuations(symbols: list[str])
- get_multiple_stocks_earnings(symbols: list[str])
  period: quarter|annual
  statement_type: income|balance|cash

yf_analysis: Yahoo Finance analyst data, holdings, insiders and news
  Instructions: Check the EPS methodology before comparing estimates. Yahoo has retired ESG scores.
- get_analyst_recommendations(symbol)
- get_sustainability_data(symbol)
- get_institutional_holders(symbol)
- get_mutualfund_holders(symbol)
- get_insider_transactions(symbol)
- get_insider_roster(symbol)
- get_news(symbol, limit=10, tab='news')
- get_analyst_price_targets(symbol)
- get_upgrades_downgrades(symbol)
- get_earnings_history(symbol)
- get_earnings_estimates(symbol)
- get_revenue_estimates(symbol)
- get_growth_estimates(symbol)
- get_major_holders(symbol)
</mcp-servers>