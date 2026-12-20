"""Home Assistant receipt interpretation; transport success alone is insufficient."""
import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlsplit

from eva.contracts.canonical_json import _reject_constant, _unique_object
from eva.providers.home_assistant_receipts import BINARY_SERVICE, STATE_PREFIX, STATE_RESOURCE


def _automation_config_target(arguments):
    """Recognize one existing REST configuration resource, not a device rule."""
    if arguments.get("transport") != "rest" or not isinstance(arguments.get("path"), str):
        return None
    parsed = urlsplit(arguments["path"])
    path = unquote(parsed.path)
    prefix = "/api/config/automation/config/"
    identifier = path[len(prefix):] if path.startswith(prefix) else ""
    if (parsed.scheme or parsed.netloc or parsed.fragment or not identifier
            or "/" in identifier or identifier in {".", ".."}):
        return None
    return path


def _full_automation_readback(arguments, result):
    """A full configuration read is evidence of readback, not semantic equality."""
    if (arguments.get("method") != "GET" or arguments.get("response_pointer") != ""
            or arguments.get("offset") != 0 or urlsplit(arguments["path"]).query
            or result.get("truncated") is not False or "selection_error" in result
            or result.get("next_offset") is not None):
        return False
    try:
        value = json.loads(result["response_json"])
    except (KeyError, TypeError, ValueError):
        return False
    return isinstance(value, dict) and type(result.get("total")) is int and result["total"] == len(value)


def _automation_batch_readbacks(receipt):
    """Accept only full requested configuration rows from the existing reader."""
    arguments, output = receipt.call.arguments, receipt.output
    if (output.get("status") != "verified"
            or arguments.get("section") != "automation_configurations"
            or arguments.get("offset") != 0):
        return set()
    requested = arguments.get("automation_ids")
    inventory = output.get("inventory")
    if not isinstance(requested, list) or not isinstance(inventory, dict):
        return set()
    rows = inventory.get("automations")
    if not isinstance(rows, list):
        return set()
    targets = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        identifier = row.get("automation_id")
        if (not isinstance(identifier, str) or identifier not in requested
                or row.get("configuration_read") is not True
                or not isinstance(row.get("coverage"), dict)
                or row["coverage"].get("complete") is not True
                or row.get("truncated", False) is not False):
            continue
        try:
            configuration = json.loads(row["configuration_json"])
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(configuration, dict):
            targets.add("/api/config/automation/config/" + identifier)
    return targets


def _ha_json(raw):
    # HA permits decimal settings. Keep booleans distinct from numbers.
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
                      parse_int=Decimal, parse_float=Decimal)


def _patch(previous, changes):
    """Preserve earlier fields unless the later partial write replaces them."""
    if not isinstance(previous, dict) or not isinstance(changes, dict) or not changes:
        return changes
    return {**previous, **{k: _patch(previous.get(k), v) for k, v in changes.items()}}


def _matches_fields(expected, actual):
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict) and expected:
        return all(k in actual and _matches_fields(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return len(expected) == len(actual) and all(_matches_fields(x, y) for x, y in zip(expected, actual))
    return expected == actual


def _rest_readbacks(receipt, expected):
    """Only live reads of the written resource, never an old snapshot or a write response."""
    args, output = receipt.call.arguments, receipt.output
    if output.get("status") != "verified" or args.get("snapshot_sha256") or args.get("offset", 0) != 0:
        return
    if receipt.call.name == "home_assistant_request":
        from eva.providers.home_assistant_receipts import state_read_target

        result = output.get("result")
        if (args.get("transport") != "rest" or args.get("method") != "GET" or args.get("body_json", "")
                or not isinstance(result, dict) or result.get("success") is not True
                or result.get("request_sent") is False or result.get("http_status", 200) != 200):
            return
        path = _automation_config_target(args) or args.get("path")
        if path not in expected:
            return
        if _full_automation_readback(args, result):
            yield path, _ha_json(result["response_json"])
        elif (args.get("response_pointer") == "/state" and (entity := state_read_target(args))
              and result.get("truncated") is False and "selection_error" not in result
              and result.get("next_offset") is None):
            yield path, {"entity_id": entity, "state": _ha_json(result.get("response_json"))}
    elif receipt.call.name == "read_home_assistant_inventory":
        inventory = output.get("inventory")
        if not isinstance(inventory, dict):
            return
        if args.get("section") == "automation_configurations":
            for path in expected.keys() & _automation_batch_readbacks(receipt):
                rows = [r for r in inventory["automations"] if isinstance(r, dict)
                        and r.get("automation_id") == path.rsplit("/", 1)[1]]
                yield path, _ha_json(rows[0]["configuration_json"]) if len(rows) == 1 else None
        elif args.get("section") == inventory.get("section") == "entities":
            seen = set()
            for row in inventory.get("items", ()):
                if isinstance(row, dict) and isinstance(row.get("entity_id"), str):
                    path = STATE_PREFIX + row["entity_id"]
                    yield path, row if path not in seen else None
                    seen.add(path)
    elif receipt.call.name == "read_home_assistant_state":
        row = output.get("state")
        if (isinstance(row, dict) and row.get("source") == "home_assistant_state"
                and isinstance(args.get("target"), str) and row.get("entity_id") == args["target"]):
            yield STATE_PREFIX + args["target"], row


def _setting(path: str, body: dict[str, object]) -> tuple[str, dict[str, object]] | None:
    """Map exact service fields to observable settings, never measured room temperature."""
    entity = body.get("entity_id")
    if not isinstance(entity, str) or not STATE_RESOURCE.fullmatch(STATE_PREFIX + entity):
        return None
    domain = entity.partition(".")[0]
    fields = body.keys() - {"entity_id"}
    expected: dict[str, object] = {"entity_id": entity}
    if domain == "climate" and path in ("/api/services/climate/set_temperature", "/api/services/climate/set_hvac_mode"):
        if path.endswith("/set_temperature"):
            if not fields <= {"temperature", "hvac_mode"} or not isinstance(body.get("temperature"), Decimal):
                return None
            expected["attributes"] = {"temperature": body["temperature"]}
        elif fields != {"hvac_mode"}:
            return None
        if "hvac_mode" in fields:
            if body["hvac_mode"] not in ("heat", "off", "auto", "cool", "heat_cool", "dry", "fan_only"):
                return None
            expected["state"] = body["hvac_mode"]
    elif domain == "media_player" and path == "/api/services/media_player/volume_set":
        level = body.get("volume_level")
        if fields != {"volume_level"} or not isinstance(level, Decimal) or not 0 <= level <= 1:
            return None
        expected["attributes"] = {"volume_level": level}
    else:
        return None
    return STATE_PREFIX + entity, expected


def _service_targets(path, raw):
    """Check contradictions for explicit on/off targets only. Do not infer area or device effects."""
    match = BINARY_SERVICE.fullmatch(path)
    if not match:
        return
    body = _ha_json(raw or "{}")
    ids = body.get("entity_id") if isinstance(body, dict) else None
    for target in ids if isinstance(ids, list) else [ids]:
        if (isinstance(target, str) and re.fullmatch(r"(light|switch|input_boolean|automation|fan|media_player)\.[a-z0-9_]+", target)
                and match[1] in (target.partition(".")[0], "homeassistant")):
            yield STATE_PREFIX + target, match[2]


def _checked(path, wanted, actual) -> bool | None:
    entity = path.rsplit("/", 1)[1]
    if wanted is None:  # DELETE: existence contradicts removal; no absence proof here.
        return False if actual is not None else None
    if isinstance(wanted, str):
        from eva.providers.home_effects import _matches
        if actual is not None and (not isinstance(actual, dict) or actual.get("entity_id") != entity
                                   or not _matches({"entity_id": entity}, actual, wanted, {})):
            return False
        return True if actual is not None else None  # Only the state, never additional parameters.
    if not isinstance(actual, dict) or (not path.startswith(STATE_PREFIX) and actual.get("id", entity) != entity):
        return False
    if path.startswith(STATE_PREFIX):
        state = actual.get("state")
        if not isinstance(state, str) or state.strip().casefold() in {"", "unknown", "unavailable"}:
            return False
    if not wanted:
        return None  # Legacy empty configuration: require a full read, without claiming values.
    return _matches_fields(wanted, actual)


def rest_change_verified(receipts) -> bool | None:
    """Only prove supported writes against fresh observations. None leaves other protocols alone."""
    failed, expected, observed = set(), {}, {}
    power: dict[str, str] = {}
    unsupported = False
    try:
        for receipt in receipts:
            args, output = receipt.call.arguments, receipt.output
            method = args.get("method")
            if receipt.call.name == "home_assistant_request" and args.get("transport") != "rest":
                unsupported = True
            if (receipt.call.name != "home_assistant_request" or args.get("transport") != "rest"
                    or method not in ("POST", "PUT", "PATCH", "DELETE")):
                if expected:
                    for path, data in _rest_readbacks(receipt, expected):
                        if path in expected:
                            observed[path] = data
                continue
            path, body = args.get("path"), args.get("body_json", "")
            if method == "POST" and path == "/api/template":
                # Rendering a template is a read. It can neither create a
                # pending write nor satisfy a missing resource readback.
                continue
            key = (method, path, body, args.get("target_query", ""))
            result = output.get("result")
            if (output.get("status") != "verified" or not isinstance(result, dict)
                    or result.get("success") is not True or result.get("request_sent") is False
                    or not 200 <= result.get("http_status", 200) < 300):
                failed.add(key)
                continue
            failed.discard(key)
            target = _automation_config_target(args)
            resource = unquote(urlsplit(path).path)
            if not target and not resource.startswith(STATE_PREFIX):
                if (method == "POST" and not args.get("target_query") and body
                        and isinstance(fields := _ha_json(body), dict) and (setting := _setting(path, fields))):
                    entity, values = setting
                    previous = expected.get(entity)
                    if isinstance(previous, str):
                        power[entity] = previous
                    expected[entity] = _patch(previous, values)
                    observed.pop(entity, None)
                    continue
                unsupported |= exact_readback_path(args) is None
                if method == "POST":
                    for entity, service in _service_targets(resource, body):
                        if isinstance(expected.get(entity), dict):
                            # A service response cannot discharge a pending state write.
                            expected[entity].pop("state", None)
                            power[entity] = service
                        else:
                            expected[entity] = service
                        observed.pop(entity, None)
                continue
            target = target or resource
            power.pop(target, None)
            observed.pop(target, None)
            if method == "DELETE":
                expected[target] = None
                continue
            values = _ha_json(body or "{}")
            if not isinstance(values, dict):
                return False
            if method == "PATCH" and isinstance(expected.get(target), dict):
                values = _patch(expected[target], values) if values else expected[target]
            if target.startswith(STATE_PREFIX):
                entity = target.removeprefix(STATE_PREFIX)
                if (not entity or "/" in entity or values.get("entity_id", entity) != entity
                        or not isinstance(values.get("state"), str)
                        or values["state"].strip().casefold() in {"", "unknown", "unavailable"}):
                    return False
                values["entity_id"] = entity
            expected[target] = values
        checks = [_checked(path, wanted, observed.get(path)) for path, wanted in expected.items()]
        checks.extend(_checked(path, service, observed.get(path)) for path, service in power.items())
        if failed or False in checks:
            return False
        return True if checks and None not in checks and not unsupported else None
    except (InvalidOperation, ValueError, TypeError, RecursionError):
        return False


def exact_readback_path(args) -> str | None:
    """One local resource, never an address, a selector or a provider response."""
    method, path = args.get("method"), args.get("path")
    if (args.get("transport") != "rest" or method not in ("POST", "PUT", "PATCH")
            or not isinstance(path, str) or args.get("target_query")):
        return None
    try:
        body = _ha_json(args.get("body_json", ""))
        if not isinstance(body, dict) or not body:
            return None
        if re.fullmatch(r"/api/config/automation/config/[A-Za-z0-9_-]{1,140}", path):
            return path
        if STATE_RESOURCE.fullmatch(path):
            return path if isinstance(body.get("state"), str) else None
        if method == "POST" and (setting := _setting(path, body)):
            return setting[0]
        if method == "POST" and set(body) == {"entity_id"} and isinstance(body["entity_id"], str):
            return next((target for target, _ in _service_targets(path, args["body_json"])), None)
    except (InvalidOperation, ValueError, TypeError, RecursionError):
        return None
    return None
