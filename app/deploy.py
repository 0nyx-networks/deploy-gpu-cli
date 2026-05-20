from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from .config import SearchFilter, Settings, TargetProfile
from .runpod import RunPodClient, RunPodError, resolve_gpu_type_ids
from .tailscale import TailscaleClient

log = logging.getLogger("deploy")


@dataclass
class DeployRequest:
    target: str
    name: str | None = None
    # Optional RunPod GPU type id override (e.g. "NVIDIA GeForce RTX 5090").
    gpu_type_id: str | None = None
    dry_run: bool = False
    wait_for_tailscale: bool = True
    wait_timeout: float = 300.0


@dataclass
class DeployResult:
    target: str
    hostname: str
    gpu_type_id: str
    pod_id: str | None
    deleted_offline_devices: list[str]
    auth_key_created: bool
    tailscale_online: bool
    raw: dict[str, Any]


_HOSTNAME_RE = re.compile(r"[^a-z0-9-]+")


def normalize_hostname(name: str) -> str:
    """Tailscale hostnames must be DNS-safe; lower-case and strip junk."""
    s = _HOSTNAME_RE.sub("-", name.lower()).strip("-")
    return s[:60] or "pod"


def _tag_list(profile_tag: str | None, settings: Settings) -> list[str]:
    if profile_tag:
        return [t.strip() for t in profile_tag.split(",") if t.strip()]
    return settings.tailscale_tag_list


def _with_tag_prefix(tags: list[str]) -> list[str]:
    return [t if t.startswith("tag:") else f"tag:{t}" for t in tags]


def _build_env(profile: TargetProfile, hostname: str, auth_key: str, settings: Settings) -> dict[str, str]:
    """Container env passed to the RunPod pod."""
    env = {
        **profile.env,
        "TAILSCALE_HOSTNAME": hostname,
        "TAILSCALE_AUTHKEY": auth_key,
    }
    if settings.ssh_public_key:
        env.setdefault("PUBLIC_KEY", settings.ssh_public_key)
    return env


def select_gpu_type_ids(
    search: SearchFilter,
    override: str | None = None,
) -> list[str]:
    """Resolve the priority-ordered GPU type IDs for the REST API.

    With the REST API, a single create_pod call accepts a list and picks
    the best available match, so no per-GPU iteration or pricing lookup
    is needed on the client side.
    """
    if override is not None:
        return [str(override)]
    if not search.gpu_name:
        raise RuntimeError("search.gpu_name is empty; specify at least one GPU type")
    ids = resolve_gpu_type_ids(search.gpu_name)
    if not ids:
        raise RuntimeError(f"could not resolve any RunPod GPU type id from {search.gpu_name!r}")
    return ids


def _split_region(region: list[str]) -> tuple[list[str], list[str]]:
    """Split a mixed list into (country_codes, data_center_ids).

    Entries containing "-" are treated as RunPod data-center IDs
    (e.g. "AP-JP-1"), otherwise as ISO-3166 country codes (e.g. "JP").
    Both lists preserve the user's preferred order.
    """
    countries: list[str] = []
    dcs: list[str] = []
    for raw in region:
        v = raw.strip()
        if not v:
            continue
        if "-" in v:
            dcs.append(v.upper())
        else:
            countries.append(v.upper())
    return countries, dcs


# Error categories returned by `_classify_create_error`. "auth" is fatal;
# the rest indicate a transient capacity issue.
_CATEGORY_NO_STOCK = "no_stock"
_CATEGORY_NO_RESOURCE = "no_resource"
_CATEGORY_QUOTA = "quota"
_CATEGORY_AUTH = "auth"
_CATEGORY_OTHER = "other"


def _classify_create_error(msg: str) -> str:
    m = msg.lower()
    if "no longer any instances" in m or "no instances" in m or "unavailable" in m or "out of stock" in m:
        return _CATEGORY_NO_STOCK
    if "does not have the resources" in m or "insufficient" in m or "no machine" in m:
        return _CATEGORY_NO_RESOURCE
    if "quota" in m or "limit" in m or "exceed" in m:
        return _CATEGORY_QUOTA
    if "unauthorized" in m or "forbidden" in m or "api key" in m or "401" in m or "403" in m:
        return _CATEGORY_AUTH
    return _CATEGORY_OTHER


def deploy(req: DeployRequest, settings: Settings | None = None) -> DeployResult:
    settings = settings or Settings()
    profile = TargetProfile.load(req.target)
    log.info("target=%s", req.target)

    profile_hostname = profile.env.get("TAILSCALE_HOSTNAME")
    fallback = profile_hostname or f"pod-{req.target}-{int(time.time())}"
    hostname = normalize_hostname(req.name or fallback)
    log.info("hostname=%s", hostname)

    # Pre-flight: refuse if a pod with this name already exists.
    if not req.dry_run:
        with RunPodClient(settings.runpod_api_key) as _rp:
            existing = _rp.find_by_name(hostname)
        if existing:
            ids = [str(p.get("id")) for p in existing]
            raise RuntimeError(
                f"RunPod pod(s) with name={hostname!r} already exist: {ids}. "
                f"Destroy first: deploy-gpu-cli destroy {ids[0]}"
            )

    raw_tags = _tag_list(profile.env.get("TAILSCALE_TAG"), settings)
    api_tags = _with_tag_prefix(raw_tags)
    deleted: list[str] = []

    with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
        deleted = ts.purge_offline(hostname)
        if deleted:
            log.info("deleted offline tailscale devices: %s", deleted)

    search = profile.search
    gpu_type_ids = select_gpu_type_ids(search, override=req.gpu_type_id)
    country_codes, data_center_ids = _split_region(search.region)
    log.info(
        "resolved gpu_type_ids=%s country_codes=%s data_center_ids=%s",
        gpu_type_ids, country_codes, data_center_ids,
    )

    container_disk = search.container_disk_gb or profile.disk_gb
    allowed_cuda = list(search.cuda_versions) if search.cuda_versions else None
    gpu_count = max(1, int(search.num_gpus))
    ports_list = [f"{p}/tcp" for p in profile.exposed_ports]
    # dockerStartCmd is a JSON array, so the script content is passed as-is
    # with no shell or GraphQL escaping required.
    docker_start_cmd = ["bash", "-c", profile.onstart_text()]

    with RunPodClient(settings.runpod_api_key) as rp:
        if req.dry_run:
            return DeployResult(
                target=req.target,
                hostname=hostname,
                gpu_type_id=gpu_type_ids[0],
                pod_id=None,
                deleted_offline_devices=deleted,
                auth_key_created=False,
                tailscale_online=False,
                raw={
                    "dry_run": True,
                    "cloud_type": search.cloud_type,
                    "gpu_type_ids": gpu_type_ids,
                    "country_codes": country_codes,
                    "data_center_ids": data_center_ids,
                    "gpu_count": gpu_count,
                    "min_vcpu_per_gpu": search.min_vcpu_per_gpu,
                    "min_ram_per_gpu_gb": search.min_ram_per_gpu_gb,
                    "min_download_mbps": search.min_download_mbps,
                    "allowed_cuda_versions": allowed_cuda,
                    "container_disk_gb": int(container_disk),
                    "volume_gb": int(search.volume_gb),
                    "support_public_ip": search.support_public_ip,
                    "env_keys": sorted({
                        **profile.env,
                        "TAILSCALE_HOSTNAME": "",
                        "TAILSCALE_AUTHKEY": "",
                    }.keys()),
                },
            )

        def _do_create(env: dict[str, str]) -> dict[str, Any]:
            return rp.create_pod(
                name=hostname,
                image=profile.image,
                gpu_type_ids=gpu_type_ids,
                gpu_count=gpu_count,
                container_disk_gb=int(container_disk),
                volume_gb=int(search.volume_gb),
                volume_mount_path=search.volume_mount_path,
                ports=ports_list or None,
                env=env,
                docker_start_cmd=docker_start_cmd,
                cloud_type=search.cloud_type,
                country_codes=country_codes or None,
                data_center_ids=data_center_ids or None,
                network_volume_id=search.network_volume_id,
                min_vcpu_per_gpu=int(search.min_vcpu_per_gpu),
                min_ram_per_gpu_gb=int(search.min_ram_per_gpu_gb),
                min_download_mbps=search.min_download_mbps,
                min_upload_mbps=search.min_upload_mbps,
                support_public_ip=search.support_public_ip,
                allowed_cuda_versions=allowed_cuda,
            )

        # ---- Phase 1: probe with empty Tailscale auth key ----
        # The REST API picks the best (gpuTypeId, dataCenterId) combination
        # from our lists in one call, so a single create call is enough to
        # confirm whether anything is available at all.
        probe_env = {**profile.env, "TAILSCALE_HOSTNAME": hostname, "TAILSCALE_AUTHKEY": ""}
        if settings.ssh_public_key:
            probe_env.setdefault("PUBLIC_KEY", settings.ssh_public_key)

        probe_pod_id: str | None = None
        picked_gpu_id: str = ""
        picked_dc_id: str = ""
        try:
            try:
                resp_probe = _do_create(probe_env)
            except RunPodError as e:
                msg = str(e)
                category = _classify_create_error(msg)
                if category == _CATEGORY_AUTH:
                    log.error("authentication error from RunPod; aborting: %s", e)
                    raise
                log.error(
                    "probe create_pod failed [%s] | request: gpu_type_ids=%s country=%s dc=%s "
                    "gpu_count=%s vcpu_per_gpu=%s ram_per_gpu_gb=%s container_disk_gb=%s "
                    "volume_gb=%s download_mbps=%s upload_mbps=%s public_ip=%s "
                    "cloud_type=%s cuda=%s | error: %s",
                    category, gpu_type_ids, country_codes, data_center_ids,
                    gpu_count, search.min_vcpu_per_gpu, search.min_ram_per_gpu_gb,
                    int(container_disk), int(search.volume_gb),
                    search.min_download_mbps, search.min_upload_mbps,
                    search.support_public_ip, search.cloud_type, allowed_cuda, msg,
                )
                raise RuntimeError(
                    f"no RunPod machine available for the requested constraints "
                    f"({category}); error: {e}"
                ) from e

            probe_pod_id = str(resp_probe.get("id") or "")
            if not probe_pod_id:
                raise RuntimeError(f"probe create_pod returned no id: {resp_probe!r}")
            # The REST response includes the actual selection so we can pin
            # the real create to the same machine class.
            machine = resp_probe.get("machine") or {}
            picked_dc_id = str(machine.get("dataCenterId") or "")
            gpu_info = resp_probe.get("gpu") or {}
            picked_gpu_id = (
                str(gpu_info.get("id") or "")
                or str((machine.get("gpuTypeId") or machine.get("gpuDisplayName") or ""))
                or gpu_type_ids[0]
            )
            log.info(
                "probe succeeded pod_id=%s picked_gpu=%s picked_dc=%s; terminating probe before issuing Tailscale key",
                probe_pod_id, picked_gpu_id, picked_dc_id,
            )
        finally:
            if probe_pod_id:
                try:
                    rp.terminate_pod(probe_pod_id)
                    log.info("probe pod %s terminated", probe_pod_id)
                except Exception as e:
                    log.warning("failed to terminate probe pod %s (non-fatal): %s", probe_pod_id, e)

        # ---- Phase 2: issue Tailscale key now that a machine is known to exist ----
        auth_key, auth_key_id = "", ""
        with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
            key_record = ts.create_auth_key(
                tags=api_tags,
                ephemeral=True,
                reusable=False,
                preauthorized=True,
                expiry_seconds=600,
                description=f"deploy-gpu-cli {hostname}",
            )
            auth_key = key_record["key"]
            auth_key_id = key_record["id"]
            log.info("created tailscale auth-key id=%s tags=%s", auth_key_id, api_tags)

        env = _build_env(profile, hostname, auth_key, settings)

        # ---- Phase 3: real pod, pinned to the same gpu/dc as the probe ----
        real_gpu_ids = [picked_gpu_id] if picked_gpu_id else gpu_type_ids
        real_dcs = [picked_dc_id] if picked_dc_id else (data_center_ids or None)
        log.info(
            "creating real pod gpu_type_ids=%s dc=%s (matching probe)",
            real_gpu_ids, real_dcs,
        )

        resp: dict[str, Any] = {}
        pod_id: str | None = None
        gpu_used = ""
        try:
            resp = rp.create_pod(
                name=hostname,
                image=profile.image,
                gpu_type_ids=real_gpu_ids,
                gpu_count=gpu_count,
                container_disk_gb=int(container_disk),
                volume_gb=int(search.volume_gb),
                volume_mount_path=search.volume_mount_path,
                ports=ports_list or None,
                env=env,
                docker_start_cmd=docker_start_cmd,
                cloud_type=search.cloud_type,
                country_codes=country_codes or None,
                data_center_ids=real_dcs,
                network_volume_id=search.network_volume_id,
                min_vcpu_per_gpu=int(search.min_vcpu_per_gpu),
                min_ram_per_gpu_gb=int(search.min_ram_per_gpu_gb),
                min_download_mbps=search.min_download_mbps,
                min_upload_mbps=search.min_upload_mbps,
                support_public_ip=search.support_public_ip,
                allowed_cuda_versions=allowed_cuda,
                data_center_priority="custom" if real_dcs else "availability",
            )
            pod_id = str(resp.get("id") or "")
            if pod_id:
                gpu_info = resp.get("gpu") or {}
                gpu_used = str(gpu_info.get("id") or picked_gpu_id or real_gpu_ids[0])
        except RunPodError as e:
            # The machine might have been claimed between probe termination
            # and the real create. Revoke the Tailscale key to avoid leaks.
            with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
                try:
                    ts.revoke_key(auth_key_id)
                    log.info("revoked orphaned tailscale auth-key id=%s", auth_key_id)
                except Exception as rev_err:
                    log.warning("revoke_key failed (non-fatal): %s", rev_err)
            raise RuntimeError(
                f"real pod create failed after successful probe "
                f"(gpu={real_gpu_ids!r} dc={real_dcs!r}); the machine may have "
                f"been claimed. Retry the deploy command. error: {e}"
            ) from e

        if not pod_id:
            raise RuntimeError("real pod create returned no id; response: " + repr(resp))

    online = False
    if req.wait_for_tailscale:
        log.info("waiting up to %.0fs for tailscale registration of %s", req.wait_timeout, hostname)
        with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
            try:
                dev = ts.wait_for_online(hostname, timeout=req.wait_timeout)
                log.info("tailscale online: name=%s addresses=%s", dev.get("name"), dev.get("addresses"))
                online = True
            except Exception as e:
                log.error(
                    "tailscale wait failed: %s. Pod %s is still running; "
                    "destroy it manually if you want to abort.",
                    e, pod_id,
                )
            if online and auth_key_id:
                try:
                    ts.revoke_key(auth_key_id)
                    log.info("revoked tailscale auth-key id=%s", auth_key_id)
                except Exception as e:
                    log.warning("revoke_key failed (non-fatal): %s", e)

    return DeployResult(
        target=req.target,
        hostname=hostname,
        gpu_type_id=gpu_used,
        pod_id=pod_id,
        deleted_offline_devices=deleted,
        auth_key_created=True,
        tailscale_online=online,
        raw=resp,
    )
