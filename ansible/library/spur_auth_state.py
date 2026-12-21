#!/usr/bin/python
"""Report this host's next-start auth state without changing anything.

The next start is what the toolkit is about to produce: the preserved or
re-rendered spur.conf, the service environment the units will carry, and the
key files at the paths that environment resolves to. Keys are read as root,
which is the daemons' service user.
"""

import os
from pathlib import Path
import socket
import stat
import subprocess

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(
        argument_spec={
            "roles": {"type": "list", "elements": "str", "required": True},
            "home": {"type": "path", "required": True},
            "cluster": {"type": "str", "required": True},
            "auth_enabled": {"type": "bool", "default": False},
            "auth_mode": {"type": "str", "default": "permissive"},
            "key_dir": {"type": "path", "default": "/etc/spur"},
            "overwrite_conf": {"type": "bool", "default": False},
            "unit_dir": {"type": "path", "default": "/etc/systemd/system"},
            "run_dir": {"type": "path", "default": "/run/spur"},
            "install_dir": {"type": "path"},
        },
        supports_check_mode=True,
    )
    from ansible.module_utils import spur_auth as auth

    params = module.params
    daemon_roles = [r for r in params["roles"] if r in auth.ROLE_KEYS]
    login = "login" in params["roles"]
    live = auth.read_config(os.path.join(params["home"], "etc/spur.conf"))
    rendered = {
        "exists": True,
        "cluster_name": params["cluster"],
        "plugin": "spur" if params["auth_enabled"] else "jwt",
        "mode": params["auth_mode"] if params["auth_enabled"] else "permissive",
        "jwt_key": False,
        "auth_section": params["auth_enabled"],
        "plugin_set": True,
    }
    if not daemon_roles:
        following = dict(rendered, exists=False)
    elif params["overwrite_conf"] or not live["exists"]:
        following = rendered
    else:
        following = {k: live[k] for k in rendered}
    native = bool(daemon_roles) and following["plugin"] == "spur"

    units = {
        role: auth.read_text(os.path.join(params["unit_dir"], auth.UNITS[role]))
        for role in daemon_roles
    }
    authd_unit = auth.read_text(os.path.join(params["unit_dir"], "spurauthd.service"))
    authd_args = auth.unit_exec_args(authd_unit or "")
    intended = auth.key_dir_environment(params["key_dir"])
    service_env = {}
    for role in daemon_roles:
        if not native:
            service_env[role] = {}
        elif params["auth_enabled"]:
            service_env[role] = intended[role]
        else:
            existing = auth.unit_environment(units[role] or "")
            service_env[role] = {
                variable: existing[variable]
                for variable, _ in auth.ROLE_KEYS[role].values()
                if existing.get(variable)
            }

    keys = {}
    checks = dict(auth.key_paths(daemon_roles, service_env)) if native else {}
    mint_needed = native or (login and params["auth_enabled"])
    if mint_needed:
        jwks = (
            os.path.join(params["key_dir"], "auth.jwks")
            if params["auth_enabled"]
            else authd_args.get("jwks", os.path.join(auth.AUTH_DIR, "auth.jwks"))
        )
        checks[("spurauthd", "auth.jwks")] = (jwks, "hmac")
    for (role, name), (path, kind) in sorted(checks.items()):
        entry = {"role": role, "name": name, "path": path, "kind": kind}
        try:
            entry.update(auth.read_key_set(path, kind), ok=True)
        except auth.KeyError_ as error:
            entry.update(ok=False, reason=str(error))
        keys[role + "/" + name] = entry

    mint_cluster = (
        params["cluster"] if params["auth_enabled"] else authd_args.get("cluster", "")
    )
    socket_path = Path(params["run_dir"], mint_cluster or params["cluster"], "auth.sock")
    # A stopped spurauthd leaves its socket file behind; only an accepted
    # connection proves the mint is serving.
    try:
        socket_ready = stat.S_ISSOCK(socket_path.stat().st_mode)
        if socket_ready:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(3)
                probe.connect(str(socket_path))
    except OSError:
        socket_ready = False
    auth_keys_cli = None
    if params["auth_enabled"] and "controller" in daemon_roles and params["install_dir"]:
        try:
            auth_keys_cli = subprocess.run(
                [os.path.join(params["install_dir"], "spur"), "auth-keys", "--help"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            auth_keys_cli = False
    module.exit_json(
        changed=False,
        roles=params["roles"],
        live={k: live[k] for k in ("exists", "cluster_name", "plugin", "mode")},
        next={k: following[k] for k in ("cluster_name", "plugin", "mode")},
        config_problems=auth.config_problems(following) if daemon_roles else [],
        native=native,
        mint_needed=mint_needed,
        auth_keys_cli=auth_keys_cli,
        service_env=service_env,
        keys=keys,
        mint={
            "unit": authd_unit is not None,
            "cluster": mint_cluster,
            "socket": str(socket_path),
            "ready": socket_ready,
        },
    )


if __name__ == "__main__":
    main()
