"""Validate the caller's versioned Spark input order independently of projection syntax."""

import re


def declared_input_order(receipt, version, columns):
    """Return the ordered names only when the receipt matches the entire declared schema."""
    if (type(receipt) is not dict
            or set(receipt) != {"profile", "version", "column_count", "members"}
            or receipt["profile"] != "SPARK_VISIBLE_INPUT_ORDER"
            or receipt["version"] != version):
        return None
    items = receipt["members"]
    count = receipt["column_count"]
    if type(items) is not list or type(count) is not int or not 1 <= count == len(items) <= 64:
        return None
    names = []
    for i, entry in enumerate(items, 1):
        if (type(entry) is not dict or set(entry) != {"name", "source_ordinal"}
                or type(entry["source_ordinal"]) is not int or entry["source_ordinal"] != i
                or not isinstance(entry["name"], str) or not re.fullmatch(r"[A-Za-z_]\w*", entry["name"], re.ASCII)):
            return None
        names.append(entry["name"])
    labels = {n.lower() for n in names}
    if len(labels) != len(names) or labels != columns:
        return None
    return names
