"""Isolated execution, remote browser and live desktop streaming for Adam.

Two independent backends are supplied:
- DockerSandboxRuntime: no-network code execution, suitable for untrusted snippets.
- VercelSandboxDesktopRuntime: full remote Linux desktop + browser streaming through
  Vercel Sandbox and screen-relay (Sandbox CLI >= 4.12.0).

Neither backend is started at import time. The Vercel viewer URL is a bearer secret:
never log it, commit it, send it to untrusted tools, or expose it publicly.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlparse


class RuntimeUnavailable(RuntimeError):
    pass


class RuntimePolicyError(PermissionError):
    pass


@dataclass(frozen=True)
class SandboxLimits:
    memory: str = "2g"
    cpus: str = "2"
    pids: int = 128
    timeout_seconds: int = 30
    max_output_bytes: int = 65536

    def __post_init__(self) -> None:
        if self.pids < 16 or self.timeout_seconds < 1 or self.max_output_bytes < 1024:
            raise ValueError("invalid sandbox resource limits")


@dataclass
class DesktopSession:
    name: str
    sandbox_name: str
    created_at: float
    viewer_url: str = field(repr=False)
    mode: str = "desktop"
    # viewer_url contains a control token. Keep the session object private.


class DockerSandboxRuntime:
    """Fail-closed local container runner. Containers have no network or host privileges."""

    def __init__(self, workspace_root: str | Path, image: str = "python:3.12-slim",
                 limits: Optional[SandboxLimits] = None) -> None:
        self.root = Path(workspace_root).resolve(); self.root.mkdir(parents=True, exist_ok=True)
        self.image, self.limits = image, limits or SandboxLimits()
        self.docker = shutil.which("docker")
        self._containers: set[str] = set()

    def _require_docker(self) -> str:
        if not self.docker: raise RuntimeUnavailable("Docker is not installed; refusing to run code on the host")
        return self.docker

    @staticmethod
    def _safe_name(name: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", name):
            raise ValueError("sandbox name must be 1..63 safe characters")
        return name

    def create(self, name: str, workspace: str | Path) -> str:
        docker, name = self._require_docker(), self._safe_name(name)
        path = Path(workspace).resolve()
        if path != self.root and self.root not in path.parents:
            raise RuntimePolicyError("workspace must remain inside Adam's configured workspace root")
        path.mkdir(parents=True, exist_ok=True)
        limits = self.limits
        args = [docker, "run", "--detach", "--rm", "--name", name, "--init",
                "--network", "none", "--read-only", "--pids-limit", str(limits.pids),
                "--memory", limits.memory, "--cpus", limits.cpus,
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=256m",
                "--user", "10001:10001", "--workdir", "/workspace",
                "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1",
                "--volume", f"{path}:/workspace:rw", self.image, "sleep", "infinity"]
        result = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise RuntimeError(f"Docker sandbox creation failed: {result.stderr[-2000:]}")
        self._containers.add(name)
        return result.stdout.strip()

    def run(self, name: str, argv: Sequence[str], *, timeout: Optional[int] = None) -> dict[str, Any]:
        docker, name = self._require_docker(), self._safe_name(name)
        if name not in self._containers: raise RuntimePolicyError("sandbox was not created by this runtime instance")
        if not argv or any(not isinstance(x, str) or "\x00" in x for x in argv):
            raise ValueError("command must be a non-empty argument vector")
        if len(argv) > 64 or sum(len(x) for x in argv) > 8192: raise ValueError("command exceeds runtime limits")
        effective_timeout = timeout if timeout is not None else self.limits.timeout_seconds
        if effective_timeout < 1 or effective_timeout > 600:
            raise ValueError("command timeout must be between 1 and 600 seconds")
        try:
            proc = subprocess.run([docker, "exec", "--user", "10001:10001", name, *argv],
                                  capture_output=True, text=True, timeout=effective_timeout, check=False)
        except subprocess.TimeoutExpired:
            # Terminate the whole container so a timed-out exec cannot keep running.
            subprocess.run([docker, "rm", "--force", name], capture_output=True, text=True, timeout=30, check=False)
            self._containers.discard(name)
            return {"returncode": 124, "stdout": "", "stderr": "sandbox command timed out; container terminated",
                    "timed_out": True, "network": "disabled"}
        max_bytes = self.limits.max_output_bytes
        out = proc.stdout.encode("utf-8", "replace")[-max_bytes:].decode("utf-8", "replace")
        err = proc.stderr.encode("utf-8", "replace")[-max_bytes:].decode("utf-8", "replace")
        return {"returncode": proc.returncode, "stdout": out, "stderr": err,
                "timed_out": False, "network": "disabled"}

    def close(self, name: str) -> None:
        docker, name = self._require_docker(), self._safe_name(name)
        if name not in self._containers: return
        subprocess.run([docker, "rm", "--force", name], capture_output=True, text=True, timeout=30, check=False)
        self._containers.discard(name)


class VercelSandboxDesktopRuntime:
    """Programmatic wrapper for Vercel Sandbox's live desktop/browser streaming."""

    # Pin the desktop image for repeatable builds; deployments may override with a reviewed digest.
    IMAGE = "vercel-labs/screen-relay/sandbox-desktop:0.1.3"

    def __init__(self, *, project_id: Optional[str] = None, team_id: Optional[str] = None,
                 cli: str = "sandbox", image: Optional[str] = None,
                 allowed_domains: Optional[Sequence[str]] = None,
                 workspace_root: str | Path = "./adam_workspace") -> None:
        self.cli = shutil.which(cli)
        self.project_id, self.team_id = project_id, team_id
        self.image = image or os.environ.get("ADAM_DESKTOP_IMAGE", self.IMAGE)
        self.allowed_domains = self._normalize_domains(allowed_domains or [])
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.sessions: dict[str, DesktopSession] = {}
        self.sandboxes: set[str] = set()
        self.audit: list[dict[str, Any]] = []
        if not self.cli: raise RuntimeUnavailable("Vercel Sandbox CLI is missing; install and authenticate Sandbox CLI >= 4.12.0")

    @staticmethod
    def _normalize_domains(domains: Sequence[str]) -> set[str]:
        normalized: set[str] = set()
        for item in domains:
            value = str(item).casefold().strip().rstrip(".")
            wildcard = value.startswith("*.")
            domain = value[2:] if wildcard else value
            if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", domain):
                raise ValueError(f"invalid allowed browser domain: {item}")
            normalized.add("*." + domain if wildcard else domain)
        return normalized

    @staticmethod
    def _safe_name(name: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name): raise ValueError("invalid sandbox name")
        return name

    def _run_cli(self, args: Sequence[str], timeout: int = 90) -> str:
        try:
            proc = subprocess.run([self.cli, *args], capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeUnavailable("Sandbox CLI command timed out") from exc
        if proc.returncode:
            # Avoid leaking bearer links or tokens through exception/audit text.
            message = re.sub(r"https://[^\s]+", "[private-url-redacted]", proc.stderr[-1500:])
            message = re.sub(r"(?i)(token=)[^\s&]+", r"\1[redacted]", message)
            raise RuntimeError(f"Sandbox CLI failed ({proc.returncode}): {message}")
        return proc.stdout.strip()

    def create_desktop(self, name: str = "adam-desktop", *, timeout: str = "30m") -> dict[str, Any]:
        name = self._safe_name(name)
        if not re.fullmatch(r"[1-9][0-9]*(s|m|h)", timeout):
            raise ValueError("sandbox timeout must look like 30m, 900s, or 2h")
        if name in self.sandboxes:
            raise RuntimePolicyError("sandbox already exists in this runtime instance")
        # Begin with egress denied for every session. Only after creation do we
        # switch to a restricted allowlist, and a failed policy change destroys
        # the sandbox rather than leaving an unrestricted half-configured VM.
        args = ["create", "--name", name, "--timeout", timeout, "-p", "8080",
                "--image", self.image, "--network-policy", "deny-all"]
        if self.project_id: args += ["--project", self.project_id]
        if self.team_id: args += ["--team", self.team_id]
        output = self._run_cli(args, timeout=180)
        try:
            if self.allowed_domains:
                policy_args = ["config", "network-policy", name, "--network-policy", "restricted"]
                for allowed_domain in sorted(self.allowed_domains):
                    policy_args += ["--allowed-domain", allowed_domain]
                self._run_cli(policy_args, timeout=90)
        except Exception:
            try:
                self._run_cli(["stop", name], timeout=90)
            except Exception:
                pass
            raise
        self.sandboxes.add(name)
        self.audit.append({"action": "create_desktop", "name": name, "time": time.time(),
                           "image": self.image, "network_policy": "restricted" if self.allowed_domains else "deny-all",
                           "allowed_domains": sorted(self.allowed_domains)})
        return {"name": name, "created": True, "cli_output": output, "desktop_stream_ready": False,
                "network_policy": "restricted" if self.allowed_domains else "deny-all"}

    def resume_desktop(self, name: str = "adam-desktop", *, mode: str = "desktop") -> DesktopSession:
        """Resume a named persistent sandbox, then start a fresh desktop stream.

        Vercel restores the sandbox filesystem, not its prior processes. The
        screen-relay desktop/browser therefore receives a new process and viewer
        token after resume; the old viewer URL must not be reused.
        """
        name = self._safe_name(name)
        if mode not in {"desktop", "browser"}:
            raise ValueError("mode must be desktop or browser")
        self._run_cli(["exec", name, "--", "true"], timeout=90)
        self.sandboxes.add(name)
        self.audit.append({"action": "resume_desktop", "name": name, "mode": mode, "time": time.time()})
        return self.start_stream(name, mode=mode)

    def extend_timeout(self, name: str, duration: str = "10m") -> str:
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        if not re.fullmatch(r"[1-9][0-9]*(s|m|h)", duration):
            raise ValueError("extension must look like 10m, 900s, or 2h")
        output = self._run_cli(["extend", name, duration], timeout=60)
        self.audit.append({"action": "extend_timeout", "name": name, "duration": duration, "time": time.time()})
        return output

    def start_stream(self, name: str = "adam-desktop", *, mode: str = "desktop") -> DesktopSession:
        name = self._safe_name(name)
        if mode not in {"desktop", "browser"}: raise ValueError("mode must be desktop or browser")
        if name not in self.sandboxes:
            raise RuntimePolicyError("create the isolated sandbox before starting its desktop stream")
        if name in self.sessions:
            return self.sessions[name]
        domain = self._run_cli(["domain", name, "8080"])
        public_url = domain.strip().splitlines()[-1].strip()
        parsed = urlparse(public_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise RuntimeError("Sandbox CLI did not return a valid HTTPS desktop domain")
        relay = self._run_cli(["exec", name, "--", "screen-relay", "up", "-d", "--public", public_url], timeout=120)
        match = re.search(r"https://[^\s]+", relay)
        if not match or "#token=" not in match.group(0):
            raise RuntimeError("screen-relay did not return a tokenized private viewer URL")
        viewer = match.group(0).rstrip(".,)")
        session = DesktopSession(name=name, sandbox_name=name, created_at=time.time(), viewer_url=viewer, mode=mode)
        self.sessions[name] = session
        # Never store viewer token in persistent audit data.
        self.audit.append({"action": "start_stream", "name": name, "mode": mode, "time": time.time(), "viewer_token_redacted": True})
        return session

    def _check_target(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise RuntimePolicyError("browser navigation accepts only HTTPS URLs")
        if parsed.username or parsed.password:
            raise RuntimePolicyError("credentials must not be embedded in a URL")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            address = None
        if address is not None and (not address.is_global or address.is_private or address.is_loopback or address.is_link_local or address.is_reserved):
            raise RuntimePolicyError("browser navigation to non-public IP addresses is blocked")
        if self.allowed_domains:
            host = parsed.hostname.casefold().strip(".")
            matched = False
            for rule in self.allowed_domains:
                if rule.startswith("*."):
                    suffix = rule[2:]
                    matched = matched or (host != suffix and host.endswith("." + suffix))
                else:
                    matched = matched or host == rule
            if not matched:
                raise RuntimePolicyError(f"domain {host} is not in Adam's browser allowlist")
        return url

    def open_browser(self, url: str, name: str = "adam-desktop") -> DesktopSession:
        name = self._safe_name(name)
        if not self.allowed_domains:
            raise RuntimePolicyError("browser navigation is disabled: create a runtime with explicit allowed_domains; this sandbox was otherwise created with deny-all egress")
        url = self._check_target(url)
        if name not in self.sandboxes:
            self.create_desktop(name)
        if name not in self.sessions:
            self.start_stream(name, mode="browser")
        # Do not disable Chromium's native sandbox. Vercel Sandbox is the outer VM boundary.
        self._run_cli(["exec", name, "--", "screen-relay", "run", "--", "chromium",
                       "--no-first-run", "--start-maximized", "--user-data-dir=/vercel/sandbox/adam-browser-profile", url], timeout=120)
        session = self.sessions[name]; session.mode = "browser"
        self.audit.append({"action": "open_browser", "name": name, "domain": urlparse(url).hostname, "time": time.time()})
        return session

    def launch_app(self, name: str, argv: Sequence[str]) -> dict[str, Any]:
        name = self._safe_name(name)
        if name not in self.sandboxes:
            self.create_desktop(name)
        if name not in self.sessions:
            self.start_stream(name, mode="desktop")
        if not argv or any(not isinstance(x, str) or "\x00" in x for x in argv): raise ValueError("application must be an argument vector")
        if len(argv) > 32 or sum(len(x) for x in argv) > 4096: raise ValueError("application command is too long")
        output = self._run_cli(["exec", name, "--", "screen-relay", "run", "--", *argv], timeout=120)
        self.audit.append({"action": "launch_app", "name": name, "binary": Path(argv[0]).name, "time": time.time()})
        return {"started": True, "output": output}

    def run_command(self, name: str, argv: Sequence[str], timeout: int = 60) -> dict[str, Any]:
        """Run an argument-vector command inside Vercel's microVM; never via host shell."""
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        if not argv or any(not isinstance(x, str) or "\x00" in x for x in argv): raise ValueError("command must be an argument vector")
        if timeout < 1 or timeout > 600: raise ValueError("command timeout must be 1..600 seconds")
        output = self._run_cli(["exec", name, "--", *argv], timeout=timeout + 30)
        self.audit.append({"action": "run_command", "name": name, "binary": Path(argv[0]).name, "time": time.time()})
        return {"output": output, "sandboxed": True}

    def _remote_workspace_path(self, remote_path: str) -> str:
        if not isinstance(remote_path, str) or not remote_path.startswith("/vercel/sandbox/"):
            raise RuntimePolicyError("remote file paths must be inside /vercel/sandbox")
        pure = PurePosixPath(remote_path)
        if ".." in pure.parts or "\x00" in remote_path:
            raise RuntimePolicyError("remote file path traversal is blocked")
        normalized = str(pure)
        if normalized == "/vercel/sandbox" or not normalized.startswith("/vercel/sandbox/"):
            raise RuntimePolicyError("remote file path must name a file below /vercel/sandbox")
        return normalized

    def _local_workspace_path(self, local_path: str | Path) -> Path:
        candidate = Path(local_path)
        if not candidate.is_absolute():
            candidate = self.workspace_root / candidate
        resolved = candidate.resolve()
        if resolved == self.workspace_root or self.workspace_root not in resolved.parents:
            raise RuntimePolicyError("local file transfers must remain inside Adam's configured workspace")
        return resolved

    def upload_file(self, name: str, local_path: str | Path,
                    remote_path: str = "/vercel/sandbox/uploads/input.bin") -> dict[str, Any]:
        """Copy one local workspace file into the isolated remote workspace."""
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        local = self._local_workspace_path(local_path)
        if not local.is_file() or local.is_symlink():
            raise FileNotFoundError("upload source must be an existing regular file")
        remote = self._remote_workspace_path(remote_path)
        self._run_cli(["cp", str(local), f"{name}:{remote}"], timeout=180)
        self.audit.append({"action": "upload_file", "name": name, "remote_path": remote,
                           "bytes": local.stat().st_size, "time": time.time()})
        return {"uploaded": True, "remote_path": remote, "bytes": local.stat().st_size}

    def download_file(self, name: str, remote_path: str,
                      local_path: str | Path) -> dict[str, Any]:
        """Copy one remote workspace file into Adam's configured local workspace."""
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        remote = self._remote_workspace_path(remote_path)
        local = self._local_workspace_path(local_path)
        local.parent.mkdir(parents=True, exist_ok=True)
        self._run_cli(["cp", f"{name}:{remote}", str(local)], timeout=180)
        if not local.is_file() or local.is_symlink():
            raise RuntimeError("sandbox copy completed without producing a regular local file")
        self.audit.append({"action": "download_file", "name": name, "remote_path": remote,
                           "local_name": local.name, "bytes": local.stat().st_size, "time": time.time()})
        return {"downloaded": True, "local_path": str(local), "bytes": local.stat().st_size}

    def screen_action(self, name: str, action: str, *args: Any) -> dict[str, Any]:
        """Perform a documented screen-relay action in the remote desktop.

        Coordinates are normalized to 0..1. Input actions should be invoked only
        through an approval-gated Adam tool; this low-level method does not grant
        user consent by itself.
        """
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        allowed = {"screenshot", "click", "move", "scroll", "type", "key"}
        if action not in allowed:
            raise ValueError(f"unsupported screen action: {action}")
        if action in {"click", "move", "scroll"}:
            if len(args) != 2:
                raise ValueError(f"{action} requires exactly two normalized coordinates")
            coords = [float(x) for x in args]
            if any(not 0.0 <= x <= 1.0 for x in coords):
                raise ValueError("screen coordinates must be between 0 and 1")
            cli_args = [action, *(f"{x:.6f}" for x in coords)]
        elif action == "type":
            if len(args) != 1 or not isinstance(args[0], str) or len(args[0]) > 4096 or "\x00" in args[0]:
                raise ValueError("type requires one string of at most 4096 characters")
            cli_args = ["type", args[0]]
        elif action == "key":
            if len(args) != 1 or not isinstance(args[0], str) or not re.fullmatch(r"[A-Za-z0-9_+-]{1,40}", args[0]):
                raise ValueError("key requires one safe key name")
            cli_args = ["key", args[0]]
        else:
            if len(args) != 1:
                raise ValueError("screenshot requires one remote output path")
            cli_args = ["screenshot", self._remote_workspace_path(str(args[0]))]
        output = self._run_cli(["exec", name, "--", "screen-relay", *cli_args], timeout=90)
        self.audit.append({"action": f"screen_{action}", "name": name, "time": time.time()})
        return {"action": action, "output": output}

    def desktop_status(self, name: str) -> str:
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        return self._run_cli(["exec", name, "--", "screen-relay", "status"], timeout=45)

    def desktop_logs(self, name: str) -> str:
        name = self._safe_name(name)
        if name not in self.sandboxes:
            raise RuntimePolicyError("sandbox does not exist in this runtime instance")
        # Caller receives only bounded logs; URLs/tokens are redacted by _run_cli errors.
        return self._run_cli(["exec", name, "--", "screen-relay", "logs"], timeout=45)[-12000:]

    def viewer_url(self, name: str) -> str:
        session = self.sessions.get(self._safe_name(name))
        if not session: raise KeyError("desktop stream has not been started")
        return session.viewer_url

    def close_stream(self, name: str) -> None:
        name = self._safe_name(name)
        if name not in self.sessions:
            return
        self._run_cli(["exec", name, "--", "screen-relay", "down"], timeout=45)
        session = self.sessions.pop(name, None)
        if session: session.viewer_url = ""
        self.audit.append({"action": "close_stream", "name": name, "time": time.time()})

    def stop_sandbox(self, name: str) -> str:
        name = self._safe_name(name)
        self.close_stream(name) if name in self.sessions else None
        if name not in self.sandboxes:
            return "already stopped or not owned by this runtime instance"
        output = self._run_cli(["stop", name], timeout=90)
        self.sandboxes.discard(name)
        session = self.sessions.pop(name, None)
        if session:
            session.viewer_url = ""
        self.audit.append({"action": "stop_sandbox", "name": name, "time": time.time()})
        return output


__all__ = ["SandboxLimits", "DesktopSession", "DockerSandboxRuntime", "VercelSandboxDesktopRuntime",
           "RuntimeUnavailable", "RuntimePolicyError"]
