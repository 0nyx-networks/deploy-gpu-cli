from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .config import Settings
from .deploy import DeployRequest, deploy
from .runpod import RunpodClient, RunpodError

api = FastAPI(title="deploy-gpu-cli", version="0.3.0")


class DeployBody(BaseModel):
    target: str = Field(..., examples=["ollama", "comfyui"])
    name: str | None = None
    gpu_type_id: str | None = None
    dry_run: bool = False
    wait_for_tailscale: bool = True
    wait_timeout: float = 300.0


@api.post("/deploy")
def post_deploy(body: DeployBody) -> dict:
    try:
        result = deploy(DeployRequest(**body.model_dump()))
    except (RunpodError, FileNotFoundError, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "target": result.target,
        "hostname": result.hostname,
        "gpu_type_id": result.gpu_type_id,
        "pod_id": result.pod_id,
        "deleted_offline_devices": result.deleted_offline_devices,
        "auth_key_created": result.auth_key_created,
        "tailscale_online": result.tailscale_online,
    }


@api.get("/pods")
def get_pods() -> dict:
    settings = Settings()
    try:
        with RunpodClient(settings.runpod_api_key) as rp:
            pods = rp.list_pods()
    except RunpodError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "pods": [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "status": p.get("desiredStatus"),
                "image": p.get("imageName"),
                "cost_per_hr": p.get("costPerHr"),
                "machine_id": p.get("machineId"),
            }
            for p in pods
        ]
    }


@api.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
