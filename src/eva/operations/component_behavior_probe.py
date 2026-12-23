"""Parse pinned host probes into a bounded check before crossing the update boundary.

The legacy verify signature is a data format. A probe can report observations,
compare values and optionally check stdout from one fixed host health command.
Neither candidate input nor observations can supply executable names or arguments.
"""
from __future__ import annotations

import ast
import re


def configured_behavior_checks(config):
    """Pin one optional command per host-owned verifier. No implicit grants."""
    from eva.operations.reviewed_component_application import _verified_behavior_source
    from eva.operations.component_release_import import ALLOWED_PATHS

    probes = config.get("behavior_verifiers", {})
    checks = config.get("behavior_checks", {})
    if not isinstance(probes, dict):
        raise ValueError("runtime behavior bindings differ")
    if (not isinstance(checks, dict) or set(checks) - set(probes)
            or any(not isinstance(cmd, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", cmd)
                   for cmd in checks.values())):
        raise ValueError("invalid host behavior check configuration")
    for source_path, binding in probes.items():
        if source_path not in ALLOWED_PATHS:
            raise ValueError("runtime behavior source is outside the existing class")
        _verified_behavior_source(binding)
    return dict(checks)


def _read_value(node, *, output_name):
    match node:
        case ast.Constant(value=value) if isinstance(value, (str, bool, int)) or value is None:
            return lambda context: value
        case ast.Name(id=name) if name in ("source_sha256", output_name):
            return lambda context: context[name]
        case ast.Subscript(value=ast.Name(id="observation"), slice=ast.Constant(value=str(key))):
            return lambda context: context["observation"][key]
        case ast.Compare(left=left, ops=[ast.Eq()], comparators=[right]):
            lhs = _read_value(left, output_name=output_name)
            rhs = _read_value(right, output_name=output_name)
            return lambda context: lhs(context) == rhs(context)
        case _:
            raise ValueError("unsupported behavior verifier expression")


def _probe_command(steps, allowed_command):
    # Only a single literal, argument-free health check on the host PATH.
    match steps:
        case [ast.Assign(targets=[ast.Name(id=name)], value=ast.Call(func=ast.Name(id="run"),
              args=[ast.List(elts=[ast.Constant(value=str(command))])], keywords=options)), *guards]:
            if command != allowed_command or name in {"observation", "source_sha256", "run"}:
                raise ValueError("invalid behavior check command")
        case _:
            raise ValueError("unsupported behavior verifier steps")
    limits = {"deadline": 15, "limit": 1024 * 1024}
    if len({option.arg for option in options}) != len(options):
        raise ValueError("duplicate behavior check limits")
    for option in options:
        if (option.arg not in limits or not isinstance(option.value, ast.Constant)
                or type(option.value.value) is not int or not 1 <= option.value.value <= limits[option.arg]):
            raise ValueError("invalid behavior check limits")
        limits[option.arg] = option.value.value
    # The runner always validates text before exposing it, including for probes
    # that expressed this guard explicitly in the original verify body.
    if guards:
        match guards:
            case [ast.If(test=ast.UnaryOp(op=ast.Not(), operand=ast.Call(
                func=ast.Name(id="isinstance"), args=[ast.Name(id=checked), ast.Name(id="str")], keywords=[])),
                body=[ast.Raise(exc=ast.Call(func=ast.Name(id="TypeError"),
                    args=[ast.Constant(value=str())], keywords=[]), cause=None)], orelse=[])] if checked == name:
                pass
            case _:
                raise ValueError("unsupported behavior verifier guard")
    return name, command, limits


def parse_behavior_probe(raw: bytes, *, allowed_command: str | None):
    try:
        body = ast.parse(raw.decode("utf-8"), filename="behavior-probe.py").body
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("invalid behavior verifier syntax") from exc
    match body:
        case [ast.FunctionDef(name="verify", decorator_list=[], returns=None, type_params=[],
                args=ast.arguments(posonlyargs=[], args=[ast.arg(arg="observation", annotation=None)],
                    kwonlyargs=[ast.arg(arg="source_sha256", annotation=None), ast.arg(arg="run", annotation=None)],
                    vararg=None, kwarg=None, defaults=[], kw_defaults=[None, None]),
                body=[*steps, ast.Return(value=ast.Dict(keys=keys, values=values))])]:
            pass
        case _:
            raise ValueError("unsupported behavior verifier definition")
    output, command, limits = _probe_command(steps, allowed_command) if steps else (None, None, {})
    fields = {}
    for key, value in zip(keys, values, strict=True):
        if not isinstance(key, ast.Constant) or type(key.value) is not str or key.value in fields:
            raise ValueError("invalid behavior verifier result field")
        fields[key.value] = _read_value(value, output_name=output)
    if "verified" not in fields:
        raise ValueError("behavior verifier lacks verdict")

    def verify(observation, *, source_sha256, run):
        context = {"observation": observation, "source_sha256": source_sha256}
        if command is not None:
            if output is None:
                raise ValueError("missing behavior probe output name")
            text = run([command], **limits)
            if not isinstance(text, str):
                raise TypeError("expected bounded stdout text")
            context[output] = text
        return {key: read(context) for key, read in fields.items()}

    return verify
