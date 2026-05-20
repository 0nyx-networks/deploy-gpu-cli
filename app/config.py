from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = ROOT / "templates"

_log = logging.getLogger("config")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runpod credential.
    runpod_api_key: str = Field(default="", alias="RUNPOD_API_KEY")

    # Tailscale.
    tailscale_api_key: str = Field(default="", alias="TAILSCALE_API_KEY")
    tailscale_tailnet: str = Field(default="-", alias="TAILSCALE_TAILNET")
    tailscale_tags: str = Field(default="tag:cloud-gpu-pods", alias="TAILSCALE_TAGS")

    # Optional SSH key injected via Runpod's PUBLIC_KEY env var.
    ssh_public_key: str = Field(default="", alias="SSH_PUBLIC_KEY")

    @property
    def tailscale_tag_list(self) -> list[str]:
        return [t.strip() for t in self.tailscale_tags.split(",") if t.strip()]


class SearchFilter(BaseModel):
    """Runpod GPU search/filter constraints.

    Field names mirror the Runpod console's "Filter GPUs" / "Region" dialogs
    so a profile.json maps 1:1 to what an operator would tick in the UI.
    """

    # ---- GPU selection (Filter GPUs > GPU picker) ----
    gpu_name: list[str] = Field(default_factory=list)
    # Client-side filter on catalog `memoryInGb` (vRAM per GPU).
    gpu_ram_gb_min: int | None = None
    max_dph: float | None = None

    # ---- Region (Region dialog) ----
    # Mixed list of either ISO-3166 alpha-2 country codes (e.g. "JP") or
    # specific Runpod data-center IDs (e.g. "AP-JP-1"). Entries containing
    # "-" are treated as data_center_id; otherwise as country_code.
    # Tried in order; an empty list means "any region".
    region: list[str] = Field(default_factory=list)

    # ---- Filter GPUs dialog ----
    cloud_type: Literal["ALL", "SECURE", "COMMUNITY"] = "SECURE"
    # vCPUs / GPU (UI: "vCPUs / GPU").
    min_vcpu_per_gpu: int = 1
    # System RAM / GPU in GB (UI: "RAM / GPU").
    min_ram_per_gpu_gb: int = 1
    # UI: "Internet speed" (Mbps). Passed as Runpod minDownload / minUpload.
    min_download_mbps: int | None = None
    min_upload_mbps: int | None = None
    # UI: "Public IP".
    support_public_ip: bool = False
    # UI: "CUDA versions". List of allowed CUDA versions (e.g. ["12.8", "13.0"]).
    cuda_versions: list[str] = Field(default_factory=list)

    # ---- Pod-creation parameters (not exposed in the Filter dialog) ----
    network_volume_id: str | None = None

    @model_validator(mode="after")
    def _warn_unlikely_combinations(self) -> "SearchFilter":
        """Emit warnings for filter combinations that are very unlikely to
        find any matching machine on Runpod. These are *not* validation
        errors (the user may know better than us); they only surface common
        foot-guns in the logs before we waste time on doomed create attempts.
        """
        if self.cloud_type == "COMMUNITY" and (self.min_download_mbps or 0) >= 300:
            _log.warning(
                "search.min_download_mbps=%s on COMMUNITY pool is very restrictive; "
                "most community hosts advertise <300 Mbps. Consider lowering or using SECURE.",
                self.min_download_mbps,
            )
        if self.cloud_type == "COMMUNITY" and self.support_public_ip:
            _log.warning(
                "search.support_public_ip=true on COMMUNITY pool is rarely satisfied; "
                "most community hosts do not provide public IPs."
            )
        return self


class TargetProfile(BaseModel):
    name: str
    image: str
    onstart_script: str  # path relative to template dir
    env: dict[str, Annotated[str, BeforeValidator(str)]] = Field(default_factory=dict)
    runtype: Literal["ssh", "ssh_proxy", "args", "jupyter"] = "ssh"
    # ---- Pod-creation settings (NOT search filters) ----
    num_gpus: int = 1
    container_disk_gb: int = 32
    volume_gb: int = 0
    volume_mount_path: str = "/workspace"
    search: SearchFilter = Field(default_factory=SearchFilter)
    exposed_ports: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _warn_resource_combinations(self) -> "TargetProfile":
        total_vcpu = self.search.min_vcpu_per_gpu * max(1, self.num_gpus)
        if total_vcpu > 32:
            _log.warning(
                "search.min_vcpu_per_gpu(%s) * num_gpus(%s) = %s vCPU is very high; "
                "few machines satisfy this.",
                self.search.min_vcpu_per_gpu, self.num_gpus, total_vcpu,
            )
        total_ram = self.search.min_ram_per_gpu_gb * max(1, self.num_gpus)
        if total_ram > 256:
            _log.warning(
                "search.min_ram_per_gpu_gb(%s) * num_gpus(%s) = %s GB RAM is very high; "
                "few machines satisfy this.",
                self.search.min_ram_per_gpu_gb, self.num_gpus, total_ram,
            )
        return self

    @classmethod
    def load(cls, target: str) -> "TargetProfile":
        path = TEMPLATE_DIR / target / "profile.json"
        if not path.exists():
            raise FileNotFoundError(f"profile not found: {path}")
        data = json.loads(path.read_text())
        return cls.model_validate(data)

    def onstart_text(self) -> str:
        path = TEMPLATE_DIR / self.onstart_script
        return path.read_text()
