"""
Minimal JSON-Schema (subset) validator used to check tool arguments before
they are forwarded to Blender. Standard library only.

Supported keywords: type, enum, anyOf, properties, required,
additionalProperties (bool), items, minItems, maxItems, minLength, maxLength,
pattern, minimum, maximum, exclusiveMinimum, exclusiveMaximum.
"""

import math
import re


class SchemaError(ValueError):
    pass


def _type_ok(value, expected):
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return False


def validate(value, schema, path="arguments"):
    if not schema:
        return
    if "anyOf" in schema:
        errors = []
        for sub in schema["anyOf"]:
            try:
                validate(value, sub, path)
                break
            except SchemaError as exc:
                errors.append(str(exc))
        else:
            raise SchemaError("%s: izin verilen biçimlerin hiçbirine uymuyor (%s)" % (path, " | ".join(errors)))

    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_type_ok(value, t) for t in types):
            raise SchemaError("%s: beklenen tür %s" % (path, "/".join(types)))

    if "enum" in schema and value not in schema["enum"]:
        raise SchemaError("%s: geçersiz değer %r; izin verilenler: %s" % (path, value, ", ".join(map(str, schema["enum"]))))

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise SchemaError("%s: en az %d karakter olmalı" % (path, schema["minLength"]))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise SchemaError("%s: en fazla %d karakter olabilir" % (path, schema["maxLength"]))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise SchemaError("%s: biçim geçersiz" % path)

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise SchemaError("%s: sonlu bir sayı olmalı" % path)
        if "minimum" in schema and value < schema["minimum"]:
            raise SchemaError("%s: en az %s olmalı" % (path, schema["minimum"]))
        if "maximum" in schema and value > schema["maximum"]:
            raise SchemaError("%s: en fazla %s olabilir" % (path, schema["maximum"]))
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise SchemaError("%s: %s değerinden büyük olmalı" % (path, schema["exclusiveMinimum"]))
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise SchemaError("%s: %s değerinden küçük olmalı" % (path, schema["exclusiveMaximum"]))

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise SchemaError("%s: en az %d öğe olmalı" % (path, schema["minItems"]))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise SchemaError("%s: en fazla %d öğe olabilir" % (path, schema["maxItems"]))
        if "items" in schema:
            for i, item in enumerate(value):
                validate(item, schema["items"], "%s[%d]" % (path, i))

    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                raise SchemaError("%s: '%s' parametresi zorunlu" % (path, req))
        if schema.get("additionalProperties") is False:
            unknown = [k for k in value if k not in props]
            if unknown:
                raise SchemaError("%s: bilinmeyen parametre(ler): %s; geçerli olanlar: %s"
                                  % (path, ", ".join(unknown), ", ".join(props) or "(yok)"))
        for key, sub in props.items():
            if key in value:
                validate(value[key], sub, "%s.%s" % (path, key))
