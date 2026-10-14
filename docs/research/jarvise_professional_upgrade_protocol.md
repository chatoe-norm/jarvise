# Jarvise System Context: Professional Skill Upgrade Protocol

## 1. System Objective
This document outlines the protocol to upgrade the Jarvise Autonomous Trader from a standard retail analytics baseline to an Institutional/Professional grade system. It dictates the integration of advanced on-chain, microstructure, and alternative data pipelines while strictly adhering to the Core Operating Doctrine (Capital Preservation).

## 2. Advanced Data Integration (Phase: Professional Edge)

### 2.1 On-Chain & Smart Money Tracking (Fund Flow Analysis)
*   **Nansen API:** Integrate to track "Smart Money" movements. Monitor VC and whale accumulation/distribution phases.
*   **Arkham Intelligence API:** Utilize for On-chain Forensics.
    *   *Actionable Logic:* Flag massive institutional transfers to/from Centralized Exchanges (CEXs). Treat large inflows to CEXs as impending sell pressure (Caution -> FLAT) and outflows as buy pressure (Confidence Boost).

### 2.2 Institutional Microstructure & Order Flow
*   **Kaiko:** Integrate for high-fidelity, tick-by-tick data and historical Order Book snapshots.
    *   *Actionable Logic:* Use Kaiko data to calculate exact historical slippage and spread costs for highly accurate Expected Value (EV) backtesting.
*   **Coinalyze:** Connect for Aggregated Cumulative Volume Delta (CVD) and Futures Open Interest (OI) across multiple exchanges.
    *   *Actionable Logic:* Detect impending Liquidation Cascades. Spot price breakouts must be validated by supporting CVD to prevent trap entries.

### 2.3 Alternative Data, Sentiment, and Macro
*   **LunarCrush:** Fetch real-time Social Sentiment and Social Volume metrics.
    *   *Actionable Logic:* Implement a "Hype Filter". If a token exhibits extreme social volume without solid price structure confirmation, veto the trade (FLAT).
*   **NewsRiver / The Tie:** Integrate AI-parsed news sentiment feeds for reactive trading during macro events.
*   **FRED API (Federal Reserve Economic Data):** Monitor US macroeconomic releases (e.g., CPI, FOMC).
    *   *Actionable Logic:* Hardcode a pause (FLAT mode) during scheduled high-impact macro events until the ATR (Average True Range) volatility normalizes.

## 3. Data Pipeline & Infrastructure Architecture
To handle institutional-grade data, the system architecture must be upgraded:
*   **Workflow Automation (n8n):** Deploy `n8n` to orchestrate multi-source API calls, manage rate limits, and map complex JSON responses into a unified schema for the Jarvise analyzer.
*   **Data Warehouse (PostgreSQL):** Migrate from lightweight local storage (SQLite) to PostgreSQL.
    *   *Requirement:* Ensure robust storage of time-series tick data, trade logs, and indicator states. This is mandatory for running multi-variable, walk-forward backtests.
*   **Cron & Scheduling:** Separate data ingestion threads from execution threads to ensure zero latency during trade execution.

## 4. Updates to Core Operating Doctrine
*   **EV Validation Rule Update:** EV ($EV = (Win\% \times AvgWin) - (Loss\% \times AvgLoss)$) must now dynamically incorporate historical slippage models derived from Kaiko, replacing static percentage estimates.
*   **Expanded Invalidation/Kill-Switch:** The system must automatically transition to FLAT not only on price stops but also when conflicting anomalies are detected between on-chain data (e.g., massive whale deposits) and technical structure (e.g., bullish breakout).