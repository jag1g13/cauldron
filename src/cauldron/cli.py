import importlib.resources
import pathlib
import sys

import click

from cauldron import (
    backend,
    config,
    devcontainers,
    flexbuild,
    flexmounts,
    podman_remote,
    project,
    ssh,
    vscode,
)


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

    _check_fuse_prerequisites(cfg, rt)

    click.echo("All checks passed.")


def _fuse_in_use(cfg, container):
    """True when the project uses (or defaults to) the fuse transport."""
    if container is None:
        return False
    if config.flex_transport(cfg) == "fuse" and config.flex_mounts(cfg):
        return True
    try:
        return any(e.get("via") == "fuse" for e in flexmounts.load_manifest(container))
    except ValueError:
        return False


def _check_fuse_prerequisites(cfg, rt):
    """Verify host and target prerequisites for the fuse transport.

    Only runs when the project actually uses (or defaults to) fuse mounts.
    """
    try:
        container = project.container_name()
    except Exception:
        return
    if not _fuse_in_use(cfg, container):
        return

    click.echo("Checking flex agent binaries (Go toolchain)... ", nl=False)
    try:
        flexbuild.ensure_binaries()
        click.echo("ok")
    except flexbuild.FlexBuildError as exc:
        click.echo("failed")
        raise click.ClickException(str(exc)) from exc

    if rt.container_running(container):
        click.echo("Checking target /dev/fuse... ", nl=False)
        if rt.exec_check(container, ["test", "-e", "/dev/fuse"]):
            click.echo("ok")
        else:
            click.echo("failed")
            raise click.ClickException(
                "the fuse transport needs /dev/fuse in the target; enable it "
                "(podman passes --device /dev/fuse; smolvm guests have it in "
                "the kernel — verify the image is not stripping it)"
            )
        if not rt.exec_check(container, ["sh", "-c", "command -v fusermount3"]):
            click.echo(
                "warning: fusermount3 not found in the target; the injected "
                "client mounts directly as root, so this only matters if the "
                "direct mount ever fails"
            )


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


def _flex_warn(message):
    """Report a flex-mount problem as a warning, not an abort."""
    click.echo(f"Warning: {message}", err=True)


def _setup_flex_mounts(container, cfg):
    """Resolve the flex-mount context for a project start.

    Returns the active backend module when flex mounts are enabled and
    supported (the layout is created and pre-start reapply is dispatched),
    or None when the feature does not apply. An enabled-but-unsupported
    backend warns and continues without flex mounts.
    """
    if not config.flex_mounts(cfg):
        return None
    rt = backend.active()
    if not flexmounts.flex_supported(rt):
        click.echo(
            "Flex mounts are not supported on this platform/backend; "
            "ignoring flex_mounts.",
            err=True,
        )
        return None

    flexmounts.ensure_layout(container)
    if flexmounts.flex_reapply_at(rt) == "pre-start":
        flexmounts.reapply(container, warn=_flex_warn, phase="pre-start")
    return rt


def _flex_post_start(container, rt):
    """Dispatch post-start reapply for a container just started.

    Native binds land at the backend's advertised phase (handled in the
    pre-start dispatch above for pre-start backends); fuse mounts are always
    re-established here, because the in-guest FUSE client needs a running
    target and is torn down by a restart.
    """
    if rt is not None:
        flexmounts.reapply(container, warn=_flex_warn, phase="post-start")


def _flex_refuse_if_unsupported():
    """Raise a clean CLI error when the active backend has no flex support."""
    rt = backend.active()
    if not flexmounts.flex_supported(rt):
        raise click.ClickException(
            "Flex mounts are not supported on this platform/backend."
        )
    return rt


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

    flex_rt = _setup_flex_mounts(container, cfg)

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
                result = backend.active().restart_container(
                    container, nested=config.backend_smolvm_nested(cfg)
                )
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
                _flex_post_start(container, flex_rt)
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
            result = backend.active().start_container(
                container, nested=config.backend_smolvm_nested(cfg)
            )
            if result.returncode != 0:
                raise click.ClickException(
                    f"Failed to start container {container}."
                    f"{_port_conflict_hint(result)}"
                )
            if not backend.active().container_running(container):
                raise click.ClickException(f"Container {container} did not start.")
            _ensure_runtime_dir(container, uid, gid)
            _flex_post_start(container, flex_rt)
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
    if flex_rt is not None:
        root_mounts = getattr(flex_rt, "flex_root_mounts", None)
        if root_mounts is not None:
            mounts = root_mounts(container) + mounts
        # Fuse transport prerequisites (FEAT04 part 2): creation-time wiring
        # is unconditional whenever flex mounts are enabled, so switching
        # a mount to --via fuse never requires recreating the target.
        fuse_mounts_fn = getattr(flex_rt, "flex_fuse_mounts", None)
        if fuse_mounts_fn is not None:
            mounts = fuse_mounts_fn(container) + mounts
        fuse_devices_fn = getattr(flex_rt, "flex_fuse_devices", None)
        if fuse_devices_fn is not None:
            devices = list(config.container_devices(cfg)) + fuse_devices_fn()
        else:
            devices = config.container_devices(cfg)
        fuse_caps_fn = getattr(flex_rt, "flex_fuse_capabilities", None)
        cap_add = fuse_caps_fn() if fuse_caps_fn is not None else None
    else:
        devices = config.container_devices(cfg)
        cap_add = None
    # The env is always the requested project's own config. When nested, its
    # host-resource values (e.g. $SSH_AUTH_SOCK) already resolve to the real
    # host paths inherited from the parent, and the target image's defaults
    # (PATH, etc.) are left intact rather than being replaced by the parent's.
    env = config.container_env(cfg)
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
        devices=devices,
        cap_add=cap_add,
        podman_socket=socket_path,
        podman_client=client_path,
        entrypoint=has_entrypoint,
        nested=config.backend_smolvm_nested(cfg),
        network=config.container_network(cfg),
    )
    if result.returncode != 0:
        raise click.ClickException(
            f"Failed to start container {container}.{_port_conflict_hint(result)}"
        )

    if not backend.active().container_running(container):
        raise click.ClickException(f"Container {container} did not start.")

    _ensure_runtime_dir(container, uid, gid)
    _flex_post_start(container, flex_rt)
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

    from cauldron import flexfuse

    flexfuse.stop_agent(container)
    click.echo(f"Container {container} stopped.")


@cli.command()
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
@click.option(
    "--force", is_flag=True, help="Stop a running container before removing it."
)
def rm(name, force):
    """Remove the project's container."""
    container = project.container_name(override=name)

    if not backend.active().container_exists(container):
        raise click.ClickException(f"Container '{container}' does not exist.")

    if backend.active().container_running(container) and not force:
        raise click.ClickException(
            f"Container '{container}' is running. "
            "Stop it first or use --force to remove it."
        )

    click.echo(f"Removing container {container}...")
    if not backend.active().remove_container(container, force=force):
        raise click.ClickException(f"Failed to remove container {container}.")

    flexmounts.cleanup(container, warn=_flex_warn)

    click.echo(f"Container {container} removed.")


@cli.command()
@click.argument("source")
@click.option("--read-only", is_flag=True, help="Mount under the read-only flex root.")
@click.option(
    "--via",
    type=click.Choice(["native", "fuse"]),
    default=None,
    help="Transport override (default: [container] flex_transport). "
    "'fuse' routes the export through the host 9P agent and the in-target "
    "FUSE mount; it is required for single-file sources.",
)
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
def mount(source, read_only, name, via):
    """Export a host directory (or file, with --via fuse) into the flex roots.

    The directory appears at /home/cauldron/mounts/rw/<name> (or ro/ with
    --read-only) inside the target. With a running target the export is
    applied live; where the transport cannot hot-mount (for example a
    stopped smolvm machine) the entry is recorded and deferred to the next
    `cauldron up`.
    """
    container = project.container_name(override=name)
    cfg = config.load_config(project.project_dir())
    if not config.flex_mounts(cfg):
        raise click.ClickException(
            "Flex mounts are not enabled; set [container] flex_mounts = true."
        )
    _flex_refuse_if_unsupported()
    if via is None:
        via = config.flex_transport(cfg)

    try:
        entry, outcome = flexmounts.add_mount(
            container, source, read_only=read_only, via=via
        )
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    except flexbuild.FlexBuildError as exc:
        raise click.ClickException(str(exc)) from exc

    target = flexmounts.entry_target(entry["name"], entry["read_only"])
    if outcome == flexmounts.DEFERRED:
        click.echo(
            f"Recorded {entry['source']} at {target}; deferred to the next cauldron up."
        )
    else:
        click.echo(f"Mounted {entry['source']} at {target}.")


@cli.command()
@click.argument("mount_name")
@click.option(
    "--read-only",
    "read_only",
    flag_value=True,
    default=None,
    help="Only look in the read-only flex root.",
)
@click.option(
    "--rw",
    "read_only",
    flag_value=False,
    help="Only look in the read-write flex root.",
)
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
def umount(mount_name, read_only, name):
    """Remove a flex mount from a container.

    The backend unmount happens first (no-op when the target is not
    running, since nothing is attached), then the manifest entry is
    dropped.
    """
    container = project.container_name(override=name)
    _flex_refuse_if_unsupported()
    try:
        entry = flexmounts.remove_mount(container, mount_name, read_only=read_only)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    mode = "ro" if entry["read_only"] else "rw"
    click.echo(f"Unmounted {entry['name']} ({mode}) from {container}.")


@cli.command()
@click.option("--name", help="Container name (default: cauldron-<project-dir-name>).")
def mounts(name):
    """List a container's flex mounts."""
    container = project.container_name(override=name)
    try:
        entries = flexmounts.list_mounts(container)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if not entries:
        click.echo("No flex mounts.")
        return

    name_width = max(len(e["name"]) for e in entries)
    source_width = max(len(e["source"]) for e in entries)
    for entry in entries:
        mode = "ro" if entry["read_only"] else "rw"
        status = "active" if entry["active"] else "inactive"
        reason = "" if entry["active"] else entry.get("reason", "")
        via = "" if entry.get("via", "native") == "native" else f" [{entry['via']}]"
        click.echo(
            f"{entry['name']:<{name_width}}  "
            f"{mode:<2}  "
            f"{status:<8}  "
            f"{entry['source']:<{source_width}}  "
            f"{reason}{via}"
        )


@cli.command()
@click.option(
    "--all", "all_containers", is_flag=True, help="Include stopped containers."
)
def ps(all_containers):
    """List Cauldron-managed containers."""
    containers = backend.active().list_containers(all_containers=all_containers)

    if not containers:
        click.echo("No Cauldron containers.")
        return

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
