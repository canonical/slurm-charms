# Copyright 2025-2026 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Classes and functions for composing Slurm service managers."""

__all__ = [
    "SecretManager",
    "SlurmManager",
]

import base64
import datetime
import json
import logging
import secrets
import shutil
import socket
import textwrap
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from charmed_hpc_libs.errors import AptError, SystemdError
from charmed_hpc_libs.ops import (
    AptLifecycleManager,
    EnvManager,
    NodeExporterManager,
    call,
    systemctl,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .errors import SlurmOpsError
from .options import marshal_options, parse_options

_logger = logging.getLogger(__name__)


_ADDITIONAL_SLURM_PACKAGES: dict[str, list[str]] = {
    "sackd": ["slurm-client"],
    "slurmctld": ["slurm-wlm-plugins", "libpmix-dev"],
    "slurmd": ["slurm-client", "libpmix-dev", "openmpi-bin"],
    "slurmrestd": ["slurm-wlm-basic-plugins"],
}
"""Additional `apt` packages required by each Slurm service beyond the primary package."""


class SecretManager(Protocol):  # pragma: no cover
    """Protocol for defining Slurm secret managers."""

    def generate(self) -> dict[str, str]:
        """Generate a new, cryptographically secure secret."""
        raise NotImplementedError

    def set(self, content: Mapping[str, str]) -> None:
        """Write secret content to the key file, replacing any existing content."""
        raise NotImplementedError

    def apply(self, content: Mapping[str, str]) -> None:
        """Apply new secret content to the key file, overwriting or extending existing content."""
        raise NotImplementedError

    @property
    def path(self) -> Path:
        """Get path to the secret file."""
        raise NotImplementedError


class _JWTSecretManager(SecretManager):
    """Manage the `jwt_hs256.key` secret file."""

    def __init__(self, manager: SlurmManager, /, user: str, group: str) -> None:
        """Initialize the JWT secret manager.

        Args:
            manager: The operations manager for the Slurm backend.
            user: The system user that owns the key.
            group: The system group that owns the key.
        """
        self._file = manager.etc_path / "jwt_hs256.key"
        self._user = user
        self._group = group

    def generate(self) -> dict[str, str]:
        """Generate a new, cryptographically secure `jwt_hs256.key` secret.

        Returns:
            A dictionary with a single ``"key"`` entry containing the
            PEM-encoded RSA private key as a string.
        """
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_bytes = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        return {"key": key_bytes}

    def get(self) -> str:
        """Get the contents of the current `jwt_hs256.key` secret file.

        Returns:
            The PEM-encoded RSA private key as a string.

        Raises:
            FileNotFoundError: If the key file does not exist.
            OSError: If the key file cannot be read.
        """
        return self._file.read_text()

    def set(self, content: Mapping[str, str]) -> None:
        """Replace the `jwt_hs256.key` file with the provided key.

        Args:
            content: A dictionary with a "key" entry containing a PEM-encoded RSA private key
            string.

        Raises:
            OSError: If the key file cannot be written or its permissions cannot be set.
        """
        self._file.write_text(content["key"])
        self._file.chmod(0o600)
        shutil.chown(self._file, self._user, self._group)

        _log_security_event(
            "INFO",
            "authn_token_deleted",
            "slurm-jwt",
            "Deleted Slurm JWT key",
        )

        _log_security_event(
            "INFO",
            "authn_token_created",
            "slurm-jwt",
            "New Slurm JWT key set",
        )

    def apply(self, content: Mapping[str, str]) -> None:
        """Apply new JWT key content to the `jwt_hs256.key` secret file, overwriting existing.

        This is equivalent to calling `set`.

        Args:
            content: A dictionary with a "key" entry containing a PEM-encoded RSA private key
            string.

        Raises:
            OSError: If the key file cannot be written or its permissions cannot be set.
        """
        self.set(content)

    @property
    def path(self) -> Path:
        """Get the path to the `jwt_hs256.key` secret file."""
        return self._file


class _SlurmSecretManager(SecretManager):
    """Manage the `slurm.jwks` key file."""

    def __init__(self, manager: SlurmManager, /, user: str, group: str) -> None:
        """Initialize the Slurm auth key secret manager.

        Args:
            manager: Instance of the Slurm service operations manager.
            user: The system user that owns the key.
            group: The system group that owns the key.
        """
        self._file = manager.etc_path / "slurm.jwks"
        self._user = user
        self._group = group

    def generate(self) -> dict[str, str]:
        """Generate cryptographically secure Slurm auth key data.

        Returns:
            A dictionary where the `key` entry is a base64-encoded random byte string suitable for
            use as a Slurm authentication key, and the `keyid` entry is a unique identifier for the
            key.
        """
        # Auth key entries must each have a unique ID consistent across all units.
        # Secret revision number cannot be used as it is not known to secret observers.
        # Secret `unique_identifier` property is not unique per revision.
        # Therefore, a newly generated UUID is included with the secret contents.
        return {"key": base64.b64encode(secrets.token_bytes(2048)).decode(), "keyid": str(uuid4())}

    def get(self) -> dict[str, list[dict[str, str]]]:
        """Read and validate the `slurm.jwks` key file.

        Returns:
            A dictionary with a `"keys"` list. Returns `{"keys": []}` if the file does not exist.

        Raises:
            SlurmOpsError: If the file exists but cannot be read or contains invalid data.
        """
        try:
            data = json.loads(self._file.read_text())
        except FileNotFoundError:
            _logger.warning("%s not found. returning empty keys list", self._file)
            return {"keys": []}
        except OSError as e:
            raise SlurmOpsError(f"Failed to read {self._file}") from e
        except json.JSONDecodeError as e:
            raise SlurmOpsError(f"Failed to parse {self._file}") from e

        if not isinstance(data, dict):
            raise SlurmOpsError(f"Invalid key data in {self._file}: expected a JSON object")

        if not isinstance(data.get("keys"), list):
            raise SlurmOpsError(f"Invalid key data in {self._file}: 'keys' must be a list")

        return data

    def set(self, content: Mapping[str, str]) -> None:
        """Replace the `slurm.jwks` key file with a single key entry.

        Args:
            content: A dictionary containing `key`, the base64-encoded key material to set, and
            `keyid`, a unique identifier for the key.

        Raises:
            ValueError: If `key` or `keyid` is empty.
        """
        new_entry = self._build_new_entry(content["key"], content["keyid"])
        self._write({"keys": [new_entry]})

        _log_security_event(
            "INFO",
            "authn_token_created",
            "slurm-auth",
            f"Slurm authentication key set with key ID: {content['keyid']}",
        )

    def apply(self, content: Mapping[str, str]) -> None:
        """Append a key to the `slurm.jwks` key file.

        Args:
            content: A dictionary containing `key`, the base64-encoded key material to add, and
            `keyid`, a unique identifier for the key.

        Raises:
            ValueError: If `key` or `keyid` is empty.
        """
        new_entry = self._build_new_entry(content["key"], content["keyid"])
        data = self.get()
        data["keys"].append(new_entry)
        self._write(data)

        _log_security_event(
            "INFO",
            "authn_token_created",
            "slurm-auth",
            f"New Slurm authentication key added with key ID: {content['keyid']}",
        )

    def keep_latest_key(self) -> None:
        """Preserve only the most recently added key in the `slurm.jwks` key file.

        Removes all previously added keys, keeping only the last entry.

        Raises:
            SlurmOpsError: If the key file contains no keys.
        """
        data = self.get()
        if not data["keys"]:
            raise SlurmOpsError("No keys found in slurm.jwks")

        # Most recently added key is last in list
        last_entry = data["keys"][-1]
        removed_keyids = [entry["kid"] for entry in data["keys"][:-1]]
        self._write({"keys": [last_entry]})

        _log_security_event(
            "INFO",
            "authn_token_deleted",
            "slurm-auth",
            f"Deleted Slurm authentication key IDs: {removed_keyids}. Current key ID: {last_entry['kid']}",
        )

    @property
    def path(self) -> Path:
        """Get the path to the `slurm.jwks` secret file."""
        return self._file

    def _write(self, data: dict[str, list[dict[str, str]]]) -> None:
        """Write out slurm.jwks data to a file.

        Args:
            data: slurm.jwks file data to write out.
        """
        self._file.write_text(json.dumps(data))
        self._file.chmod(0o600)
        shutil.chown(self._file, self._user, self._group)

    @staticmethod
    def _build_new_entry(key: str, keyid: str) -> dict[str, str]:
        """Build a new key entry for the `slurm.jwks` key file.

        Args:
            key: The base64-encoded key material.
            keyid: A unique identifier for the key.

        Returns:
            A dictionary representing a JWK entry with `alg`, `kty`, `kid`, and `k` fields,
            as described in the Slurm authentication documentation.

        Raises:
            ValueError: If `key` or `keyid` is empty.

        See Also:
            The format of the key entry is defined in the Slurm documentation:
            https://slurm.schedmd.com/authentication.html#multiple_key_setup
        """
        if not key:
            raise ValueError("Empty key provided")
        if not keyid:
            raise ValueError("Empty key ID provided")
        return {
            "alg": "HS256",
            "kty": "oct",
            "kid": keyid,
            "k": key,
        }


class SlurmManager(ABC, AptLifecycleManager):
    """Base class for composing Slurm service managers."""

    def __init__(self, service: str) -> None:
        super().__init__(service, additional_packages=_ADDITIONAL_SLURM_PACKAGES.get(service, []))
        self._service = service
        self._env_manager = EnvManager(file=f"/etc/default/{service}")

        self.service = self._ops_manager.service_manager_for(service)
        self.key = _SlurmSecretManager(self, user=self.user, group=self.group)
        self.jwt = _JWTSecretManager(self, user=self.user, group=self.group)
        # `AptLifecycleManager` binds `install` to the underlying `AptOpsManager` method as an
        # instance attribute, which would shadow the `install` method defined below. Remove it so
        # the Slurm-specific `install` method is used instead.
        del self.install

    @property
    @abstractmethod
    def user(self) -> str:  # noqa D102  # pragma: no cover
        raise NotImplementedError

    @property
    @abstractmethod
    def group(self) -> str:  # noqa D102  # pragma: no cover
        raise NotImplementedError

    @cached_property
    def node_exporter(self) -> NodeExporterManager:
        """Get the `node-exporter` lifecycle manager."""
        return NodeExporterManager()

    @property
    def hostname(self) -> str:
        """Hostname of the machine the managed Slurm service is running on."""
        return socket.gethostname().split(".")[0]

    @property
    def etc_path(self) -> Path:
        """Path to the Slurm configuration directory."""
        return Path("/etc/slurm")

    @property
    def var_lib_path(self) -> Path:
        """Path to the Slurm variable state data directory."""
        return Path("/var/lib/slurm")

    @property
    def var_run_path(self) -> Path:
        """Path to the Slurm variable runtime data directory."""
        return Path("/var/run/slurm")

    def install(self, *, update: bool = True) -> None:
        """Install the Slurm service and apply Slurm-specific post-install configuration.

        Args:
            update: If `True`, update the `apt` cache before installing packages.

        Raises:
            SlurmOpsError: Raised if the `apt` install or post-install configuration fails.
        """
        try:
            self._ops_manager.install(update=update)
        except AptError as e:
            raise SlurmOpsError(f"failed to install {self._service}. reason: {e}") from e

        self._create_state_save_location()
        self._apply_overrides()

    def reconfigure(self) -> None:
        """Reconfigure the managed Slurm service.

        Raises:
            SlurmOpsError: Raised if the managed Slurm service fails to reconfigure.
        """
        try:
            # Reset systemd start-rate-limit before deliberate restarts to prevent tripping
            # StartLimitBurst during frequent config changes. Auto-restarts still catch crash loops.
            #
            # `check=False` because `systemctl reset-failed` exits non-zero when the unit is
            # not currently loaded (e.g. stopped during initial deploy), and there is no
            # start-limit state to clear in that case.
            systemctl("reset-failed", self._service, check=False)
            self.service.enable()
            self.service.restart()
        except SystemdError as e:
            raise SlurmOpsError(f"failed to reconfigure Slurm service '{self._service}'") from e

    def _set_ulimit(self) -> None:
        """Set `ulimit` on nodes that need to be able to open many files at once."""
        ulimit_config_file = Path("/etc/security/limits.d/20-charmed-hpc-openfile.conf")
        ulimit_config = textwrap.dedent("""
            * soft nofile  1048576
            * hard nofile  1048576
            * soft memlock unlimited
            * hard memlock unlimited
            * soft stack unlimited
            * hard stack unlimited
            """)
        _logger.debug("setting ulimit configuration for node to:\n%s", ulimit_config)
        ulimit_config_file.write_text(ulimit_config)
        ulimit_config_file.chmod(0o644)

    def _create_state_save_location(self) -> None:
        """Create `StateSaveLocation` for Slurm services.

        Notes:
            `StateSaveLocation` is used by slurmctld, slurmd, and slurmdbd
            to checkpoint runtime information should a service crash, and it
            serves as the location where the JWT token used to generate user
            access tokens is stored as well.
        """
        _logger.debug("creating slurm `StateSaveLocation` directory")
        target = self.var_lib_path / "checkpoint"
        target.mkdir(mode=0o755, parents=True, exist_ok=True)
        self.var_lib_path.chmod(0o755)
        shutil.chown(self.var_lib_path, "slurm", "slurm")
        shutil.chown(target, "slurm", "slurm")

    def _apply_overrides(self) -> None:
        """Override defaults supplied provided by Slurm Debian packages."""
        match self._service:
            case "sackd":
                _logger.debug("overriding default sackd service configuration")
                sackd_restart_override = Path(
                    "/etc/systemd/system/sackd.service.d/10-charmed-hpc.conf"
                )
                sackd_restart_override.parent.mkdir(exist_ok=True, parents=True)
                sackd_restart_override.write_text(
                    textwrap.dedent("""
                        [Unit]
                        StartLimitIntervalSec=90
                        StartLimitBurst=10
                        [Service]
                        Restart=on-failure
                        RestartSec=10
                        """)
                )
                # TODO: https://github.com/canonical/charmed-hpc-libs/issues/54 -
                #   Make `sackd` create its service environment file so that we
                #   aren't required to manually create it here.
                _logger.debug("creating sackd environment file")
                self._env_manager.path.touch(mode=0o644, exist_ok=True)
            case "slurmctld":
                _logger.debug("overriding default slurmctld service configuration")
                self._set_ulimit()

                nofile_override = Path(
                    "/etc/systemd/system/slurmctld.service.d/10-charmed-hpc.conf"
                )
                nofile_override.parent.mkdir(exist_ok=True, parents=True)
                nofile_override.write_text(
                    textwrap.dedent("""
                        [Service]
                        LimitMEMLOCK=infinity
                        LimitNOFILE=1048576
                        Restart=on-failure
                        RestartSec=10
                        """)
                )
                systemctl("disable", "--now", "munge")
            case "slurmd":
                _logger.debug("overriding default slurmd service configuration")
                self._set_ulimit()

                nofile_override = Path("/etc/systemd/system/slurmd.service.d/10-charmed-hpc.conf")
                nofile_override.parent.mkdir(exist_ok=True, parents=True)
                nofile_override.write_text(
                    textwrap.dedent("""
                        [Unit]
                        StartLimitIntervalSec=90
                        StartLimitBurst=10

                        [Service]
                        LimitMEMLOCK=infinity
                        LimitNOFILE=1048576
                        Restart=on-failure
                        RestartSec=10
                        """)
                )

                systemctl("disable", "--now", "munge")
            case "slurmrestd":
                # TODO: https://github.com/canonical/charmed-hpc-libs/issues/39 -
                #   Make `slurmrestd` package preinst hook create the system user and group
                #   so that we do not need to do it manually here.
                _logger.debug("creating slurmrestd user and group")
                result = call("groupadd", "--gid", "64031", "slurmrestd", check=False)
                if result.returncode == 9:
                    _logger.debug("group 'slurmrestd' already exists")
                elif result.returncode != 0:
                    raise SlurmOpsError(
                        f"failed to create group 'slurmrestd'. stderr: {result.stderr}"
                    )

                result = call(
                    "adduser",
                    "--system",
                    "--group",
                    "--uid",
                    "64031",
                    "--no-create-home",
                    "--home",
                    "/nonexistent",
                    "slurmrestd",
                    check=False,
                )
                if result.returncode == 9:
                    _logger.debug("user 'slurmrestd' already exists")
                elif result.returncode != 0:
                    raise SlurmOpsError(
                        f"failed to create user 'slurmrestd'. stderr: {result.stderr}"
                    )

                # slurmrestd's preinst script does not create environment file.
                _logger.debug("creating slurmrestd environment file")
                Path("/etc/default/slurmrestd").touch(mode=0o644)

                _logger.debug("overriding default slurmrestd service configuration")
                config_override = Path("/usr/lib/systemd/system/slurmrestd.service")
                config_override.write_text(
                    textwrap.dedent("""
                        [Unit]
                        Description=Slurm REST daemon
                        After=network.target slurmctld.service
                        ConditionPathExists=/etc/slurm/slurm.conf
                        Documentation=man:slurmrestd(8)

                        [Service]
                        Type=simple
                        EnvironmentFile=-/etc/default/slurmrestd
                        Environment="SLURM_JWT=daemon"
                        ExecStart=/usr/sbin/slurmrestd $SLURMRESTD_OPTIONS -vv 0.0.0.0:6820
                        ExecReload=/bin/kill -HUP $MAINPID
                        User=slurmrestd
                        Group=slurmrestd

                        # Restart service if failed
                        Restart=on-failure
                        RestartSec=30s

                        [Install]
                        WantedBy=multi-user.target
                        """)
                )
            case _:
                _logger.debug("'%s' does not require any overrides", self._service)

        systemctl("daemon-reload")

    @contextmanager
    def _edit_options(self) -> Iterator[dict[str, Any]]:
        """Edit `<SERVICE>_OPTIONS` in the service environment file."""
        options = self._load_options()
        yield options
        self._save_options(options)

    def _load_options(self) -> dict[str, Any]:
        """Load `<SERVICE>_OPTIONS` from the service environment file."""
        return parse_options(self._env_manager.get(f"{self._service.upper()}_OPTIONS") or "")

    def _save_options(self, options: Mapping[str, Any]) -> None:
        """Save `<SERVICE>_OPTIONS` to the service environment file."""
        self._env_manager.set(
            {f"{self._service.upper()}_OPTIONS": marshal_options(options)}, quote=False
        )


def _log_security_event(level: str, event_type: str, event_data: str, description: str) -> None:
    """Log an OWASP security event.

    Args:
        level: OWASP log level of the security event (e.g. `"INFO"`, `"WARN"`).
        event_type: The OWASP event type.
        event_data: Name of the event data field in OWASP format.
        description: Human-readable description of the event.

    Note:
        The `level` argument is the OWASP severity level, not the Python log level.
        All security events are emitted at `DEBUG` level in the charm logs.

    See Also:
        https://cheatsheetseries.owasp.org/cheatsheets/Logging_Vocabulary_Cheat_Sheet.html
    """
    # Implementation of this function is inspired by the function with the same name in `ops`:
    # https://github.com/canonical/operator/blob/9affc1e/ops/log.py#L154
    log_message = {
        "datetime": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "level": level,
        "type": "security",
        "appid": "slurm-charms",
        "event": f"{event_type}:{event_data}",
        "description": description,
    }
    _logger.debug(json.dumps(log_message))
