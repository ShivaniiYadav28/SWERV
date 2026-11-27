# SWERV Delivery Time Prediction Dataset

This standalone Python workspace extracts real completed SWERV dispatch
requests from MongoDB and also supports a separate, clearly labeled synthetic
prototype for experimentation. Synthetic records never enter MongoDB or the
real delivery dataset, and synthetic evaluation does not establish real-world
accuracy.

## Requirements

- Python 3.10 or newer
- A MongoDB URI with read access to `dispatchrequests` and
  `dispatchrequestactivities` and `proofOfDeliveries`

The pipeline only uses MongoDB `find` queries. For least-privilege access, use a
MongoDB account with read-only permissions for the SWERV database.

## Setup

From the repository root, create a virtual environment and install the Python
dependencies:

```powershell
cd ml/delivery_time_prediction
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

The script reads `MONGO_URI` from the process environment. It also loads the
existing `backend/.env` when present, without overriding an environment value.
If you need a separate ML environment file, copy `.env.example` to `.env` in
this workspace and set `MONGO_URI` there. Do not commit `.env` or share the URI.
If the URI does not specify a database, this pipeline follows the backend's
Mongoose default database (`test`). Set `MONGO_DATABASE` to override that name.

For a local read-only database user, grant read access to the SWERV database;
the pipeline itself never inserts, updates, deletes, or runs write commands.

## Run

From `ml/delivery_time_prediction`, print current MongoDB-backed collection
progress without writing the CSV or report:

```powershell
python src/dataset.py --check
```

Export the verified real dataset and its quality report:

```powershell
python src/dataset.py
```

Both commands use projected, batched MongoDB reads only. The export command
writes only under the ignored local `data/real/` directory; it does not modify
the tracked processed or synthetic datasets and does not insert, update, or
delete MongoDB records. The report includes valid and excluded records with
reasons, POD/lifecycle timestamp conflicts, missing values, label availability,
chronological split counts, and training readiness.

Outputs are written to `data/real/`:

- `delivery_time_dataset.csv`
- `data_quality_report.json`
- `manifest.json`

Each row must have explicitly established real/operational provenance and
exactly one POD from the physical MongoDB collection `proofofdeliveries`. Its
lifecycle `delivered` event timestamp must exactly match the POD `deliveredAt`
instant after UTC normalization; missing, duplicate, invalid, and conflicting
POD data is excluded and reported. Synthetic/demo and unknown-provenance
records are excluded and counted separately. Provenance must contain an
explicit recognized real marker (`real`, `operational`, `production`, or
`live`); missing, unrecognized, or conflicting markers are not treated as real.
The target is `delivery_duration_minutes`, calculated from the final valid
assignment before pickup to the verified delivery time. Dispatch and POD IDs,
timestamps, and split labels are provenance columns, not model inputs. The
explicit feature allowlist contains request/assignment times, priority, and
package fields. Pickup/destination coordinates and assignment coordinate
snapshots are not queried or exported.
The manifest records source collections, export time, code revision, hashes,
and `synthetic_rows: 0`.

The export is split chronologically by assignment time into train/validation/
test partitions. Records sharing the same assignment timestamp remain in one
partition. Readiness is false unless the existing 200-record training floor is
preserved and all three partitions meet their minimum sizes. Export does not
train or retrain any model. The real output is intentionally separate from the
current training workflow; wait for separate approval before training.

Each request is matched to its lifecycle and assignment activity records. With
repeated assignments, the pipeline uses the latest assignment event before
pickup and verifies it matches the agent currently assigned to the completed
request. The real exporter validates assignment, assigned, pickup, in-transit
and delivery events; duplicate lifecycle events; event ordering; reassignment
history; the final assigned agent; positive target duration; and the verified
POD timestamp. Invalid rows are excluded and counted by reason in the quality
report. Agent GPS history is never queried or used.

Agent vehicle type is currently left out: SWERV activity events do not capture
the vehicle value at assignment time, and the agent's current vehicle value
cannot establish what it was historically. The MongoDB projection also omits
customer names, email, phone, address, instructions, agent data, and credential
or tracking collections.

## Training remains separate

The real exporter writes only to `data/real/` and does not feed or invoke the
existing training command. Do not copy the exported data into `data/processed/`
or train on it as part of this readiness workflow. Model training and real-data
model evaluation require separate approval. The existing trainer retains its
200-record minimum and chronological test gate; synthetic and real datasets
must remain separate.

## Independent synthetic evaluation

To check an already saved synthetic Gradient Boosting artifact against a new
set of generated scenarios, run:

```powershell
python -m src.independent_evaluation
```

This command generates a separate 2,000-row dataset with its own seed and
target-generation formula. It uses the existing approved prediction-time
feature allowlist, loads `models/synthetic/gradient_boosting.joblib` without
training or saving a model, checks the live API on port 8001, and writes its
files under `data/processed/independent_testing/`. The report records the
artifact hash before and after evaluation. These results remain synthetic-only
and are not real-world validation.

Run the safety, extraction, and export tests with Python's built-in test runner:

```powershell
python -m unittest discover -s tests -v
```

## LaDe-D local research dataset

The separate `src.lade_research` workflow prepares a 10,000-row local research
subset from one pinned LaDe-D Jilin delivery shard. It does not call MongoDB,
modify the existing SWERV datasets, change production features, or save a model:

```powershell
python -m src.lade_research
```

The source is a 2,271,457-byte Parquet file from the Hugging Face dataset at a
pinned revision. Although the official project overview describes CSV files,
the selected current Hugging Face artifact is Parquet; the script converts its
validated rows to a prepared CSV. Only this one delivery shard is downloaded;
no pickup data, trajectories, or other city shards are used. Raw input is
stored under ignored `data/raw/`, and prepared files are stored under ignored
`data/real/lade_d/`.

The preparation validates unique `order_id` values, timestamp formats,
positive durations, `ds`/delivery-date agreement, and the documented
2022-05-01 through 2022-10-31 coverage. It reports every exclusion reason and
the number of valid unique rows before selection; it refuses to evaluate unless
at least 10,000 are available. Delivery duration is computed only as
`delivery_time - accept_time`, interpreting source times as China Standard
Time (UTC+08:00) and storing timestamps in UTC.

The CSV retains UTC timestamps and source-row provenance for audit, but omits
raw package/courier IDs, coordinates, GPS fields, and all other source fields.
The model's explicit feature allowlist contains only acceptance-time hour,
weekday, and month. Delivery timestamps and labels are never model inputs.
Equal acceptance timestamps remain in one chronological train/validation/test
split. The script compares a train-median baseline with two regressors, selects
using validation MAE, then reports held-out test metrics. It saves no model;
results are marked successful only if the selected model beats the median
baseline on test MAE.

The Hugging Face card carries Apache-2.0 license metadata, while the
maintainers describe LaDe as research-purpose data and refer to terms that are
not linked in the fetched README. This workflow is limited to local research
evaluation, not deployment or production use. Resolve any additional terms
with the dataset provider before broader use. Outputs include a quality report,
evaluation report, and a manifest with source and output hashes, source/code
revisions, time coverage, and `synthetic_rows: 0`. The dataset is external
research data and must never be represented as SWERV operational data.

### All-valid Jilin feature research

The follow-up `src.lade_research_v2` workflow uses the already-downloaded,
hash-pinned Jilin shard and writes a new bundle to
`data/real/lade_d_all_valid_v3/`. It refuses to run if that output directory
already exists, preserving both the earlier 10k dataset and any previous v2
results. It performs no MongoDB access and saves no model artifacts:

```powershell
python -m src.lade_research_v2
```

This version uses all valid unique source rows (not a chronological prefix),
derives minute-of-day and cyclic acceptance-time, weekday, and month features,
and excludes `aoi_type` because the source documentation does not establish
that it is available at prediction time. It also excludes region and all
identifiers, coordinates, GPS, delivery-time, delivery-date, and post-delivery
fields from model features.

Evaluation uses expanding monthly validation blocks (June, July, and August)
and a final September-October test period. Both a training-only global median
and a training-only hourly median with a global fallback are evaluated against
Gradient Boosting and Random Forest using absolute-error objectives. Reports
include MAE, RMSE, R², monthly test metrics, acceptance-hour sample counts and
errors, fold-level stability, and the source/output hashes. No improvement is
claimed unless a model beats both baselines in every rolling validation fold
and in the final test period.

Focused preparation tests:

```powershell
python -m unittest discover -s tests -p test_lade_research.py -v
```

## Synthetic prototype

When there are not enough real deliveries, generate a separate set of 10,000
Bengaluru-style examples and compare the same three models. This path does not
connect to MongoDB and does not read or overwrite the real CSV or reports:

```powershell
python -m src.synthetic_dataset
python -m src.train_synthetic
```

The generator uses a fixed random seed. Every row has `data_source=synthetic`
and a synthetic record ID. Its target includes distance, assignment-time
traffic period, priority, category, weight, quantity, and random variation.
Delivery timestamps and post-assignment values are not exported as model
features; the existing assignment-time allowlist is reused.

Outputs are kept separate:

- Dataset: `data/processed/synthetic_delivery_time_dataset.csv`
- Metrics and provenance: `data/processed/synthetic_training_evaluation_report.json`
- Three trained pipelines and metadata: `models/synthetic/`

Training uses the newest 20% chronologically as test data. For 10,000 rows,
that is 8,000 training rows and 2,000 test rows. It compares Linear Regression,
Random Forest, and Gradient Boosting using MAE, RMSE, and R², then identifies
the lowest-MAE model. Scores describe performance on generated data only and
do not establish accuracy on real deliveries.

### Run FastAPI with the selected synthetic model

The API now defaults to the model selected in the synthetic evaluation report:
`models/synthetic/gradient_boosting.joblib`. You can still choose another
artifact explicitly. Relative `DELIVERY_MODEL_PATH` values are resolved from
this prediction workspace, so the result does not depend on the shell's current
directory.

```powershell
$report = Get-Content data/processed/synthetic_training_evaluation_report.json -Raw | ConvertFrom-Json
$env:DELIVERY_MODEL_PATH = $report.best_model_artifact
python -m uvicorn src.api:app --host 127.0.0.1 --port 8001
```

`GET http://127.0.0.1:8001/health` shows availability and a model version that
contains `synthetic`. `POST /predict` keeps the existing response schema, and
its model version identifies the synthetic artifact. Missing or invalid models
still return the existing unavailable response.

Run all tests, including synthetic data, leakage, chronological split, model
loading, and API checks:

```powershell
python -m unittest discover -s tests -v
```

## Run the local prediction service

Start the API from this workspace:

```powershell
python -m uvicorn src.api:app --host 127.0.0.1 --port 8001
```

Open `http://127.0.0.1:8001/docs` for the local API description. `GET /health`
reports service status (`status: "ok"`), model availability (`model_available`),
the loaded model/baseline version (`model_version`), and artifact loading
status (`artifacts_loaded`). `POST /predict` accepts only request creation and
assignment timestamps, priority, package category, weight, quantity, and optional
pickup/destination coordinate pairs. It rejects extra fields such as delivery time
or final status. Straight-line distance is derived from valid coordinate pairs using
the same calculation as the dataset pipeline.

For deployment configuration, Render settings, artifact loading strategies, and
backend integration architecture, see [DEPLOYMENT.md](DEPLOYMENT.md) and
[render.yaml](render.yaml).

The service defaults to the selected synthetic Gradient Boosting model, or the
path set by `DELIVERY_MODEL_PATH`. It verifies that the artifact is a fitted
scikit-learn pipeline with the expected input columns and checks the synthetic
metadata when it is present. The synthetic model is for local prototype testing;
its evaluation does not establish accuracy on real SWERV deliveries. If the
artifact is missing or invalid, `POST /predict` returns HTTP 503 with
`prediction_status: "unavailable"` and a null prediction. It never returns a
placeholder duration. If a model is generated after the API starts, the
service checks again on the next request. Model artifacts use Python
pickle-based joblib format, so only load files generated and controlled by
this project.

The service binds to localhost for development. The existing Node.js backend
can call it through `ML_SERVICE_BASE_URL` and uses the existing `/predict`
response fields. Do not expose it publicly before adding the deployment and
access controls required by the target environment.

## Version 2 generalization workflow

The version 2 workflow uses one shared target generator for training,
validation, and a new final independent test. It leaves the original datasets,
reports, and model artifacts in place.

Generate new training and validation datasets:

```powershell
python -m src.v2_dataset
```

This writes 10,000 training rows and 2,000 validation rows under
`data/processed/v2/`, with independent seeds and no overlapping scenarios.
The shared target code is `src/v2_target.py`. It converts aware timestamps to
`Asia/Kolkata` before identifying weekday rush hours. Its simulated target is:

```text
road_distance = straight_line_distance * triangular(1.12, 1.31, 1.52)
travel_minutes = road_distance / uniform_speed(21, 32 km/h) * 60 * congestion
duration = max(5, travel_minutes * priority_factor * package_factor
              + 6 + 0.72 * sqrt(weight_kg) + 1.1 * (quantity - 1)
              + Gamma(shape=1.7, scale=1.7)
              + Normal(0, max(2.5, 9% of travel_minutes)))
```

Congestion is sampled from 1.12–1.42 on weekday rush hours, 0.96–1.20 on
weekday non-rush hours, and 0.90–1.16 on weekends. Priority and package
factors are defined in `v2_target.py`. The target uses the generated true
trip distance even when a coordinate pair is hidden from model inputs; this
represents a real delivery whose label exists while its map coordinates are
missing. It also means missing-coordinate predictions have less information.
Quantities range from 1 to 5, timestamps cover all local hours, distances
span a wider city radius, and coordinate pairs are sometimes unavailable.

Tune and compare models using training data for fitting and validation data
for model selection:

```powershell
python -m src.v2_training
```

The report and new artifact are saved under `data/processed/v2/` and
`models/v2/`. The final model is refit on training plus validation after the
validation selection is complete. It uses local-hour features and coordinate
availability indicators derived from inputs already present in `/predict`.
The request and response schemas are unchanged. The model loader selects the
matching v1 or v2 feature builder from artifact metadata.

For the final independent evaluation only, start FastAPI with the selected v2
artifact on a separate local port:

```powershell
$report = Get-Content data/processed/v2/training_report.json -Raw | ConvertFrom-Json
$env:DELIVERY_MODEL_PATH = $report.model_artifact
python -m uvicorn src.api:app --host 127.0.0.1 --port 8003
```

Then, in another terminal, generate and evaluate the new 2,000-row independent
test:

```powershell
python -m src.v2_independent_evaluation
```

The independent dataset is created after validation-based selection and kept
separate at `data/processed/v2/independent_test_dataset.csv`. Its evaluation
report is `data/processed/v2/independent_evaluation_report.json`. It is not
used to tune or train the model. The API can be tested by the existing Node.js
integration by setting `ML_SERVICE_BASE_URL=http://127.0.0.1:8003` for the
backend process. All results remain synthetic and do not establish
real-world accuracy.
