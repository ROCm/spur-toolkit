"""next-start native-auth validation for both spur_auth_enabled values."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
ANSIBLE = ROOT / "ansible"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ANSIBLE / "module_utils" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


auth = load("spur_auth")


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def hmac_set(material=b"s" * 32, kid="auth-1", **extra):
    key = dict(alg="HS256", kty="oct", kid=kid, use="default", k=b64(material), **extra)
    return json.dumps({"keys": [key]})


def ed_sets(seed, kid):
    public = auth.ed25519_public(seed)
    base = dict(alg="EdDSA", kty="OKP", crv="Ed25519", kid=kid, use="default", x=b64(public))
    return json.dumps({"keys": [dict(base, d=b64(seed))]}), json.dumps({"keys": [base]})


def write_keys(directory, root=b"a"):
    """All seven files of one trust root, like `spur auth-keys`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "auth.jwks").write_text(hmac_set(root * 32))
    for index, family in enumerate(("controller", "cred", "node")):
        signing, verify = ed_sets(bytes([index]) + root * 31, family[:4] + "-1")
        (directory / (family + "-signing.jwks")).write_text(signing)
        (directory / (family + "-verification.jwks")).write_text(verify)
    for path in directory.iterdir():
        path.chmod(0o600)
    return directory


class JwksValidation(unittest.TestCase):
    def test_ed25519_derivation_matches_rfc8032_vectors(self):
        for seed, public in (
            ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
             "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"),
            ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
             "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"),
        ):
            self.assertEqual(auth.ed25519_public(bytes.fromhex(seed)).hex(), public)

    def test_valid_sets_fingerprint_without_exposing_material(self):
        result = auth.parse_jwks(hmac_set(), "hmac")
        self.assertEqual(result["default"], "auth-1")
        self.assertNotIn(b64(b"s" * 32), json.dumps(result))
        signing, verify = ed_sets(b"\x01" * 32, "ctrl-1")
        self.assertEqual(
            auth.parse_jwks(signing, "signing")["keys"],
            auth.parse_jwks(verify, "verify")["keys"],
        )

    def test_rejects_every_startup_failure_the_daemon_rejects(self):
        signing, verify = ed_sets(b"\x02" * 32, "k")
        sign_key = json.loads(signing)["keys"][0]
        verify_key = json.loads(verify)["keys"][0]
        other = auth.ed25519_public(b"\x03" * 32)
        cases = {
            "invalid": ("{", "hmac"),
            "no keys": ('{"keys": []}', "hmac"),
            "at least 32 bytes": (hmac_set(b"short"), "hmac"),
            "no default": (json.dumps({"keys": [dict(json.loads(hmac_set())["keys"][0], use=None)]}), "hmac"),
            "more than one default": (
                json.dumps({"keys": [json.loads(hmac_set(kid="a"))["keys"][0], json.loads(hmac_set(kid="b"))["keys"][0]]}),
                "hmac",
            ),
            "duplicate kid": (json.dumps({"keys": [sign_key, sign_key]}), "signing"),
            "not usable at this time": (hmac_set(exp=1), "hmac"),
            "unknown algorithm": (hmac_set().replace("HS256", "HS512"), "hmac"),
            "private key in verification": (json.dumps({"keys": [sign_key]}), "verify"),
            "missing private key": (json.dumps({"keys": [verify_key]}), "signing"),
            "does not match": (json.dumps({"keys": [dict(sign_key, x=b64(other))]}), "signing"),
            "malformed key material": (json.dumps({"keys": [dict(sign_key, x="")]}), "signing"),
            "unsupported curve": (json.dumps({"keys": [dict(verify_key, crv="X25519")]}), "verify"),
            "unknown use": (hmac_set().replace('"default"', '"sig"'), "hmac"),
        }
        for reason, (data, kind) in cases.items():
            with self.subTest(reason=reason), self.assertRaisesRegex(auth.KeyError_, reason):
                auth.parse_jwks(data, kind)

    def test_reads_files_like_the_daemon(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(auth.KeyError_, "not found"):
                auth.read_key_set(root / "missing.jwks", "hmac")
            with self.assertRaisesRegex(auth.KeyError_, "regular file"):
                auth.read_key_set(root, "hmac")
            big = root / "big.jwks"
            big.write_bytes(b" " * (auth.MAX_FILE_BYTES + 1))
            with self.assertRaisesRegex(auth.KeyError_, "too large"):
                auth.read_key_set(big, "hmac")
            target = root / "auth.jwks"
            target.write_text(hmac_set())
            (root / "link.jwks").symlink_to(target)
            self.assertEqual(auth.read_key_set(root / "link.jwks", "hmac")["default"], "auth-1")
            if os.geteuid():
                target.chmod(0)
                with self.assertRaisesRegex(auth.KeyError_, "failed to read"):
                    auth.read_key_set(target, "hmac")

    def test_config_and_unit_parsing(self):
        config = auth.parse_config(
            'cluster_name = "c1"\n[controller]\nplugin = "x"\n[auth]\nplugin = "spur" # native\nmode = \'required\'\n'
        )
        self.assertEqual((config["cluster_name"], config["plugin"], config["mode"]), ("c1", "spur", "required"))
        self.assertEqual(auth.parse_config("")["plugin"], "jwt")
        self.assertEqual(auth.config_problems(config), [])
        no_plugin = auth.parse_config('cluster_name = "c1"\n[auth]\nmode = "permissive"\n')
        self.assertIn("[auth] table has no plugin key", auth.config_problems(no_plugin))
        self.assertIn("invalid", " ".join(auth.config_problems(dict(config, plugin="none"))))
        env = auth.unit_environment('Environment=HOME=/h\nEnvironment="SPUR_AUTH_JWKS=/k dir/auth.jwks" A=1\n')
        self.assertEqual(env["SPUR_AUTH_JWKS"], "/k dir/auth.jwks")
        self.assertEqual(
            auth.unit_exec_args("ExecStart=/b/spurauthd --cluster c --jwks /k/auth.jwks\n"),
            {"cluster": "c", "jwks": "/k/auth.jwks"},
        )


def state(roles, live=("spur", "permissive"), following=None, keys=None, ready=True, native=None, exists=True, cluster="c"):
    following = following or live
    return {
        "roles": roles,
        "live": {"exists": exists, "cluster_name": cluster, "plugin": live[0], "mode": live[1]},
        "next": {"cluster_name": cluster, "plugin": following[0], "mode": following[1]},
        "config_problems": [],
        "native": following[0] == "spur" if native is None else native,
        "mint_needed": following[0] == "spur",
        "keys": keys or {},
        "mint": {"unit": True, "cluster": cluster, "socket": "/run/spur/c/auth.sock", "ready": ready},
    }


def host_keys(directory, roles):
    environment = auth.key_dir_environment(str(directory))
    keys = {}
    for (role, name), (path, kind) in auth.key_paths(roles, environment).items():
        entry = {"role": role, "name": name, "path": path, "kind": kind}
        try:
            entry.update(auth.read_key_set(path, kind), ok=True)
        except auth.KeyError_ as error:
            entry.update(ok=False, reason=str(error))
        keys[role + "/" + name] = entry
    return keys


class FleetRules(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.good = write_keys(self.root / "good")
        self.other = write_keys(self.root / "other", b"b")

    def fleet(self, hosts, operation="rolling", phase="verify", enabled=False, ha=False, **kw):
        wrapped = {n: {"state": s, "tolerated": kw.pop("tolerate_" + n, False)} for n, s in hosts.items()}
        return auth.evaluate_fleet(wrapped, operation, phase, enabled, "c", ha, **kw)

    def native_fleet(self, agent_dir=None):
        return {
            "ctl-0": state(["controller"], keys=host_keys(self.good, ["controller"])),
            "gpu-1": state(["agent"], keys=host_keys(agent_dir or self.good, ["agent"])),
        }

    def test_positive_native_and_non_native_runs(self):
        self.assertEqual(self.fleet(self.native_fleet())["problems"], [])
        plain = {"ctl-0": state(["controller"], live=("jwt", "permissive")), "gpu-1": state(["agent"], live=("jwt", "permissive"))}
        result = self.fleet(plain)
        self.assertEqual((result["problems"], result["native"]), ([], False))

    def test_disabled_flag_still_validates_preserved_native_keys_and_mint(self):
        broken = self.root / "broken"
        shutil.copytree(self.good, broken)
        (broken / "cred-verification.jwks").write_text("{")
        problems = self.fleet(self.native_fleet(broken))["problems"]
        self.assertTrue(any("gpu-1" in p and "cred-verification.jwks" in p and "invalid" in p for p in problems), problems)
        hosts = self.native_fleet()
        hosts["gpu-1"]["mint"]["ready"] = False
        self.assertTrue(any("spurauthd mint" in p for p in self.fleet(hosts)["problems"]))

    def test_later_host_trust_mismatch_is_reported_before_restart(self):
        problems = self.fleet(self.native_fleet(self.other))["problems"]
        self.assertTrue(any(p.startswith("gpu-1:") and "does not trust" in p for p in problems), problems)

    def test_posture_drop_requires_explicit_disable(self):
        hosts = {"ctl-0": state(["controller"], following=("jwt", "permissive"))}
        self.assertTrue(any("drop the native [auth]" in p for p in self.fleet(hosts, operation="deploy")["problems"]))
        self.assertEqual(self.fleet(hosts, operation="deploy", allow_disable=True)["problems"], [])

    def test_ha_rolling_refuses_transitions_and_mixed_controllers(self):
        mixed = {
            "ctl-0": state(["controller"], keys=host_keys(self.good, ["controller"])),
            "ctl-1": state(["controller"], live=("spur", "required"), keys=host_keys(self.good, ["controller"])),
        }
        self.assertTrue(any("HA cluster" in p for p in self.fleet(mixed, ha=True)["problems"]))
        switch = {
            "ctl-0": state(["controller"], live=("jwt", "permissive"), following=("spur", "permissive"), native=True),
            "ctl-1": state(["controller"], live=("jwt", "permissive"), following=("spur", "permissive"), native=True),
        }
        result = self.fleet(switch, phase="preflight", enabled=True, ha=True,
                            source=auth.read_source(str(self.good)))
        self.assertTrue(any("HA cluster" in p for p in result["problems"]))
        deploy = self.fleet(switch, operation="deploy", phase="preflight", enabled=True, ha=True,
                            source=auth.read_source(str(self.good)))
        self.assertEqual((deploy["problems"], deploy["transition"]), ([], ["ctl-0", "ctl-1"]))

    def test_enabled_flag_on_preserved_non_native_config_is_refused(self):
        hosts = {"ctl-0": state(["controller"], live=("jwt", "permissive"))}
        result = self.fleet(hosts, phase="preflight", enabled=True, source=auth.read_source(str(self.good)))
        self.assertTrue(any("spur_overwrite_conf=true" in p for p in result["problems"]))

    def test_empty_source_on_established_cluster_is_not_a_fresh_install(self):
        empty = self.root / "empty"
        empty.mkdir()
        source = auth.read_source(str(empty))
        result = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=source)
        self.assertTrue(any("already has a native trust root" in p for p in result["problems"]))
        result = self.fleet(self.native_fleet(), operation="deploy", phase="preflight", enabled=True, source=source,
                            new_trust_root=True)
        self.assertEqual((result["problems"], result["generate"], result["rotating"]), ([], True, True))
        fresh = {"ctl-0": state(["controller"], live=("jwt", "permissive"), following=("spur", "permissive"), exists=False)}
        result = self.fleet(fresh, operation="deploy", phase="preflight", enabled=True, source=source)
        self.assertEqual((result["problems"], result["generate"]), ([], True))

    def test_source_that_would_replace_the_trust_root_is_refused(self):
        result = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=auth.read_source(str(self.other)))
        self.assertTrue(any("does not contain" in p for p in result["problems"]))
        broken = self.root / "src-broken"
        shutil.copytree(self.good, broken)
        (broken / "node-verification.jwks").write_text(ed_sets(b"\x09" * 32, "node-1")[1])
        problems = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=auth.read_source(str(broken)))["problems"]
        self.assertTrue(any("node-signing.jwks is not in node-verification.jwks" in p for p in problems), problems)

    def test_missing_remote_keys_are_repaired_by_copy_not_refused_in_preflight(self):
        missing = self.root / "missing"
        missing.mkdir()
        hosts = self.native_fleet(missing)
        result = self.fleet(hosts, phase="preflight", enabled=True, source=auth.read_source(str(self.good)))
        self.assertEqual(result["problems"], [])
        problems = self.fleet(hosts, phase="verify", enabled=True)["problems"]
        self.assertTrue(problems)
        self.assertTrue(all(p.startswith("gpu-1: agent ") and p.endswith("key set file not found") for p in problems), problems)

    def test_unreachable_agents_follow_tolerance_but_controllers_do_not(self):
        hosts = dict(self.native_fleet(), **{"gpu-2": {"unreachable": True, "msg": "down"}})
        self.assertEqual(self.fleet(hosts)["problems"], ["gpu-2: auth state unavailable (down)"])
        result = self.fleet(hosts, **{"tolerate_gpu-2": True})
        self.assertEqual(result["problems"], [])
        self.assertTrue(result["warnings"])
        hosts = {"ctl-0": {"unreachable": True}, "gpu-1": self.native_fleet()["gpu-1"]}
        self.assertTrue(any(p.startswith("ctl-0") for p in self.fleet(hosts)["problems"]))

    def test_shared_defect_is_not_suppressed_by_agent_tolerance(self):
        broken = self.root / "shared"
        shutil.copytree(self.good, broken)
        (broken / "auth.jwks").unlink()
        hosts = {
            "ctl-0": state(["controller"], keys=host_keys(broken, ["controller"])),
            "gpu-1": state(["agent"], keys=host_keys(broken, ["agent"])),
            "gpu-2": {"unreachable": True, "msg": "down"},
        }
        result = self.fleet(hosts, **{"tolerate_gpu-2": True})
        self.assertEqual(result["warnings"], ["gpu-2: unreachable, skipped by spur_ignore_unreachable_agents"])
        expected = {
            "ctl-0: controller %s: key set file not found" % (broken / "auth.jwks"),
            "gpu-1: agent %s: key set file not found" % (broken / "auth.jwks"),
        }
        self.assertEqual(set(result["problems"]), expected)
        incomplete = auth.read_source(str(broken))
        result = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=incomplete,
                            **{"tolerate_gpu-1": True})
        self.assertEqual(result["problems"], ["the control-node key source is incomplete (missing auth.jwks); restore it or empty it"])

    def test_disable_needs_a_non_native_next_start_on_deploy_only(self):
        still_native = {"ctl-0": state(["controller"])}
        problems = self.fleet(still_native, operation="deploy", allow_disable=True)["problems"]
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith('ctl-0: spur_auth_disable=true but the next-start spur.conf is still plugin="spur"'))
        dropping = {"ctl-0": state(["controller"], following=("jwt", "permissive"))}
        self.assertEqual(
            self.fleet(dropping, operation="rolling", allow_disable=True)["problems"],
            ["spur_auth_disable=true is only supported by deploy.yml"],
        )
        problems = self.fleet(self.native_fleet(), operation="deploy", phase="verify", enabled=True, allow_disable=True)["problems"]
        self.assertIn("spur_auth_disable=true and spur_auth_enabled=true contradict each other; pass one", problems)

    def test_trust_root_rotation_is_deploy_only(self):
        source = auth.read_source(str(self.other))
        rolling = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=source, new_trust_root=True)
        self.assertEqual(len(rolling["problems"]), 1)
        self.assertIn("rolling_upgrade.yml", rolling["problems"][0])
        self.assertIn("deploy.yml", rolling["problems"][0])
        deploy = self.fleet(self.native_fleet(), operation="deploy", phase="preflight", enabled=True, source=source,
                            new_trust_root=True)
        self.assertEqual((deploy["problems"], deploy["rotating"]), ([], True))
        same = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=auth.read_source(str(self.good)),
                          new_trust_root=True)
        self.assertEqual((same["problems"], same["rotating"]), ([], False))
        empty = self.root / "empty-rotate"
        empty.mkdir()
        regen = self.fleet(self.native_fleet(), phase="preflight", enabled=True, source=auth.read_source(str(empty)),
                           new_trust_root=True)
        self.assertTrue(any("rolling_upgrade.yml" in p for p in regen["problems"]), regen["problems"])

    def test_generation_before_install_needs_auth_keys_on_the_generator(self):
        empty = self.root / "empty-gen"
        empty.mkdir()
        fresh = {"ctl-0": dict(state(["controller"], live=("jwt", "permissive"), following=("spur", "permissive")),
                               auth_keys_cli=False)}
        source = auth.read_source(str(empty))
        problems = self.fleet(fresh, phase="preflight", enabled=True, source=source, generator="ctl-0")["problems"]
        self.assertTrue(any(p.startswith("ctl-0: the installed spur CLI has no auth-keys command") for p in problems), problems)
        deploy = self.fleet(fresh, operation="deploy", phase="preflight", enabled=True, source=source, generator="ctl-0")
        self.assertEqual((deploy["problems"], deploy["generate"]), ([], True))
        fresh["ctl-0"]["auth_keys_cli"] = True
        self.assertEqual(
            self.fleet(fresh, operation="deploy", phase="preflight", enabled=True, source=source, generator="ctl-0")["problems"], []
        )

    def test_join_refused_while_a_controller_would_switch_without_restart(self):
        hosts = {
            "ctl-0": state(["controller"], live=("jwt", "permissive"), following=("spur", "permissive")),
            "gpu-9": state(["agent"], live=("jwt", "permissive"), following=("spur", "permissive"), exists=False),
        }
        problems = self.fleet(hosts, operation="add_nodes", phase="preflight", joining=["gpu-9"])["problems"]
        self.assertIn(
            "ctl-0: next-start [auth] is spur/permissive but the running controller uses jwt/permissive; "
            "add_nodes.yml does not restart controllers, so converge them with deploy.yml first",
            problems,
        )
        self.assertIn('gpu-9: joining with plugin="spur" but the controllers run [\'jwt\']; pass -e spur_auth_enabled=false', problems)

    def test_join_must_match_controller_plugin(self):
        hosts = {
            "ctl-0": state(["controller"], keys=host_keys(self.good, ["controller"])),
            "gpu-9": state(["agent"], live=("jwt", "permissive"), exists=False),
        }
        problems = self.fleet(hosts, operation="add_nodes", phase="preflight", joining=["gpu-9"])["problems"]
        self.assertTrue(any("gpu-9: joining" in p for p in problems), problems)


@unittest.skipUnless(shutil.which("ansible-playbook"), "requires ansible-core")
class StateModule(unittest.TestCase):
    """The real module, run through ansible-playbook against fixture paths."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "etc").mkdir()
        self.units = self.root / "units"
        self.units.mkdir()

    def collect(self, **args):
        args.setdefault("home", str(self.root))
        args.setdefault("cluster", "c")
        args.setdefault("unit_dir", str(self.units))
        args.setdefault("run_dir", str(self.root / "run"))
        out = self.root / "out.json"
        playbook = self.root / "p.yml"
        playbook.write_text(yaml.safe_dump([{
            "hosts": "localhost", "gather_facts": False,
            "tasks": [
                {"spur_auth_state": args, "register": "r"},
                {"ansible.builtin.copy": {"content": "{{ r | to_json }}", "dest": str(out)}},
            ],
        }]))
        result = subprocess.run(
            ["ansible-playbook", "-i", "localhost,", "-c", "local", str(playbook),
             "-e", "ansible_python_interpreter=" + sys.executable],
            cwd=ANSIBLE, env=dict(os.environ, ANSIBLE_CONFIG=str(ANSIBLE / "ansible.cfg")),
            text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(out.read_text())

    def test_disabled_flag_preserves_custom_key_paths_of_a_native_config(self):
        keys = write_keys(self.root / "custom")
        (self.root / "etc/spur.conf").write_text('cluster_name = "c"\n[auth]\nplugin = "spur"\n')
        (self.units / "spurd.service").write_text(
            "[Service]\n" + "".join(
                "Environment=%s=%s\n" % (v, keys / n) for n, (v, _) in auth.ROLE_KEYS["agent"].items()
            )
        )
        (self.units / "spurauthd.service").write_text(
            "[Service]\nExecStart=/b/spurauthd --cluster c --jwks %s/auth.jwks\n" % keys
        )
        result = self.collect(roles=["agent"], auth_enabled=False)
        self.assertTrue(result["native"])
        self.assertEqual(result["service_env"]["agent"]["SPUR_AUTH_JWKS"], str(keys / "auth.jwks"))
        self.assertTrue(all(k["ok"] for k in result["keys"].values()), result["keys"])
        self.assertNotIn("/etc/spur/", json.dumps(result["keys"]))

    def test_mint_ready_only_when_the_socket_accepts(self):
        import socket

        keys = write_keys(self.root / "k")
        common = dict(roles=["agent"], auth_enabled=True, key_dir=str(keys), overwrite_conf=True)
        path = self.root / "run/c/auth.sock"
        path.parent.mkdir(parents=True)
        self.assertFalse(self.collect(**common)["mint"]["ready"])
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(path))
        server.listen(1)
        self.assertTrue(self.collect(**common)["mint"]["ready"])
        server.close()
        self.assertTrue(path.exists())
        self.assertFalse(self.collect(**common)["mint"]["ready"])

    def test_role_specific_requirements(self):
        keys = write_keys(self.root / "k")
        common = dict(auth_enabled=True, key_dir=str(keys), overwrite_conf=True)
        controller = set(self.collect(roles=["controller"], **common)["keys"])
        self.assertEqual(controller, {
            "controller/auth.jwks", "controller/controller-signing.jwks", "controller/cred-signing.jwks",
            "controller/node-signing.jwks", "spurauthd/auth.jwks",
        })
        dual = set(self.collect(roles=["controller", "agent"], **common)["keys"])
        self.assertTrue({"agent/controller-verification.jwks", "agent/cred-verification.jwks"} < dual)

    def test_reports_whether_the_installed_cli_can_generate_keys(self):
        keys = write_keys(self.root / "k")
        bindir = self.root / "bin"
        bindir.mkdir()
        common = dict(roles=["controller"], auth_enabled=True, key_dir=str(keys), overwrite_conf=True,
                      install_dir=str(bindir))
        self.assertIs(self.collect(**common)["auth_keys_cli"], False)
        cli = bindir / "spur"
        cli.write_text('#!/bin/sh\n[ "$1" = auth-keys ]\n')
        cli.chmod(0o755)
        self.assertIs(self.collect(**common)["auth_keys_cli"], True)
        self.assertIsNone(self.collect(**dict(common, roles=["agent"]))["auth_keys_cli"])

    def test_non_native_needs_no_keys_and_overwrite_predicts_rendered_config(self):
        (self.root / "etc/spur.conf").write_text('cluster_name = "c"\n')
        result = self.collect(roles=["controller", "agent"], auth_enabled=False)
        self.assertEqual((result["native"], result["keys"]), (False, {}))
        (self.root / "etc/spur.conf").write_text('cluster_name = "c"\n[auth]\nplugin = "spur"\n')
        result = self.collect(roles=["agent"], auth_enabled=False, overwrite_conf=True)
        self.assertEqual((result["live"]["plugin"], result["next"]["plugin"]), ("spur", "jwt"))


if __name__ == "__main__":
    unittest.main()
