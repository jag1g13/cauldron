import importlib.resources
import pathlib
import sys

import click

from cauldron import (
    backend,
    config,
    devcontainers,
    egress,
    podman,
    podman_remote,
    project,
    ssh,
    vscode,
)


def _egress_warn(message):
    """Surface an egress warning on the terminal without failing."""
    click.echo(f"warning: {message}")


def _read_data_file(name):
    """Return the text of a reference file shipped with Cauldron."""
    return importlib.resources.files("cauldron.data").joinpath(name).read_text()


@click.group(invoke_without_command=True)
@click.version_option()
@click.option("--verbose", "-v", is_flag=True, help="Show Podman output in real time.")
@click.pass_context
def cli(ctx, verbose):
    """Cauldron — containerised development environments with rootless Podman."""
    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose
    try:
        backend.active().set_verbose(verbose)
    except ValueError as exc:
        # A malformed backend type would otherwise surface as a raw traceback
        # out of this group callback; turn it into a clean configuration error.
        raise click.ClickException(str(exc)) from exc
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@cli.command()
def check():
    """Check that the configured runtime can pull, build, and run."""
    cfg = config.load_config()
    base_image = config.base_image(cfg)
    rt = backend.active()
    backend_name = config.backend_type(cfg)
    podman_socket = config.container_podman_socket(cfg)

    if backend_name == "podman":
        if podman_remote.running_in_remote():
            click.echo("Running inside an existing cauldron (host Podman in use).")
        else:
            click.echo("Not running inside a cauldron.")

    steps = [(f"{backend_name} is installed", rt.version)]
    if backend_name == "smolvm":
        steps.append(("KVM device is available and writable", rt.kvm_check))
    steps += [
        ("base image is available", lambda: rt.ensure_base_image(base_image)),
        ("test environment can run", lambda: rt.run_test_container(base_image)),
    ]

    for description, step in steps:
        click.echo(f"Checking {description}... ", nl=False)
        outcome = step()
        ok, hint = outcome if isinstance(outcome, tuple) else (outcome, "")
        if ok:
            click.echo("ok")
        else:
            click.echo("failed")
            raise click.ClickException(hint or f"Check failed: {description}")

    if backend_name == "podman" and podman_socket:
        click.echo("Checking host Podman socket... ", nl=False)
        try:
            # When already running against the host socket there is nothing to
            # verify; otherwise the host socket must exist at the default path.
            if not podman_remote.running_in_remote():
                podman_remote.ensure_socket()
            click.echo("ok")
        except podman_remote.RemoteError as exc:
            click.echo("unavailable")
            click.echo(f"warning: {exc}")

    _report_egress_capabilities(cfg, backend_name)

    click.echo("All checks passed.")


def _report_egress_capabilities(cfg, backend_name):
    """Report the egress transport availability when a policy is active."""
    policy = config.network_policy(cfg)
    if not policy:
        return

    click.echo(f"Checking egress ({policy['mode']} mode)... ", nl=False)
    if policy["mode"] == "steer":
        click.echo("steer is best-effort, not a security boundary")
        return

    if backend_name == "smolvm":
        click.echo("enforced")
        click.echo(
            "  smolvm enforce uses the native hostname allowlist; readonly "
            "domains degrade to open (no interception)"
        )
        return

    fatal, warns = egress.contradictory_options(
        policy,
        config.container_network(cfg),
        config.container_podman_socket(cfg),
        backend_name,
    )
    for message in warns:
        _egress_warn(message)
    if fatal:
        click.echo("unavailable")
        click.echo(f"  {fatal}")
        return

    # Podman enforce depends on the runtime's internal-network isolation,
    # which a nested runtime interception can defeat; report the probe result.
    try:
        spec = egress.reconcile(
            project.project_dir(), policy, backend_name, warn=_egress_warn
        )
    except (RuntimeError, FileNotFoundError) as exc:
        click.echo("unavailable")
        click.echo(f"  gateway reconcile failed: {exc}")
        return
    if not podman.network_exists(spec["network"]):
        click.echo("ready")
        click.echo("  private network not created yet (cauldron up creates it)")
        return
    if egress.probe_raw_egress(spec):
        click.echo("unavailable")
        click.echo(
            "  raw-IP egress leaks from internal networks on this host "
            '(nested runtime); use mode = "steer"'
        )
    else:
        click.echo("enforced")


@cli.command()
def init():
    """Create a .cauldron directory with template files for this project."""
    cauldron_dir = pathlib.Path.cwd() / ".cauldron"

    try:
        cauldron_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise click.ClickException(f"Failed to create {cauldron_dir}: {exc}") from exc

    rel_dir = cauldron_dir.relative_to(pathlib.Path.cwd())

    dockerfile = cauldron_dir / "Dockerfile"
    if dockerfile.exists():
        click.echo(f"Keeping existing {rel_dir / 'Dockerfile'}")
    else:
        dockerfile.write_text(_read_data_file("Dockerfile"))
        click.echo(f"Created {rel_dir / 'Dockerfile'}")

    config_file = cauldron_dir / "cauldron.toml"
    if config_file.exists():
        click.echo(f"Keeping existing {rel_dir / 'cauldron.toml'}")
    else:
        config_file.write_text(_read_data_file("cauldron.toml"))
        click.echo(f"Created {rel_dir / 'cauldron.toml'}")

    post_build = cauldron_dir / "post_build.sh"
    if post_build.exists():
        click.echo(f"Keeping existing {rel_dir / 'post_build.sh'}")
    else:
        post_build.write_text(_read_data_file("post_build.sh"))
        post_build.chmod(0o755)
        click.echo(f"Created {rel_dir / 'post_build.sh'}")


def _tty_flags():
    """Return (interactive, tty) based on the current stdin/stdout."""
    return sys.stdin.isatty(), sys.stdout.isatty()


SCRIPT_INSTALL_PATH = "/usr/local/share/cauldron"


def _run_lifecycle_hook(container, hook, scripts):
    """Run a lifecycle hook script inside the container if configured.

    Returns True if the hook is not configured or exits successfully.
    Streams hook output to the terminal.
    """
    if hook not in scripts:
        return True
    script_path = f"{SCRIPT_INSTALL_PATH}/{hook}.sh"
    click.echo(f"Running {hook} script...")
    return backend.active().exec_hook_in_container(container, script_path) == 0


def _ensure_runtime_dir(container, uid, gid):
    """Fix up /run/user/<uid> when a mount target sits under it.

    Podman auto-creates the missing parent directories of a bind mount
    target as root-owned (0755) when the container is created. When a
    target is under /run/user/<uid> (e.g. the SSH agent socket
    passthrough), that directory is the XDG_RUNTIME_DIR fallback for the
    container user and stays root-owned, so sockets and pid files written
    there fail with EACCES. Restore the systemd convention of a
    user-owned 0700 runtime directory.

    The repair is skipped when the directory itself or any of its
    ancestors is a mount point other than a container-local tmpfs:
    chown/chmod through a bind or volume mount would change the host
    filesystem, or fail on a read-only mount.

    This is a Podman-specific quirk (auto-created bind-mount parents); it does
    not apply to the smolvm backend.
    """
    if config.backend_type(config.load_config()) == "smolvm":
        return
    runtime_dir = f"/run/user/{uid}"
    mounts = backend.active().container_mounts(container)
    for mount in mounts:
        destination = mount.get("Destination", "")
        if runtime_dir != destination and not runtime_dir.startswith(destination + "/"):
            continue
        if mount.get("Type", "") != "tmpfs":
            return
    if not any(
        mount.get("Destination", "").startswith(runtime_dir + "/") for mount in mounts
    ):
        return
    ok = backend.active().exec_check(
        container,
        [
            "sh",
            "-c",
            f"mkdir -p {runtime_dir} && chown {uid}:{gid} {runtime_dir}"
            f" && chmod 700 {runtime_dir}",
        ],
        user="0",
    )
    if not ok:
        raise click.ClickException(
            f"Failed to fix ownership of {runtime_dir} in {container}. "
            f"Repair it with: {backend.active()._podman_bin()} exec -u 0 {container}"
            f" chown {uid}:{gid} {runtime_dir}"
        )


def _build_ok(result):
    """Return True if a Podman build result indicates success.

    ``build_project_image`` returns a ``subprocess.CompletedProcess`` so the
    caller can inspect ``stderr``; a plain bool is also accepted.
    """
    if isinstance(result, bool):
        return result
    return result.returncode == 0


def _stderr_suffix(result):
    """Format captured stderr for appending to an error message."""
    stderr = (getattr(result, "stderr", "") or "").strip()
    return f"\n{stderr}" if stderr else ""


def _port_conflict_hint(result):
    """Build an extra error line for a container start failure caused by a port
    already being in use.

    When the podman failure is a host port bind error, identify which other
    cauldron container (if any) is holding the port. Returns a newline-prefixed
    hint string, or ``""`` if the failure is not a port conflict.
    """
    stderr = getattr(result, "stderr", "") or ""
    if not backend.active().is_port_in_use_error(stderr):
        return ""

    port = backend.active().port_from_error(stderr)
    if port is None:
        return (
            "\nA host port is already in use. Find what owns it (e.g. "
            "`ss -tlnp`) or change this project's port in cauldron.toml."
        )

    owners = backend.active().find_port_owner(port)
    if owners:
        return (
            f"\nPort {port} is already in use by cauldron container "
            f"{', '.join(owners)}. Stop or remove that container, or change "
            "this project's port in cauldron.toml."
        )
    return (
        f"\nPort {port} is already in use, but no cauldron container holds it. "
        "A non-cauldron process on the host owns the port."
    )


def _recover_template_base(result, base_image, project_dir):
    """Recover from a build failure caused by a Dev Container template image.

    Templates (``ghcr.io/devcontainers/templates/...``) use a non-standard
    layer media type that Podman cannot build from, failing with
    ``Unknown media type during manifest conversion``. The equivalent
    pre-built images at ``mcr.microsoft.com/devcontainers/...`` build fine.

    If the failure matches and a matching MCR image can be verified, prompt
    the user to update ``cauldron.toml`` and return the new base image so the
    caller can retry. Returns None (so the caller surfaces the original
    error) when the failure is not a template issue, no replacement can be
    verified, or the user declines.
    """
    stderr = getattr(result, "stderr", "") or ""
    if not (
        devcontainers.is_template_manifest_error(stderr)
        and devcontainers.is_template_image(base_image)
    ):
        return None

    click.echo(
        f"The base image {base_image!r} is a Dev Container template. "
        "Templates are OCI artifacts whose layers Podman cannot build from "
        "directly; use the equivalent pre-built image instead."
    )
    suggestion = devcontainers.resolve_mcr_image(base_image)
    if not suggestion:
        name = devcontainers.template_name(base_image)
        click.echo(
            "Could not verify a matching image (is the registry reachable?). "
            f"Try {devcontainers.MCR_PREFIX}{name}:latest and update "
            "base_image manually, then retry."
        )
        return None
    click.echo(f"Suggested replacement: {suggestion}")
    if click.confirm(
        f"Update cauldron.toml to use {suggestion} and retry the build?",
        default=True,
    ):
        updated = config.set_base_image(project_dir, suggestion)
        if not updated:
            click.echo(
                "No base_image entry found to update; please edit "
                "cauldron.toml manually."
            )
            return None
        click.echo(f"Updated base_image in {updated}.")
        return suggestion
    return None


def _prepare_egress(cfg, project_dir, policy):
    """Refuse contradictions, reconcile and start the gateway.

    Returns the ``(spec, settings)`` pair the target container needs. Any
    failure (contradictory options, a leaking enforce probe, image build,
    gateway start) aborts before the target is created, per the spec's
    "never start a target whose gateway is not running" rule.
    """
    backend_type = config.backend_type(cfg)
    fatal, warns = egress.contradictory_options(
        policy,
        config.container_network(cfg),
        config.container_podman_socket(cfg),
        backend_type,
    )
    if fatal:
        raise click.ClickException(
            f'{fatal}. Use mode = "steer", or remove the conflicting option.'
        )
    for message in warns:
        _egress_warn(message)
    if podman_remote.running_in_remote():
        _egress_warn(
            "egress control is designed for projects run directly on the "
            "host; inside a nested cauldron the gateway settings may not "
            "resolve"
        )

    spec = egress.reconcile(project_dir, policy, backend_type, warn=_egress_warn)
    egress.ensure_network(spec)
    if policy["mode"] == "enforce" and backend_type == "podman":
        verdict = egress.probe_raw_egress(spec)
        if verdict == "leak":
            raise click.ClickException(
                "Enforcement probe failed: a container attached only to the "
                "private egress network still reached the internet by raw IP "
                "(a nested runtime interception is completing the "
                'connections). mode = "enforce" cannot hold on this host; '
                'use mode = "steer".'
            )
        if verdict != "blocked":
            raise click.ClickException(
                "Enforcement probe inconclusive: Cauldron could not confirm "
                "that the private egress network blocks raw-IP traffic (the "
                "probe failed to run or its result could not be read as a "
                'blocked connection). Refusing to start an "enforce" target '
                'it cannot prove is isolated; re-run, or use mode = "steer".'
            )
    if egress.needs_restart(spec):
        click.echo(f"Starting egress gateway {spec['container']}...")
        egress.start_gateway(spec)
    return spec, egress.target_settings(
        spec, backend_type, config.container_network(cfg)
    )


def _start_project_container(container, build=False, no_build=False, restart=False):
    """Ensure the project's container exists and is running.

    If the container already exists and is stopped, it is started. If it does
    not exist, the image is built (subject to build/no_build flags) and a new
    container is created and started.

    When ``restart`` is true, an existing container is restarted instead of
    being left running. If ``build`` is also true, the existing container is
    removed so it can be recreated from the rebuilt image.

    Configured lifecycle scripts are copied into the image at build time and
    executed at the appropriate lifecycle points.
    """
    if build and no_build:
        raise click.ClickException("--build and --no-build cannot be used together.")

    image = project.project_image_name()
    project_dir = project.project_dir()
    uid, gid = project.host_user()
    cfg = config.load_config(project_dir)
    base_image = config.base_image(cfg)
    scripts = config.container_scripts(cfg)
    podman_socket = config.container_podman_socket(cfg)
    build_network = config.container_build_network(cfg)
    has_entrypoint = "entrypoint" in scripts

    policy = config.network_policy(cfg)
    egress_spec = None
    egress_settings = None
    if policy:
        egress_spec, egress_settings = _prepare_egress(cfg, project_dir, policy)
        if backend.active().container_exists(container):
            applied = egress.applied_target_hash(egress_spec)
            if applied != egress_spec["hash"]:
                if policy["mode"] == "enforce":
                    reason = (
                        "under a different egress policy"
                        if applied
                        else "without enforced egress"
                    )
                    raise click.ClickException(
                        f'mode = "enforce" cannot be applied to the existing '
                        f"container {container}: it was created {reason} and "
                        "still has unrestricted networking. Recreate it with "
                        "`cauldron up --build`."
                    )
                _egress_warn(
                    "egress policy changed since this container was created; "
                    "it still carries the old injected settings — recreate it "
                    "with `cauldron up --build`"
                )

    if backend.active().container_exists(container):
        if restart:
            if build:
                click.echo(
                    f"Stopping and removing existing container {container} for rebuild..."
                )
                if backend.active().container_running(
                    container
                ) and not backend.active().stop_container(container):
                    raise click.ClickException(f"Failed to stop container {container}.")
                if not backend.active().remove_container(container):
                    raise click.ClickException(
                        f"Failed to remove container {container}."
                    )
                # Fall through to build and recreate the container.
            else:
                click.echo(f"Restarting container {container}...")
                result = backend.active().restart_container(container)
                if result.returncode != 0:
                    raise click.ClickException(
                        f"Failed to restart container {container}."
                        f"{_port_conflict_hint(result)}"
                    )
                if not backend.active().container_running(container):
                    raise click.ClickException(
                        f"Container {container} did not restart."
                    )
                _ensure_runtime_dir(container, uid, gid)
                if not _run_lifecycle_hook(container, "post_start", scripts):
                    raise click.ClickException(
                        f"post_start script failed for {container}."
                    )
                click.echo(f"Container {container} is running.")
                return
        else:
            if backend.active().container_running(container):
                _ensure_runtime_dir(container, uid, gid)
                return
            click.echo(f"Starting existing container {container}...")
            result = backend.active().start_container(container)
            if result.returncode != 0:
                raise click.ClickException(
                    f"Failed to start container {container}."
                    f"{_port_conflict_hint(result)}"
                )
            if not backend.active().container_running(container):
                raise click.ClickException(f"Container {container} did not start.")
            _ensure_runtime_dir(container, uid, gid)
            if not _run_lifecycle_hook(container, "post_start", scripts):
                raise click.ClickException(f"post_start script failed for {container}.")
            click.echo(f"Container {container} is running.")
            return

    if no_build:
        if not backend.active().image_exists(image):
            raise click.ClickException(
                f"Image '{image}' is missing and --no-build was specified."
            )
    elif build or not backend.active().image_exists(image):
        click.echo("Building project image...")
        resolved_base = base_image or backend.active().BASE_IMAGE
        if not backend.active().ensure_base_image(resolved_base):
            raise click.ClickException("Failed to ensure base image.")

        dockerfile = project.find_dockerfile()
        intermediate = None
        if dockerfile:
            intermediate = f"{image.split(':')[0]}-intermediate:latest"
            click.echo(f"Building intermediate image from {dockerfile}...")
            result = backend.active().build_image(
                intermediate,
                dockerfile,
                dockerfile.parent,
                build_args={"CAULDRON_BASE": resolved_base},
                build_network=build_network,
            )
            if result.returncode != 0:
                new_base = _recover_template_base(result, resolved_base, project_dir)
                if new_base:
                    if not backend.active().ensure_base_image(new_base):
                        raise click.ClickException("Failed to ensure base image.")
                    click.echo(f"Retrying intermediate build with {new_base}...")
                    result = backend.active().build_image(
                        intermediate,
                        dockerfile,
                        dockerfile.parent,
                        build_args={"CAULDRON_BASE": new_base},
                        build_network=build_network,
                    )
                if result.returncode != 0:
                    raise click.ClickException(
                        "Failed to build intermediate image from "
                        f"{dockerfile}.{_stderr_suffix(result)}"
                    )

        project_base = intermediate or resolved_base
        result = backend.active().build_project_image(
            image,
            uid,
            gid,
            project_base,
            scripts=scripts,
            project_dir=project_dir,
            build_network=build_network,
            ca_cert=egress.ca_crt_path() if egress_spec else None,
        )
        if not _build_ok(result):
            new_base = _recover_template_base(result, project_base, project_dir)
            if new_base:
                if not backend.active().ensure_base_image(new_base):
                    raise click.ClickException("Failed to ensure base image.")
                click.echo(f"Retrying project image build with {new_base}...")
                result = backend.active().build_project_image(
                    image,
                    uid,
                    gid,
                    new_base,
                    scripts=scripts,
                    project_dir=project_dir,
                    build_network=build_network,
                    ca_cert=egress.ca_crt_path() if egress_spec else None,
                )
            if not _build_ok(result):
                raise click.ClickException(
                    f"Failed to build project image.{_stderr_suffix(result)}"
                )

    click.echo(f"Starting container {container}...")
    socket_path = None
    client_path = None
    if config.backend_type(cfg) == "podman":
        nested = podman_remote.running_in_remote()
        if podman_socket:
            try:
                if nested:
                    socket_path, client_path = podman_remote.host_backend_paths()
                else:
                    socket_path = podman_remote.ensure_socket()
                    client_path = podman_remote.ensure_client()
            except podman_remote.RemoteError as exc:
                raise click.ClickException(str(exc)) from exc
        if nested:
            # Nested: reuse this cauldron's host mounts, since re-deriving them
            # from the config would expand $HOME etc. to cauldron-local paths
            # the host cannot bind-mount.
            mounts = podman_remote.host_sibling_mounts(project_dir)
        else:
            mounts = config.container_mounts(cfg)
    else:
        mounts = config.container_mounts(cfg)
    # The env is always the requested project's own config. When nested, its
    # host-resource values (e.g. $SSH_AUTH_SOCK) already resolve to the real
    # host paths inherited from the parent, and the target image's defaults
    # (PATH, etc.) are left intact rather than being replaced by the parent's.
    env = config.container_env(cfg)
    run_kwargs = {}
    if egress_settings:
        env = egress.merge_injected_env(env, egress_settings["env"], warn=_egress_warn)
        mounts = mounts + egress_settings["mounts"]
        if egress_settings.get("networks"):
            run_kwargs["networks"] = egress_settings["networks"]
        if egress_settings.get("dns"):
            run_kwargs["dns"] = egress_settings["dns"]
        if egress_settings.get("net_backend"):
            run_kwargs["net_backend"] = egress_settings["net_backend"]
        if egress_settings.get("allow_hosts"):
            run_kwargs["allow_hosts"] = egress_settings["allow_hosts"]
    result = backend.active().run_container(
        name=container,
        image=image,
        workdir=project_dir,
        project_dir=project_dir,
        uid=uid,
        gid=gid,
        env=env,
        mounts=mounts,
        ports=config.container_ports(cfg),
        known_hosts=config.container_known_hosts(cfg),
        devices=config.container_devices(cfg),
        podman_socket=socket_path,
        podman_client=client_path,
        entrypoint=has_entrypoint,
        nested=config.backend_smolvm_nested(cfg),
        network=config.container_network(cfg),
        **run_kwargs,
    )
    if result.returncode != 0:
        raise click.ClickException(
            f"Failed to start container {container}.{_port_conflict_hint(result)}"
        )

    if not backend.active().container_running(container):
        raise click.ClickException(f"Container {container} did not start.")

    if egress_spec:
        egress.record_target_hash(egress_spec)

    _ensure_runtime_dir(container, uid, gid)
    if not _run_lifecycle_hook(container, "post_start", scripts):
        raise click.ClickException(f"post_start script failed for {container}.")

    click.echo(f"Container {container} is running.")


@cli.command()
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
@click.option("--build", is_flag=True, help="Force a rebuild of the project image.")
@click.option(
    "--no-build", is_flag=True, help="Never build; fail if the image is missing."
)
def up(name, build, no_build):
    """Start or restart the project's container, building the image if needed.

    Also sets up Remote-SSH (host key pair, in-container sshd and the SSH
    config) so the container is reachable via `ssh` without VSCode. Setup is
    best-effort: a failure is reported but does not prevent the container from
    starting.
    """
    container = project.container_name(override=name)

    _start_project_container(container, build=build, no_build=no_build, restart=True)

    try:
        ssh.ensure_remote_ssh(container)
    except ssh.SSHError as exc:
        click.echo(f"warning: Remote-SSH setup skipped: {exc}")


@cli.command()
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
def stop(name):
    """Stop the project's container."""
    container = project.container_name(override=name)

    if not backend.active().container_exists(container):
        raise click.ClickException(f"Container '{container}' does not exist.")

    click.echo(f"Stopping container {container}...")
    if not backend.active().stop_container(container):
        raise click.ClickException(f"Failed to stop container {container}.")

    # In steer mode the gateway stops with the target; in enforce mode it
    # stays up (and keeps the private network owned) until `cauldron rm`.
    project_dir = project.project_dir()
    cfg = config.load_config(project_dir)
    policy = config.network_policy(cfg)
    if policy and policy["mode"] == "steer":
        spec = egress.render_state(
            project_dir, policy, config.backend_type(cfg), warn=_egress_warn
        )
        egress.stop_gateway(spec)

    click.echo(f"Container {container} stopped.")


@cli.command()
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
@click.option(
    "--force", is_flag=True, help="Stop a running container before removing it."
)
@click.option(
    "--purge-logs",
    is_flag=True,
    help="Also delete the egress gateway access logs for this project.",
)
def rm(name, force, purge_logs):
    """Remove the project's container."""
    container = project.container_name(override=name)
    project_dir = project.project_dir()

    if not backend.active().container_exists(container):
        # The target may already be gone (a build that failed after the
        # gateway started, or an `egress reload` that created a gateway with
        # no target yet). Still reclaim any recorded egress state, then report
        # the container as absent rather than stranding the gateway/network.
        if egress.project_state_dir(project_dir).is_dir():
            egress.teardown(project_dir, purge_logs=purge_logs)
            click.echo("Egress gateway and private network removed.")
        raise click.ClickException(f"Container '{container}' does not exist.")

    if backend.active().container_running(container) and not force:
        raise click.ClickException(
            f"Container '{container}' is running. "
            "Stop it first or use --force to remove it."
        )

    click.echo(f"Removing container {container}...")
    if not backend.active().remove_container(container, force=force):
        raise click.ClickException(f"Failed to remove container {container}.")

    if egress.project_state_dir(project_dir).is_dir():
        egress.teardown(project_dir, purge_logs=purge_logs)
        click.echo("Egress gateway and private network removed.")

    click.echo(f"Container {container} removed.")


@cli.command()
@click.option(
    "--all", "all_containers", is_flag=True, help="Include stopped containers."
)
def ps(all_containers):
    """List Cauldron-managed containers."""
    containers = backend.active().list_containers(all_containers=all_containers)

    # Egress gateways always run in host Podman, even for smolvm projects, so
    # a smolvm `ps` (which lists machines only) would hide them. Merge any
    # host-Podman gateways the active backend did not report.
    if backend.active() is not podman:
        seen = {c["name"] for c in containers}
        for gw in podman.list_containers(all_containers=all_containers):
            name = gw["name"]
            if name.startswith(f"{egress.GATEWAY_PREFIX}-") and name not in seen:
                containers.append(gw)
                seen.add(name)

    # Egress gateways are infrastructure, not projects: they are counted in
    # the footer rather than listed as rows.
    gateways = [
        c for c in containers if c["name"].startswith(f"{egress.GATEWAY_PREFIX}-")
    ]
    containers = [c for c in containers if c not in gateways]

    if containers:
        name_width = max(len(c["name"]) for c in containers)
        image_width = max(len(c["image"]) for c in containers)
        status_width = max(len(c["status"]) for c in containers)
        ports = [", ".join(c["ports"]) or "-" for c in containers]
        ports_width = max(len(p) for p in ports)

        header = (
            f"{'NAME':<{name_width}}  {'IMAGE':<{image_width}}  "
            f"{'STATUS':<{status_width}}  {'PORTS':<{ports_width}}  PROJECT"
        )
        click.echo(header)
        for c, ports_str in zip(containers, ports):
            click.echo(
                f"{c['name']:<{name_width}}  "
                f"{c['image']:<{image_width}}  "
                f"{c['status']:<{status_width}}  "
                f"{ports_str:<{ports_width}}  "
                f"{c['project_dir']}"
            )
    elif not gateways:
        click.echo("No Cauldron containers.")
        return

    if gateways:
        click.echo(
            f"{len(gateways)} egress gateway(s): "
            + ", ".join(sorted(g["name"] for g in gateways))
        )


@cli.command("exec", context_settings={"ignore_unknown_options": True})
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
@click.option(
    "--interactive/--no-interactive",
    default=None,
    help="Enable or disable stdin attachment (default: based on stdin).",
)
@click.option(
    "--tty/--no-tty",
    default=None,
    help="Enable or disable pseudo-TTY allocation (default: based on stdout).",
)
@click.argument("command", required=False, default=None)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def exec_command(name, interactive, tty, command, args):
    """Run a command or open a shell in the project's container.

    If the container is not running, it is started first.
    """
    container = project.container_name(override=name)
    _start_project_container(container)

    detected_interactive, detected_tty = _tty_flags()
    if interactive is None:
        interactive = detected_interactive
    if tty is None:
        tty = detected_tty

    if command is None:
        command = backend.active().container_shell(container)
        args = ()

    exit_code = backend.active().exec_in_container(
        container, command, args=args, interactive=interactive, tty=tty
    )
    raise SystemExit(exit_code)


@cli.command()
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
def code(name):
    """Open the project directory in VSCode via Remote-SSH."""
    container = project.container_name(override=name)
    _start_project_container(container)

    if not vscode.code_available():
        raise click.ClickException(
            "VSCode CLI ('code') not found. "
            "Make sure VSCode is installed and 'code' is on your PATH."
        )

    try:
        ssh.ensure_remote_ssh(container)
    except ssh.SSHError as exc:
        raise click.ClickException(str(exc)) from exc

    project_dir = project.project_dir()
    click.echo(f"Opening {project_dir} in VSCode...")
    exit_code = vscode.open_in_code(container, project_dir)
    raise SystemExit(exit_code)


@cli.group("egress")
def egress_group():
    """Inspect and manage egress control for this project."""


@egress_group.command()
def status():
    """Show the effective egress policy and gateway state."""
    project_dir = project.project_dir()
    cfg = config.load_config(project_dir)
    policy = config.network_policy(cfg)
    if not policy:
        raise click.ClickException("No [network] egress policy is configured.")
    backend_type = config.backend_type(cfg)
    state = egress.gateway_status(
        project_dir,
        policy,
        backend_type,
        warn=_egress_warn,
        container_network=config.container_network(cfg),
    )
    click.echo(f"Project: {project_dir}")
    click.echo(f"Backend: {state['backend']}  Mode: {state['mode']}")
    if state["mode"] == "steer":
        click.echo("  steer is best-effort: it is not a security boundary")
    else:
        transport = (
            "Podman internal network"
            if state["backend"] == "podman"
            else "smolvm native hostname allowlist"
        )
        click.echo(f"  enforce via the {transport}")
    click.echo(
        f"Gateway: {state['container']} "
        f"({'running' if state['gateway_running'] else 'stopped'}, "
        f"image {'built' if state['image_exists'] else 'not built'})"
    )
    click.echo(
        f"Network: {state['network']} "
        f"({'exists' if state['network_exists'] else 'absent'})"
    )
    click.echo(
        f"Rules: {state['allowed_open']} open, "
        f"{state['allowed_readonly']} readonly; interception "
        f"{'on' if state['interception'] else 'off'}"
    )
    if state["readonly_requested"] and not state["interception"]:
        click.echo(
            "warning: readonly domains are degraded to open on this backend/mode"
        )
    if state["proxy_address"]:
        click.echo(f"Proxy: {state['proxy_address']}")
    else:
        click.echo("Proxy: not injected (backend enforces natively)")
    click.echo(
        "DNS: "
        + ("pointed at the gateway" if state["dns_injected"] else "not injected")
    )
    click.echo(f"State: {state['state_dir']}")
    if state["stale_policy"]:
        click.echo(
            "warning: the policy changed since the gateway started; run "
            "'cauldron egress reload'"
        )


@egress_group.command()
@click.option(
    "--lines",
    "-n",
    default=50,
    show_default=True,
    help="Number of trailing log lines to print.",
)
def logs(lines):
    """Print the gateway's access log."""
    path = egress.logs_path(project.project_dir())
    if not path.is_file():
        raise click.ClickException(f"No gateway access log at {path}.")
    for line in path.read_text().splitlines()[-lines:]:
        click.echo(line)


@egress_group.command()
def reload():
    """Re-render the gateway config and restart it if it changed."""
    project_dir = project.project_dir()
    cfg = config.load_config(project_dir)
    policy = config.network_policy(cfg)
    if not policy:
        raise click.ClickException("No [network] egress policy is configured.")
    spec = egress.reconcile(
        project_dir, policy, config.backend_type(cfg), warn=_egress_warn
    )
    if egress.needs_restart(spec):
        egress.ensure_network(spec)
        egress.start_gateway(spec)
        click.echo(f"Egress gateway {spec['container']} restarted.")
    else:
        click.echo("Egress gateway config unchanged.")


@egress_group.command("rotate-ca")
def rotate_ca():
    """Regenerate the host-wide egress CA (rare; invalidates baked trust)."""
    if not click.confirm(
        "Regenerate the host-wide egress CA? Certificates baked into project "
        "images become invalid; every project needs a fresh "
        "'cauldron up --build' and its gateway an 'cauldron egress reload'.",
        default=False,
    ):
        raise SystemExit("Aborted.")
    egress.rotate_ca()
    click.echo(f"CA regenerated at {egress.ca_crt_path()}.")
