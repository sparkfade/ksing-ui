"""Render client configurations from data-only templates (no template execution)."""

import copy
import json
import re
from pathlib import Path

NODES = "${KSING_NODES}"
ALL_TAGS = "${KSING_ALL_TAGS}"
REAL_TAGS = "${KSING_REAL_TAGS}"
MARKERS = {NODES, ALL_TAGS, REAL_TAGS}
SECTIONS = {"singbox": ("outbounds", "tag"), "mihomo": ("proxies", "name")}
MAX_BYTES = 128 * 1024
DEFAULTS = {
    kind: json.loads((Path(__file__).resolve().parent / "templates" / (kind + ".json")).read_text("utf-8"))
    for kind in SECTIONS
}


def validate(kind, template):
    section, label = SECTIONS[kind]
    if not isinstance(template, dict):
        raise ValueError("订阅模板顶层必须是对象")
    try:
        size = len(json.dumps(template, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (RecursionError, ValueError) as exc:
        raise ValueError("订阅模板必须为有效 JSON 数据") from exc
    if size > MAX_BYTES:
        raise ValueError("订阅模板不能超过 128 KiB")
    entries = template.get(section)
    if not isinstance(entries, list) or entries.count(NODES) != 1:
        raise ValueError("%s 列表必须包含一次 %s" % (section, NODES))
    groups = template.get("proxy-groups", []) if kind == "mihomo" else []
    if not isinstance(groups, list):
        raise ValueError("proxy-groups 必须为列表")
    names = set()
    for entry in [item for item in entries if item != NODES] + groups:
        if not isinstance(entry, dict):
            raise ValueError("节点和分组必须为对象")
        name = entry.get(label)
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("节点和分组的 %s 不能为空或重复" % label)
        names.add(name)

    # 标记必须是列表项，不能拼进字符串、作为键或出现在其他字段。
    allowed = {(section, i) for i, item in enumerate(entries) if item == NODES}
    groups_key = "proxy-groups" if kind == "mihomo" else section
    for i, group in enumerate(groups if kind == "mihomo" else entries):
        members = group.get(section) if isinstance(group, dict) else None
        if isinstance(members, list):
            allowed.update((groups_key, i, section, j) for j, item in enumerate(members)
                           if item in (ALL_TAGS, REAL_TAGS))
    pending = [((), template)]
    while pending:
        path, value = pending.pop()
        if len(path) > 48:
            raise ValueError("订阅模板嵌套过深")
        if isinstance(value, dict):
            if any("${KSING_" in key for key in value):
                raise ValueError("订阅占位符不能用作键")
            pending.extend((path + (key,), item) for key, item in value.items())
        elif isinstance(value, list):
            pending.extend((path + (i,), item) for i, item in enumerate(value))
        elif isinstance(value, str) and "${KSING_" in value:
            if path not in allowed or value not in MARKERS:
                raise ValueError("订阅占位符位置或写法错误: %s" % ".".join(map(str, path)))


def _status_template(kind):
    # 无真实节点时不使用定制内容，避免空测速组/远程规则依赖或误从自定义出站直连。
    cfg = copy.deepcopy(DEFAULTS[kind])
    if kind == "singbox":
        cfg["dns"] = {
            "servers": [{"type": "udp", "tag": "local", "server": "223.5.5.5", "server_port": 53}],
            "rules": [], "final": "local", "strategy": "prefer_ipv4", "disable_cache": True,
        }
        cfg.pop("http_clients")
        route = cfg["route"]
        route.pop("default_http_client")
        route["rule_set"] = []
        route["rules"] = route["rules"][:3]
        cfg["outbounds"][0]["outbounds"] = [ALL_TAGS]
        cfg["outbounds"][0].pop("default")
        cfg["outbounds"].pop(1)
    else:
        cfg["dns"]["nameserver"] = ["https://223.6.6.6/dns-query", "https://119.29.29.29/dns-query"]
        cfg["proxy-groups"][0]["proxies"] = [ALL_TAGS]
        cfg["proxy-groups"].pop(1)
        cfg.pop("rule-providers")
        cfg["rules"] = [rule for rule in cfg["rules"] if not rule.startswith("RULE-SET,")]
    return cfg


MIHOMO_RESERVED = {
    "DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE", "GLOBAL",
}


def render(kind, nodes, template=None):
    section, label = SECTIONS[kind]
    status_only = not any(not n.get("socks") for n in nodes)
    if status_only:
        template = _status_template(kind)
    elif template is None:
        template = DEFAULTS[kind]

    static_entries = template[section] + (template.get("proxy-groups", []) if kind == "mihomo" else [])
    used = {entry[label] for entry in static_entries if isinstance(entry, dict)}
    if kind == "mihomo":
        used |= MIHOMO_RESERVED
    dynamic, tags, real_tags = [], [], []
    for i, n in enumerate(nodes):
        name = str(n.get("name") or "node").strip() or "node"
        tag = name
        if tag in used:
            tag = "%s [%s]" % (name, n.get("sid") or i)
        while tag in used:
            tag += "_"
        used.add(tag)
        tags.append(tag)
        if kind == "singbox":
            proxy = {"type": "socks" if n.get("socks") else "anytls", "tag": tag,
                     "server": n["server"], "server_port": n["port"]}
            if not n.get("socks"):
                proxy.update(password=n["password"],
                             tls={"enabled": True, "server_name": n["sni"], "insecure": n["insecure"]})
        else:
            proxy = {"type": "socks5" if n.get("socks") else "anytls", "name": tag,
                     "server": n["server"], "port": n["port"], "udp": True}
            if not n.get("socks"):
                proxy.update(password=n["password"], **{"skip-cert-verify": n["insecure"]})
                if n["sni"]:
                    proxy["sni"] = n["sni"]
        dynamic.append(proxy)
        if not n.get("socks"):
            real_tags.append(tag)

    def expand(value):
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        if isinstance(value, list):
            result = []
            for item in value:
                if item == NODES:
                    result.extend(dynamic)
                elif item == ALL_TAGS:
                    result.extend(tags or ["direct" if kind == "singbox" else "DIRECT"])
                elif item == REAL_TAGS:
                    result.extend(real_tags)
                else:
                    result.append(expand(item))
            return result
        return value

    cfg = expand(template)
    if kind == "singbox":
        if status_only:
            cfg["outbounds"][0]["default"] = cfg["outbounds"][0]["outbounds"][0]
        return json.dumps(cfg, ensure_ascii=False, indent=2)
    # YAML block mapping with JSON-compatible flow values. Escape YAML-only line
    # separators/control characters too, so node labels cannot alter the document.
    def yaml_value(value):
        encoded = json.dumps(value, ensure_ascii=False)
        return re.sub(r"[\x7f-\x9f\u2028\u2029\ufeff]", lambda m: "\\u%04x" % ord(m[0]), encoded)

    lines = ["# ksing-ui 订阅 (mihomo)"]
    for key, value in cfg.items():
        plain_key = re.fullmatch(r"[a-z][a-z0-9-]*", key) and key not in (
            "null", "true", "false", "on", "off", "yes", "no", "y", "n")
        label = key if plain_key else yaml_value(key)
        if isinstance(value, list) and value:
            lines.append(label + ":")
            lines.extend("  - " + yaml_value(item) for item in value)
        else:
            lines.append("%s: %s" % (label, yaml_value(value)))
    return "\n".join(lines) + "\n"
