# Economic environment

This is a hypothetical, uncalibrated model, not an economic forecast or an
assertion of causality. No real historical observations are bundled. The
configuration is [economics.json](../src/enterprisesim/data/economics.json);
all parameters are illustrative. Rates are percentage points, not decimal
fractions: `2` means 2%. Outputs are monthly first-of-month observations for
January 2021 through December 2030. Synthetic 2021-25 is explicitly labelled
`synthetic_history`; 2026-30 is `forecast_scenario`.

## Variables and units

The code names below are stable CSV columns. Definitions and permitted ranges
are in `economics.definitions`. All rate ranges are in percentage points.

| Columns | Definition, unit and range |
|---|---|
| `uk_gdp_growth`, `euro_gdp_growth`, `us_gdp_growth` | Real GDP growth, year-on-year %, -50 to 50. |
| `uk_cpi_inflation`, `euro_cpi_inflation`, `us_cpi_inflation` | Consumer inflation, year-on-year %, -30 to 50. |
| `uk_ppi_inflation` | UK producer inflation, year-on-year %, -50 to 100. |
| `uk_wage_inflation` | UK nominal wage growth, year-on-year %, -30 to 50. |
| `boe_rate`, `ecb_rate`, `fed_rate` | Annual policy rate %, -5 to 30. |
| `gbp_eur`, `gbp_usd` | EUR or USD per GBP, strictly positive, 0.05 to 10. |
| `electricity_index`, `gas_index`, `steel_index`, `aluminium_index`, `electronics_index`, `freight_index` | Nominal input cost indices, 0.01 to 10,000. |
| `uk_demand_index`, `europe_demand_index`, `us_demand_index` | Industrial demand volume indices, 0.01 to 10,000. |

Indices start from an **initial state** of 100 at the start of January 2021;
the first simulated observation includes the first month's innovation and may
not equal 100. They are model indices, not observed market price levels. A value
outside a defined range raises an error rather than being clipped. The model
does not emit monthly inflation rates: annual-to-monthly conversion, where
required, uses `(1 + r/100)^(1/12) - 1`, including for negative `r > -100`.

## Equations and timing

Each period first samples a five-state Markov regime. An override replaces that
month's sampled regime, which then determines the next transition. Four
multivariate-normal innovations have configured correlation matrix (validated
symmetry, unit diagonal and positive semidefiniteness); independent residual
innovations are also sampled. The default correlations are assumptions, not
empirical estimates. The annual GDP and CPI core processes are
`x_t = target(regime) + rho*(core_(t-1)-target(regime)) + noise_t`;
GDP targets add the regime shift while CPI targets do not. GDP persistence is
0.8, CPI and PPI 0.85, policy rates 0.9. A wage persistence of 0.85 and
fixed innovation loadings are specified in `simulation.py`. Core is the
unshocked state; reported previous values include the previous month's shock.

Other relationships use only `t-1` reported inputs:

* PPI adds `0.25 * mean(log(electricity/100), log(gas/100))` each month;
  wages add `0.025*(UK CPI - 2)` to their mean-reverting process.
* The rate target is its initial rate plus `0.5*(regional CPI - 2)`;
  rate setting responds gradually through its AR coefficient.
* Log FX changes include `0.0015*(BoE rate - foreign rate)` plus shocks,
  noise, and reversion toward its initial exchange rate.
* Log commodity/input indices revert to 100 and add
  `0.002*(mean regional GDP growth - 1.77) +
  0.001*(UK PPI - 2)` plus innovations.
* Log industrial demand adds `0.35*effective_monthly(regional GDP) -
  0.001*(regional policy rate - its initial rate)` and reverts toward 100
  by 0.02 per month, with idiosyncratic innovation.

The relationship coefficients and reversion strengths can be configured.
Positive indices and FX follow exponentiated log processes. This is a stylised
monthly approximation: a lagged annual GDP rate is converted to an effective
monthly growth rate for demand, not interpreted directly as a monthly rate.
The model does not reconstruct actual annual growth from twelve monthly
observations. The baseline can enter a recession; “baseline” does not guarantee
positive growth. Energy does not feed CPI or GDP in this version. Fixed
coefficients, short lags, and limited feedback should not be used as evidence
of real-world magnitudes.

## Scenarios and shocks

Eight named scenarios are provided: baseline, strong expansion, mild and
severe recession, stagflation, energy crisis, sterling depreciation, and supply
chain disruption. Inspect the JSON for exact dates and parameters; custom
scenarios may add valid shocks and non-overlapping regime overrides.
For each shock its magnitude is applied in full for `duration` months, then
falls by `persistence^n` each subsequent month, or ends immediately if
`recovery` is `immediate`. Rate shock magnitudes are percentage points;
index/FX magnitudes are additive **log** offsets (e.g. 0.5 multiplies by
`exp(0.5)`). Overlapping direct shocks add in their specified space. A direct
offset is applied once to the current core value, never compounded into the
same variable's AR state; lagged effects propagate via other equations. This
avoids counting the direct shock twice, but deliberately does not model all
possible feedback loops.

Runs with identical seed and model configuration use a paired random stream.
Regime overrides alter the state and therefore future transition paths; two
scenarios can diverge after an override. Comparing whole-period means can dilute
short shocks. The CLI comparison reports both mean and maximum absolute
differences. It requires matching seeds and model parameters.

## Historical replay and provenance

Use locally downloaded, pre-transformed CSV data from ONS, Bank of England,
ECB, FRED, World Bank or other sources. No APIs are called. The CSV schema is
shown by [the synthetic fixture](../examples/economic_history_synthetic_fixture.csv).
Each row must contain:

`variable,observation_date,release_date,value,unit,source,transformation,source_type`

`variable` must be a code above, `unit` must exactly match its definition,
dates are ISO dates, values must be finite and in range, and source and
transformation must be nonempty. `source_type` must be `historical_observation`
or `synthetic_fixture`. The caller is responsible for accurate labelling,
source attribution, vintage selection, and performing the documented
transformation before import; the importer never fetches or transforms data.
Release dates are mandatory, even if a source lacks them. Unknown release dates
must be researched, not guessed. Multiple revisions can be supplied with
distinct release dates.

For each first-of-month query, `latest_available` chooses the latest
observation date whose observation and release dates are both no later than
that day, and then the latest eligible release/vintage for that observation.
It carries observations forward indefinitely; users must assess staleness.
In particular, quarterly data are never interpolated or applied before their
release. `exact_month` instead requires an observation date in the same month
which is also released by the first day; neither policy uses future information.
`--missing error` rejects the entire import if any provided series lacks a
month; `--missing omit` leaves missing observations absent. Coverage is checked
for series supplied in the CSV, not necessarily every defined variable.
Selected source, observation date, release date, source unit, transformation
and classification are stored per materialised observation. Unselected raw
input/vintages are not archived; retain the input file independently.

## Storage, API and diagnostics

The migration adds `economic_variables`, `economic_scenarios`,
`economic_shocks`, `economic_runs`, `economic_regimes`, and
`economic_observations`. A unique `(run_id, month, variable_code)` identifies
each value. Runs snapshot their model and scenario configuration; names are
unique and cannot be overwritten. These statistical FX paths are scoped by
run/month/scenario and **never** inserted into the existing unscoped
`exchange_rates` table, whose date/pair uniqueness represents a single
accounting rate. Converting a selected path to an accounting rate would require
an explicit future policy; no automatic translation is performed.

Use `conditions_at(session, run_name, date)` in `economics.store` for a
first-of-month dictionary with `date`, `run`, `regime`, and `values`. Missing
historical variables are absent, not zero. `dataset(session, run_name)` returns
a pandas DataFrame with `date`, one float column per available code, and
`regime` (null for historical runs). CSV export preserves these names and ISO
dates; synthetic series are complete. Provenance is available in
`economic_observations`, not the wide CSV. No automatic Parquet dependency is
required.

`diagnose-economics` reports sample means, standard deviations, min/max,
lag-one autocorrelation, regime proportions, missing series/month counts,
correlations of levels and first differences separately, and whether a
synthetic run exactly regenerates from its stored seed and configuration.
It does not estimate innovation correlations. Correlation is undefined for
constant series. Reproducibility depends on the model implementation and NumPy
version; this is not a guarantee of identical random streams across versions.
`compare-economics` shows paired scenario differences as a simple transmission
diagnostic, not an attribution or calibrated impulse response.

`economic-ensemble` evaluates paired baseline, severe-recession and energy-crisis
paths for independent seeds, summarising per-seed mean outcomes and paired
differences over a configurable interval. Each simulation creates its own RNG
and state. Equal seeds and unchanged configurations consume the same underlying
random draws; overrides alter the regime state and can change later transitions
even though the transition uniforms and innovations remain paired. No historical
calibration is inferred from these synthetic distributions.
