param(
    [Parameter(Position = 0)]
    [ValidateSet("run", "down", "test", "lint", "load", "local")]
    [string]$Task = "run"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

try {
    switch ($Task) {
        "run" {
            docker compose up --build
        }
        "down" {
            docker compose down -v
        }
        "test" {
            docker compose up -d --wait db
            python -m pytest tests/ -v
        }
        "lint" {
            python -m ruff check app tests scripts
        }
        "load" {
            docker compose up -d --build --wait
            python scripts/load_test.py
        }
        "local" {
            python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
        }
    }
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}
