import Image from "next/image";
import type { DashboardData, Forecast, ForecastRow } from "@/lib/types";
import { ComparisonChart } from "./ComparisonChart";
import { ForecastChart } from "./ForecastChart";
import { QuestionBar } from "./QuestionBar";

const number = (value: number | null | undefined, unit = "") => value == null ? "Pending" : `${value.toFixed(2)}${unit}`;
const date = (value: string) => new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }).format(new Date(value));
const delivery = (value: string, timeZone: string) => new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone }).format(new Date(value));
const zoneLabel = (value: string) => value.replace(/[()]/g, "").replace(/\s+/g, " ").trim();
const day = (value: string) => new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(new Date(`${value}T00:00:00Z`));
const time = (value: string) => new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "UTC" }).format(new Date(value));
const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;

function berlinHeading(rows: ForecastRow[]) {
  const zones = new Set(rows.map((row) => zoneLabel(row.german_timezone)));
  return zones.size === 1 ? `Berlin time (${[...zones][0]})` : "Berlin time (CET/CEST)";
}

export function Dashboard({ health, forecast: forecastResult, evaluation: evaluationResult, series: seriesResult }: DashboardData) {
  const forecast = forecastResult.data;
  const evaluation = evaluationResult.data;
  const series = seriesResult.data;
  const connection = connectionState(health, forecastResult.issue?.status, forecast?.forecast_origin_utc);
  const questionEnabled = health.data?.checks?.database === "ok";
  const hasMixedBerlinZones = new Set(forecast?.rows.map((row) => zoneLabel(row.german_timezone))).size > 1;
  const showingOlderForecast = connection.label === "Data pending" || connection.label === "Forecast missed";
  const recoveredHours = forecast?.input_quality?.recovered_price_hours ?? 0;

  return (
    <main>
      <header className="masthead">
        <p className="market-label">Germany - Day-ahead market</p>
        <h1><Image className="title-icon" src="/current-price-icon.png" alt="" width={425} height={419} priority />Current Price</h1>
        <p className="project-description">Current Price uses recent SMARD market and grid data to forecast tomorrow&apos;s German day-ahead electricity prices before the auction closes at 12:00 Berlin time. It also compares the previous forecast with the auction results and explains the model&apos;s latest performance.</p>
      </header>

      <dl className="status-grid" aria-label="Forecast service summary">
        <div className="meta-card" data-testid="model-card"><dt>Model</dt><dd>CNN LSTM</dd></div>
        <div className="meta-card" data-testid="update-card"><dt>Last update</dt><dd>{forecast ? `${date(forecast.generated_at_utc)} UTC` : "Awaiting first run"}</dd></div>
        <div className="meta-card" data-testid="status-card"><dt>Status</dt><dd><span className={`status ${connection.tone}`}>{connection.label}</span></dd></div>
      </dl>

      {connection.notice ? (
        <div className={`service-notice ${connection.tone}`} role="status">
          <strong>{connection.notice.title}</strong>
          <span>{connection.notice.message}</span>
        </div>
      ) : null}

      <section className="dashboard-card forecast-chart-card" aria-labelledby="forecast-title">
        <div className="section-heading">
          <div><p className="section-label">{showingOlderForecast ? "Last completed forecast" : forecast?.delivery_date ? `Delivery day ${day(forecast.delivery_date)}` : "Next 24 delivery hours"}</p><h2 id="forecast-title">Day-ahead price path</h2></div>
          <p className="unit">EUR / MWh</p>
        </div>
        {forecast?.rows.length ? <ForecastChart rows={forecast.rows} /> : <Empty text={connection.emptyMessage} />}
        {forecast?.rows.length ? <InputQualityNote forecast={forecast} /> : null}
      </section>

      {forecast?.rows.length ? (
        <section className="dashboard-card forecast-table-card" aria-labelledby="forecast-table-title">
          <div className="section-heading table-heading">
            <div><p className="section-label">{forecast.rows.length} hourly values</p><h2 id="forecast-table-title">Hourly forecast</h2></div>
            <p className="table-hint">Six rows visible</p>
          </div>
          <div className="table-wrap forecast-table" role="region" aria-label="Scrollable hourly electricity price forecast" tabIndex={0}>
            <table>
              <caption className="sr-only">{`All ${forecast.rows.length} hourly forecast values`}</caption>
              <colgroup><col className="col-berlin" /><col className="col-utc" /><col className="col-price" /><col className="col-unit" /></colgroup>
              <thead><tr><th>{berlinHeading(forecast.rows)}</th><th>UTC time</th><th className="numeric">Price</th><th>Unit</th></tr></thead>
              <tbody>{forecast.rows.map((row) => <tr key={row.horizon}><td>{delivery(row.delivery_time_utc, "Europe/Berlin")}{hasMixedBerlinZones ? <small className="inline-zone">{zoneLabel(row.german_timezone).split(" ")[0]}</small> : null}</td><td>{delivery(row.delivery_time_utc, "UTC")}</td><td className={`numeric ${row.predicted_price_eur_mwh < 0 ? "negative" : ""}`}>{row.predicted_price_eur_mwh.toFixed(2)}</td><td>EUR/MWh</td></tr>)}</tbody>
            </table>
          </div>
          <MobileForecast rows={forecast.rows} />
        </section>
      ) : null}

      <section className="dashboard-card evaluation" aria-labelledby="evaluation-title">
        <div className="section-heading">
          <div><p className="section-label">Previous forecast</p><h2 id="evaluation-title">Prediction vs. observed price</h2></div>
          {evaluation ? <span className={`status ${evaluation.status === "complete" ? "ok" : "pending"}`}>{`${evaluation.status === "complete" ? evaluation.expected_actual_hours ?? 24 : evaluation.available_actual_hours} / ${evaluation.expected_actual_hours ?? 24} actuals`}</span> : null}
        </div>
        <div className="evaluation-grid">
          <div>{series?.rows.length ? <ComparisonChart rows={series.rows} /> : <Empty text="The prior forecast comparison will appear after a forecast run." />}</div>
          <div className="metrics">
            <Metric label="MAE" value={number(evaluation?.metrics?.mae_eur_mwh)} unit="EUR/MWh" />
            <Metric label="RMSE" value={number(evaluation?.metrics?.rmse_eur_mwh)} unit="EUR/MWh" />
            <Metric label="sMAPE" value={number(evaluation?.metrics?.smape_pct, "%")} />
            <Metric label="Guarded MAPE" value={number(evaluation?.metrics?.mape_guarded_pct, "%")} note={evaluation?.metrics ? `${evaluation.metrics.mape_excluded_hours} excluded below ${evaluation.metrics.mape_min_abs_actual_eur_mwh} EUR/MWh` : undefined} />
            <div className="worst"><span>Worst hour</span><strong>{evaluation?.worst_hour ? number(evaluation.worst_hour.absolute_error_eur_mwh, " EUR/MWh") : "Pending"}</strong>{evaluation?.worst_hour ? <small>{date(evaluation.worst_hour.delivery_time_utc)} UTC</small> : null}</div>
          </div>
        </div>
      </section>

      <QuestionBar enabled={questionEnabled} disabledReason={connection.questionMessage} />
      <footer>{`• notjustauser • DATA SOURCE: SMARD${recoveredHours > 0 ? " • ENERGY-CHARTS / FRAUNHOFER ISE (CC BY 4.0)" : ""}`}</footer>
    </main>
  );
}

function MobileForecast({ rows }: { rows: ForecastRow[] }) {
  return (
    <div className="forecast-mobile-scroll" role="region" aria-label="Scrollable hourly electricity price cards" tabIndex={0}>
      <ul className="forecast-mobile" aria-label={`All ${rows.length} hourly forecast values`}>
        {rows.map((row) => (
          <li key={row.horizon}>
            <div className="mobile-hour-time">
              <strong>{delivery(row.delivery_time_utc, "Europe/Berlin")}</strong>
              <span>{zoneLabel(row.german_timezone)}</span>
              <small>{delivery(row.delivery_time_utc, "UTC")} UTC</small>
            </div>
            <b className={row.predicted_price_eur_mwh < 0 ? "negative" : ""}>{row.predicted_price_eur_mwh.toFixed(2)} <small>EUR/MWh</small></b>
          </li>
        ))}
      </ul>
    </div>
  );
}

function connectionState(health: DashboardData["health"], forecastStatus?: number, forecastOrigin?: string) {
  if (health.issue?.kind === "not_configured") return {
    label: "Not configured", tone: "error", emptyMessage: "Forecast data is unavailable until the backend API address is configured.",
    questionMessage: "Questions are unavailable until the backend API address is configured.",
    notice: { title: "Backend API not configured", message: "Set the frontend API address, then restart the frontend." },
  };
  if (health.issue) return {
    label: "Unreachable", tone: "error", emptyMessage: "Forecast data is unavailable because the backend could not be reached.",
    questionMessage: "Questions are unavailable while the backend cannot be reached.",
    notice: { title: "Backend unavailable", message: "The dashboard could not connect to the forecast service." },
  };
  if (!health.data?.checks) return {
    label: "Incompatible", tone: "error", emptyMessage: "Forecast data is unavailable because the backend response is not compatible with this dashboard.",
    questionMessage: "Questions are unavailable until the current backend is running.",
    notice: { title: "Wrong backend is running", message: "Stop the service on port 8000 and restart FastAPI from this project's backend folder." },
  };
  if (health.data.checks.database === "error") return {
    label: "Setup required", tone: "error", emptyMessage: "Forecast data will appear after the database is connected and the first job completes.",
    questionMessage: "Questions are unavailable until the database is connected.",
    notice: { title: "Database unavailable", message: "The backend is online, but its database connection needs attention." },
  };
  if (health.data.checks.model === "error") return {
    label: "Degraded", tone: "error", emptyMessage: "Forecast data is unavailable while model validation is failing.",
    questionMessage: undefined,
    notice: { title: "Model validation failed", message: "The backend is online, but the production model assets did not validate." },
  };
  if (forecastStatus === 404) return {
    label: "Ready", tone: "pending", emptyMessage: "The backend and database are connected. The first completed forecast is still pending.",
    questionMessage: undefined,
    notice: { title: "Awaiting first forecast", message: "The service is ready; forecast values will appear after the daily job completes." },
  };
  if (health.data.latest_job?.status === "missed" && forecastOrigin && health.data.latest_job.forecast_origin_utc !== forecastOrigin) return {
    label: "Forecast missed", tone: "pending", emptyMessage: "The latest forecast could not be made before the auction closed.",
    questionMessage: undefined,
    notice: { title: "Forecast missed", message: `The auction for ${health.data.latest_job.delivery_date ? day(health.data.latest_job.delivery_date) : "the next delivery day"} closed before complete source data was available, so no forecast was made for it. The forecast shown is from ${date(forecastOrigin)} UTC.` },
  };
  if (health.data.latest_job?.status === "pending" && forecastOrigin && health.data.latest_job.forecast_origin_utc !== forecastOrigin) return {
    label: "Data pending", tone: "pending", emptyMessage: "The latest forecast is waiting for complete source data.",
    questionMessage: undefined,
    notice: { title: "Forecast update pending", message: `The latest scheduled run is waiting for complete source data and will retry before the auction closes. The forecast shown is from ${date(forecastOrigin)} UTC.` },
  };
  return { label: "Live", tone: "ok", emptyMessage: "No completed forecast is available yet.", questionMessage: undefined, notice: null };
}

function InputQualityNote({ forecast }: { forecast: Forecast }) {
  const quality = forecast.input_quality;
  const parts: string[] = [];
  if (quality) {
    if (quality.recovered_price_hours) parts.push(`${plural(quality.recovered_price_hours, "price hour")} taken from Energy-Charts`);
    if (quality.filled_price_hours) parts.push(`${plural(quality.filled_price_hours, "price hour")} estimated`);
    if (quality.filled_load_actual_hours) parts.push(`${plural(quality.filled_load_actual_hours, "actual-load hour")} estimated from the load forecast`);
    if (quality.filled_load_forecast_hours) parts.push(`${plural(quality.filled_load_forecast_hours, "forecast-load hour")} estimated`);
  }
  const issued = forecast.gate_closure_utc && forecast.issued_before_gate_closure != null
    ? forecast.issued_before_gate_closure
      ? `Issued ${time(forecast.generated_at_utc)} UTC, before the auction closed at ${time(forecast.gate_closure_utc)} UTC.`
      : `Issued ${time(forecast.generated_at_utc)} UTC, after the auction closed.`
    : null;
  if (!quality && !issued) return null;
  const inputs = !quality ? null : parts.length ? `Inputs: ${parts.join(", ")}; all other hours are real data.` : "Inputs: all real SMARD data.";
  return <p className="data-quality" data-testid="data-quality">{[issued, inputs].filter(Boolean).join(" ")}</p>;
}

function Metric({ label, value, unit, note }: { label: string; value: string; unit?: string; note?: string }) {
  return <div className="metric"><span>{label}</span><strong>{value}</strong>{unit ? <small>{unit}</small> : null}{note ? <small>{note}</small> : null}</div>;
}

function Empty({ text }: { text: string }) {
  return <div className="empty" role="status">{text}</div>;
}
