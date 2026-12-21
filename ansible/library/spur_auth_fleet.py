#!/usr/bin/python
"""Fleet barrier: refuse before any restart unless every target can start.

Runs on the control node over every host's spur_auth_state result and, when
keys are about to be copied, the local key source.
"""

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(
        argument_spec={
            "hosts": {"type": "dict", "required": True},
            "operation": {
                "choices": ["deploy", "rolling", "add_nodes", "health"],
                "required": True,
            },
            "phase": {"choices": ["preflight", "verify"], "required": True},
            "auth_enabled": {"type": "bool", "default": False},
            "cluster": {"type": "str", "required": True},
            "ha": {"type": "bool", "default": False},
            "allow_disable": {"type": "bool", "default": False},
            "new_trust_root": {"type": "bool", "default": False},
            "source_dir": {"type": "path"},
            "joining": {"type": "list", "elements": "str", "default": []},
            "generator": {"type": "str"},
        },
        supports_check_mode=True,
    )
    from ansible.module_utils import spur_auth as auth

    params = module.params
    source = None
    if params["auth_enabled"] and params["phase"] == "preflight" and params["source_dir"]:
        source = auth.read_source(params["source_dir"])
    result = auth.evaluate_fleet(
        params["hosts"],
        params["operation"],
        params["phase"],
        params["auth_enabled"],
        params["cluster"],
        params["ha"],
        allow_disable=params["allow_disable"],
        new_trust_root=params["new_trust_root"],
        source=source,
        joining=params["joining"],
        generator=params["generator"],
    )
    if result["problems"]:
        module.fail_json(
            msg="Native auth startup preflight failed before any restart:\n- "
            + "\n- ".join(result["problems"]),
            **result
        )
    module.exit_json(changed=False, **result)


if __name__ == "__main__":
    main()
