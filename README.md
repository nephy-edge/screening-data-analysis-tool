# Lending — LTV / Unit Economics Analysis

React + FastAPI re-implementation of the Lendable **SC Analysis for LTV and UE**
workbook (Lending, Revolving and Rental models), verified against the workbook
calculation engine.

The Rental & Subscription model is hidden in the deployed app; its code lives in
`rental/`.

Code layout: `lending/`, `revolving/` and `rental/` hold each model's engine,
`shared/` the code all models use (exports, warehouse, AI, storage, login),
`web_api/` the backend, `web/` the React app and `tests/` the test suite
(grouped the same way: `tests/lending/`, `tests/revolving/`, `tests/rental/`,
`tests/shared/`).

## Run locally

```powershell
cd web
npm install
npm run dev
```

This starts the FastAPI backend on `http://localhost:8000` and the React app (Vite)
alongside it. Secrets (Snowflake, Google, DeepInfra, AWS, Slack) are read from `.env`.

## Development

Install runtime + dev dependencies into the project venv:

```powershell
.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt
```

Lint and format (via [Ruff](https://docs.astral.sh/ruff/)):

```powershell
.venv\Scripts\ruff.exe check .
.venv\Scripts\ruff.exe format .
```

Run tests:

```powershell
.venv\Scripts\pytest.exe
```

Optionally enable pre-commit hooks so lint/format run automatically on `git commit`:

```powershell
.venv\Scripts\pre-commit.exe install
```

CI (`.github/workflows/ci.yml`) runs `ruff check`, `ruff format --check`, and `pytest`
on every push and pull request.

## Deploy

CircleCI builds `Dockerfile.web` (React app + FastAPI in one image), checks it starts
healthy, and deploys it to ECS Express. Configuration and secrets come from the task's
environment variables.
