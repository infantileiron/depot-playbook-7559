from .conversation import parse, redact, retention_minutes, score_rows, visible


def _citation(row):
    return (row["source"], row["version"], row["section"])


def _groups(rows):
    # Branches assign their own local IDs, so scoring and citation identity
    # rest on (source, version, section). Synced duplicates must not inflate
    # term frequencies or push a clause below the minimum score.
    groups = {}
    for row in rows:
        groups.setdefault(_citation(row), []).append(row)
    merged = []
    for members in groups.values():
        members = sorted(members, key=lambda row: row["id"])
        representative = dict(members[0])
        representative["terms"] = sorted({term for member in members for term in member["terms"]})
        merged.append((representative, members))
    return merged


def _reply(applied, others):
    claims = "、".join(f"{value} 分钟" for value in others if value is not None)
    if applied is not None and claims:
        return (f"各馆同版同段原文不一致，柜台尚未核实。请按 {applied} 分钟把握；"
                f"{claims}的说法未经核实，勿当作保证。")
    return "各馆同版同段原文不一致，柜台尚未核实；请以柜台当面答复为准。"


def _item(representative, members, score, hits, policy):
    label, count = redact(representative["title"], policy["redact_contacts"])
    item = {
        "id": representative["id"], "title": label, "score": score, "matched_terms": hits,
        "citation": {"source": representative["source"], "document_version": representative["version"],
                     "section": representative["section"]},
    }
    if len(members) > 1:
        item["copies"] = len(members)
    passages = sorted({member["passage"] for member in members})
    if len(passages) == 1:
        evidence, redacted = redact(passages[0], policy["redact_contacts"])
        item["passage"] = evidence
        item["redaction_count"] = count + redacted
        return item, False
    variants = []
    for passage in passages:
        evidence, redacted = redact(passage, policy["redact_contacts"])
        count += redacted
        variants.append({"minutes": retention_minutes(passage), "passage": evidence})
    # Unverified conflict: quote the smallest retention window so the visitor can
    # still make the pickup, and never present a larger value as guaranteed.
    variants.sort(key=lambda variant: (variant["minutes"] is None, variant["minutes"] or 0,
                                       variant["passage"]))
    applied = variants[0]
    item["passage"] = applied["passage"]
    item["redaction_count"] = count
    conflict = {"status": "unverified", "variants": variants,
                "reply": _reply(applied["minutes"], [variant["minutes"] for variant in variants[1:]])}
    if applied["minutes"] is not None:
        conflict["applied_minutes"] = applied["minutes"]
    item["conflict"] = conflict
    return item, True


def evaluate(query, records, policy, context):
    tokens, topic, limit = parse(query)
    if not isinstance(policy.get("redact_contacts"), bool):
        raise ValueError("redact_contacts 须为布尔值")
    threshold = policy.get("minimum_score")
    if type(threshold) is not int or not 2 <= threshold <= 24:
        raise ValueError("minimum_score 须为 2 至 24 的整数")
    groups = _groups(visible(records, context))
    ranked = score_rows([representative for representative, _ in groups], tokens, topic, 2)
    ambiguous = topic is None and ranked and len({
        row["topic"] for score, row, _ in ranked if score == ranked[0][0]
    }) > 1
    candidates = [entry for entry in ranked if entry[0] >= threshold]
    if ambiguous or not candidates:
        return {"items": [], "metadata": {"status": "clarify" if ambiguous else "abstain",
                                           "recognized_topic": topic,
                                           "reply": "请补充取件、归还或验收及具体情形。"}}
    members_by_id = {representative["id"]: members for representative, members in groups}
    items = []
    unverified = False
    for score, representative, hits in candidates[:limit]:
        item, conflicted = _item(representative, members_by_id[representative["id"]],
                                 score, hits, policy)
        unverified = unverified or conflicted
        items.append(item)
    metadata = {"status": "cited", "recognized_topic": topic}
    if unverified:
        metadata["unverified"] = True
    return {"items": items, "metadata": metadata}
