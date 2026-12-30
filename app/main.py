"""The factory App (skeleton). Runs on Databricks Apps, deployed by the bundle. Roles are added one by one."""

import os

import uvicorn
from fastapi import FastAPI

app = FastAPI(title="Agent factory")


@app.get("/health")
def health():
    return {"status": "ok", "app": "agent-factory", "roles_ready": []}


if __name__ == "__main__":
    # Databricks Apps tells the app which port to use through DATABRICKS_APP_PORT.
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("DATABRICKS_APP_PORT", "8000")))
