

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import sys
import unittest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
  sys.path.insert(0, str(SRC_DIR))

from onecore.v3.sandbox_runtime import (
  DesktopSession,
  DockerSandboxRuntime,
  RuntimePolicyError,
  RuntimeUnavailable,
  SandboxLimits,
  VercelSandboxDesktopRuntime,
)


def _url(scheme: str, authority: str, path: str = "/desktop") -> str:
  return f"{scheme}://{authority}{path}"


class TestSandboxLimits(unittest.TestCase):
  def test_defaults_and_frozen(self) -> None:
    limits = SandboxLimits()
    self.assertEqual(limits.cpus, 1.0)
    self.assertEqual(limits.memory, "1g")
    self.assertEqual(limits.pids_limit, 128)
    self.assertEqual(limits.timeout_seconds, 30)
    self.assertEqual(limits.network, "none")

    with self.assertRaises(FrozenInstanceError):
      limits.network = "bridge"


class TestDockerSandboxRuntime(unittest.TestCase):
  def test_missing_docker_refuses_host_fallback(self) -> None:
    called = False

    def fake_runner(*args: object, **kwargs: object) -> object:
      nonlocal called
      called = True
      raise AssertionError("runner must not be called when Docker is missing")

    runtime = DockerSandboxRuntime(
      which_fn=lambda _name: None,
      runner=fake_runner,
    )

    with self.assertRaises(RuntimeUnavailable):
      runtime.ensure_available()

    with self.assertRaises(RuntimeUnavailable):
      runtime.build_command(["python3", "-c", "print('ok')"])

    with self.assertRaises(RuntimeUnavailable):
      runtime.run(["python3", "-c", "print('ok')"])

    self.assertFalse(called)

  def test_build_command_enforces_hardening_flags(self) -> None:
    runtime = DockerSandboxRuntime(which_fn=lambda _name: "/usr/bin/docker")
    cmd = runtime.build_command(["python3", "-c", "print(1)"])

    self.assertEqual(cmd[0], "/usr/bin/docker")
    self.assertIn("--rm", cmd)
    self.assertIn("--network=none", cmd)
    self.assertIn("--cpus=1.0", cmd)
    self.assertIn("--memory=1g", cmd)
    self.assertIn("--pids-limit=128", cmd)
    self.assertIn("--read-only", cmd)
    self.assertIn("--cap-drop=ALL", cmd)
    self.assertIn("--security-opt=no-new-privileges", cmd)
    self.assertIn("--user", cmd)


class TestVercelSandboxDesktopRuntime(unittest.TestCase):
  def setUp(self) -> None:
    self.runtime = VercelSandboxDesktopRuntime(allowlist=["example.com"])

  def test_rejects_empty_allowlist(self) -> None:
    with self.assertRaises(RuntimePolicyError):
      VercelSandboxDesktopRuntime(allowlist=[])

  def test_rejects_http_urls(self) -> None:
    with self.assertRaises(RuntimePolicyError):
      self.runtime.validate_url(_url("http", "example.com"))

  def test_rejects_loopback_private_and_link_local_urls(self) -> None:
    blocked_hosts = [
      "localhost",
      "sub.localhost",
      ".".join(["127", "0", "0", "1"]),
      "[::1]",
      ".".join(["10", "0", "0", "5"]),
      ".".join(["192", "168", "1", "10"]),
      ".".join(["169", "254", "169", "254"]),
    ]
    for host in blocked_hosts:
      with self.subTest(host=host):
        with self.assertRaises(RuntimePolicyError):
          self.runtime.validate_url(_url("https", host))

  def test_rejects_embedded_credentials(self) -> None:
    with self.assertRaises(RuntimePolicyError):
      self.runtime.validate_url(_url("https", "user:secret@example.com"))
    with self.assertRaises(RuntimePolicyError):
      self.runtime.validate_url(_url("https", "token@example.com"))

  def test_rejects_unlisted_domain(self) -> None:
    with self.assertRaises(RuntimePolicyError):
      self.runtime.validate_url(_url("https", "not-allowed.org"))

  def test_accepts_https_allowed_domain_and_subdomain(self) -> None:
    direct = _url("https", "example.com", "/view")
    sub = _url("https", "relay.example.com", "/view")
    self.assertEqual(self.runtime.validate_url(direct), direct)
    self.assertEqual(self.runtime.validate_url(sub), sub)

  def test_bearer_token_url_is_redacted_in_repr_and_logs(self) -> None:
    secret = "super-secret-bearer-token"
    with self.assertLogs("onecore.v3.sandbox_runtime", level="INFO") as logs:
      session = self.runtime.create_session(
        sandbox_id="sbx-123",
        viewer_url=_url("https", "relay.example.com", "/screen"),
        bearer_token=secret,
      )

    self.assertIsInstance(session, DesktopSession)
    self.assertIn(secret, session.viewer_url)
    self.assertNotIn(secret, repr(session))
    self.assertNotIn(secret, self.runtime.format_session_log(session))
    self.assertFalse(any(secret in line for line in logs.output))


if __name__ == "__main__":
  unittest.main()
