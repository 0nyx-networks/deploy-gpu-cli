from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass
from typing import Any, NoReturn, Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import Settings, TEMPLATE_DIR, TargetProfile
from .deploy import DeployRequest, deploy, select_gpu_type_ids
from .runpod import RunpodClient, RunpodError
from .tailscale import TailscaleClient, TailscaleError

app = typer.Typer(
    add_completion=True,
    help="Deploy GPU pods to Runpod with Tailscale auth-key provisioning. "
    "Run `--install-completion bash` to enable shell tab-completion.",
)
console = Console()

_output_format: str = "text"


@app.callback()
def _global_options(
    fmt: str = typer.Option(
        "text",
        "--format",
        help="Output format: text | json | yaml. For json/yaml, logs are suppressed.",
    ),
) -> None:
    global _output_format
    _output_format = fmt


def _die(msg: str) -> NoReturn:
    console.print(f"[red]error:[/red] {msg}")
    raise typer.Exit(code=1)


def _setup_logging(verbose: bool) -> None:
    quiet = _output_format in ("json", "yaml")
    logging.basicConfig(
        level=logging.DEBUG if verbose else (logging.CRITICAL if quiet else logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)


def _emit(data: Any) -> None:
    if _output_format == "json":
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    elif _output_format == "yaml":
        import yaml
        print(yaml.dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False), end="")
    else:
        if isinstance(data, str):
            console.print(data)
        else:
            console.print_json(json.dumps(data, ensure_ascii=False, default=str))


def _pick_target_or_die(target: Optional[str]) -> str:
    if target is not None:
        return target
    available = sorted(p.name for p in TEMPLATE_DIR.iterdir() if p.is_dir() and not p.name.startswith("_"))
    if len(available) == 1:
        return available[0]
    if available:
        _die(f"TARGET argument is required. Available targets: {', '.join(available)}")
    _die("TARGET argument is required (no templates found)")
    return ""  # unreachable


# =============================================================================
# Pod normalization / resolve
# =============================================================================


@dataclass
class PodSummary:
    id: str
    label: str
    status: str
    gpu_name: str
    image: str
    cost_per_hr: float
    geolocation: str
    machine_id: str
    raw: dict[str, Any]


def _normalize_pod(p: dict[str, Any]) -> PodSummary:
    machine = p.get("machine") or {}
    gpu = p.get("gpu") or {}
    # REST API: machine.gpuDisplayName / gpuTypeId (with includeMachine=true)
    # plus top-level gpu.displayName / gpu.id.
    gpu_name = (
        machine.get("gpuDisplayName")
        or machine.get("gpuTypeId")
        or gpu.get("displayName")
        or gpu.get("id")
        or ""
    )
    if not gpu_name and isinstance(p.get("gpus"), list) and p["gpus"]:
        gpu_name = p["gpus"][0].get("id") or ""
    runtime = p.get("runtime") or {}
    if not gpu_name and isinstance(runtime.get("gpus"), list) and runtime["gpus"]:
        gpu_name = runtime["gpus"][0].get("id") or ""
    dph = p.get("costPerHr") or p.get("adjustedCostPerHr") or p.get("price") or 0.0
    try:
        cost = float(dph)
    except (TypeError, ValueError):
        cost = 0.0
    # REST API: machine.dataCenterId is the canonical region; location is a
    # human-friendly string when available.
    geo = (
        str(machine.get("dataCenterId") or "")
        or str(machine.get("location") or "")
    )
    return PodSummary(
        id=str(p.get("id") or ""),
        label=str(p.get("name") or ""),
        status=str(p.get("desiredStatus") or p.get("lastStatusChange") or ""),
        gpu_name=str(gpu_name),
        # REST response uses "image"; legacy/GraphQL used "imageName".
        image=str(p.get("image") or p.get("imageName") or ""),
        cost_per_hr=cost,
        geolocation=geo,
        machine_id=str(p.get("machineId") or machine.get("machineId") or ""),
        raw=p,
    )


def _list_pods(settings: Settings) -> list[PodSummary]:
    with RunpodClient(settings.runpod_api_key) as rp:
        return [_normalize_pod(p) for p in rp.list_pods()]


def _resolve_pod(settings: Settings, ref: str) -> PodSummary:
    ref = ref.strip()
    pods = _list_pods(settings)
    matches = [p for p in pods if p.id == ref or p.label == ref]
    if not matches:
        raise RuntimeError(f"no Runpod pod matches {ref!r}")
    if len(matches) > 1:
        ids = [f"{m.id}({m.label})" for m in matches]
        raise RuntimeError(f"{ref!r} matches multiple pods: {ids}; pass an exact id")
    return matches[0]


def _render_pods(rows: list[PodSummary]) -> None:
    payload = [
        {
            "id": r.id,
            "label": r.label,
            "status": r.status,
            "gpu_name": r.gpu_name,
            "image": r.image,
            "cost_per_hr": r.cost_per_hr,
            "geolocation": r.geolocation,
        }
        for r in rows
    ]
    if _output_format in ("json", "yaml"):
        _emit(payload)
        return
    t = Table(title="Runpod pods")
    for col in ("id", "label", "status", "gpu_name", "image", "geo", "cost_per_hr"):
        t.add_column(col)
    for r in rows:
        t.add_row(
            r.id, r.label, r.status, r.gpu_name,
            r.image[:48], r.geolocation, f"{r.cost_per_hr:.4f}",
        )
    console.print(t)


# =============================================================================
# deploy / offers
# =============================================================================


@app.command("deploy")
def cmd_deploy(
    target: Optional[str] = typer.Argument(None, help="Target template name under templates/ (e.g. ollama, comfyui)."),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Runpod pod name / Tailscale hostname."),
    gpu_type_id: Optional[str] = typer.Option(None, "--gpu-type-id", help="Override the GPU type id (e.g. 'NVIDIA GeForce RTX 5090')."),
    dry_run: bool = typer.Option(False, "--dry-run/--execute", help="Default is execute. Pass --dry-run to plan only."),
    wait: bool = typer.Option(False, "--wait/--no-wait", help="Wait for the new pod to register with Tailscale before returning."),
    wait_timeout: float = typer.Option(300.0, "--wait-timeout", help="Tailscale registration wait timeout (seconds)."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """End-to-end one-shot deploy."""
    _setup_logging(verbose)
    target = _pick_target_or_die(target)
    req = DeployRequest(
        target=target, name=name, gpu_type_id=gpu_type_id, dry_run=dry_run,
        wait_for_tailscale=wait, wait_timeout=wait_timeout,
    )
    try:
        result = deploy(req)
    except (RunpodError, TailscaleError, FileNotFoundError, RuntimeError) as e:
        _die(str(e))
    _emit({
        "target": result.target,
        "hostname": result.hostname,
        "gpu_type_id": result.gpu_type_id,
        "pod_id": result.pod_id,
        "deleted_offline_devices": result.deleted_offline_devices,
        "auth_key_created": result.auth_key_created,
        "tailscale_online": result.tailscale_online,
        "dry_run": dry_run,
    })


@app.command("offers")
def cmd_offers(
    target: Optional[str] = typer.Argument(None, help="Target template name."),
    limit: int = typer.Option(10, "--limit"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Preview the resolved Runpod GPU type IDs for the profile.

    The REST API has no public GPU-types catalog endpoint, so pricing /
    VRAM details are not available here. The output is the priority-ordered
    list of `gpuTypeIds` that `deploy` will send to Runpod.
    """
    _setup_logging(verbose)
    target = _pick_target_or_die(target)
    profile = TargetProfile.load(target)
    try:
        ids = select_gpu_type_ids(profile.search)
    except RuntimeError as e:
        _die(str(e))
    rows = [{"priority": i + 1, "gpu_type_id": gid} for i, gid in enumerate(ids[:limit])]
    if _output_format in ("json", "yaml"):
        _emit(rows)
        return
    t = Table(title=f"Runpod GPU type IDs for {target}")
    for col in ("priority", "gpu_type_id"):
        t.add_column(col)
    for r in rows:
        t.add_row(str(r["priority"]), r["gpu_type_id"])
    console.print(t)


# =============================================================================
# pods / status
# =============================================================================


@app.command("pods")
def cmd_pods(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """List Runpod pods."""
    _setup_logging(verbose)
    settings = Settings()
    if not settings.runpod_api_key:
        _die("RUNPOD_API_KEY is not set")
    try:
        rows = _list_pods(settings)
    except RunpodError as e:
        _die(str(e))
    _render_pods(rows)


@app.command("status")
def cmd_status(
    target: Optional[str] = typer.Argument(None, help="Pod id or label; omit to list all."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Show status of one or all pods."""
    _setup_logging(verbose)
    settings = Settings()
    if target is None:
        try:
            rows = _list_pods(settings)
        except RunpodError as e:
            _die(str(e))
        _render_pods(rows)
        return
    try:
        pod = _resolve_pod(settings, target)
    except (RunpodError, RuntimeError) as e:
        _die(str(e))
    _emit({
        "id": pod.id,
        "label": pod.label,
        "status": pod.status,
        "gpu_name": pod.gpu_name,
        "image": pod.image,
        "cost_per_hr": pod.cost_per_hr,
        "geolocation": pod.geolocation,
        "machine_id": pod.machine_id,
        "raw": pod.raw,
    })


# =============================================================================
# logs / stop / start
# =============================================================================


@app.command("logs")
def cmd_logs(
    target: str = typer.Argument(..., help="Pod id or label"),
    tail: int = typer.Option(100, "--tail", "-n", help="(unused on Runpod, kept for parity)"),
    daemon: bool = typer.Option(False, "--daemon", help="(unused on Runpod)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Print runtime / status info for a pod.

    Note: Runpod's public API does not expose container stdout/stderr.
    Use `runpodctl get logs <pod-id>` or the Web Console for full logs.
    """
    _setup_logging(verbose)
    settings = Settings()
    try:
        pod = _resolve_pod(settings, target)
    except (RunpodError, RuntimeError) as e:
        _die(str(e))
    try:
        with RunpodClient(settings.runpod_api_key) as rp:
            text = rp.get_logs(pod.id, tail=tail, daemon=daemon)
        console.print(text, end="")
    except RunpodError as e:
        _die(str(e))


@app.command("stop")
def cmd_stop(
    target: str = typer.Argument(..., help="Pod id or label"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Stop (pause) a pod. Storage billing typically continues."""
    _setup_logging(verbose)
    settings = Settings()
    try:
        pod = _resolve_pod(settings, target)
    except (RunpodError, RuntimeError) as e:
        _die(str(e))
    try:
        with RunpodClient(settings.runpod_api_key) as rp:
            resp = rp.stop_pod(pod.id)
    except RunpodError as e:
        _die(str(e))
    _emit({"stopped": pod.id, "api_response": resp})


@app.command("start")
def cmd_start(
    target: str = typer.Argument(..., help="Pod id or label"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Resume a stopped pod."""
    _setup_logging(verbose)
    settings = Settings()
    try:
        pod = _resolve_pod(settings, target)
    except (RunpodError, RuntimeError) as e:
        _die(str(e))
    try:
        with RunpodClient(settings.runpod_api_key) as rp:
            rp.resume_pod(pod.id)
    except RunpodError as e:
        _die(str(e))
    _emit({"started": pod.id})


# =============================================================================
# destroy
# =============================================================================


@app.command("destroy")
def cmd_destroy(
    target: str = typer.Argument(..., help="Pod id or label"),
    wait_timeout: float = typer.Option(120.0, "--wait-timeout", help="Wait timeout (seconds) for the pod to disappear."),
    skip_tailscale: bool = typer.Option(False, "--skip-tailscale", help="Skip Tailscale device deletion."),
    yes: bool = typer.Option(False, "-y", "--yes", help="Skip the y/N confirmation prompt."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Terminate a pod, wait for confirmation, then clean up Tailscale."""
    _setup_logging(verbose)
    settings = Settings()
    try:
        pod = _resolve_pod(settings, target)
    except (RunpodError, RuntimeError) as e:
        _die(str(e))

    msg: dict[str, Any] = {"destroyed": pod.id, "label": pod.label}

    if not yes:
        summary = (
            f"  id={pod.id}  label={pod.label!r}\n"
            f"  gpu={pod.gpu_name!r}  geo={pod.geolocation!r}  cost_per_hr={pod.cost_per_hr:.4f}"
        )
        tail_actions = ["terminate the pod"]
        if not skip_tailscale and pod.label:
            tail_actions.append(f"delete Tailscale device(s) named {pod.label!r}")
        console.print(f"[yellow]About to:[/yellow] {', '.join(tail_actions)}\n{summary}")
        if not typer.confirm("proceed?", default=False):
            console.print("[dim]aborted by user[/dim]")
            raise typer.Exit(code=1)

    try:
        with RunpodClient(settings.runpod_api_key) as rp:
            existed = rp.terminate_pod(pod.id)
            msg["already_gone"] = not existed
            if existed:
                try:
                    rp.wait_for_destroyed(pod.id, timeout=wait_timeout)
                    msg["confirmed"] = True
                except RunpodError as e:
                    msg["confirmed"] = False
                    msg["wait_error"] = str(e)
            else:
                msg["confirmed"] = True
    except RunpodError as e:
        _die(str(e))

    label = pod.label
    if skip_tailscale or not label:
        msg["tailscale_deleted"] = []
        if not label and not skip_tailscale:
            msg["tailscale_skipped_reason"] = "no label on pod"
    else:
        try:
            with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
                deleted = ts.delete_by_hostname(label)
            msg["tailscale_deleted"] = deleted
        except Exception as e:
            msg["tailscale_deleted"] = []
            msg["tailscale_error"] = str(e)

    _emit(msg)


# =============================================================================
# Tailscale helpers
# =============================================================================


@app.command("ts-find")
def cmd_ts_find(
    hostname: str = typer.Argument(..., help="Hostname to look up"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Print every Tailscale device whose label contains the given hostname."""
    _setup_logging(verbose)
    settings = Settings()
    target = hostname.lower()
    with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
        devices = ts.list_devices()
    rows = []
    for d in devices:
        labels = ts._candidate_labels(d)
        if any(target in lbl for lbl in labels):
            rows.append({
                "id": d.get("nodeId") or d.get("id"),
                "online": d.get("online"),
                "hostname": d.get("hostname"),
                "name": d.get("name"),
                "givenName": d.get("givenName"),
                "lastSeen": d.get("lastSeen"),
            })
    _emit({"target": hostname, "matches": rows})


@app.command("ts-purge")
def cmd_ts_purge(
    name: str = typer.Argument(..., help="Hostname to purge offline duplicates of"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Delete all Offline Tailscale devices that share this hostname."""
    _setup_logging(verbose)
    settings = Settings()
    with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
        deleted = ts.purge_offline(name)
    _emit({"deleted": deleted})


# =============================================================================
# serve / ssh
# =============================================================================


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
) -> None:
    """Run the FastAPI HTTP wrapper."""
    import uvicorn
    uvicorn.run("app.api:api", host=host, port=port, reload=False)


@app.command("ssh")
def cmd_ssh(
    target: str = typer.Argument(..., help="Pod id or label"),
    user: str = typer.Option("root", "--user", "-u", help="SSH user name"),
    port: int = typer.Option(22, "--port", "-p", help="SSH port (Runpod direct connection)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Show SSH connection info (Runpod direct + Tailscale)."""
    _setup_logging(verbose)
    settings = Settings()
    try:
        pod = _resolve_pod(settings, target)
    except (RunpodError, RuntimeError) as e:
        _die(str(e))
    label = pod.label
    if not label:
        _die(f"pod {pod.id} has no label; cannot find Tailscale device")

    # Runpod-direct SSH endpoint (best-effort).
    direct_host = ""
    direct_port = port
    raw = pod.raw
    runtime = raw.get("runtime") or {}
    ports_info = runtime.get("ports") or []
    for p in ports_info:
        if int(p.get("privatePort") or 0) == 22:
            direct_host = str(p.get("ip") or "")
            direct_port = int(p.get("publicPort") or port)
            break
    if not direct_host:
        direct_host = str(raw.get("publicIp") or "")

    try:
        with TailscaleClient(settings.tailscale_api_key, settings.tailscale_tailnet) as ts:
            device = ts.find_online_by_hostname(label)
            if not device:
                _die(f"Tailscale device with hostname={label!r} not found or offline")
            addresses = device.get("addresses", [])
            if not addresses:
                _die(f"Tailscale device {label!r} has no addresses")
            ssh_addr = next((a for a in addresses if ":" not in str(a)), addresses[0])
    except TailscaleError as e:
        _die(str(e))

    direct_command = f"ssh -p {direct_port} {user}@{direct_host}" if direct_host else "(Runpod direct address unavailable)"
    tailscale_command = f"ssh {user}@{ssh_addr}"

    if _output_format in ("json", "yaml"):
        _emit({
            "pod_id": pod.id,
            "label": label,
            "direct_host": direct_host,
            "direct_port": direct_port,
            "direct_ssh_command": direct_command,
            "tailscale_ip": ssh_addr,
            "tailscale_ssh_command": tailscale_command,
        })
    else:
        console.print(f"\n[green]Runpod Direct SSH:[/green]\n  [bold]{direct_command}[/bold]")
        console.print(f"\n[green]Tailscale SSH:[/green]\n  [bold]{tailscale_command}[/bold]")
        console.print(f"  Tailscale IP: {ssh_addr}")
        console.print(f"\n[dim]{label} (id={pod.id})[/dim]\n")


def main() -> None:
    app()


if __name__ == "__main__":
    sys.exit(main() or 0)
