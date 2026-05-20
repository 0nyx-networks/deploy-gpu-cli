from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

log = logging.getLogger("runpod")

# Runpod REST API base. See https://docs.runpod.io/api-reference/overview .
API_BASE = "https://rest.runpod.io/v1"


class RunpodError(RuntimeError):
    pass


# Short-name -> full Runpod GPU type id mapping. The full IDs match the
# `gpuTypeIds` enum in the REST API OpenAPI schema. The REST API has no
# `/gpuTypes` endpoint, so we resolve names locally to avoid an extra
# dependency on the legacy GraphQL catalog.
_GPU_ALIAS: dict[str, list[str]] = {
    "rtx5090": ["NVIDIA GeForce RTX 5090"],
    "rtx4090": ["NVIDIA GeForce RTX 4090"],
    "rtx3090": ["NVIDIA GeForce RTX 3090"],
    "rtxa6000": ["NVIDIA RTX A6000"],
    "rtxa5000": ["NVIDIA RTX A5000"],
    "rtxa4500": ["NVIDIA RTX A4500"],
    "rtxa4000": ["NVIDIA RTX A4000"],
    "rtx6000ada": ["NVIDIA RTX 6000 Ada Generation"],
    "rtx4000ada": ["NVIDIA RTX 4000 Ada Generation"],
    "rtx2000ada": ["NVIDIA RTX 2000 Ada Generation"],
    "rtxpro6000blackwell": ["NVIDIA RTX PRO 6000 Blackwell Server Edition"],
    "h100": ["NVIDIA H100 80GB HBM3", "NVIDIA H100 PCIe", "NVIDIA H100 NVL"],
    "h100pcie": ["NVIDIA H100 PCIe"],
    "h100sxm": ["NVIDIA H100 80GB HBM3"],
    "h100nvl": ["NVIDIA H100 NVL"],
    "h200": ["NVIDIA H200"],
    "a100": ["NVIDIA A100 80GB PCIe", "NVIDIA A100-SXM4-80GB"],
    "a100pcie": ["NVIDIA A100 80GB PCIe"],
    "a100sxm": ["NVIDIA A100-SXM4-80GB"],
    "a40": ["NVIDIA A40"],
    "l40s": ["NVIDIA L40S"],
    "l40": ["NVIDIA L40"],
    "l4": ["NVIDIA L4"],
}


def _norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def resolve_gpu_type_ids(names: list[str]) -> list[str]:
    """Map user-facing GPU names (short aliases or exact IDs) to Runpod IDs.

    The order of the input list is preserved; aliases expand to all their
    candidate full IDs. Unknown entries are passed through verbatim so the
    REST API can validate them and surface an error.
    """
    if not names:
        return []
    resolved: list[str] = []
    seen: set[str] = set()

    def _add(gpu_id: str) -> None:
        if gpu_id and gpu_id not in seen:
            resolved.append(gpu_id)
            seen.add(gpu_id)

    for raw in names:
        s = raw.strip()
        if not s:
            continue
        # Exact full ID (already a Runpod gpuTypeIds value).
        if s.upper().startswith(("NVIDIA ", "AMD ", "INTEL ")):
            _add(s)
            continue
        norm = _norm(s)
        aliases = _GPU_ALIAS.get(norm)
        if aliases:
            for full_id in aliases:
                _add(full_id)
        else:
            # Unknown alias: pass through; REST API will reject if invalid.
            _add(s)
    return resolved


class RunpodClient:
    """Thin REST API client for Runpod (https://rest.runpod.io/v1).

    Uses HTTP Bearer auth with the user's Runpod API key. No GraphQL.
    """

    def __init__(self, api_key: str, *, timeout: float = 60.0):
        if not api_key:
            raise RunpodError("RUNPOD_API_KEY is empty")
        self._http = httpx.Client(
            base_url=API_BASE,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "RunpodClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- low-level request helper ----------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        try:
            r = self._http.request(method, path, json=json_body, params=params)
        except httpx.HTTPError as e:
            raise RunpodError(f"{method} {path} network error: {e}") from None

        if r.status_code == 404 and allow_404:
            return None
        if r.status_code >= 400:
            # Try to surface a structured error payload.
            try:
                body = r.json()
                if isinstance(body, dict):
                    msg = (
                        body.get("error")
                        or body.get("message")
                        or body.get("detail")
                        or json.dumps(body, ensure_ascii=False)
                    )
                else:
                    msg = str(body)
            except Exception:
                msg = r.text or f"HTTP {r.status_code}"
            if r.status_code == 401:
                msg = (
                    f"{msg or 'Unauthorized'} | Runpod REST API rejected the API key. "
                    "Legacy keys created before 2024-11-11 are GraphQL-only and do NOT "
                    "work with the v1 REST API. Generate a new key at "
                    "https://www.console.runpod.io/user/settings (Permission: All, or "
                    "Restricted with Pod read/write) and update RUNPOD_API_KEY."
                )
            elif r.status_code == 403:
                msg = (
                    f"{msg or 'Forbidden'} | The API key is valid but lacks permission "
                    "for this endpoint. Re-create the key with Permission=All or grant "
                    "Pod read/write under Restricted at "
                    "https://www.console.runpod.io/user/settings."
                )
            raise RunpodError(f"{method} {path} -> {r.status_code}: {msg}")
        if r.status_code == 204 or not r.content:
            return {}
        try:
            return r.json()
        except Exception as e:
            raise RunpodError(f"{method} {path} returned non-JSON body: {e}") from None

    # ---- pod CRUD --------------------------------------------------------

    def list_pods(self) -> list[dict[str, Any]]:
        resp = self._request("GET", "/pods", params={"includeMachine": "true"})
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict):
            for k in ("pods", "data", "items"):
                v = resp.get(k)
                if isinstance(v, list):
                    return v
        return []

    def get_pod(self, pod_id: str) -> dict[str, Any]:
        resp = self._request("GET", f"/pods/{pod_id}", params={"includeMachine": "true"}, allow_404=True)
        return resp or {}

    def find_by_name(self, name: str) -> list[dict[str, Any]]:
        return [p for p in self.list_pods() if str(p.get("name") or "") == name]

    def create_pod(
        self,
        *,
        name: str,
        image: str,
        gpu_type_ids: list[str],
        gpu_count: int = 1,
        container_disk_gb: int = 32,
        volume_gb: int = 0,
        volume_mount_path: str = "/workspace",
        ports: list[str] | None = None,
        env: dict[str, str] | None = None,
        docker_start_cmd: list[str] | None = None,
        cloud_type: str = "SECURE",
        country_codes: list[str] | None = None,
        data_center_ids: list[str] | None = None,
        network_volume_id: str | None = None,
        min_vcpu_per_gpu: int = 1,
        min_ram_per_gpu_gb: int = 1,
        min_download_mbps: int | None = None,
        min_upload_mbps: int | None = None,
        support_public_ip: bool = False,
        allowed_cuda_versions: list[str] | None = None,
        gpu_type_priority: str = "availability",
        data_center_priority: str = "availability",
    ) -> dict[str, Any]:
        """POST /v1/pods. Field names mirror the REST API JSON body."""
        if not gpu_type_ids:
            raise RunpodError("create_pod requires at least one gpu_type_ids entry")
        body: dict[str, Any] = {
            "name": name,
            "imageName": image,
            "computeType": "GPU",
            "gpuTypeIds": list(gpu_type_ids),
            "gpuCount": int(gpu_count),
            "gpuTypePriority": gpu_type_priority,
            "containerDiskInGb": int(container_disk_gb),
            "volumeInGb": int(volume_gb),
            "volumeMountPath": volume_mount_path,
            "cloudType": cloud_type,
            "minVCPUPerGPU": int(min_vcpu_per_gpu),
            "minRAMPerGPU": int(min_ram_per_gpu_gb),
            "supportPublicIp": bool(support_public_ip),
            "env": env or {},
        }
        if docker_start_cmd:
            body["dockerStartCmd"] = list(docker_start_cmd)
        if ports is not None:
            body["ports"] = list(ports)
        if country_codes:
            body["countryCodes"] = list(country_codes)
        if data_center_ids:
            body["dataCenterIds"] = list(data_center_ids)
            body["dataCenterPriority"] = data_center_priority
        if network_volume_id:
            body["networkVolumeId"] = network_volume_id
        if allowed_cuda_versions:
            body["allowedCudaVersions"] = list(allowed_cuda_versions)
        if min_download_mbps is not None:
            body["minDownloadMbps"] = int(min_download_mbps)
        if min_upload_mbps is not None:
            body["minUploadMbps"] = int(min_upload_mbps)
        return self._request("POST", "/pods", json_body=body) or {}

    def stop_pod(self, pod_id: str) -> dict[str, Any]:
        return self._request("POST", f"/pods/{pod_id}/stop") or {}

    def resume_pod(self, pod_id: str) -> dict[str, Any]:
        return self._request("POST", f"/pods/{pod_id}/start") or {}

    def terminate_pod(self, pod_id: str) -> bool:
        resp = self._request("DELETE", f"/pods/{pod_id}", allow_404=True)
        return resp is not None

    def wait_for_destroyed(
        self,
        pod_id: str,
        *,
        timeout: float = 120.0,
        poll_interval: float = 3.0,
    ) -> bool:
        deadline = time.monotonic() + timeout
        last_log = 0.0
        while time.monotonic() < deadline:
            if not self.get_pod(pod_id):
                return True
            now = time.monotonic()
            if now - last_log > 15:
                log.info("waiting for pod %s to disappear", pod_id)
                last_log = now
            time.sleep(poll_interval)
        raise RunpodError(f"timed out after {timeout:.0f}s waiting for pod {pod_id} to disappear")

    # ---- logs (Runpod REST API does not expose container stdout/stderr) --

    def get_logs(self, pod_id: str, *, tail: int | None = None, daemon: bool = False) -> str:
        """Return best-effort status info; the REST API does not expose container logs."""
        pod = self.get_pod(pod_id)
        if not pod:
            return ""
        lines: list[str] = []
        desired = pod.get("desiredStatus")
        last = pod.get("lastStatusChange") or pod.get("lastStartedAt")
        lines.append(f"[runpod] status: {desired!r} lastStatusChange={last!r}")
        machine = pod.get("machine") or {}
        if machine:
            lines.append(
                "[runpod] machine: "
                f"dataCenterId={machine.get('dataCenterId')!r} "
                f"location={machine.get('location')!r} "
                f"machineId={pod.get('machineId')!r}"
            )
        text = "\n".join(lines) + "\n"
        text += (
            "[runpod] NOTE: the REST API does not expose container logs. "
            "Use `runpodctl logs <pod-id>` or the web console for stdout/stderr.\n"
        )
        if tail:
            text = "\n".join(text.splitlines()[-tail:]) + "\n"
        if daemon:
            text = "[runpod] --daemon flag is not supported on Runpod (no-op)\n" + text
        return text
