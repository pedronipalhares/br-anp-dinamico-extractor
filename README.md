# Brazil · ANP liquid fuel sales

Follow changes in Brazilian fuel-market participation. Reconcile corporate groups and legal entities before aggregating market shares.

**Energy and biofuels** · Python 3.11 · [Portfolio index](https://github.com/pedronipalhares/equity-research-data)

> **Download verified** · The live run produced 3 local file(s) and passed the runner’s output checks. This confirms retrieval at test time. It does not establish that every historical period is complete.

## Data and method

**Source** — `www.gov.br`

1. [br_anp_dinamico](extractors/br_anp_dinamico.py) → `BR_ANP_DINAMICO_GROUPS.csv`, `BR_ANP_DINAMICO_RAW.csv`, `BR_ANP_DINAMICO_SUMM_MARKET.csv` and additional files.

**Implementation guide** — [`_fetch_with_bypass()`](extractors/br_anp_dinamico.py#L68) · [`fetch_with_playwright()`](extractors/br_anp_dinamico.py#L91) · [`_download_and_extract_zip()`](extractors/br_anp_dinamico.py#L216) · [`_process_sales_data()`](extractors/br_anp_dinamico.py#L230) · [`normalized_header()`](extractors/br_anp_dinamico.py#L247) · [`extract()`](extractors/br_anp_dinamico.py#L374) · [`run()`](extractors/br_anp_dinamico.py#L408)

## Installation

Use an isolated environment. The commands below use macOS or Linux.

```sh
git clone https://github.com/pedronipalhares/br-anp-dinamico-extractor.git
cd br-anp-dinamico-extractor
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## Access and configuration

The code does not require an API key. Access remains subject to the source provider’s terms and availability.

## Run and verify

```sh
python -m unittest -v
python run.py --check
python run.py
```

The tests load the source modules with outbound connections disabled and check local file writes, empty results, path containment and log redaction. The second command prints the [execution plan](source.json) without downloading data. The final command runs the pipeline.

## Outputs

Look under `datasets/`. The runner checks for populated files and reports how many were written during this run. A prior file can remain available when the source has no update. Check observation dates before using it.

| File or pattern | Fields and units |
| --- | --- |
| `BR_ANP_DINAMICO_GROUPS.csv` | `Year`, `Month`, `ProductName`, `RegionOrigin`, `StateOrigin`, `RegionDestination`, `StateDestination`, `Market`, `Date`, `CompanyGroup`, `k_m3` |
| `BR_ANP_DINAMICO_RAW.csv` | `Year`, `Month`, `Company`, `ProductName`, `RegionOrigin`, `StateOrigin`, `RegionDestination`, `StateDestination`, `Market`, `k_m3`, `Date`, `CompanyGroup` |
| `BR_ANP_DINAMICO_SUMM_MARKET.csv` | `Date`, `ProductName`, `StateDestination`, `Market`, `k_m3` |
| `Liquidos_Vendas_Atual.csv` | Source-dependent fields. Inspect the output header. |
| `Liquidos_Vendas_Historico_2007_a_2017.csv` | Source-dependent fields. Inspect the output header. |

## Inspect a result

Run this from the repository root after a successful refresh.

```python
from pathlib import Path

import pandas as pd

files = sorted(Path("datasets").glob("BR_ANP_DINAMICO_GROUPS.csv"))
if not files:
    raise FileNotFoundError("Check the download summary and available products.")
frame = pd.read_csv(files[0], low_memory=False)
print(files[0].name, frame.shape)
print(frame.columns.tolist())
print(frame.tail(5).to_string(index=False))
```

## Troubleshooting and reproducibility

- **Access error** — Check the provider’s availability and your access rights. For HTTP 429, wait before retrying. Keep certificate verification enabled.
- **Empty or changed output** — Compare the source release with the expected fields above. Review the parser before filling gaps or treating missing values as zero.
- **Revision history** — Archive dated copies outside Git and record the retrieval date and source release. Re-running the same query can revise prior periods.

The repository tracks code and declared reference files. Credentials, local inputs, downloaded data, logs and virtual environments stay out of Git. Review the original provider’s terms before sharing derived data.
