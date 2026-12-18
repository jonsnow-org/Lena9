"""Isolated Docker and Vercel desktop sandbox runtime adapters for OneCore V3.

This module uses only the Python standard library, does not import from ``adam/``,
does not touch OneCore V3 model weights or training loops, and never creates a
sandbox environment at import time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import logging
import os
import shutil
import subprocess
from typing import Callable, Iterable, Mapping, Sequence
from urllib.parse import urlparse


logger = logging.getLogger(__name__)


class RuntimeUnavailable(RuntimeError):
  """Raised when a required sandbox runtime backend is unavailable."""


class RuntimePolicyError(PermissionError):
  """Raised when an operation violates sandbox isolation or URL policy."""


@dataclass(frozen=True)
class SandboxLimits:
  """Resource and network isolation limits for sandbox execution."""

  cpus: float = 1.0
  memory: str = "1g"
  pids_limit: int = 128
  timeout_seconds: int = 30
  network: str = "none"


@dataclass(frozen=True)
class DesktopSession:
  """Metadata describing an active remote desktop sandbox session."""

  sandbox_id: str
  viewer_url: str
  allowlist: tuple[str, ...] = field(default_factory=tuple)
  persistent: bool = False

  def __repr__(self) -> str:
    return (
        f"DesktopSession(sandbox_id={self.sandbox_id!r}, "
        "viewer_url='<redacted>', "
        f"allowlist={self.allowlist!r}, "
        f"persistent={self.persistent!r})"
    )


def _normalize_allowlist(domains: Iterable[str]) -> tuple[str, ...]:
  normalized: list[str] = []
  for domain in domains:
    item = domain.strip().lower().rstrip(".")
    if item:
      normalized.append(item)
  return tuple(dict.fromkeys(normalized))


def _is_host_allowed(hostname: str, allowlist: tuple[str, ...]) -> bool:
  host = hostname.strip().lower().rstrip(".")
  if not host or not allowlist:
    return False
  for allowed in allowlist:
    if host == allowed or host.endswith(f".{allowed}"):
      return True
  return False


def _validate_remote_url(url: str, allowlist: tuple[str, ...]) -> str:
  """Validate a remote URL against HTTPS, SSRF, credential, and allowlist rules."""
  parsed = urlparse(url)
  scheme = (parsed.scheme or "").lower()
  if scheme != "https":
    raise RuntimePolicyError("Only HTTPS URLs are allowed for remote desktop access.")

  if parsed.username is not None or parsed.password is not None:
    raise RuntimePolicyError("URLs containing embedded credentials are not allowed.")

  hostname = (parsed.hostname or "").strip().lower().rstrip(".")
  if not hostname:
    raise RuntimePolicyError("URL must include a valid hostname.")

  if hostname == "localhost" or hostname.endswith(".localhost"):
    raise RuntimePolicyError("Loopback hostnames are not allowed.")

  try:
    ip_obj = ipaddress.ip_address(hostname)
  except ValueError:
    ip_obj = None

  if ip_obj is not None:
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
      raise RuntimePolicyError(
          "Private, loopback, link-local, or reserved IP addresses are not allowed."
      )

  if not _is_host_allowed(hostname, allowlist):
    raise RuntimePolicyError(f"Host {hostname!r} is not in the allowed domain list.")

  return url


class DockerSandboxRuntime:
  """Isolated local Docker sandbox adapter with strict default hardening.

  Never falls back to direct host execution if Docker is missing.
  """

  def __init__(
      self,
      image: str = "python:3.11-slim",
      limits: SandboxLimits | None = None,
      *,
      user: str = "65534:65534",
      read_only_root: bool = True,
      docker_bin: str = "docker",
      which_fn: Callable[[str], str | None] = shutil.which,
      runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
  ) -> None:
    self.image = image
    self.limits = limits if limits is not None else SandboxLimits()
    self.user = user
    self.read_only_root = read_only_root
    self.docker_bin = docker_bin
    self._which = which_fn
    self._runner = runner

  def ensure_available(self) -> str:
    """Return the Docker executable path or raise RuntimeUnavailable."""
    resolved = self._which(self.docker_bin)
    if not resolved:
      raise RuntimeUnavailable(
          f"Docker binary {self.docker_bin!r} is not available; refusing host fallback."
      )
    return resolved

  def build_command(
      self,
      command: Sequence[str],
      *,
      env: Mapping[str, str] | None = None,
      workdir: str = "/tmp",
  ) -> list[str]:
    """Construct a hardened ``docker run`` command without executing it."""
    if not command:
      raise ValueError("command must not be empty")

    docker_path = self.ensure_available()
    cmd: list[str] = [
        docker_path,
        "run",
        "--rm",
        f"--network={self.limits.network}",
        f"--cpus={self.limits.cpus}",
        f"--memory={self.limits.memory}",
        f"--pids-limit={self.limits.pids_limit}",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--user",
        self.user,
        "--workdir",
        workdir,
    ]
    if self.read_only_root:
      cmd.extend(["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m"])
    if env:
      for key, value in env.items():
        cmd.extend(["-e", f"{key}={value}"])
    cmd.append(self.image)
    cmd.extend(command)
    return cmd

  def run(
      self,
      command: Sequence[str],
      *,
      env: Mapping[str, str] | None = None,
      workdir: str = "/tmp",
  ) -> subprocess.CompletedProcess[str]:
    """Execute a command strictly inside an isolated Docker container."""
    docker_cmd = self.build_command(command, env=env, workdir=workdir)
    try:
      return self._runner(
          docker_cmd,
          capture_output=True,
          text=True,
          timeout=self.limits.timeout_seconds,
          check=False,
      )
    except FileNotFoundError as exc:
      raise RuntimeUnavailable(
          "Docker execution failed because the binary was not found; refusing host fallback."
      ) from exc


class VercelSandboxDesktopRuntime:
  """Remote desktop and browser adapter using Vercel Sandbox and screen-relay."""

  def __init__(
      self,
      allowlist: Iterable[str],
      *,
      relay_endpoint: str | None = None,
      persistent: bool = False,
  ) -> None:
    self.allowlist = _normalize_allowlist(allowlist)
    if not self.allowlist:
      raise RuntimePolicyError("VercelSandboxDesktopRuntime requires a non-empty allowlist.")
    self.persistent = persistent
    self.relay_endpoint = (
        self.validate_url(relay_endpoint) if relay_endpoint is not None else None
    )

  def validate_url(self, url: str) -> str:
    """Validate that a target or viewer URL obeys HTTPS, SSRF, and allowlist policies."""
    return _validate_remote_url(url, self.allowlist)

  def create_session(
      self,
      sandbox_id: str,
      viewer_url: str,
      *,
      bearer_token: str | None = None,
  ) -> DesktopSession:
    """Create a validated DesktopSession without logging sensitive bearer URLs."""
    validated_url = self.validate_url(viewer_url)
    token = bearer_token if bearer_token is not None else os.environ.get("SCREEN_RELAY_TOKEN")
    if token:
      session_url = f"{validated_url}{'&' if '?' in validated_url else '?'}token={token}"
    else:
      session_url = validated_url

    logger.info(
        "Created desktop session sandbox_id=%s persistent=%s viewer_url=<redacted>",
        sandbox_id,
        self.persistent,
    )
    return DesktopSession(
        sandbox_id=sandbox_id,
        viewer_url=session_url,
        allowlist=self.allowlist,
        persistent=self.persistent,
    )

  def format_session_log(self, session: DesktopSession) -> str:
    """Return a safe log string that never exposes the bearer-token viewer URL."""
    return (
        f"DesktopSession(sandbox_id={session.sandbox_id}, "
        "viewer_url=<redacted>, "
        f"persistent={session.persistent})"
    )
