"""Extractor for Brazilian weekly fuel prices by state (ANP SLP).

Pulls ANP's "Levantamento de Preços" weekly survey broken down by UF,
for all surveyed products (ETANOL HIDRATADO, GASOLINA COMUM, OLEO DIESEL,
GLP, GNV, etc.). Combines the current file (since 2013) with the pre-2013
archive (2004-2012) and produces a long-form dataset with both retail
(revenda) and distribution (distribuicao) average prices per UF.
"""

import concurrent.futures
import io
import logging
import os
import ssl
import sys
import unicodedata
import warnings
from pathlib import Path

import pandas as pd
import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from import_utils import save_dataset

try:
    from curl_cffi.requests import Session as CffiSession
except ImportError:
    CffiSession = None

# Offline compatibility
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

warnings.filterwarnings("ignore")
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

URLS = {
    "current": "https://www.gov.br/anp/pt-br/assuntos/precos-e-defesa-da-concorrencia/precos/precos-revenda-e-de-distribuicao-combustiveis/shlp/semanal/semanal-estados-desde-2013.xlsx",
    "historical": "https://www.gov.br/anp/pt-br/assuntos/precos-e-defesa-da-concorrencia/precos/precos-revenda-e-de-distribuicao-combustiveis/shlp/2001-2012/semanal-estados-2004-a-2012.xlsx",
}

COLUMN_MAP = {
    "DATA FINAL": "Date",
    "REGIÃO": "Region",
    "REGIAO": "Region",
    "ESTADO": "State",
    "PRODUTO": "Product",
    "NÚMERO DE POSTOS PESQUISADOS": "NumStations",
    "NUMERO DE POSTOS PESQUISADOS": "NumStations",
    "PREÇO MÉDIO REVENDA": "RetailPrice",
    "PRECO MEDIO REVENDA": "RetailPrice",
    "PREÇO MÉDIO DISTRIBUIÇÃO": "DistributorPrice",
    "PRECO MEDIO DISTRIBUICAO": "DistributorPrice",
    "MARGEM MÉDIA REVENDA": "RetailMargin",
    "MARGEM MEDIA REVENDA": "RetailMargin",
}

OUTPUT_COLUMNS = ["Date", "Region", "State", "Product", "RetailPrice", "DistributorPrice", "RetailMargin", "NumStations"]


class TLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.options |= 0x4
        ctx.check_hostname=True
        ctx.verify_mode = ssl.CERT_REQUIRED
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def _create_session():
    session = requests.Session()
    session.mount("https://", TLSAdapter())
    retry = Retry(total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _fetch_excel(url, label):
    logger.info(f"Fetching {label} from: {url}")
    content = None

    # Try curl_cffi first (Chrome impersonation to bypass 403)
    if CffiSession:
        try:
            logger.info(f"Trying curl_cffi for {label}")
            with CffiSession() as sess:
                resp = sess.get(url, timeout=180, impersonate="chrome")
                if resp.status_code == 200:
                    content = resp.content
                    logger.info(f"curl_cffi succeeded for {label}")
                else:
                    logger.warning(f"curl_cffi returned {resp.status_code}, falling back to requests")
        except Exception as e:
            logger.warning(f"curl_cffi failed for {label}: {str(e)}, falling back to requests")

    # Fallback to requests if curl_cffi didn't work
    if content is None:
        response = _create_session().get(url, verify=True, timeout=180)
        response.raise_for_status()
        content = response.content

    raw = pd.read_excel(io.BytesIO(content), sheet_name=0, header=None)
    logger.info(f"Fetched {label}, raw shape: {raw.shape}")
    return raw


def _locate_header_row(raw: pd.DataFrame) -> int:
    """Find the header row by scanning for a row that contains both DATA FINAL and PRODUTO."""
    for idx in range(min(len(raw), 40)):
        values = {str(v).strip().upper() for v in raw.iloc[idx].tolist() if pd.notna(v)}
        if "DATA FINAL" in values and "PRODUTO" in values and "ESTADO" in values:
            return idx
    raise ValueError("Could not locate header row containing DATA FINAL / PRODUTO / ESTADO")


def _process(raw: pd.DataFrame, label: str) -> pd.DataFrame:
    header_idx = _locate_header_row(raw)
    logger.info(f"[{label}] header row at index {header_idx}")
    df = raw.iloc[header_idx + 1 :].copy()
    df.columns = [str(c).strip() for c in raw.iloc[header_idx].tolist()]

    # Drop rows without a product (footer/notes)
    df = df[df["PRODUTO"].notna() & df["ESTADO"].notna() & df["DATA FINAL"].notna()]

    # Rename to our schema, keep only what we care about
    rename = {src: dst for src, dst in COLUMN_MAP.items() if src in df.columns}
    df = df.rename(columns=rename)

    # Some historical files lack margin or distribution — fill with NaN so concat aligns
    for col in OUTPUT_COLUMNS:
        if col not in df.columns:
            df[col] = pd.NA

    df = df[OUTPUT_COLUMNS]

    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    for num_col in ["RetailPrice", "DistributorPrice", "RetailMargin", "NumStations"]:
        df[num_col] = pd.to_numeric(df[num_col], errors="coerce")

    def _strip_accents(value: str) -> str:
        return "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c))

    df["Region"] = df["Region"].astype(str).map(lambda v: _strip_accents(v).strip().upper())
    df["State"] = df["State"].astype(str).map(lambda v: _strip_accents(v).strip().upper())
    df["Product"] = df["Product"].astype(str).map(lambda v: _strip_accents(v).strip().upper())

    df = df.dropna(subset=["Date"])
    logger.info(f"[{label}] processed shape: {df.shape}")
    return df


def _fetch_all_parallel() -> dict:
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = {executor.submit(_fetch_excel, url, label): label for label, url in URLS.items()}
        for future in concurrent.futures.as_completed(futures):
            label = futures[future]
            results[label] = future.result()
    return results


def _build_state_monthly(data: pd.DataFrame) -> pd.DataFrame:
    """Monthly state×product mean of RetailPrice and DistributorPrice.

    One row per (month-start, state, product, metric). Used by the
    Sugar & Ethanol prices-by-state tab to avoid pulling the full
    weekly series (~557K rows) just to monthly-resample it.
    """
    df = data[["Date", "Region", "State", "Product", "RetailPrice", "DistributorPrice"]].copy()
    df["Date"] = pd.to_datetime(df["Date"]).values.astype("datetime64[M]")
    long = (
        df.melt(
            id_vars=["Date", "Region", "State", "Product"],
            value_vars=["RetailPrice", "DistributorPrice"],
            var_name="metric",
            value_name="value",
        )
        .dropna(subset=["value"])
    )
    monthly = (
        long.groupby(["Date", "Region", "State", "Product", "metric"], as_index=False)["value"]
        .mean()
    )
    monthly["dims"] = monthly.apply(
        lambda r: {"region": r["Region"], "state": r["State"], "product": r["Product"], "metric": r["metric"]},
        axis=1,
    )
    monthly = monthly.rename(columns={"Date": "date"})[["date", "value", "dims"]]
    monthly["date"] = pd.to_datetime(monthly["date"]).dt.date
    return monthly


def _build_region_weekly(data: pd.DataFrame) -> pd.DataFrame:
    """Weekly region×product station-weighted mean of RetailPrice and DistributorPrice.

    Aggregates UF-level rows up to the 5 ANP regions using NumStations as
    the weight when available; falls back to a simple mean if all weights
    in a group are missing.
    """
    df = data[["Date", "Region", "Product", "RetailPrice", "DistributorPrice", "NumStations"]].copy()
    df["weight"] = pd.to_numeric(df["NumStations"], errors="coerce").fillna(1.0).clip(lower=0)

    rows = []
    for metric in ("RetailPrice", "DistributorPrice"):
        sub = df.dropna(subset=[metric]).copy()
        sub["wv"] = sub[metric] * sub["weight"]
        agg = (
            sub.groupby(["Date", "Region", "Product"], as_index=False)
            .agg(wv=("wv", "sum"), w=("weight", "sum"))
        )
        agg = agg[agg["w"] > 0].copy()
        agg["value"] = agg["wv"] / agg["w"]
        agg["metric"] = metric
        rows.append(agg[["Date", "Region", "Product", "metric", "value"]])

    if not rows:
        return pd.DataFrame(columns=["date", "value", "dims"])

    out = pd.concat(rows, ignore_index=True)
    out["dims"] = out.apply(
        lambda r: {"region": r["Region"], "product": r["Product"], "metric": r["metric"]},
        axis=1,
    )
    out = out.rename(columns={"Date": "date"})[["date", "value", "dims"]]
    out["date"] = pd.to_datetime(out["date"]).dt.date
    return out


def _build_national_weekly(data: pd.DataFrame) -> pd.DataFrame:
    """Weekly national product station-weighted mean of RetailPrice and DistributorPrice."""
    df = data[["Date", "Product", "RetailPrice", "DistributorPrice", "NumStations"]].copy()
    df["weight"] = pd.to_numeric(df["NumStations"], errors="coerce").fillna(1.0).clip(lower=0)

    rows = []
    for metric in ("RetailPrice", "DistributorPrice"):
        sub = df.dropna(subset=[metric]).copy()
        sub["wv"] = sub[metric] * sub["weight"]
        agg = (
            sub.groupby(["Date", "Product"], as_index=False)
            .agg(wv=("wv", "sum"), w=("weight", "sum"))
        )
        agg = agg[agg["w"] > 0].copy()
        agg["value"] = agg["wv"] / agg["w"]
        agg["metric"] = metric
        rows.append(agg[["Date", "Product", "metric", "value"]])

    if not rows:
        return pd.DataFrame(columns=["date", "value", "dims"])

    out = pd.concat(rows, ignore_index=True)
    out["dims"] = out.apply(
        lambda r: {"product": r["Product"], "metric": r["metric"]}, axis=1
    )
    out = out.rename(columns={"Date": "date"})[["date", "value", "dims"]]
    out["date"] = pd.to_datetime(out["date"]).dt.date
    return out


def _write_aggregate(long: pd.DataFrame, series_id: str, stats: dict) -> None:
    if long.empty:
        logger.warning("%s: no rows to write", series_id)
        return
    result = record_series(long, series_id=series_id, run_id=stats["run_id"])
    stats["rows_written"] += result.rows_written
    stats["rows_added"]   += result.rows_added
    stats["rows_revised"] += result.rows_revised
    logger.info(
        "%s compatibility hook: processed %d, added %d, revised %d",
        series_id, result.rows_written, result.rows_added, result.rows_revised,
    )


def run():
    """Entry point with Offline compatibility wrapper."""
    with track_run("br_fuel_prices_pump_by_state") as stats:
        logger.info("Starting Brazilian fuel prices by state extraction")

        raw_frames = _fetch_all_parallel()
        processed = [_process(raw, label) for label, raw in raw_frames.items()]

        data = pd.concat(processed, ignore_index=True)
        data = data.sort_values(["Date", "State", "Product"])
        data = data.drop_duplicates(subset=["Date", "State", "Product"], keep="last")

        logger.info(f"Combined shape: {data.shape}")
        logger.info(f"Date range: {data['Date'].min()} -> {data['Date'].max()}")

        output_path = save_dataset(data, "BR_FUEL_PRICES_PUMP_BY_STATE.csv", index=False)
        logger.info(f"Saved to {output_path}")

        # Compatibility conversion: melt metric columns with dims={region,state,product,metric}
        value_cols = [c for c in ("RetailPrice", "DistributorPrice", "RetailMargin", "NumStations") if c in data.columns]
        long = (
            data.melt(
                id_vars=["Date", "Region", "State", "Product"],
                value_vars=value_cols,
                var_name="metric",
                value_name="value",
            )
            .dropna(subset=["value"])
        )
        long["dims"] = long.apply(
            lambda r: {"region": r["Region"], "state": r["State"], "product": r["Product"], "metric": r["metric"]},
            axis=1,
        )
        long = long.rename(columns={"Date": "date"})[["date", "value", "dims"]]
        long["date"] = pd.to_datetime(long["date"]).dt.date

        result = record_series(long, series_id="BR_FUEL_PRICES_PUMP_BY_STATE", run_id=stats["run_id"])
        stats["rows_written"] += result.rows_written
        stats["rows_added"]   += result.rows_added
        stats["rows_revised"] += result.rows_revised
        logger.info(
            f"BR_FUEL_PRICES_PUMP_BY_STATE compatibility hook: processed {result.rows_written}, "
            f"added {result.rows_added}, revised {result.rows_revised}"
        )

        # Pre-aggregates
        _write_aggregate(_build_state_monthly(data),     "BR_FUEL_PRICES_PUMP_BY_STATE_MONTHLY", stats)
        _write_aggregate(_build_region_weekly(data),     "BR_FUEL_PRICES_PUMP_BY_REGION_WEEKLY", stats)
        _write_aggregate(_build_national_weekly(data),   "BR_FUEL_PRICES_PUMP_NATIONAL_WEEKLY",  stats)


def main():
    """Backwards-compatible alias for run()."""
    return run()


if __name__ == "__main__":
    run()
