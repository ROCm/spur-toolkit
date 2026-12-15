"""Next-start native-auth readiness: config, service environment and JWKS checks.

Mirrors ROCm/spur `native_jwks.rs` + `auth.rs` + `spurctld/native_keys.rs` so a
key set that would abort daemon startup is rejected before any restart. Results
carry only non-secret fingerprints; key material is never returned or logged.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import time

AUTH_DIR = "/etc/spur"
MAX_FILE_BYTES = 1048576
MAX_KEYS = 64
HMAC_MIN_LEN = 32

# name -> (environment override, kind). spurauthd reads auth.jwks via --jwks.
ROLE_KEYS = {
    "controller": {
        "auth.jwks": ("SPUR_AUTH_JWKS", "hmac"),
        "controller-signing.jwks": ("SPUR_CONTROLLER_SIGNING_JWKS", "signing"),
        "cred-signing.jwks": ("SPUR_CRED_SIGNING_JWKS", "signing"),
        "node-signing.jwks": ("SPUR_NODE_SIGNING_JWKS", "signing"),
    },
    "agent": {
        "auth.jwks": ("SPUR_AUTH_JWKS", "hmac"),
        "controller-verification.jwks": (
            "SPUR_CONTROLLER_VERIFICATION_JWKS",
            "verify",
        ),
        "cred-verification.jwks": ("SPUR_CRED_VERIFICATION_JWKS", "verify"),
    },
}
UNITS = {"controller": "spurctld.service", "agent": "spurd.service"}


class KeyError_(ValueError):
    """A key set the daemon would refuse at startup."""


# --- Ed25519 public-key derivation (RFC 8032 5.1.5), for the signing d<->x check.
_P = 2**255 - 19
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _recover_x(y):
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = x * _I % _P
    return _P - x if x & 1 else x


_BY = 4 * pow(5, _P - 2, _P) % _P
_BX = _recover_x(_BY)
_B = (_BX, _BY, 1, _BX * _BY % _P)


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    aa = (y1 - x1) * (y2 - x2) % _P
    bb = (y1 + x1) * (y2 + x2) % _P
    cc = t1 * 2 * _D * t2 % _P
    dd = z1 * 2 * z2 % _P
    e, f, g, h = bb - aa, dd - cc, dd + cc, bb + aa
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def ed25519_public(seed):
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar = (scalar & ((1 << 254) - 8)) | (1 << 254)
    point, base = (0, 1, 1, 0), _B
    while scalar:
        if scalar & 1:
            point = _add(point, base)
        base = _add(base, base)
        scalar >>= 1
    zinv = pow(point[2], _P - 2, _P)
    x, y = point[0] * zinv % _P, point[1] * zinv % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _b64url(value):
    if not isinstance(value, str):
        raise ValueError
    padded = value + "=" * (-len(value) % 4)
    if not re.fullmatch(r"[A-Za-z0-9_-]*={0,2}", padded):
        raise ValueError
    return base64.urlsafe_b64decode(padded)


def fingerprint(kind, material):
    tag = b"spur-hmac\0" if kind == "hmac" else b"spur-ed25519\0"
    return hashlib.sha256(tag + material).hexdigest()[:16]


def parse_jwks(data, kind, now=None):
    """Return {"default": kid, "keys": {kid: fingerprint}} or raise KeyError_."""
    now = int(time.time()) if now is None else now
    try:
        document = json.loads(data)
    except (ValueError, UnicodeDecodeError) as error:
        raise KeyError_("JWKS JSON is invalid: %s" % error)
    raw = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(raw, list):
        raise KeyError_("JWKS JSON is invalid: missing keys array")
    if not raw:
        raise KeyError_("JWKS has no keys")
    if len(raw) > MAX_KEYS:
        raise KeyError_("JWKS has too many keys")
    keys, defaults = {}, []
    for entry in raw:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(f), str) for f in ("alg", "kty", "kid")
        ):
            raise KeyError_("JWKS JSON is invalid: key needs string alg/kty/kid")
        kid = entry["kid"]
        if not kid:
            raise KeyError_("kid is empty")
        if kid in keys:
            raise KeyError_("duplicate kid %s" % kid)
        for field in ("not_before", "exp"):
            value = entry.get(field)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise KeyError_("JWKS JSON is invalid: %s on kid %s" % (field, kid))
        use = entry.get("use")
        if use is not None and not isinstance(use, str):
            raise KeyError_("JWKS JSON is invalid: use on kid %s" % kid)
        use = (use or "").strip()
        if use not in ("", "default"):
            raise KeyError_("unknown use value on kid %s" % kid)
        keys[kid] = _material(entry, kind)
        if use == "default":
            defaults.append(entry)
    if not defaults:
        raise KeyError_("JWKS has no default key")
    if len(defaults) > 1:
        raise KeyError_("JWKS has more than one default key")
    entry = defaults[0]
    nbf, exp = entry.get("not_before"), entry.get("exp")
    if (nbf is not None and now < nbf) or (exp is not None and now >= exp):
        raise KeyError_("default key %s is not usable at this time" % entry["kid"])
    return {"default": entry["kid"], "keys": keys}


def _material(entry, kind):
    kid = entry["kid"]
    if kind == "hmac":
        if entry["alg"] != "HS256":
            raise KeyError_("unknown algorithm %s on kid %s" % (entry["alg"], kid))
        if entry["kty"] != "oct":
            raise KeyError_("unsupported kty on kid %s" % kid)
        try:
            secret = _b64url(entry.get("k"))
        except (ValueError, TypeError):
            raise KeyError_("malformed key material on kid %s" % kid)
        if len(secret) < HMAC_MIN_LEN:
            raise KeyError_(
                "HMAC key material must be at least 32 bytes (kid %s)" % kid
            )
        return fingerprint("hmac", secret)
    if entry["alg"] != "EdDSA":
        raise KeyError_("unknown algorithm %s on kid %s" % (entry["alg"], kid))
    if entry["kty"] != "OKP":
        raise KeyError_("unsupported kty on kid %s" % kid)
    if entry.get("crv") != "Ed25519":
        raise KeyError_("unsupported curve on kid %s" % kid)

    def fixed(name):
        try:
            value = _b64url(entry.get(name))
        except (ValueError, TypeError):
            raise KeyError_("malformed key material on kid %s" % kid)
        if len(value) != 32:
            raise KeyError_("malformed key material on kid %s" % kid)
        return value

    if kind == "verify":
        if entry.get("d"):
            raise KeyError_("unexpected private key in verification set (kid %s)" % kid)
        return fingerprint("ed25519", fixed("x"))
    if not entry.get("d"):
        raise KeyError_("missing private key in signing set (kid %s)" % kid)
    public = ed25519_public(fixed("d"))
    if entry.get("x") is not None and fixed("x") != public:
        raise KeyError_("public key does not match private key (kid %s)" % kid)
    return fingerprint("ed25519", public)


def read_key_set(path, kind, now=None):
    """Load a key file the way the daemon does (follows symlinks, 1 MiB cap)."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        raise KeyError_("key set file not found")
    except OSError as error:
        raise KeyError_("failed to read key set: %s" % error.strerror)
    if not stat.S_ISREG(info.st_mode):
        raise KeyError_("not a regular file")
    if info.st_size > MAX_FILE_BYTES:
        raise KeyError_("key set file is too large")
    try:
        with open(path, "rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except OSError as error:
        raise KeyError_("failed to read key set: %s" % error.strerror)
    return parse_jwks(data, kind, now)


# --- spur.conf: only top-level cluster_name and the [auth] table matter here.
def _toml_value(text):
    text = text.strip()
    if text[:1] in "\"'":
        quote = text[0]
        end = text.find(quote, 1)
        return text[1:end] if end > 0 else text[1:]
    return text.split("#", 1)[0].strip()


def parse_config(text):
    """Return {"exists", "cluster_name", "plugin", "mode", "jwt_key"} with spur defaults."""
    result = {
        "exists": True,
        "cluster_name": "",
        "plugin": "jwt",
        "mode": "permissive",
        "jwt_key": False,
        "auth_section": False,
        "plugin_set": False,
    }
    table = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        header = re.match(r"^\[\s*([^\]]+?)\s*\]", line)
        if header:
            table = header.group(1)
            result["auth_section"] |= table == "auth"
            continue
        if "=" not in line:
            continue
        name, value = (part.strip() for part in line.split("=", 1))
        if table == "" and name == "cluster_name":
            result["cluster_name"] = _toml_value(value)
        elif table == "auth" and name in ("plugin", "mode"):
            result[name] = _toml_value(value)
            result["plugin_set"] |= name == "plugin"
        elif table == "auth" and name in ("jwt_key", "jwt_key_file"):
            result["jwt_key"] = bool(_toml_value(value))
    return result


def read_config(path):
    try:
        return parse_config(Path(path).read_text())
    except FileNotFoundError:
        return dict(parse_config(""), exists=False)


def unit_environment(text):
    """Environment= assignments of a systemd unit (last assignment wins)."""
    environment = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("Environment="):
            continue
        try:
            words = shlex.split(line[len("Environment=") :])
        except ValueError:
            continue
        for word in words:
            if "=" in word:
                name, value = word.split("=", 1)
                environment[name] = value
    return environment


def unit_exec_args(text):
    for line in text.splitlines():
        if line.strip().startswith("ExecStart="):
            try:
                words = shlex.split(line.strip()[len("ExecStart=") :])
            except ValueError:
                return {}
            args = {}
            for index, word in enumerate(words[:-1]):
                if word.startswith("--"):
                    args[word[2:]] = words[index + 1]
            return args
    return {}


def read_text(path):
    try:
        return Path(path).read_text()
    except OSError:
        return None


def key_paths(roles, environment):
    """Resolved key path per file for the union of this host's daemon roles."""
    paths = {}
    for role in roles:
        for name, (variable, kind) in ROLE_KEYS[role].items():
            value = (environment.get(role) or {}).get(variable, "").strip()
            paths[(role, name)] = (value or os.path.join(AUTH_DIR, name), kind)
    return paths


def key_dir_environment(key_dir):
    return {
        role: {variable: os.path.join(key_dir, name) for name, (variable, _) in keys.items()}
        for role, keys in ROLE_KEYS.items()
    }


def config_problems(config):
    """Startup validation spur applies to the [auth] table (config.rs)."""
    problems = []
    # spur's [auth] table has no default for plugin.
    if config.get("auth_section") and not config.get("plugin_set"):
        problems.append("[auth] table has no plugin key")
    if config["plugin"] not in ("jwt", "none", "spur"):
        problems.append('unsupported [auth] plugin "%s"' % config["plugin"])
    if config["mode"] not in ("disabled", "permissive", "required"):
        problems.append('unsupported [auth] mode "%s"' % config["mode"])
    if config["plugin"] == "none" and config["mode"] == "required":
        problems.append('plugin = "none" with mode = "required" is invalid')
    if (
        config["mode"] == "required"
        and config["plugin"] != "spur"
        and not config["jwt_key"]
    ):
        problems.append('mode = "required" without a jwt_key/jwt_key_file')
    return problems


SOURCE_KINDS = {
    "auth.jwks": "hmac",
    "controller-signing.jwks": "signing",
    "controller-verification.jwks": "verify",
    "cred-signing.jwks": "signing",
    "cred-verification.jwks": "verify",
    "node-signing.jwks": "signing",
    "node-verification.jwks": "verify",
}
PAIRS = (("controller", "controller-signing.jwks", "controller-verification.jwks"),
         ("cred", "cred-signing.jwks", "cred-verification.jwks"))


def read_source(directory, now=None):
    """Validate the control-node key source; never returns key material."""
    result = {"present": [], "missing": [], "sets": {}, "problems": []}
    for name, kind in sorted(SOURCE_KINDS.items()):
        path = os.path.join(directory, name)
        if not os.path.lexists(path):
            result["missing"].append(name)
            continue
        result["present"].append(name)
        try:
            result["sets"][name] = read_key_set(path, kind, now)
        except KeyError_ as error:
            result["problems"].append("%s: %s" % (path, error))
    for _, signing, verify in PAIRS + (("node", "node-signing.jwks", "node-verification.jwks"),):
        sign_set, verify_set = result["sets"].get(signing), result["sets"].get(verify)
        if sign_set and verify_set and not _trusts(verify_set, sign_set):
            result["problems"].append(
                "%s: default key of %s is not in %s" % (directory, signing, verify)
            )
    return result


def _trusts(verifier, signer):
    kid = signer["default"]
    return verifier["keys"].get(kid) == signer["keys"][kid]


def evaluate_fleet(
    hosts,
    operation,
    phase,
    auth_enabled,
    cluster,
    ha,
    allow_disable=False,
    new_trust_root=False,
    source=None,
    joining=(),
    generator=None,
):
    """Fleet-wide next-start verdict.

    hosts: {name: {"roles": [...], "state": spur_auth_state result or
    {"unreachable"/"failed"...}, "tolerated": bool}}. Returns
    {"problems", "warnings", "transition", "rotating", "native", "generate", "established"}.
    """
    problems, warnings = [], []
    states = {}
    for name, host in sorted(hosts.items()):
        state = host.get("state") or {}
        if state.get("unreachable") or state.get("failed") or "next" not in state:
            if host.get("tolerated") and state.get("unreachable"):
                warnings.append("%s: unreachable, skipped by spur_ignore_unreachable_agents" % name)
                continue
            problems.append(
                "%s: auth state unavailable (%s)"
                % (name, state.get("msg") or ("unreachable" if state.get("unreachable") else "not collected"))
            )
            continue
        states[name] = state

    daemons = {n: s for n, s in states.items() if set(s["roles"]) & {"controller", "agent"}}
    controllers = {n: s for n, s in daemons.items() if "controller" in s["roles"]}

    for name, state in sorted(daemons.items()):
        for problem in state.get("config_problems", []):
            problems.append("%s: next-start spur.conf: %s" % (name, problem))

    for field in ("plugin", "cluster_name"):
        values = {}
        for name, state in daemons.items():
            values.setdefault(state["next"][field], []).append(name)
        if len(values) > 1:
            problems.append(
                "next-start [auth]/%s differs across the fleet: %s"
                % (field, "; ".join("%s=%r" % (v, sorted(h)) for v, h in sorted(values.items())))
            )

    if allow_disable and auth_enabled:
        problems.append("spur_auth_disable=true and spur_auth_enabled=true contradict each other; pass one")
    elif allow_disable and operation != "deploy":
        problems.append("spur_auth_disable=true is only supported by deploy.yml")
    for name, state in sorted(daemons.items()):
        live, following = state["live"], state["next"]
        if auth_enabled and following["plugin"] != "spur":
            hint = (
                "enable native auth on the running cluster with deploy.yml first"
                if operation == "add_nodes"
                else "re-run with -e spur_overwrite_conf=true to render the native [auth] block"
            )
            problems.append(
                '%s: spur_auth_enabled=true but the preserved spur.conf is plugin="%s"; %s'
                % (name, following["plugin"], hint)
            )
        if allow_disable and not auth_enabled and following["plugin"] == "spur":
            problems.append(
                '%s: spur_auth_disable=true but the next-start spur.conf is still plugin="spur"; '
                "re-run with -e spur_overwrite_conf=true to render it without the native [auth] block"
                % name
            )
        if live["exists"] and live["plugin"] == "spur" and following["plugin"] != "spur" and not allow_disable:
            problems.append(
                '%s: this run would drop the native [auth] block (plugin "spur" -> "%s"). '
                "Pass -e spur_auth_enabled=true to keep native auth, or -e spur_auth_disable=true "
                "to disable it intentionally" % (name, following["plugin"])
            )

    transition = sorted(
        name
        for name, state in controllers.items()
        if state["live"]["exists"]
        and (state["live"]["plugin"], state["live"]["mode"]) != (state["next"]["plugin"], state["next"]["mode"])
    )
    live_modes = {
        (s["live"]["plugin"], s["live"]["mode"]) for s in controllers.values() if s["live"]["exists"]
    }
    if operation == "rolling" and ha and (transition or len(live_modes) > 1):
        problems.append(
            "rolling_upgrade.yml cannot change [auth] plugin/mode on an HA cluster one controller at a "
            "time (live: %s; changing: %s). Use deploy.yml in a maintenance window"
            % (
                "; ".join(
                    "%s=%s/%s" % (n, s["live"]["plugin"], s["live"]["mode"])
                    for n, s in sorted(controllers.items())
                ),
                ", ".join(transition) or "none",
            )
        )
    if operation == "add_nodes":
        for name, state in sorted(controllers.items()):
            live, following = state["live"], state["next"]
            if live["exists"] and (live["plugin"], live["mode"]) != (following["plugin"], following["mode"]):
                problems.append(
                    "%s: next-start [auth] is %s/%s but the running controller uses %s/%s; add_nodes.yml "
                    "does not restart controllers, so converge them with deploy.yml first"
                    % (name, following["plugin"], following["mode"], live["plugin"], live["mode"])
                )
        established = {
            s["live"]["plugin"] if s["live"]["exists"] else s["next"]["plugin"]
            for s in controllers.values()
        }
        for name in joining:
            state = daemons.get(name)
            if state and established and state["next"]["plugin"] not in established:
                problems.append(
                    '%s: joining with plugin="%s" but the controllers run %s; pass -e spur_auth_enabled=%s'
                    % (name, state["next"]["plugin"], sorted(established), str("spur" in established).lower())
                )

    native = any(s["native"] for s in daemons.values())
    established = any(
        s["live"]["exists"] and s["live"]["plugin"] == "spur" for s in daemons.values()
    ) or any(
        k["ok"] for s in states.values() for k in s.get("keys", {}).values()
    )
    generate = rotating = False
    copy = auth_enabled and phase == "preflight"
    if copy:
        if source is None:
            problems.append("control-node key source was not inspected")
        elif not source["present"]:
            if established and not new_trust_root:
                problems.append(
                    "the control-node key source is empty but this cluster already has a native "
                    "trust root (live plugin=\"spur\" or valid on-host keys). Restore "
                    "spur_auth_keys_dir from backup, or pass -e spur_auth_new_trust_root=true "
                    "to replace it deliberately"
                )
            generate = True
            rotating = established
        elif source["missing"]:
            problems.append(
                "the control-node key source is incomplete (missing %s); restore it or empty it"
                % ", ".join(source["missing"])
            )
        else:
            problems.extend("control-node key source " + p for p in source["problems"])
            if not source["problems"]:
                for name, state in sorted(states.items()):
                    for key in state.get("keys", {}).values():
                        incoming = source["sets"].get(key["name"])
                        if key["ok"] and incoming and incoming["keys"].get(key["default"]) != key["keys"][key["default"]]:
                            rotating = True
                            if not new_trust_root:
                                problems.append(
                                    "%s: %s (%s) uses a trust root the control-node source does not contain; "
                                    "copying would replace it. Pass -e spur_auth_new_trust_root=true to rotate deliberately"
                                    % (name, key["path"], key["role"])
                                )
        if rotating and new_trust_root and operation != "deploy":
            problems.append(
                "spur_auth_new_trust_root=true replaces keys the daemons load only at startup, so "
                "restarted and not-yet-restarted hosts would disagree for the whole %s run. "
                "Rotate the trust root with deploy.yml in a maintenance window"
                % ("rolling_upgrade.yml" if operation == "rolling" else "add_nodes.yml")
            )
        if generate and operation != "deploy" and generator:
            tool = (states.get(generator) or {}).get("auth_keys_cli")
            if tool is False:
                problems.append(
                    "%s: the installed spur CLI has no auth-keys command, and this run generates keys "
                    "before installing the new build. Pre-populate spur_auth_keys_dir with keys "
                    "generated by the new release, or enable native auth with deploy.yml" % generator
                )

    if not copy:
        for name, state in sorted(states.items()):
            for key in state.get("keys", {}).values():
                if not key["ok"]:
                    problems.append(
                        "%s: %s %s: %s" % (name, key["role"], key["path"], key["reason"])
                    )
            mint = state.get("mint", {})
            if (
                state.get("mint_needed")
                and (not auth_enabled or operation == "health")
                and not mint.get("ready")
            ):
                problems.append(
                    "%s: native auth needs the spurauthd mint but %s is not ready%s"
                    % (name, mint.get("socket"), "" if mint.get("unit") else " (no spurauthd.service)")
                )
            if (
                state.get("native")
                and not auth_enabled
                and mint.get("cluster")
                and mint["cluster"] != state["next"]["cluster_name"]
            ):
                problems.append(
                    "%s: spurauthd mints for cluster %r but spur.conf is cluster %r"
                    % (name, mint["cluster"], state["next"]["cluster_name"])
                )
        problems.extend(_trust_problems(states))
    if auth_enabled:
        for name, state in sorted(daemons.items()):
            if state["next"]["cluster_name"] != cluster:
                problems.append(
                    "%s: spurauthd will mint for cluster %r but spur.conf is cluster %r"
                    % (name, cluster, state["next"]["cluster_name"])
                )
    return {
        "problems": problems,
        "warnings": warnings,
        "transition": transition,
        "rotating": rotating,
        "native": native,
        "generate": generate,
        "established": established,
    }


def _trust_problems(states):
    """Every verifier must trust every signer's current default key."""
    problems = []
    loaded = [
        (name, key)
        for name, state in sorted(states.items())
        for key in state.get("keys", {}).values()
        if key["ok"]
    ]
    for signer_name, signer in loaded:
        if signer["name"] == "auth.jwks":
            targets = [(n, k) for n, k in loaded if k["name"] == "auth.jwks"]
        else:
            family = signer["name"].split("-", 1)[0]
            if signer["kind"] != "signing" or family == "node":
                continue
            targets = [
                (n, k)
                for n, k in loaded
                if k["name"] in (family + "-verification.jwks", family + "-signing.jwks")
                and (n, k) != (signer_name, signer)
            ]
        for target_name, target in targets:
            if not _trusts(target, signer):
                problems.append(
                    "%s: %s %s does not trust the current %s key of %s (%s)"
                    % (
                        target_name,
                        target["role"],
                        target["path"],
                        signer["name"],
                        signer_name,
                        signer["path"],
                    )
                )
    return problems
