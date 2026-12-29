"""
Extractor for Brazilian ANP Dynamic Panel data

This module extracts data from the ANP Dynamic Panel, including sales data for liquid fuels.
It processes both current and historical data, and creates summary files with market data.
"""

import csv

import pandas as pd
import requests as rq
import ssl
import urllib3
import warnings
import logging
import zipfile
import os
import sys
import tempfile
import re
import unicodedata
from pathlib import Path
from urllib.parse import urljoin
from urllib3.util.ssl_ import create_urllib3_context
from concurrent.futures import ThreadPoolExecutor
from bs4 import BeautifulSoup

try:
    from curl_cffi.requests import Session as CffiSession
except ImportError:
    CffiSession = None

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None

# Add the parent directory to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from import_utils import ensure_datasets_dir, save_dataset

# Offline compatibility
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Disable SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.simplefilter(action='ignore', category=FutureWarning)
warnings.filterwarnings("ignore")

class TLSAdapter(rq.adapters.HTTPAdapter):
    """Custom adapter to handle TLS connections with specific SSL context."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = create_urllib3_context()
        ctx.check_hostname=True
        ctx.verify_mode = ssl.CERT_REQUIRED
        kwargs['ssl_context'] = ctx
        return super(TLSAdapter, self).init_poolmanager(*args, **kwargs)

def _fetch_with_bypass(url, timeout=30, is_binary=False):
    """Fetch URL using curl_cffi (Chrome impersonation) with Playwright fallback.

    Bypass Akamai/Cloudflare 403 blocks by impersonating Chrome browser.
    """
    # Try curl_cffi first (Chrome impersonation)
    if CffiSession:
        try:
            logger.info(f"Fetching {url} with curl_cffi (Chrome impersonation)")
            with CffiSession() as sess:
                resp = sess.get(url, timeout=timeout, impersonate="chrome")
                if resp.status_code == 200:
                    return resp.content if is_binary else resp.text
                else:
                    logger.warning(f"curl_cffi returned {resp.status_code}, trying Playwright")
        except Exception as e:
            logger.warning(f"curl_cffi failed: {str(e)}, trying Playwright")

    # Fallback to Playwright
    if async_playwright:
        try:
            logger.info(f"Fetching {url} with Playwright browser")
            import asyncio
            async def fetch_with_playwright():
                async with async_playwright() as p:
                    browser = await p.chromium.launch()
                    page = await browser.new_page()
                    await page.goto(url, wait_until='domcontentloaded', timeout=timeout*1000)
                    content = await page.content() if not is_binary else await page.evaluate("() => document.documentElement.innerHTML")
                    await browser.close()
                    return content

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(fetch_with_playwright())
        except Exception as e:
            logger.error(f"Playwright fallback also failed: {str(e)}")

    # Final fallback: raise error
    raise Exception(f"Could not fetch {url} with either curl_cffi or Playwright")

class BrazilANPDinamicoExtractor:
    """Extractor for Brazilian ANP Dynamic Panel data"""
    
    def __init__(self):
        """Initialize the extractor with URLs and file paths"""
        self.page_url = 'https://www.gov.br/anp/pt-br/centrais-de-conteudo/paineis-dinamicos-da-anp/paineis-dinamicos-do-abastecimento/painel-dinamico-do-mercado-brasileiro-de-combustiveis-liquidos'
        self.filename = 'BR_ANP_DINAMICO_RAW.csv'
        self.filename_groups = 'BR_ANP_DINAMICO_GROUPS.csv'
        self.filename_summ = 'BR_ANP_DINAMICO_SUMM_MARKET.csv'
        
        # Company grouping data
        self.company_groups = pd.DataFrame(
            {'CompanyGroup': ['Raízen', 'Raízen', 'Raízen', 'Raízen',
                             'Ultra',
                             'Vibra'],
             'Company': ['PETRÓLEO SABBÁ S.A.', 'RAIZEN MIME COMBUSTIVEIS S/A.', 'RAIZEN S.A.', 'CENTROESTE DISTRIBUICAO DE DERIVADOS DE PETROLEO S/A',
                        'IPIRANGA PRODUTOS DE PETRÓLEO S.A',
                        'VIBRA ENERGIA S.A']}
        )
    
    def _create_session(self):
        """Create a session with retry logic and connection pooling"""
        session = rq.Session()
        session.mount('https://', TLSAdapter())
        return session
    
    def _find_download_url(self):
        """Scrape the ANP page to find the current download URL for the ZIP file"""
        try:
            logger.info(f"Searching for download link on {self.page_url}")
            try:
                # Try bypass first (curl_cffi → Playwright)
                html_content = _fetch_with_bypass(self.page_url, timeout=30, is_binary=False)
                soup = BeautifulSoup(html_content, 'html.parser')
            except Exception as e:
                logger.warning(f"Bypass fetch failed: {str(e)}, falling back to requests")
                session = self._create_session()
                response = session.get(self.page_url, verify=True, timeout=30)
                response.raise_for_status()
                soup = BeautifulSoup(response.content, 'html.parser')
            
            # Look for links that end with .zip or contain 'liquidos' and 'zip'
            # Also check for links in common download patterns
            candidate_urls = []
            
            # Strategy 1: Find all links ending with .zip
            for link in soup.find_all('a', href=True):
                href = link.get('href', '')
                if not href:
                    continue
                
                # Make URL absolute if relative
                if not href.startswith('http'):
                    href = urljoin(self.page_url, href)
                
                # Check if it's a zip file related to liquid fuels
                if href.endswith('.zip'):
                    # Prioritize links containing 'liquidos' or 'mdpg'
                    if 'liquidos' in href.lower() or 'mdpg' in href.lower():
                        candidate_urls.insert(0, href)  # Higher priority
                    else:
                        candidate_urls.append(href)
            
            # Strategy 2: Look for download buttons or text containing "download" or "baixar"
            if not candidate_urls:
                for link in soup.find_all('a', href=True):
                    href = link.get('href', '')
                    text = link.get_text(strip=True).lower()
                    
                    if ('download' in text or 'baixar' in text or 'dados' in text) and '.zip' in href:
                        if not href.startswith('http'):
                            href = urljoin(self.page_url, href)
                        candidate_urls.append(href)
            
            # Strategy 3: Search for links in script tags or data attributes
            if not candidate_urls:
                # Look for URLs in script tags
                for script in soup.find_all('script'):
                    if script.string:
                        # Find URLs containing 'liquidos' and '.zip'
                        matches = re.findall(r'https?://[^\s"\'<>]+liquidos[^\s"\'<>]*\.zip', script.string, re.IGNORECASE)
                        candidate_urls.extend(matches)
                        # Also try mdpg pattern
                        matches = re.findall(r'https?://[^\s"\'<>]+mdpg[^\s"\'<>]*\.zip', script.string, re.IGNORECASE)
                        candidate_urls.extend(matches)
            
            if candidate_urls:
                # Return the first candidate (prioritized ones first)
                download_url = candidate_urls[0]
                logger.info(f"Found download URL: {download_url}")
                return download_url
            else:
                logger.warning("Could not find download URL on page, trying fallback patterns")
                # Fallback: try common patterns
                # Check if there's a direct link pattern we can construct
                # Based on user's example: dados-abertos/arquivos/mdpg/liquidos.zip
                fallback_url = urljoin(self.page_url, '/dados-abertos/arquivos/mdpg/liquidos.zip')
                logger.info(f"Trying fallback URL: {fallback_url}")
                return fallback_url
                
        except Exception as e:
            logger.error(f"Error finding download URL: {str(e)}")
            # Fallback to a common pattern
            fallback_url = urljoin(self.page_url, '/dados-abertos/arquivos/mdpg/liquidos.zip')
            logger.warning(f"Using fallback URL: {fallback_url}")
            return fallback_url
    
    def _download_and_extract_zip(self, temp_dir):
        """Download and extract zip file from URL."""
        download_url = self._find_download_url()
        logger.info("Downloading ANP Dynamic Panel data from %s", download_url)
        with self._create_session() as session:
            response = session.get(download_url, verify=True, timeout=60)
            response.raise_for_status()

        zip_path = temp_dir / "anp_dinamico.zip"
        zip_path.write_bytes(response.content)
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(temp_dir)
            logger.info("Files in zip: %s", ', '.join(archive.namelist()))

    def _process_sales_data(self, file_path, is_historical=False):
        """Read an ANP sales CSV and raise an error identifying any unreadable file."""
        source_columns = {
            'ano': 'Year',
            'mes': 'Month',
            'agente regulado': 'Company',
            'codigo do produto': 'ProductCode',
            'nome do produto': 'ProductName',
            'regiao origem': 'RegionOrigin',
            'uf origem': 'StateOrigin',
            'regiao destinatario': 'RegionDestination',
            'uf destino': 'StateDestination',
            'mercado destinatario': 'Market',
            'quantidade de produto (mil m3)': 'k_m3',
        }
        output_columns = list(source_columns.values())

        def normalized_header(column):
            return ''.join(
                char for char in unicodedata.normalize('NFKD', column)
                if not unicodedata.combining(char)
            ).casefold().strip()

        try:
            # Archives use both UTF-8 and Windows-1252. Older 2007–2017
            # exports may start directly with a data row.
            for encoding in ('utf-8-sig', 'cp1252'):
                try:
                    with file_path.open(encoding=encoding, newline='') as source:
                        first_row = next(csv.reader(source, delimiter=';'), [])
                        headerless = is_historical and bool(first_row) and first_row[0].strip().isdigit()
                        source.seek(0)
                        df = pd.read_csv(
                            source, sep=';', decimal=',', low_memory=False,
                            header=None if headerless else 0,
                        )
                    break
                except UnicodeDecodeError:
                    if encoding == 'cp1252':
                        raise

            if df.empty:
                raise ValueError('no sales rows')
            if not isinstance(df.index, pd.RangeIndex):
                raise ValueError('sales row has more fields than the header')
            if headerless:
                df.columns = output_columns
            else:
                mapped = [source_columns.get(normalized_header(column)) for column in first_row]
                matched = [column for column in mapped if column is not None]
                missing = set(output_columns) - set(matched)
                if missing:
                    raise ValueError('missing required columns: ' + ', '.join(sorted(missing)))
                if len(matched) != len(set(matched)):
                    raise ValueError('duplicate required column headers')
                df.columns = mapped
                df = df[output_columns]

            df = df.drop(columns='ProductCode')
            df['Date'] = pd.to_datetime(dict(year=df.Year, month=df.Month, day=1))
            if df['Date'].isna().any():
                raise ValueError('missing sales year or month')
            volumes = df['k_m3']
            if not pd.api.types.is_numeric_dtype(volumes):
                volumes = volumes.str.replace(',', '.', regex=False)
                if is_historical:
                    # ANP's 2017 export sometimes groups the six decimal digits:
                    # e.g. 15.625.000 represents 15.625000 thousand m³.
                    rows_2017 = df['Date'].dt.year.eq(2017)
                    volumes.loc[rows_2017] = volumes.loc[rows_2017].str.replace(
                        r'^([+-]?\d+)\.(\d{3})\.(\d{3})$', r'\1.\2\3', regex=True,
                    )
            df['k_m3'] = pd.to_numeric(volumes, errors='raise')
            return df
        except (OSError, ValueError, csv.Error) as exc:
            raise ValueError(f"Failed to read ANP sales file {file_path.name}: {exc}") from exc

    def _load_retained_2017_sales(self):
        """Return accepted 2017 rows while ANP's live ZIP has a source gap."""
        retained_file = ensure_datasets_dir() / self.filename
        if not retained_file.exists():
            raise FileNotFoundError(
                f"ANP ZIP omits 2017 and no accepted fallback exists at {retained_file}"
            )

        retained = pd.read_csv(retained_file, encoding='utf-8-sig')
        sales_columns = [
            'Year', 'Month', 'Company', 'ProductName', 'RegionOrigin',
            'StateOrigin', 'RegionDestination', 'StateDestination', 'Market',
            'k_m3', 'Date',
        ]
        missing_columns = set(sales_columns) - set(retained.columns)
        if missing_columns:
            raise ValueError(
                'Accepted ANP fallback is missing required columns: '
                + ', '.join(sorted(missing_columns))
            )

        retained_2017 = retained.loc[
            pd.to_numeric(retained['Year'], errors='coerce').eq(2017), sales_columns
        ].copy()
        if retained_2017.empty:
            raise ValueError('ANP ZIP omits 2017 and the accepted fallback has no 2017 rows')
        retained_2017['Date'] = pd.to_datetime(retained_2017['Date'])
        return retained_2017
    
    def _process_data(self, temp_dir):
        """Process all sales files before preparing any outputs."""
        current = self._process_sales_data(temp_dir / "Liquidos_Vendas_Atual.csv")
        middle = self._process_sales_data(temp_dir / "Liquidos_Vendas_Historico_2018_a_2023.csv")
        historical = self._process_sales_data(
            temp_dir / "Liquidos_Vendas_Historico_2007_a_2017.csv", is_historical=True,
        )

        df = pd.concat([current, middle, historical])
        if not pd.to_numeric(df['Year'], errors='coerce').eq(2017).any():
            df = pd.concat([df, self._load_retained_2017_sales()])

        df = pd.merge(df, self.company_groups, how='left', on='Company')
        df['CompanyGroup'] = df['CompanyGroup'].fillna('Other')
        return df

    def _create_summary_files(self, df):
        """Create the raw data and the group and market summaries."""
        group_summ = df.drop(columns='Company')
        group_columns = group_summ.drop(columns='k_m3').columns.to_list()
        group_summ = group_summ.pivot_table(index=group_columns, values='k_m3', aggfunc='sum').reset_index()
        market_summ = df.pivot_table(
            index=['Date', 'ProductName', 'StateDestination', 'Market'],
            values='k_m3',
            aggfunc='sum',
        ).reset_index()
        return df, group_summ, market_summ

    def _save_data(self, raw_df, group_summ, market_summ):
        """Save all three outputs to the configured datasets directory."""
        for filename, frame in (
            (self.filename, raw_df),
            (self.filename_groups, group_summ),
            (self.filename_summ, market_summ),
        ):
            file_path = save_dataset(frame, filename, index=False, encoding='utf-8-sig')
            logger.info("Saved ANP sales data to %s", file_path)

    def extract(self):
        """Extract, validate and save all sales data."""
        logger.info("Starting Brazilian ANP Dynamic Panel data extraction")
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_dir = Path(temp_dir)
            self._download_and_extract_zip(temp_dir)
            df = self._process_data(temp_dir)
            self._save_data(*self._create_summary_files(df))

        logger.info("Successfully extracted data up to %s", df.Date.max())
        return df


def _to_long_anp(df: pd.DataFrame, dim_cols: dict) -> pd.DataFrame:
    """Aggregate a wide ANP dataframe to (date, value, dims) long format.

    dim_cols maps source column name -> dims key name. Value column is 'k_m3'.
    Rows with the same (date, dims) get summed before recording to avoid
    primary-key collisions.
    """
    d = df.copy()
    d['date'] = pd.to_datetime(d['Date']).dt.date
    d['value'] = pd.to_numeric(d['k_m3'], errors='coerce')
    d = d.dropna(subset=['value'])

    def _row_dims(row):
        return {out_key: (None if pd.isna(row[src]) else str(row[src])) for src, out_key in dim_cols.items()}
    d['dims'] = d.apply(_row_dims, axis=1)

    d['_dims_key'] = d['dims'].map(lambda x: tuple(sorted(x.items())))
    d = d.groupby(['date', '_dims_key'], as_index=False).agg({'value': 'sum', 'dims': 'first'})
    return d[['date', 'value', 'dims']]


def run():
    """Entry point with Offline compatibility wrapper.

    Writes CSVs as before and prepares compatibility records GROUPS and SUMM_MARKET to Offline.
    The RAW per-company dataset is intentionally left out because it is not
    consumed by any Streamlit page.
    """
    with track_run("br_anp_dinamico") as stats:
        extractor = BrazilANPDinamicoExtractor()
        df = extractor.extract()
        # Re-derive the two summary frames (same logic as _create_summary_files)
        raw_df = df.copy()

        group_summ = df.drop(['Company'], axis=1)
        index_list = group_summ.drop(columns=['k_m3']).columns.to_list()
        group_summ = group_summ.pivot_table(index=index_list, values='k_m3', aggfunc='sum').reset_index()

        market_summ = df.pivot_table(
            values=['k_m3'],
            index=['Date', 'ProductName', 'StateDestination', 'Market'],
            aggfunc='sum',
        ).reset_index()

        # BR_ANP_DINAMICO_GROUPS: Year, Month, ProductName, RegionOrigin, StateOrigin,
        # RegionDestination, StateDestination, Market, Date, CompanyGroup, k_m3
        try:
            long_groups = _to_long_anp(
                group_summ,
                dim_cols={
                    'ProductName': 'product',
                    'RegionOrigin': 'region_origin',
                    'StateOrigin': 'state_origin',
                    'RegionDestination': 'region_destination',
                    'StateDestination': 'state_destination',
                    'Market': 'market',
                    'CompanyGroup': 'company_group',
                },
            )
            r = record_series(long_groups, series_id="BR_ANP_DINAMICO_GROUPS", run_id=stats["run_id"])
            stats["rows_written"] += r.rows_written
            stats["rows_added"]   += r.rows_added
            stats["rows_revised"] += r.rows_revised
            logger.info(f"BR_ANP_DINAMICO_GROUPS compatibility hook: processed {r.rows_written}, added {r.rows_added}, revised {r.rows_revised}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Offline compatibility failed for BR_ANP_DINAMICO_GROUPS: {e}")

        # BR_ANP_DINAMICO_SUMM_MARKET: Date, ProductName, StateDestination, Market, k_m3
        try:
            long_market = _to_long_anp(
                market_summ,
                dim_cols={
                    'ProductName': 'product',
                    'StateDestination': 'state_destination',
                    'Market': 'market',
                },
            )
            r = record_series(long_market, series_id="BR_ANP_DINAMICO_SUMM_MARKET", run_id=stats["run_id"])
            stats["rows_written"] += r.rows_written
            stats["rows_added"]   += r.rows_added
            stats["rows_revised"] += r.rows_revised
            logger.info(f"BR_ANP_DINAMICO_SUMM_MARKET compatibility hook: processed {r.rows_written}, added {r.rows_added}, revised {r.rows_revised}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Offline compatibility failed for BR_ANP_DINAMICO_SUMM_MARKET: {e}")

        # ----------------------------------------------------------------
        # Pre-aggregated companion series for the Fuel Distribution page.
        # Same source data, narrower dimension sets so pages can read compact
        # local summaries instead of processing the full 495K/67K rows.
        # NI rows in StateDestination/RegionDestination are dropped; every
        # consumer chart filters them out anyway.
        # ----------------------------------------------------------------
        market_no_ni = market_summ[market_summ['StateDestination'] != 'NI'].copy()
        groups_no_ni = group_summ[
            (group_summ['StateDestination'] != 'NI')
            & (group_summ['RegionDestination'] != 'NI')
        ].copy()

        aggregates = [
            (
                "BR_ANP_DINAMICO_MARKET_BY_PRODUCT_STATE_MONTHLY",
                market_no_ni.groupby(
                    ['Date', 'ProductName', 'StateDestination'], as_index=False
                )['k_m3'].sum(),
                {
                    'ProductName': 'product',
                    'StateDestination': 'state_destination',
                },
            ),
            (
                "BR_ANP_DINAMICO_MARKET_BY_PRODUCT_SEGMENT_MONTHLY",
                market_summ.groupby(
                    ['Date', 'ProductName', 'Market'], as_index=False
                )['k_m3'].sum(),
                {
                    'ProductName': 'product',
                    'Market': 'market',
                },
            ),
            (
                "BR_ANP_DINAMICO_GROUPS_BY_PRODUCT_COMPANY_MONTHLY",
                groups_no_ni.groupby(
                    ['Date', 'ProductName', 'CompanyGroup'], as_index=False
                )['k_m3'].sum(),
                {
                    'ProductName': 'product',
                    'CompanyGroup': 'company_group',
                },
            ),
            (
                "BR_ANP_DINAMICO_GROUPS_BY_PRODUCT_COMPANY_REGION_MONTHLY",
                groups_no_ni.groupby(
                    ['Date', 'ProductName', 'CompanyGroup', 'RegionDestination'],
                    as_index=False,
                )['k_m3'].sum(),
                {
                    'ProductName': 'product',
                    'CompanyGroup': 'company_group',
                    'RegionDestination': 'region_destination',
                },
            ),
            (
                "BR_ANP_DINAMICO_GROUPS_BY_PRODUCT_COMPANY_MARKET_MONTHLY",
                groups_no_ni.groupby(
                    ['Date', 'ProductName', 'CompanyGroup', 'Market'], as_index=False
                )['k_m3'].sum(),
                {
                    'ProductName': 'product',
                    'CompanyGroup': 'company_group',
                    'Market': 'market',
                },
            ),
        ]

        for series_id, agg_df, dim_map in aggregates:
            try:
                long_agg = _to_long_anp(agg_df, dim_cols=dim_map)
                r = record_series(long_agg, series_id=series_id, run_id=stats["run_id"])
                stats["rows_written"] += r.rows_written
                stats["rows_added"]   += r.rows_added
                stats["rows_revised"] += r.rows_revised
                logger.info(
                    f"{series_id} compatibility hook: processed {r.rows_written}, "
                    f"added {r.rows_added}, revised {r.rows_revised}"
                )
            except Exception as e:  # noqa: BLE001
                logger.error(f"Offline compatibility failed for {series_id}: {e}")


def main():
    """Backwards-compatible alias for run()."""
    return run()


if __name__ == "__main__":
    run()
