"""Local review of observed subfield facts; never authorizes a rewrite."""

PORT_FIELDS = ("statement", "scope", "slot")
CONTROL_ROLES = frozenset({"CONDITION", "RELATIONAL", "STRUCTURE", "REPRESENTATION", "ERROR"})
TERMINAL_BINDING = "SQL_NAMED_RELATION_COLUMN"


def _port(record):
    return tuple(record[field] for field in PORT_FIELDS)


def _trace_port(root, mappings):
    """Follow at most one literal extraction through recorded CTE reads."""
    current = root
    visited = {_port(root)}
    chain = []
    path = None
    while reads := current.get("port_reads"):
        if len(reads) != 1:
            return None
        read = reads[0]
        producer = _port(read["producer"])
        if producer in visited or producer[0] != root["statement"] or not read.get("position"):
            return None
        tokens = read["path_tokens"]
        if read["kind"] == "EXTRACT" and path is None and tokens:
            path = tokens
        elif read["kind"] != "PASSTHROUGH" or tokens:
            return None
        next_mapping = mappings.get(producer)
        if next_mapping is None or next_mapping.get("root") is not False:
            return None
        chain.append({"consumer": dict(zip(PORT_FIELDS, _port(current))), **read})
        visited.add(producer)
        current = next_mapping

    # Missing port_reads alone cannot distinguish a physical endpoint from a
    # derived slot whose upstream binding was not emitted.
    if current.get("terminal_binding") != TERMINAL_BINDING:
        return None
    inputs = current["inputs"]
    if current["kind"] != "WHOLE_RAW" or len(inputs) != 1:
        return None
    origin = inputs[0]
    if origin.get("path_tokens") != []:
        return None
    source = {"source": origin["source"], "column": origin["column"]}
    return source, path or [], chain, current


def _observed_demand(root, mappings):
    traced = _trace_port(root, mappings)
    if traced is None:
        return None
    source, path, chain, _ = traced
    if not path:
        return None
    # Corroborate the path computed from the real reads. Flattened inputs are
    # provenance for the physical endpoint; they never provide an edge.
    if not any(all(item.get(k) == v for k, v in source.items())
               and item.get("path_tokens") == path for item in root["inputs"]):
        return None
    return {
        "protected_output": dict(zip(PORT_FIELDS, _port(root))),
        **source,
        "path_tokens": path,
        "port_reads": chain,
    }


def _closed_direct_demands(result, mappings):
    """Each slot must consume one distinct, positioned use. No partial success."""
    coverage = result.get("coverage", {})
    if (not mappings or result["unknowns"] or coverage.get("dialect") != "spark"
            or coverage.get("parsed") is not True or coverage.get("partial")
            or coverage.get("locally_reviewable_projection_only") is not True
            or len(result["uses"]) != len(mappings)):
        return {}
    by_site = {}
    for use in result["uses"]:
        p = use.get("position") or {}
        site = use.get("statement"), p.get("start"), p.get("end")
        if (None in site or site in by_site or (use["kind"], use["role"], use["clause"]) !=
                ("EXTRACT", "VALUE", "SELECT")):
            return {}
        by_site[site] = use
    entries = {}
    for key, mapping in mappings.items():
        w = (mapping or {}).get("direct_extract_read")
        if (not w or w.get("projection_count") != len(mappings) or _port(w["port"]) != key
                or key[:2] != (1, "1:1") or not 1 <= key[2] <= len(mappings)
                or not mapping["root"] or mapping["target"] is not None or mapping["kind"] != "EXTRACT"
                or w.get("binding") != TERMINAL_BINDING):
            return {}
        p = w["position"]
        # The independently emitted projection anchor is its alias (or the
        # function token for the lone unnamed root). Never let a sibling use
        # satisfy this slot, even if both roots read the same key.
        anchor = mapping.get("position") or {}
        previous = mappings.get((*key[:2], key[2] - 1)) or {}
        lower = (previous.get("position") or {}).get("end", 0)
        if (not anchor or p["start"] < lower or
                (anchor != p and p["end"] > anchor["start"]) or
                mapping.get("port_reads") or mapping.get("terminal_binding") or
                len(mapping["inputs"]) != 1 or
                any(mapping["inputs"][0][k] != w[k] for k in ("source", "column", "path_tokens"))):
            return {}
        use = by_site.pop((key[0], p["start"], p["end"]), None)
        if (not use or use["position"] != p or any(use[k] != w[k] for k in ("source", "column", "path_tokens"))):
            return {}
        entries[key] = {"protected_output": w["port"], **{k: w[k] for k in ("source", "column", "path_tokens")},
                        "port_reads": [], "direct_extract_read": w}
    return entries if not by_site else {}


def _group_demands(entries):
    sources = {}
    for entry in entries:
        statement = entry["protected_output"]["statement"]
        source, column = entry["source"], entry["column"]
        paths = sources.setdefault((statement, source, column), {})
        path = tuple((token["kind"], token["value"]) for token in entry["path_tokens"])
        paths.setdefault(path, {
            "path_tokens": entry["path_tokens"], "protected_outputs": [],
        })["protected_outputs"].append(entry["protected_output"])
    return [
        {"statement": statement, "source": source, "column": column, "paths": list(paths.values())}
        for (statement, source, column), paths in sources.items()
    ]


def _mixed_direct_demands(result, mappings):
    """Use the exact original use/consumer from the current analyzed response."""
    coverage = result["coverage"]
    size = (coverage.get("projection_slot_counts") or {}).get("1:1", 0)
    if (coverage.get("dialect") != "spark" or coverage.get("parsed") is not True or coverage.get("partial")
            or coverage.get("locally_reviewable_projection_only") is not True or result["unknowns"]
            or size != len(mappings) or not mappings or len(result["uses"]) != size
            or not any(row and row["kind"] == "WHOLE_RAW" for row in mappings.values())
            or set(mappings) != {(1, "1:1", slot) for slot in range(1, size + 1)}):
        return {}
    entries, used = {}, set()
    for key, mapping in mappings.items():
        if not mapping or not mapping["root"] or mapping["target"] is not None:
            return {}
        if mapping["kind"] == "WHOLE_RAW":
            continue
        proof = mapping.get("observed_json_input_endpoint")
        if (mapping["kind"] != "EXTRACT" or not proof or mapping.get("port_reads")
                or proof.get("version") != "declared-json-input-endpoint:1"
                or proof.get("input_binding") != {"kind": "PHYSICAL_DIRECT"}
                or proof.get("semantics") != "STATIC_ENDPOINT_ONLY"
                or any(proof.get(k) is not False for k in
                       ("value_equivalence_verified", "rowset_verified", "pruning_authorized"))
                or _port(proof["consumer"]) != key
                or proof["consumer"]["output_position"] != mapping.get("position")
                or len(mapping["inputs"]) != 1):
            return {}
        i = proof["use_index"]
        if type(i) is not int or i in used or not 0 <= i < len(result["uses"]):
            return {}
        use = result["uses"][i]
        src = {k: proof[k] for k in ("source", "column", "path_tokens")}
        binding = use.get("named_source_binding") or {}
        if ((use["statement"], use["kind"], use["role"], use["clause"]) != (key[0], "EXTRACT", "VALUE", "SELECT")
                or any(use[k] != v or mapping["inputs"][0][k] != v for k, v in src.items())
                or use.get("binding_status") or use.get("path_derivation")
                or use.get("position") != proof["function_position"]
                or use.get("json_path_position") != proof["json_path_position"]
                or binding.get("kind") != TERMINAL_BINDING or binding.get("scope") != key[1]
                or binding.get("column_position") != proof["column_position"]
                or binding.get("qualifier_position") != proof["qualifier_position"]
                or binding.get("relation_instance") != proof["terminal"]["relation_instance"]):
            return {}
        used.add(i)
        entries[key] = {"protected_output": dict(zip(PORT_FIELDS, key)), **src, "port_reads": [],
                        "observed_json_input_endpoint": proof}
    return entries


def _ambiguous_legacy_key(key):
    # Do not interpret or rewrite the string. These spellings need explicit
    # literal intent before they can support an absence result.
    return (not key or key[0].isspace() or key[-1].isspace() or key.startswith("$")
            or any(char in key for char in (".", "[", "]", "*", "\\", "'", '"')))


def _explicit_literal_identities(candidates):
    return {(c["source"], c["column"], key)
            for c in candidates if c.get("key_format") == "literal_key"
            for key in c["keys"] if isinstance(key, str)}


def _named_relation_site(use):
    binding = use.get("named_source_binding") or {}
    instance = binding.get("relation_instance") or {}
    anchor = instance.get("declaration_position") or {}
    scope = instance.get("declaration_scope")
    start, end = anchor.get("start"), anchor.get("end")
    if (binding.get("kind") == TERMINAL_BINDING and instance.get("statement") == use["statement"]
            and scope and binding.get("scope") == scope
            and type(start) is int and type(end) is int and 0 <= start < end):
        return use["statement"], scope, start, end


def _candidate_assessment(result, review, mappings, candidates, direct):
    def unknown(reason):
        return {"status": "UNKNOWN", "entries": [], "reason": reason}

    coverage = result.get("coverage", {})
    if result["unknowns"] or coverage.get("parsed") is not True or coverage.get("partial"):
        return unknown("ANALYSIS_INCOMPLETE")
    # This first slice uses Spark's ordinary statement parse, not the Hive
    # session-macro path, which can hide declarations from projection evidence.
    if coverage.get("dialect") != "spark" or {key[0] for key in mappings} != {1}:
        return unknown("REQUIRES_SINGLE_SPARK_STATEMENT")
    if not review["protected_outputs"]:
        return unknown("PROTECTED_OUTPUTS_UNSPECIFIED")
    if any(f["decision"] == "RETAIN_WHOLE" for f in review["findings"]):
        return unknown("PROTECTED_WHOLE_CARRIER")
    demands = review["observed_path_demands"]["by_protected_output"]
    if {_port(d["protected_output"]) for d in demands} != {
        _port(port) for port in review["protected_outputs"]
    }:
        return unknown("PROTECTED_PATH_UNVERIFIED")
    if any(result.get(field) for field in ("generators", "windows", "row_selections")):
        return unknown("COMPLEX_ROW_SEMANTICS")
    if any(use.get("role") in CONTROL_ROLES or use.get("clause") != "SELECT"
           for use in result["uses"]):
        return unknown("CONTROL_OR_STRUCTURAL_USE")
    # Use records alone cannot detect row modifiers such as DISTINCT.
    if coverage.get("locally_reviewable_projection_only") is not True:
        return unknown("PROJECTION_ONLY_NOT_VERIFIED")

    # Accept only the closed projection fragment. Position ties a CTE
    # passthrough occurrence to its port read; the direct terminal has only
    # a rendered projection, so require an unambiguous whole-carrier use.
    verified_reads = set()
    terminals = {}
    for mapping in mappings.values():
        if (mapping is None or mapping.get("target") is not None
                or mapping.get("kind") not in {"EXTRACT", "WHOLE_RAW"}):
            return unknown("UNSUPPORTED_PROJECTION")
        if _port(mapping) in direct:
            continue  # Already matched to a distinct direct use. No WHOLE_RAW terminal.
        traced = _trace_port(mapping, mappings)
        if traced is None:
            return unknown("UNCLOSED_PROJECTION")
        source, path, chain, terminal = traced
        if (mapping["kind"] == "EXTRACT") != bool(path):
            return unknown("UNSUPPORTED_PROJECTION")
        carrier = (source["source"], source["column"])
        terminals[_port(terminal)] = (carrier, terminal)
        verified_reads.update(
            (carrier, edge["position"]["start"], edge["position"]["end"])
            for edge in chain if edge["kind"] == "PASSTHROUGH"
        )

    remaining = []
    sql_reads = {}
    instance_reads = {}
    located_instances = {}
    for use in result["uses"]:
        carrier = (use.get("source"), use.get("column"))
        tokens = use.get("path_tokens")
        if use.get("kind") == "EXTRACT" and use.get("role") == "VALUE":
            if not tokens or any(token["kind"] != "key" for token in tokens):
                return unknown("UNSUPPORTED_PATH")
            sql_reads.setdefault(carrier, set()).add(tokens[0]["value"])
            site = _named_relation_site(use)
            if site is not None:
                instance_reads.setdefault(site, set()).add(tokens[0]["value"])
                pos = use.get("position")
                if pos:
                    original = (use["statement"], pos["start"], pos["end"])
                    located_instances[original] = None if original in located_instances else site
        elif (use.get("kind"), use.get("role"), tokens) == ("WHOLE_RAW", "CARRIER", []):
            position = use.get("position") or {}
            if (carrier, position.get("start"), position.get("end")) not in verified_reads:
                remaining.append((carrier, use))
        else:
            return unknown("UNVERIFIED_CARRIER_USE")

    for carrier, terminal in terminals.values():
        matches = [
            i for i, (seen_carrier, use) in enumerate(remaining)
            if seen_carrier == carrier and use.get("position") and use.get("expression")
            and terminal.get("expression") in {
                use["expression"], f'{use["expression"]} AS {terminal["output"]}',
            }
        ]
        if len(matches) != 1:
            return unknown("UNVERIFIED_CARRIER_USE")
        remaining.pop(matches[0])
    if remaining:
        return unknown("UNVERIFIED_CARRIER_USE")

    selected_reads = {}
    selected_vetoes = {}
    for demand in demands:
        path = demand["path_tokens"]
        if any(token["kind"] != "key" for token in path):
            return unknown("UNSUPPORTED_PATH")
        carrier = (demand["source"], demand["column"])
        selected_reads.setdefault(carrier, set()).add(path[0]["value"])
        # No spelling proves that two reads on the same actual relation
        # instance access distinct physical columns. Use real occurrence
        # anchors only, and only to deny absence.
        proof = demand.get("observed_json_input_endpoint")
        legacy = demand.get("direct_extract_read")
        site = None
        if proof is not None:
            site = _named_relation_site(result["uses"][proof["use_index"]])
        elif legacy is not None:
            pos = legacy["position"]
            site = located_instances.get((demand["protected_output"]["statement"], pos["start"], pos["end"]))
        if site is not None:
            selected_vetoes.setdefault(carrier, set()).update(instance_reads.get(site, ()))
    closed = selected_reads.keys()

    # Compare only spellings from the verified SQL projection. This index is
    # for explanations; aliases, identifier quoting and catalog identity
    # cannot be recovered from the flattened source label.
    source_spellings = {}
    for (source, _), _terminal in terminals.values():
        if source.isascii():
            source_spellings.setdefault(source.lower(), set()).add(source)

    # No per-carrier exclusion proof exists for an unregistered expression.
    # Only absence needs this inventory; a located positive read stands on its own.
    counts = coverage.get("projection_slot_counts") or {}
    projection_scope_closed = bool(counts) and set(mappings) == {
        (1, scope, slot) for scope, size in counts.items() for slot in range(1, size + 1)
    }
    explicit_literals = _explicit_literal_identities(candidates)
    entries = []
    seen = set()
    for candidate in candidates:
        source, column = candidate["source"], candidate["column"]
        carrier = (source, column)
        carrier_reason = "CARRIER_PATH_UNVERIFIED"
        if carrier not in closed and source.isascii():
            spellings = source_spellings.get(source.lower(), ())
            if source not in spellings and any((name, column) in closed for name in spellings):
                carrier_reason = ("SOURCE_NAME_CASE_AMBIGUOUS" if len(spellings) > 1
                                  else "SOURCE_NAME_CASE_MISMATCH_UNVERIFIED")
        for key in candidate["keys"]:
            if not isinstance(key, str):
                return unknown("EXPECTED_LITERAL_OBJECT_KEY")
            identity = (*carrier, key)
            if identity in seen:
                continue
            seen.add(identity)
            if identity not in explicit_literals and _ambiguous_legacy_key(key):
                status, reason = "UNKNOWN", "AMBIGUOUS_KEY_FORMAT"
            elif key in selected_reads.get(carrier, ()):
                status, reason = "OBSERVED", "OVERLAPS_OBSERVED_PATH"
            elif key in sql_reads.get(carrier, ()):
                # A sibling only blocks an absence classification. It cannot
                # substitute for a read bound to the actual protected root.
                status, reason = "UNKNOWN", "READ_OUTSIDE_SELECTED_OUTPUTS"
            elif key in selected_vetoes.get(carrier, ()):
                # We have not proved this sibling is a different actual
                # column. No read is promoted by this check.
                status, reason = "UNKNOWN", "SAME_INSTANCE_COLUMN_DISTINCTNESS_UNVERIFIED"
            elif carrier not in closed:
                status, reason = "UNKNOWN", carrier_reason
            elif not projection_scope_closed:
                status, reason = "UNKNOWN", "PROJECTION_SCOPE_NOT_CLOSED"
            else:
                status, reason = "NOT_OBSERVED_NEEDS_VALIDATION", "KEY_EXISTENCE_AND_EFFECT_UNVERIFIED"
            entries.append({"source": source, "column": column, "key": key,
                            "status": status, "reason": reason})
    statuses = {entry["status"] for entry in entries}
    status = ("UNKNOWN" if not statuses or "UNKNOWN" in statuses else
              "NOT_OBSERVED_NEEDS_VALIDATION" if "NOT_OBSERVED_NEEDS_VALIDATION" in statuses else
              "OBSERVED")
    reason = "LOCAL_OBSERVATION_ONLY" if entries else "CANDIDATE_KEYS_UNSPECIFIED"
    if any(entry["reason"] == "PROJECTION_SCOPE_NOT_CLOSED" for entry in entries):
        reason = "PROJECTION_SCOPE_NOT_CLOSED"
    return {"status": status, "entries": entries, "reason": reason}


def _filtered_key_evidence(result, ports, candidates):
    coverage = result["coverage"]
    if (len(ports) != 1 or len(result["mappings"]) != 1 or len(result["uses"]) != 2
            or result["unknowns"] or coverage["partial"] or not coverage["parsed"]):
        return None
    mapping, = result["mappings"]
    site = mapping.get("filtered_read_site")
    if not site or not mapping["root"] or _port(mapping) != _port(ports[0]):
        return None
    value, control = site["value"], site["control"]
    key = value["path_tokens"][0]["value"]
    identity = (value["source"], value["column"], key)
    if _ambiguous_legacy_key(key) and identity not in _explicit_literal_identities(candidates):
        return None
    if (_port(value["port"]) != _port(mapping) or value["binding"] != TERMINAL_BINDING
            or (control["statement"], control["scope"]) != _port(mapping)[:2]):
        return None
    def matches(use, fact, role, clause, kind, tokens):
        return (all(use[k] == fact[k] for k in ("source", "column", "position"))
                and use["statement"] == mapping["statement"] and use["path_tokens"] == tokens
                and (use["role"], use["clause"], use["kind"]) == (role, clause, kind))
    uses = result["uses"]
    if (not any(matches(u, value, "VALUE", "SELECT", "EXTRACT", value["path_tokens"]) for u in uses)
            or not any(matches(u, control, "CONDITION", "WHERE", "WHOLE_RAW", []) for u in uses)
            or not any(c["source"] == value["source"] and c["column"] == value["column"]
                       and value["path_tokens"][0]["value"] in c["keys"] for c in candidates)):
        return None
    return {"status": "OBSERVED", "basis": "LOCAL_VALUE_READ_ONLY", "rowset_verified": False,
            "pruning_authorized": False,
            "analysis": {**{k: coverage[k] for k in ("sql_sha256", "dialect", "sqlglot")},
                         "rule": "SINGLE_SOURCE_FILTER_EQ_V1", "schema_basis": "SQL_NAMED_RELATIONS"},
            "value": {**value, "role": "VALUE", "clause": "SELECT",
                      "relation_alias": control["relation_alias"], "relation_alias_position": control["relation_alias_position"]},
            "control": control}


def build_review(result, protected_outputs, candidate_keys=None) -> dict:
    """Review explicitly selected root projections by their one-based SQL slots.

    Tuple requests and control observations describe the analyzer's observed
    scope; they are not causal links to a selected output or deletion proofs.
    """
    review = {
        "status": "PROTECTED_OUTPUTS_UNSPECIFIED",
        "scope": "LOCAL_SQL_ANALYSIS",
        "protected_outputs": [],
        "unmatched_protected_outputs": [],
        "findings": [],
        "observed_control_uses": [],
        "unknowns": result["unknowns"],
        "observed_path_demands": {"by_protected_output": [], "by_source": []},
    }
    if not protected_outputs:
        if candidate_keys is not None:
            review["candidate_assessment"] = {
                "status": "UNKNOWN", "entries": [], "reason": "PROTECTED_OUTPUTS_UNSPECIFIED",
            }
        return review

    review["status"] = "REVIEW_ONLY"
    roots = {
        _port(mapping): mapping
        for mapping in result["mappings"] if mapping.get("root") is True
    }
    mappings = {}
    for mapping in result["mappings"]:
        key = _port(mapping)
        # A duplicated port cannot prove a uniquely bound producer.
        mappings[key] = None if key in mappings else mapping
    direct = _closed_direct_demands(result, mappings) or _mixed_direct_demands(result, mappings)
    entries = []
    for key in dict.fromkeys(_port(port) for port in protected_outputs):
        port = dict(zip(PORT_FIELDS, key))
        review["protected_outputs"].append(port)
        mapping = roots.get(key)
        if mapping is None:
            review["unmatched_protected_outputs"].append(port)
        elif mapping["kind"] == "WHOLE_RAW" and mapping["inputs"]:
            review["findings"].append({
                "decision": "RETAIN_WHOLE",
                "basis": "PROTECTED_ROOT_WHOLE_RAW",
                "protected_output": port,
                "evidence": mapping,
            })
        if mapping is not None and mappings.get(key) is mapping:
            entry = direct.get(key) or _observed_demand(mapping, mappings)
            if entry is not None:
                entries.append(entry)

    review["observed_path_demands"] = {
        "by_protected_output": entries, "by_source": _group_demands(entries),
    }

    coverage = result.get("coverage", {})
    analysis_status = coverage.get("analysis_status")
    if analysis_status == "NO_ANALYZABLE_SQL":
        review["path_demand_status"] = "NO_ANALYZABLE_SQL"
    elif (analysis_status == "ANALYSIS_INCOMPLETE" or coverage.get("parsed") is not True
          or coverage.get("partial") or result["unknowns"] or review["unmatched_protected_outputs"]):
        review["path_demand_status"] = "ANALYSIS_INCOMPLETE"
    elif {_port(entry["protected_output"]) for entry in entries} == {
        _port(port) for port in review["protected_outputs"]
    }:
        review["path_demand_status"] = "OBSERVED"
    elif analysis_status == "NO_JSON_USE_IN_SCOPE":
        review["path_demand_status"] = "NO_JSON_USE_IN_SCOPE"
    else:
        review["path_demand_status"] = "ANALYSIS_INCOMPLETE"

    for use in result["uses"]:
        if use.get("role") in CONTROL_ROLES:
            review["observed_control_uses"].append(use)
        if use.get("kind") == "TUPLE_REQUEST" and use.get("active") is not True:
            review["findings"].append({
                "decision": "NEEDS_PROOF",
                "basis": "TUPLE_SYNTAX_REQUEST",
                "scope": "LOCAL_SQL_ANALYSIS",
                "evidence": use,
            })
    if candidate_keys is not None:
        review["candidate_assessment"] = _candidate_assessment(result, review, mappings, candidate_keys, direct)
        local = _filtered_key_evidence(result, review["protected_outputs"], candidate_keys)
        if local is not None:
            review["observed_candidate_read"] = local
    return review
