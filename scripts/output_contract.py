"""Shared Harbor template / JSON Schema subset and evidence-aware projection."""
from __future__ import annotations

import math
import re
from typing import Any

ALIASES = {"list": "array", "dict": "object", "int": "integer", "float": "number", "bool": "boolean", "str": "string"}
TYPES = {"array": list, "object": dict, "string": str, "number": (float, int),
         "integer": int, "boolean": bool, "null": type(None)}


def schema(contract):
    if isinstance(contract, list):
        fields = {}
        for item in contract:
            if isinstance(item, str):
                fields[item] = {}
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                fields[item["name"]] = {k: v for k, v in item.items() if k != "name"}
            else:
                return {"unsupported": "field_list"}
        return {"properties": fields, "required": list(fields)}
    if not isinstance(contract, dict):
        return {} if not contract else {"unsupported": "contract"}
    if isinstance(contract.get("properties"), dict):
        spec = dict(contract)
        required = list(spec.get("required", []))
        for name in spec.pop("required_fields", []):
            if name not in required:
                required.append(name)
        spec["required"] = required
        return spec
    fields = {k: hint(v) for k, v in contract.items() if k not in ("required", "required_fields")}
    for key in ("required", "required_fields"):
        for name in contract.get(key) or ():
            if isinstance(name, str):
                fields.setdefault(name, {})
    return {"properties": fields, "required": list(fields)}


def hint(value):
    if isinstance(value, str):
        name = ALIASES.get(value, value)
        return {"type": name} if name in TYPES else {}
    if isinstance(value, list):
        return {"type": "array", **({"items": hint(value[0])} if value else {})}
    if isinstance(value, dict):
        if any(k in value for k in ("type", "properties", "items", "enum", "description", "$ref", "oneOf", "anyOf")):
            return value
        return {"type": "object", **schema(value)}
    return {}


def fields(contract):
    spec = schema(contract)
    result = dict(spec.get("properties", {}))
    for k in spec.get("required", []):
        result.setdefault(k, {})
    return result


def validate(value: Any, spec, path=""):
    """Do not silently accept unknown constraints; return actionable field paths."""
    if spec is True:
        return []
    if not isinstance(spec, dict):
        return [f"unsupported_schema:{path}"]
    supported = {"type", "properties", "required", "items", "minItems", "maxItems", "minimum",
                 "maximum", "minLength", "maxLength", "enum", "const", "additionalProperties",
                 "title", "description", "examples", "default", "$schema", "$id", "$comment"}
    errors = [f"unsupported_constraint:{path}/{k}" for k in spec if k not in supported]
    types = spec.get("type", [])
    if isinstance(types, str):
        types = [types]
    def matches(name):
        name = ALIASES.get(name, name)
        return (name in TYPES and isinstance(value, TYPES[name])
                and not (type(value) is bool and name in ("integer", "number")))
    if types and not any(matches(name) for name in types):
        return errors + [f"wrong_type:{path}"]
    if "enum" in spec and value not in spec["enum"] or "const" in spec and value != spec["const"]:
        errors.append(f"invalid_choice:{path}")
    if isinstance(value, dict):
        props = spec.get("properties", {})
        for k in spec.get("required", []):
            if k not in value:
                errors.append(f"missing_field:{path}/{k}")
        for k, child in value.items():
            if k in props:
                errors.extend(validate(child, props[k], path + "/" + k))
            elif spec.get("additionalProperties") is False:
                errors.append(f"unexpected_field:{path}/{k}")
            elif isinstance(spec.get("additionalProperties"), dict):
                errors.extend(validate(child, spec["additionalProperties"], path + "/" + k))
    if isinstance(value, list) and "items" in spec:
        for i, item in enumerate(value):
            errors.extend(validate(item, spec["items"], f"{path}/{i}"))
    if isinstance(value, (str, list)):
        key = "Length" if isinstance(value, str) else "Items"
        if not spec.get("min" + key, 0) <= len(value) <= spec.get("max" + key, math.inf):
            errors.append(f"invalid_length:{path}")
    if type(value) in (float, int):
        if not math.isfinite(value) or not spec.get("minimum", -math.inf) <= value <= spec.get("maximum", math.inf):
            errors.append(f"out_of_range:{path}")
    return errors


def project(result, contract):
    if schema(contract).get("additionalProperties") is False:
        return {k: result[k] for k in dict.fromkeys(["case_id", *fields(contract)]) if k in result}
    return result


def check(result, contract):
    spec = schema(contract)
    data = project(result, contract)
    errors = validate(data, spec)
    if "case_id" not in data or (spec.get("additionalProperties") is False and "case_id" not in fields(contract)):
        errors.append("contract_conflict:case_id")
    return errors


def evidence_ids(result):
    blocks = {b["block_id"] for b in result.get("blocks", [])
              if b.get("verification_state") != "QUARANTINED" and b.get("text")
              and not any(token in b.get("health_detail", "") for token in
                          ("cid_tokens:", "replacement_fffd:", "control_chars:", "pua_chars:"))}
    cells = {f"{t['table_id']}:{c['row']}:{c['column']}" for t in result.get("tables", [])
             for c in t["cells"] if c.get("raw_text") and "[unreadable]" not in c["raw_text"]}
    return blocks | cells


def apply(result, contract, answers=None):
    """Keep unresolved fields explicit. Only accept answers tied to actual native evidence."""
    props = fields(contract)
    required = set(schema(contract).get("required", []))
    title = next((s["title"] for s in result.get("sections", []) if s.get("kind") == "document_title"), "")
    aliases = {"title": title, "outline": result.get("sections", []), "headings": result.get("sections", []),
               "references": [b for b in result.get("blocks", []) if any(
                   re.search(r"(?:references|bibliography|参考文献)$", s, re.I) for s in b.get("section_path", []))]}
    for key in ("markdown", "parsed_markdown", "content", "full_text", "text"):
        aliases[key] = result.get("markdown", "")
    # A blank summary in a plain extraction template is a run summary. A described
    # summary or explicit JSON Schema may ask for findings and needs evidence.
    if isinstance(contract, dict) and contract.get("summary") in ("", "string") and "properties" not in contract:
        aliases["summary"] = (f"Parsed {len(result.get('pages', []))} pages, {len(result.get('sections', []))} sections, "
                              f"{len(result.get('tables', []))} tables, {len(result.get('unreliable_regions', []))} flagged regions.")
    pending = []
    allowed = evidence_ids(result) if answers else set()
    for k, spec in props.items():
        if k in result:
            continue
        if k in aliases and k not in (answers or {}) and (k != "title" or title) and not validate(aliases[k], spec):
            result[k] = aliases[k]
            continue
        if answers and k in answers:
            patch = answers[k] if isinstance(answers[k], dict) else {}
            refs = patch.get("evidence", [])
            value = patch.get("value")
            if (isinstance(refs, list) and refs and all(isinstance(i, str) and i in allowed for i in refs)
                    and value not in (None, "", [], {}) and not validate(value, spec, "/" + k)):
                result[k] = value
                result["modifications"].append({"field": k, "action": "answer_from_evidence", "evidence": refs,
                                                 "reason": patch.get("reason", "")})
                continue
            required.add(k)
        if k not in required:
            if not validate(None, spec):
                result[k] = None
            continue
        kind = spec.get("type") if isinstance(spec, dict) else None
        result[k] = [] if kind == "array" else {} if kind == "object" else "" if kind == "string" else None
        pending.append(k)
    if pending:
        if result["status"] == "ok":
            result["status"] = "partial_with_honest_annotations"
        result["uncertainty"].append({"code": "unresolved_contract", "block_id": "document",
                                      "fields": pending, "resolved": False, "reason": "Evidence or interpretation required"})
    errors = check(result, contract)
    result["contract_validation"] = {"pending_fields": pending, "errors": errors,
                                     "required_fields_present": not any(e.startswith("missing_field:") for e in errors)}
    return result
