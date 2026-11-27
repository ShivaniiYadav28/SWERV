# SWERV Delivery Time Prediction – Render Deployment Guide

This document describes the deployment architecture, configuration parameters, model artifact strategies, and backend integration requirements for deploying the SWERV Delivery Time Prediction FastAPI service on Render as a dedicated Web Service.

---

## 1. Service Overview & Architecture

SWERV uses a decoupled microservice architecture:
- **Frontend**: React / Vite hosted on Vercel.
- **Backend**: Node.js / Express hosted on Render.
- **Database**: MongoDB Atlas.
- **ML Services**: Independent Python FastAPI microservices (Delivery Time Prediction, Smart Agent Assignment, Demand Forecasting, Anomaly Detection).

### Recommended Request Flow:
```
[Browser / Client]
       │
       ▼  (HTTPS / JWT Auth)
[Node.js Backend on Render]
       │
       ▼  (Internal Server-to-Server HTTP POST /predict)
[Delivery Time Prediction Service on Render]
```

**Security Principle**: The ML service is an internal backend component. It communicates with the Node.js backend through a server-side URL (or Render Private Network). Internal URLs, credentials, and artifact paths are never exposed directly to the public browser.

---

## 2. Render Web Service Configuration

| Configuration Field | Value | Notes |
| :--- | :--- | :--- |
| **Service Type** | Web Service | Python runtime |
| **Root Directory** | `ml/delivery_time_prediction` | Isolates ML service from the rest of the repository |
| **Environment** | `Python` | Python 3.10+ |
| **Build Command** | `pip install -r requirements.txt` | Installs pinned FastAPI, scikit-learn, joblib, and pandas |
| **Start Command** | `uvicorn src.api:app --host 0.0.0.0 --port $PORT` | Binds to all interfaces using Render's `$PORT` |
| **Health Check Path** | `/health` | Verifies service liveness and artifact loading status |
| **Auto-Deploy** | Disabled (`false`) | Manual approval required for all deployments |

### Port Configuration:
Render dynamically assigns a port via the `$PORT` environment variable (default: `10000`). The service binds to `0.0.0.0` and listens on `$PORT`.

---

## 3. Environment Variables

| Variable | Required | Description | Example / Default |
| :--- | :--- | :--- | :--- |
| `PORT` | Yes (Render-injected) | HTTP listening port provided by Render | `10000` |
| `PYTHON_VERSION` | Yes | Pinned Python runtime version | `3.10.14` |
| `DELIVERY_MODEL_PATH` | Optional | Absolute or package-relative path to approved model artifact | Unset (defaults to safe 503 unavailable) |

> [!CAUTION]
> **No Hardcoded Credentials**: Never commit or hardcode MongoDB connection strings, API tokens, or S3 credentials in source code or `render.yaml`. All sensitive parameters must be configured via Render Environment Variables.

---

## 4. Model Artifact Supply Strategy

Render Web Services operate on an **ephemeral filesystem**. Any file written to the instance at runtime is lost upon container restart, scaling, or redeployment.

### Approved Artifact Delivery Strategies:
1. **Pre-packaged Release Artifact (Recommended when approved)**:
   - The validated model pipeline `.joblib` and its accompanying `.metadata.json` are packaged during CI/CD build or committed to an approved private artifact registry.
   - `DELIVERY_MODEL_PATH` is pointed to the artifact location within the deployed service directory.
2. **Object Storage Download at Startup (Cloudflare R2 / S3)**:
   - Similar to the SWERV POD evidence architecture, the model artifact can be stored in private S3/R2 storage with a SHA-256 verification hash.
   - A startup entrypoint script downloads the artifact into `/tmp/model.joblib`, verifies the digest against a pinned hash, and sets `DELIVERY_MODEL_PATH=/tmp/model.joblib`.
3. **Render Persistent Disk**:
   - A persistent disk can be mounted at `/var/data/models/` for persistent model storage across redeployments.

### Current Production Model Status:
- **No production model artifact is currently approved.**
- The genuine 10,000-record LaDe-D experiment demonstrated that the Gradient Boosting model (MAE 94.52 min) did not outperform the median baseline (MAE 91.40 min).
- Expanded research on all valid records similarly showed inconsistent improvement over the time-of-day median baseline.
- If no valid artifact is supplied via `DELIVERY_MODEL_PATH`, the service starts cleanly, reports `model_available: false, artifacts_loaded: false` on `GET /health`, and safely responds with HTTP 503 on `POST /predict`. It **never** returns synthetic or fabricated predictions in production.

---

## 5. API Endpoints

### 5.1 Health Check: `GET /health`
Returns service status and artifact readiness.

**Response (Model Loaded)**:
```json
{
  "status": "ok",
  "model_available": true,
  "model_version": "gradient_boosting-synthetic-8f3b61cb88f2",
  "artifacts_loaded": true
}
```

**Response (No Artifact Loaded / Standby)**:
```json
{
  "status": "ok",
  "model_available": false,
  "model_version": null,
  "artifacts_loaded": false
}
```

### 5.2 Prediction: `POST /predict`
Generates predicted delivery duration from assignment-time features.

**Request Schema**:
```json
{
  "request_created_at": "2026-11-07T08:00:00Z",
  "assigned_at": "2026-11-07T08:10:00Z",
  "priority": "standard",
  "package_category": "parcel",
  "weight_kg": 2.5,
  "quantity": 1,
  "pickup_latitude": 12.9,
  "pickup_longitude": 77.5,
  "destination_latitude": 13.0,
  "destination_longitude": 77.6
}
```

**Response (Available)**:
```json
{
  "predicted_duration_minutes": 24.5,
  "model_version": "gradient_boosting-synthetic-8f3b61cb88f2",
  "prediction_status": "available",
  "message": "Prediction generated by the installed trained model (24.5 minutes; version: gradient_boosting-synthetic-8f3b61cb88f2)."
}
```

**Response (Unavailable - HTTP 503)**:
```json
{
  "predicted_duration_minutes": null,
  "model_version": null,
  "prediction_status": "unavailable",
  "message": "Prediction is unavailable because no valid trained model artifact is installed."
}
```

**Validation Error - HTTP 422**:
- Returned when required fields are missing, input types are invalid, coordinate pairs are incomplete or out of bounds, timestamps lack timezones, or unassigned/post-delivery fields (like `delivered_at`) are supplied.

---

## 6. Licensing & Data Governance Constraints

1. **LaDe-D Dataset Status**:
   - Hugging Face metadata lists `Apache-2.0`, but maintainers explicitly describe LaDe as "research-purpose data" subject to unlinked research-use terms.
   - Model training and deployment rights for commercial/operational use are legally ambiguous.
   - **No LaDe-derived model artifact may be packaged, distributed, or deployed publicly without explicit clearance from Cainiao-AI.**
2. **Operational Data Isolation**:
   - Synthetic data must never be used or represented as genuine operational data.
   - The service maintains strict data provenance tracking attached to all versions and artifacts.

---

## 7. Node.js Backend Integration

In the SWERV Node.js backend (`backend/src/services/deliveryPredictionService.ts`), configure:
```env
ML_SERVICE_BASE_URL=https://swerv-delivery-time-prediction.onrender.com
# Or via Render Private Networking:
# ML_SERVICE_BASE_URL=http://swerv-delivery-time-prediction:10000
```

The backend calls `POST ${ML_SERVICE_BASE_URL}/predict` and expects the canonical JSON keys:
`predicted_duration_minutes`, `model_version`, `prediction_status`, and `message`.
If the ML service returns HTTP 503, the backend safely handles the unavailable state without crashing.
