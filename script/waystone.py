#!/usr/bin/env python3
"""Build and install explicitly configured agent content on this machine."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_INDEX = "generated:knowledge"
DEFAULT_KNOWLEDGE_DESCRIPTION = "查阅本机或工作区的操作说明和已知故障。"
ARTIFACT_CACHE_LIMIT = 10
CHECKOUT_ARTIFACTS_ENV = "WAYSTONE_CHECKOUT_ARTIFACTS"


class WaystoneError(Exception):
    pass


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_hash(root):
    """Hash names, types, file modes, file bytes and symlink targets, not mtimes."""
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise WaystoneError("item directory missing or not a directory: " + str(root))
    rows = []

    def walk(path, relative):
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            rows.append([relative, "link", 0, os.readlink(path)])
        elif stat.S_ISDIR(info.st_mode):
            rows.append([relative, "directory", mode, ""])
            for child in sorted(path.iterdir(), key=lambda p: p.name):
                name = child.name if relative == "." else relative + "/" + child.name
                walk(child, name)
        elif stat.S_ISREG(info.st_mode):
            rows.append([relative, "file", mode, file_hash(path)])
        else:
            raise WaystoneError("unsupported item entry: " + str(path))

    walk(root, ".")
    return hashlib.sha256(encoded(rows)).hexdigest()


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WaystoneError("cannot read JSON " + str(path) + ": " + str(exc)) from exc


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=".waystone-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(encoded(value))
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    os.replace(str(tmp), str(path))


def safe_relative(value):
    p = Path(value)
    if p.is_absolute() or ".." in p.parts:
        raise WaystoneError("expected an item-relative path: " + str(value))
    return p


def declared_relative(value, item_id, field):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise WaystoneError(f"expected an item-relative path for {item_id}/{field}: {value!r}")
    return safe_relative(value)


def single_line(value):
    return isinstance(value, str) and bool(value.strip()) and value.splitlines() == [value]


HARNESS_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


def target_config(name):
    path = Path(name).expanduser()
    if not path.is_file():
        path = ROOT / "targets" / (name + ".json")
    target = load_json(path)
    for key in ("name", "root", "state", "destinations"):
        if key not in target:
            raise WaystoneError("missing target field: " + key)
    if not isinstance(target["name"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", target["name"]):
        raise WaystoneError("invalid target name: " + str(target["name"]))
    for key in ("root", "state"):
        if not Path(target[key]).is_absolute():
            raise WaystoneError("target " + key + " must be an absolute path")
    if "policy_overlays" in target:
        raise WaystoneError("policy_overlays is no longer supported: use policy fragments instead")
    destinations = target["destinations"]
    if not isinstance(destinations, dict):
        raise WaystoneError("target destinations must be an object")
    unknown = set(destinations) - {"policy", "skill", "bin"}
    if unknown:
        raise WaystoneError("unknown destination kind: " + ", ".join(sorted(unknown)))
    for kind in ("policy", "skill"):
        entries = destinations.get(kind, [])
        if not isinstance(entries, list):
            raise WaystoneError("target " + kind + " destinations must be a list")
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"harness", "path"}:
                raise WaystoneError("target " + kind + " destination requires harness and path")
            harness = entry["harness"]
            if not isinstance(harness, str) or not HARNESS_NAME.fullmatch(harness):
                raise WaystoneError("invalid harness name: " + str(harness))
            if harness in seen:
                raise WaystoneError("duplicate harness for " + kind + ": " + harness)
            seen.add(harness)
            if not isinstance(entry["path"], str) or not Path(entry["path"]).is_absolute():
                raise WaystoneError("target " + kind + " destination path must be absolute")
    bin_paths = destinations.get("bin")
    if bin_paths is not None:
        values = [bin_paths] if isinstance(bin_paths, str) else bin_paths
        if (not isinstance(values, list) or any(not isinstance(value, str)
                                                or not Path(value).is_absolute() for value in values)):
            raise WaystoneError("target bin destination must be an absolute path or a list of them")
    target.setdefault("items", {})
    return target


def destination_entries(target, kind):
    """Return configured destinations of one kind, each with an optional harness."""
    value = target["destinations"].get(kind)
    if value is None:
        return []
    if isinstance(value, str):
        return [{"path": value, "harness": None}]
    entries = []
    for entry in value:
        if isinstance(entry, str):
            entries.append({"path": entry, "harness": None})
        elif isinstance(entry, dict):
            entries.append({"path": entry["path"], "harness": entry.get("harness")})
        else:
            raise WaystoneError("invalid destination for: " + kind)
    return entries


def target_harnesses(target):
    names = []
    for kind in ("policy", "skill"):
        for entry in destination_entries(target, kind):
            if entry["harness"] and entry["harness"] not in names:
                names.append(entry["harness"])
    return names


def known_targets():
    directory = ROOT / "targets"
    if not directory.is_dir():
        return set()
    return {path.stem for path in directory.glob("*.json")}


def checked_scope(value, item_id, target_name, known):
    if value == "all":
        return
    if not isinstance(value, list) or any(not isinstance(name, str) or not name for name in value):
        raise WaystoneError("invalid scope: " + item_id)
    unknown = [name for name in value if name != target_name and name not in known]
    if known and unknown:
        raise WaystoneError(item_id + " names unknown targets: " + ", ".join(unknown))


def checked_harnesses(value, item_id, available, other_targets=()):
    if not isinstance(value, list) or not value or any(not isinstance(name, str) for name in value):
        raise WaystoneError("invalid harness list: " + item_id)
    unknown = [name for name in value if name not in available]
    if unknown and len(unknown) < len(value):
        # A shared item can name a harness configured only on another in-scope target.
        for name in sorted(other_targets):
            other = target_config(str(ROOT / "targets" / (name + ".json")))
            other_harnesses = target_harnesses(other)
            unknown = [harness for harness in unknown if harness not in other_harnesses]
            if not unknown:
                break
    if unknown:
        raise WaystoneError(item_id + " names unavailable harnesses: " + ", ".join(unknown))


def item_path(base, item_id):
    if not isinstance(item_id, str):
        raise WaystoneError("item id must be a string")
    parts = item_id.split(":")
    allowed = "abcdefghijklmnopqrstuvwxyz0123456789-_"
    if len(parts) != 2 or any(not part or any(c not in allowed for c in part) for part in parts):
        raise WaystoneError("invalid item id: " + item_id)
    return Path(base).joinpath(*parts)


def discover_items(target):
    known = {}
    selected = []
    target_names = known_targets()
    available_harnesses = target_harnesses(target)
    for path in sorted((ROOT / "items").glob("*/*/ITEM.json")):
        item = load_json(path)
        if not isinstance(item, dict) or "id" not in item:
            raise WaystoneError("item metadata requires an id: " + str(path))
        item_id = item["id"]
        if item_id in (KNOWLEDGE_INDEX, "skill:knowledge"):
            raise WaystoneError("the knowledge skill is generated by Waystone: " + item_id)
        if path.parent != item_path(ROOT / "items", item_id):
            raise WaystoneError("item id does not match its directory: " + item_id)
        if item_id in known:
            raise WaystoneError("duplicate item id: " + item_id)
        requires = item.get("requires", [])
        if not isinstance(requires, list) or any(not isinstance(value, str) for value in requires):
            raise WaystoneError("invalid dependencies: " + item_id)
        for key in ("install", "checks", "item_links"):
            entries = item.get(key, [])
            if not isinstance(entries, list) or any(not isinstance(value, dict) for value in entries):
                raise WaystoneError("invalid " + key + ": " + item_id)
        if not isinstance(item.get("generated", {}), dict):
            raise WaystoneError("invalid generated files: " + item_id)
        defaults = item.get("target_defaults", {})
        if not isinstance(defaults, dict):
            raise WaystoneError("invalid target defaults: " + item_id)
        if "local_source" in defaults:
            raise WaystoneError("local_source must be registered in the target configuration: " + item_id)
        if "guide" in item:
            declared_relative(item["guide"], item_id, "guide")
        if "private" in item and item["private"] not in ("directories", "all"):
            raise WaystoneError("invalid private item mode: " + item_id)
        if item_id.startswith("knowledge:"):
            spec = item.get("knowledge")
            if (not isinstance(spec, dict)
                    or any(not single_line(spec.get(key)) for key in ("title", "description", "topic"))):
                raise WaystoneError("knowledge requires a single-line title, description and topic: " + item_id)
            if "symptom" in spec and not single_line(spec["symptom"]):
                raise WaystoneError("knowledge symptom must be a nonempty single line: " + item_id)
            sections = spec.get("symptoms", [])
            if (not isinstance(sections, list)
                    or any(not isinstance(section, dict) or set(section) != {"text", "anchor"}
                           or not single_line(section["text"]) or not isinstance(section["anchor"], str)
                           or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", section["anchor"])
                           for section in sections)):
                raise WaystoneError("knowledge symptoms require text and a lowercase anchor: " + item_id)
            if any(item.get(key) for key in ("install", "generated", "item_links")):
                raise WaystoneError("knowledge items contain one Markdown card: " + item_id)
        item["_source"] = path.parent
        known[item_id] = item
        scope = item.get("scope", "all")
        checked_scope(scope, item_id, target["name"], target_names)
        if scope == "all" or target["name"] in scope:
            if item.get("harness") is not None:
                in_scope = target_names if scope == "all" else target_names.intersection(scope)
                checked_harnesses(item["harness"], item_id, available_harnesses,
                                  in_scope - {target["name"]})
            selected.append(item)
    if not known:
        raise WaystoneError("no ITEM.json files found in items/<type>/<name>")
    unknown = set(target.get("items", {})) - set(known)
    if unknown:
        raise WaystoneError("unknown target items: " + ", ".join(sorted(unknown)))
    selected_ids = {item["id"] for item in selected}
    for item in selected:
        missing = set(item.get("requires", [])) - selected_ids
        if missing:
            raise WaystoneError(item["id"] + " requires items unavailable for this target: " + ", ".join(sorted(missing)))
    return list(known.values()), selected


def generated_path(item_dir, name, create_parents=False):
    relative = safe_relative(name)
    if not relative.parts:
        raise WaystoneError("generated file path is empty")
    path = item_dir
    for index, part in enumerate(relative.parts):
        path = path / part
        if path.is_symlink():
            raise WaystoneError("generated file path passes through a symlink: " + name)
        if index < len(relative.parts) - 1 and not path.exists() and create_parents:
            path.mkdir()
            path.chmod(0o755)
    return path


def item_target_values(item, target):
    item_id = item["id"]
    values = target.get("items", {}).get(item_id, {})
    if not isinstance(values, dict):
        raise WaystoneError("target item configuration must be an object: " + item_id)
    return {**item.get("target_defaults", {}), **values}


def generate_files(item_dir, item, values):
    generated = item.get("generated", {})
    for name, spec in generated.items():
        dest = generated_path(item_dir, name, create_parents=True)
        if "from_target" in spec:
            key = spec["from_target"]
            if key not in values:
                raise WaystoneError("target value missing: " + key)
            if spec.get("format") == "line" and isinstance(values[key], str):
                data = (values[key] + "\n").encode("utf-8")
            elif spec.get("format") == "absolute_path":
                path = target_path(values, key, item["id"])
                data = (str(path) + "\n").encode("utf-8")
            elif spec.get("format") == "json":
                data = encoded(values[key])
            else:
                raise WaystoneError("invalid target value format: " + name)
        elif "text" in spec:
            data = spec["text"].encode("utf-8")
        elif "json" in spec:
            data = encoded(spec["json"])
        elif "concat" in spec:
            chunks = []
            for part in spec["concat"]:
                if "file" in part:
                    chunks.append(generated_path(item_dir, part["file"]).read_bytes())
                else:
                    chunks.append(part["text"].encode("utf-8"))
            data = b"".join(chunks)
        else:
            raise WaystoneError("unknown generated file format: " + name)
        dest.write_bytes(data)
        dest.chmod(int(spec.get("mode", "0644"), 8))


def make_item_private(item_dir, mode):
    for directory, _, names in os.walk(item_dir):
        path = Path(directory)
        path.chmod(0o700)
        if mode == "all":
            for name in names:
                file = path / name
                if not file.is_symlink():
                    file.chmod(stat.S_IMODE(file.stat().st_mode) & 0o700)


def entry_relative(item_id, entry, harness):
    """Resolve an install entry's source path, expanding {harness} per destination."""
    raw = entry.get("from", ".")
    if "{" in raw:
        if harness is None:
            raise WaystoneError("entry uses {harness} without a harness destination: " + item_id)
        try:
            raw = raw.format(harness=harness)
        except (KeyError, IndexError, ValueError) as exc:
            raise WaystoneError("invalid entry template for " + item_id + ": " + raw) from exc
    return safe_relative(raw)


def render_policy(item_id, output, spec, target, harnesses):
    """Assemble one policy file per harness from the declared template and fragments."""
    if not isinstance(spec, dict) or set(spec) != {"slots", "fragments"}:
        raise WaystoneError("policy requires slots and fragments: " + item_id)
    local_targets = known_targets()
    slots = spec["slots"]
    if (not isinstance(slots, list) or not slots
            or any(not isinstance(slot, str) or not slot for slot in slots)
            or len(set(slots)) != len(slots)):
        raise WaystoneError("policy slots must be unique names: " + item_id)
    fragments = spec["fragments"]
    if not isinstance(fragments, dict) or not fragments:
        raise WaystoneError("policy fragments must be a non-empty object: " + item_id)
    parsed = []
    for name, meta in fragments.items():
        label = item_id + "/" + str(name)
        if not isinstance(meta, dict) or set(meta) - {"slot", "scope", "harness", "order"}:
            raise WaystoneError("invalid policy fragment metadata: " + label)
        slot = meta.get("slot")
        if slot not in slots:
            raise WaystoneError("unknown policy slot for " + label + ": " + str(slot))
        order = meta.get("order", 0)
        if not isinstance(order, int) or isinstance(order, bool):
            raise WaystoneError("policy fragment order must be an integer: " + label)
        if "harness" in meta:
            checked_harnesses(meta["harness"], label, harnesses)
        path = safe_relative(name)
        source = output / path
        if not source.is_file() or source.is_symlink():
            raise WaystoneError("policy fragment is missing: " + label)
        try:
            text = source.read_text(encoding="utf-8").rstrip()
        except UnicodeDecodeError as exc:
            raise WaystoneError("policy fragment must be UTF-8: " + label) from exc
        if not text:
            raise WaystoneError("policy fragment is empty: " + label)
        scope = meta.get("scope", "all")
        checked_scope(scope, label, target["name"], local_targets)
        parsed.append({"slot": slot, "order": order, "name": str(name),
                       "scope": scope,
                       "harness": meta.get("harness"), "text": text})
    for harness in harnesses:
        chunks = []
        for slot in slots:
            group = [fragment for fragment in parsed
                     if fragment["slot"] == slot
                     and (fragment["scope"] == "all" or target["name"] in fragment["scope"])
                     and (fragment["harness"] is None or harness in fragment["harness"])]
            chunks.extend(fragment["text"] for fragment in sorted(group, key=lambda f: (f["order"], f["name"])))
        if not chunks:
            raise WaystoneError("policy has no fragments for harness " + harness + ": " + item_id)
        rendered = generated_path(output, "rendered/" + harness + ".md", create_parents=True)
        rendered.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
        rendered.chmod(0o600)


def target_path(values, key, item_id):
    path = values.get(key)
    if not single_line(path) or "\0" in path or not Path(path).is_absolute():
        raise WaystoneError("expected absolute target path for " + item_id + "/" + key)
    return Path(path)


def target_check(check, values, item_id, stage_items, installed):
    kind = check["as"]
    if kind not in ("executable", "file", "json-value"):
        raise WaystoneError("invalid target check: " + item_id + "/" + kind)
    fields, key = values, check["from_target"]
    if "prefer_from_object" in check:
        selector = check["prefer_from_object"]
        if not isinstance(selector, list) or len(selector) != 2 or not all(map(single_line, selector)):
            raise WaystoneError("invalid prefer_from_object path for " + item_id)
        section, field = selector
        nested = values.get(section)
        if isinstance(nested, dict) and field in nested:
            fields, key = nested, field
    result = {"as": kind, "path": str(target_path(fields, key, item_id))}
    if kind == "json-value":
        keys = check["keys"]
        if not isinstance(keys, list) or not keys or any(type(key) not in (int, str) for key in keys):
            raise WaystoneError("invalid JSON check path for " + item_id)
        sources = [key for key in ("equals_target", "equals", "equals_installed") if key in check]
        if len(sources) != 1:
            raise WaystoneError(f"JSON check for {item_id} requires exactly one of "
                                "equals_target, equals, or equals_installed")
        source = sources[0]
        expected = check[source]
        if source == "equals_target":
            expected = values[expected]
        elif source == "equals_installed":
            relative = declared_relative(expected, item_id, source)
            staged = item_path(stage_items, item_id) / relative
            if not staged.exists() or not staged.resolve().is_relative_to(stage_items.resolve()):
                raise WaystoneError(f"equals_installed path must exist in the staged item: {item_id}/{relative}")
            expected = str(installed / relative)
        result.update({"keys": keys, "equals": expected})
    return result


def check_available(check):
    path = Path(check["path"])
    if not path.is_file():
        return False
    if check["as"] == "executable":
        return os.access(path, os.X_OK)
    if check["as"] == "json-value":
        try:
            actual = load_json(path)
            for key in check["keys"]:
                actual = actual[key]
        except (WaystoneError, KeyError, IndexError, TypeError):
            return False
        return actual == check["equals"]
    return True


def knowledge_cards(selected):
    return [item for item in selected if item["id"].startswith("knowledge:")]


def index_symptom(text, link):
    """Render one known-fault row; the arrow closes the symptom instead of a period."""
    return "- " + text.rstrip().rstrip("。.") + " → " + link


def render_knowledge_skill(stage, cards, description):
    """Generate the harness entry from the cards selected for this target."""
    if not single_line(description) or len(description) > 1024:
        raise WaystoneError("knowledge_description must be a nonempty single line of up to 1024 characters")
    skill_dir = item_path(stage / "items", KNOWLEDGE_INDEX)
    skill_dir.mkdir(parents=True)
    topics = {}
    symptoms = []
    for item in cards:
        card = item["knowledge"]
        filename = item["id"].split(":", 1)[1] + ".md"
        reference = "references/" + filename
        card_dir = item_path(stage / "items", item["id"])
        dest = generated_path(skill_dir, reference, create_parents=True)
        dest.symlink_to(os.path.relpath(card_dir / filename, dest.parent))
        title = card["title"]
        title = title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        url = quote(reference, safe="/")
        link = f"[{title}]({url})"
        topics.setdefault(card["topic"], []).append("- " + link + " — " + card["description"])
        if "symptom" in card:
            symptoms.append(index_symptom(card["symptom"], link))
        for section in card.get("symptoms", []):
            symptoms.append(index_symptom(section["text"], f"[{title}]({url}#{section['anchor']})"))
    frontmatter = "---\nname: knowledge\ndescription: " + json.dumps(description, ensure_ascii=False) + "\n---"
    sections = [frontmatter, "# 知识卡",
                "根据任务或报错选择条目，按需读卡片或对应小节。"]
    if symptoms:
        sections.extend(["## 已知故障", "\n".join(symptoms)])
    sections.append("## 按任务查找")
    for topic in sorted(topics, key=str.casefold):
        sections.extend(["### " + topic, "\n".join(topics[topic])])
    index = generated_path(skill_dir, "SKILL.md", create_parents=True)
    index.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    index.chmod(0o644)


def copy_knowledge_card(item_id, source, local, output):
    filename = item_id.split(":", 1)[1] + ".md"
    expected = [] if local is not None else [filename]
    if sorted(path.name for path in source.iterdir() if path.name != "ITEM.json") != expected:
        expected_name = "only ITEM.json" if local is not None else filename
        raise WaystoneError(f"expected {expected_name} for {item_id}")
    card_file = Path(local) if local is not None else source / filename
    if not card_file.is_file() or card_file.is_symlink():
        raise WaystoneError("missing Markdown source for " + item_id + ": " + str(card_file))
    output.mkdir()
    dest = output / filename
    data = card_file.read_bytes()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WaystoneError("Markdown source must be UTF-8 for " + item_id + ": " + str(card_file)) from exc
    dest.write_bytes(data)
    dest.chmod(0o600 if local is not None else 0o644)


def stage_item(item, output, target, harnesses):
    item_id = item["id"]
    source = item["_source"]
    values = item_target_values(item, target)
    local = values.get("local_source")
    output.parent.mkdir(parents=True, exist_ok=True)
    if local is not None and (not isinstance(local, str) or not Path(local).is_absolute()):
        raise WaystoneError("local source must be an absolute path for " + item_id)
    if item_id.startswith("knowledge:"):
        copy_knowledge_card(item_id, source, local, output)
        return
    if local is not None:
        local_dir = Path(local)
        if not local_dir.is_dir() or local_dir.is_symlink():
            raise WaystoneError("missing local source directory for " + item_id + ": " + local)
        if any(path.name != "ITEM.json" for path in source.iterdir()):
            raise WaystoneError("registered local source requires only ITEM.json in the package: " + item_id)
        source = local_dir

    def omit_metadata(directory, _names):
        return [".git"] + (["ITEM.json"] if Path(directory) == source else [])

    shutil.copytree(source, output, symlinks=True, ignore=omit_metadata)
    generate_files(output, item, values)
    if "policy" in item:
        render_policy(item_id, output, item["policy"], target, harnesses)


def create_item_links(stage_items, selected):
    for item in selected:
        output = item_path(stage_items, item["id"])
        for link in item.get("item_links", []):
            dependency = link["item"]
            if dependency not in item.get("requires", []):
                raise WaystoneError(item["id"] + " must require linked item: " + dependency)
            source = item_path(stage_items, dependency) / safe_relative(link["from"])
            if not source.exists():
                raise WaystoneError("linked item file is missing: " + dependency + "/" + link["from"])
            dest = generated_path(output, link["path"], create_parents=True)
            if exists(dest):
                raise WaystoneError("item link path already exists: " + item["id"] + "/" + link["path"])
            dest.symlink_to(os.path.relpath(source, dest.parent))


def iter_install_links(item, output, target, harnesses, values):
    item_id = item["id"]
    allowed = set(harnesses if item.get("harness") is None else item["harness"])
    for entry in item.get("install", []):
        kind = entry["as"]
        if kind not in ("policy", "skill", "bin", "link"):
            raise WaystoneError("unknown installation type: " + kind)
        if kind == "link":
            roots = [{"path": str(target_path(values, entry["to_target"], item_id)), "harness": None}]
        else:
            roots = destination_entries(target, kind)
        if not roots:
            raise WaystoneError("no valid destinations for: " + kind)
        roots = [root for root in roots if root["harness"] is None or root["harness"] in allowed]
        if not roots:
            raise WaystoneError(item_id + " has no " + kind + " destination for harness "
                                + ", ".join(sorted(allowed)))
        external = (target_path(values, entry["from_target"], item_id)
                    if kind == "link" and "from_target" in entry else None)
        if external is not None and not external.is_file():
            raise WaystoneError("entry source is missing for " + item_id + ": " + str(external))
        for root in roots:
            inside = entry_relative(item_id, entry, root["harness"])
            staged = output / inside
            if external is None and not staged.exists():
                raise WaystoneError("entry target is missing: " + item_id + "/" + str(inside))
            if kind == "skill" and not (staged / "SKILL.md").is_file():
                raise WaystoneError("skill entry is missing SKILL.md: " + item_id)
            if kind == "bin" and (not staged.is_file() or not staged.stat().st_mode & 0o111):
                raise WaystoneError("bin entry is not executable: " + item_id + "/" + str(inside))
            dest = Path(root["path"])
            if not dest.is_absolute():
                raise WaystoneError("entry path must be absolute: " + str(dest))
            if kind not in ("policy", "link"):
                dest = dest / safe_relative(entry.get("name", item_id.split(":", 1)[1]))
            installed = item_path(Path(target["root"]) / "items", item_id) / inside
            yield {"path": str(dest), "to": str(external if external is not None else installed)}


def finalize_items(selected, stage_items, target, harnesses):
    """Apply final permissions and describe the staged items in the manifest."""
    items = {}
    used_links = set()
    for item in selected:
        item_id = item["id"]
        output = item_path(stage_items, item_id)
        installed = item_path(Path(target["root"]) / "items", item_id)
        if "private" in item:
            make_item_private(output, item["private"])
        values = item_target_values(item, target)
        checks = [target_check(check, values, item_id, stage_items, installed) for check in item.get("checks", [])]
        links = []
        for link in iter_install_links(item, output, target, harnesses, values):
            if link["path"] in used_links:
                raise WaystoneError("two items claim the same entry: " + link["path"])
            used_links.add(link["path"])
            links.append(link)
        items[item_id] = {"digest": tree_hash(output), "links": sorted(links, key=lambda link: link["path"]),
                          "requires": item.get("requires", []), "checks": checks}
        if "guide" in item:
            relative = safe_relative(item["guide"])
            guide = output / relative
            if guide.is_symlink() or not guide.is_file() or not guide.resolve().is_relative_to(output.resolve()):
                raise WaystoneError(f"guide must be a regular file in the staged item: {item_id}/{relative}")
            items[item_id]["guide"] = str(installed / relative)
        if "local_source" in values:
            items[item_id]["local_source"] = values["local_source"]
    return items


def render(target, stage):
    harnesses = target_harnesses(target)
    all_items, selected = discover_items(target)
    source_rows = [[item["id"], tree_hash(item["_source"])]
                   for item in all_items if item.get("scope", "all") == "all"]
    content_id = hashlib.sha256(encoded(sorted(source_rows))).hexdigest()[:24]

    stage_items = stage / "items"
    for item in selected:
        stage_item(item, item_path(stage_items, item["id"]), target, harnesses)
    create_item_links(stage_items, selected)
    cards = knowledge_cards(selected)
    if cards:
        render_knowledge_skill(stage, cards, target.get("knowledge_description", DEFAULT_KNOWLEDGE_DESCRIPTION))
        selected.append({"id": KNOWLEDGE_INDEX, "requires": [card["id"] for card in cards],
                         "install": [{"as": "skill", "name": "knowledge"}]})

    items = finalize_items(selected, stage_items, target, harnesses)
    artifact_id = artifact_identity(items)
    manifest = {"schema": 1, "target": target["name"], "content_id": content_id,
                "artifact_id": artifact_id, "items": items}
    wanted(manifest, None)
    # A cached artifact is identified by its actual outputs.  An unrelated
    # shared source can change content_id without changing these outputs.
    (stage / "manifest.json").write_bytes(encoded({k: v for k, v in manifest.items() if k != "content_id"}))
    return manifest


def artifact_identity(items):
    return hashlib.sha256(encoded({"items": items})).hexdigest()[:24]


def build_cache(target):
    return ROOT / "artifacts" / target["name"]


def installed_cache(target):
    return Path(target["root"]) / "artifacts"


def build_cache_lock(cache):
    return cache.with_name("." + cache.name + ".lock")


def installed_cache_lock(target):
    return Path(target["state"]) / "artifacts.lock"


@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def store_artifact(stage, cache, manifest):
    destination = cache / manifest["artifact_id"]
    if cache.is_symlink() or destination.is_symlink():
        raise WaystoneError("artifact cache must use real directories: " + str(destination))
    if destination.exists():
        check_artifact(destination, manifest)
    else:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache, prefix=".incoming-") as temp:
            incoming = Path(temp) / "artifact"
            shutil.copytree(stage, incoming, symlinks=True)
            incoming.rename(destination)
    return destination


def prune_artifact_cache(cache, target_name, *, dry_run=False, current=None):
    if cache.is_symlink():
        raise WaystoneError("artifact cache must be a real directory: " + str(cache))
    candidates = []
    for path in cache.iterdir():
        if not re.fullmatch(r"[0-9a-f]{24}", path.name) or path.is_symlink() or not path.is_dir():
            continue
        manifest = path / "manifest.json"
        items = path / "items"
        if manifest.is_symlink() or not manifest.is_file() or items.is_symlink() or not items.is_dir():
            continue
        try:
            record = load_json(manifest)
        except WaystoneError:
            continue
        if (isinstance(record, dict) and record.get("schema") == 1 and record.get("target") == target_name
                and record.get("artifact_id") == path.name and isinstance(record.get("items"), dict)
                and artifact_identity(record["items"]) == path.name):
            candidates.append((path.name == current, manifest.stat().st_mtime_ns, path.name))
    ordered = [name for _, _, name in sorted(candidates, reverse=True)]
    keep = ordered[:ARTIFACT_CACHE_LIMIT]
    discard = ordered[ARTIFACT_CACHE_LIMIT:]
    if not dry_run:
        for name in discard:
            shutil.rmtree(cache / name)
    return {"path": str(cache), "kept": keep, "would_remove" if dry_run else "removed": discard}


def prune_artifacts(target, dry_run=False):
    caches = {}
    source = checkout_cache(target)
    for kind, cache, lock in (("build", source, build_cache_lock(source)),
                              ("installed", installed_cache(target), installed_cache_lock(target))):
        result = prune_existing_cache(cache, lock, target["name"], dry_run=dry_run)
        if result is not None:
            caches[kind] = result
    return {"target": target["name"], "caches": caches}


def checkout_cache(target):
    checkout = os.environ.get(CHECKOUT_ARTIFACTS_ENV)
    return Path(checkout) / target["name"] if checkout else build_cache(target)


def prune_existing_cache(cache, lock, target_name, *, dry_run=False):
    if cache.exists() or cache.is_symlink():
        with locked(lock):
            return prune_artifact_cache(cache, target_name, dry_run=dry_run)
    return None


def warn_cache_failure(cache, exc):
    print("waystone: artifact cache maintenance failed for " + str(cache) + ": " + str(exc), file=sys.stderr)


def refresh_artifact_cache(artifact, target_name):
    try:
        os.utime(artifact / "manifest.json", None)
        prune_artifact_cache(artifact.parent, target_name, current=artifact.name)
    except (OSError, WaystoneError) as exc:
        warn_cache_failure(artifact.parent, exc)


@contextmanager
def cached_build(target):
    with tempfile.TemporaryDirectory(prefix="waystone-build-") as temp:
        stage = Path(temp) / "artifact"
        stage.mkdir()
        manifest = render(target, stage)
        cache = build_cache(target)
        with locked(build_cache_lock(cache)):
            destination = store_artifact(stage, cache, manifest)
            yield destination, manifest
            refresh_artifact_cache(destination, target["name"])


def cache_build(target):
    with cached_build(target) as result:
        return result


def check_artifact(path, manifest):
    manifest_path = path / "manifest.json"
    if manifest_path.is_symlink():
        raise WaystoneError("artifact manifest must be a regular file: " + str(manifest_path))
    recorded = load_json(manifest_path)
    recorded.pop("content_id", None)  # accept early local build caches
    expected = {k: v for k, v in manifest.items() if k != "content_id"}
    if recorded != expected:
        raise WaystoneError("artifact cache manifest differs: " + str(path))
    for item_id, item in manifest["items"].items():
        if tree_hash(item_path(path / "items", item_id)) != item["digest"]:
            raise WaystoneError("artifact cache item differs: " + item_id)


def receipt_path(target):
    return Path(target["state"]) / "receipt.json"


def read_receipt(target):
    path = receipt_path(target)
    return load_json(path) if path.exists() else {"schema": 1, "target": target["name"], "items": {}}


def source_revision():
    marker = ROOT / ".waystone-revision"
    if not marker.exists():
        return None
    revision = marker.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise WaystoneError("invalid staged source revision")
    return revision


def link_matches(link):
    path = Path(link["path"])
    if not path.is_symlink():
        return False
    value = Path(os.readlink(path))
    if not value.is_absolute():
        value = path.parent / value
    return os.path.normpath(str(value)) == os.path.normpath(link["to"])


def exists(path):
    return os.path.lexists(str(path))


def wanted(manifest, chosen):
    if chosen and chosen not in manifest["items"]:
        raise WaystoneError("item is not enabled for this target: " + chosen)
    ordered = []
    visiting = set()
    done = set()

    def visit(item_id):
        if item_id in done:
            return
        if item_id in visiting:
            raise WaystoneError("cyclic item dependency: " + item_id)
        visiting.add(item_id)
        for dependency in manifest["items"][item_id].get("requires", []):
            visit(dependency)
        visiting.remove(item_id)
        done.add(item_id)
        ordered.append(item_id)

    if chosen and chosen.startswith("knowledge:") and KNOWLEDGE_INDEX in manifest["items"]:
        chosen = KNOWLEDGE_INDEX
    for item_id in [chosen] if chosen else sorted(manifest["items"]):
        visit(item_id)
    return ordered


def inspect(target, manifest, chosen=None, *, receipt=None):
    if receipt is None:
        receipt = read_receipt(target)
    results = []
    for item_id in wanted(manifest, chosen):
        desired = manifest["items"][item_id]
        old = receipt["items"].get(item_id)
        path = item_path(Path(target["root"]) / "items", item_id)
        info = {"item": item_id, "requires": desired.get("requires", [])}
        if old and old["owner"] == "local":
            info["action"] = ("local: keep" if path.is_dir() and not path.is_symlink()
                              else "conflict: locally maintained item missing")
            info["entry_problems"] = [link["path"] for link in old.get("links", []) if not link_matches(link)]
        elif old:
            if not path.is_dir() or tree_hash(path) != old["baseline"]:
                info["action"] = "conflict: unmarked local change or missing item"
            elif any(not link_matches(link) for link in old.get("links", [])):
                info["action"] = "conflict: managed entry changed"
            elif old["baseline"] != desired["digest"] or old.get("links", []) != desired["links"]:
                info["action"] = "update"
            else:
                info["action"] = "unchanged"
        elif exists(path):
            info["action"] = "conflict: unrecorded item exists"
        else:
            info["action"] = "install"
        info["check_problems"] = [check["path"] for check in desired.get("checks", [])
                                  if info["action"] != "local: keep" and check["as"] != "json-value"
                                  and not check_available(check)]
        owned = {link["path"] for link in old.get("links", [])} if old else set()
        info["occupied_entries"] = [link["path"] for link in desired["links"]
                                    if exists(link["path"]) and not link_matches(link)
                                    and link["path"] not in owned]
        results.append(info)
    return results


def timestamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def platform_matches(target):
    return not target.get("platform") or target["platform"] == sys.platform


def occupied_install_paths(plan):
    return sorted({path for row in plan if row["action"] != "local: keep"
                   for path in row["occupied_entries"]})


def apply(target, chosen=None, takeover=False):
    if not platform_matches(target):
        raise WaystoneError("target platform does not match this machine")
    revision = source_revision()
    with locked(installed_cache_lock(target)):
        with cached_build(target) as (artifact, manifest):
            plan, occupied = inspect_apply(target, manifest, chosen, takeover)
            target_artifact = store_artifact(artifact, installed_cache(target), manifest)
        result = install_artifact(target, target_artifact, manifest, plan, occupied, revision, takeover)
        refresh_artifact_cache(target_artifact, target["name"])
    if os.environ.get(CHECKOUT_ARTIFACTS_ENV):
        cache = checkout_cache(target)
        try:
            prune_existing_cache(cache, build_cache_lock(cache), target["name"])
        except (OSError, WaystoneError) as exc:
            warn_cache_failure(cache, exc)
    return result


def inspect_apply(target, manifest, chosen, takeover):
    plan = inspect(target, manifest, chosen)
    errors = [p["item"] + ": " + p["action"] for p in plan if p["action"].startswith("conflict")]
    for row in plan:
        for check in manifest["items"][row["item"]]["checks"]:
            if check["path"] in row["check_problems"] and check["as"] != "json-value":
                reason = "executable unavailable" if check["as"] == "executable" else "required file missing"
                errors.append(row["item"] + ": " + reason + ": " + check["path"])
    occupied = occupied_install_paths(plan)
    if errors:
        raise WaystoneError("; ".join(errors))
    if occupied and not takeover:
        raise WaystoneError("existing entries require --takeover: " + ", ".join(occupied))
    return plan, occupied


def install_artifact(target, target_artifact, manifest, plan, occupied, revision, takeover):
    receipt = read_receipt(target)
    backup = None
    links = {link["path"]: link["to"] for p in plan if p["action"] != "local: keep"
             for link in manifest["items"][p["item"]]["links"]}
    created = [{"path": path, "to": to} for path, to in sorted(links.items()) if not exists(path)]
    if takeover and (occupied or created):
        backup = Path(target["state"]) / "backups" / timestamp()
        backup.mkdir(parents=True)
        saved = [{"path": name, "saved_as": str(backup / str(index)), "installed_link": links[name]}
                 for index, name in enumerate(occupied)]
        save_json(backup / "manifest.json", {"target": target["name"], "entries": saved,
                                             "created_entries": created})
        print("waystone: takeover backup mapping: " + str(backup), file=sys.stderr)
        try:
            for entry in saved:
                shutil.move(entry["path"], entry["saved_as"])
        except OSError as exc:
            raise WaystoneError("takeover interrupted; backup mapping is at " + str(backup)) from exc
    changes = []
    for row in plan:
        item_id = row["item"]
        desired = manifest["items"][item_id]
        old = receipt["items"].get(item_id)
        if old and old["owner"] == "local":
            changes.append({"item": item_id, "action": "local: kept"})
            continue
        item_dir = item_path(Path(target["root"]) / "items", item_id)
        item_dir.parent.mkdir(parents=True, exist_ok=True)
        if old and tree_hash(item_dir) == desired["digest"]:
            action = "unchanged"
        else:
            if item_dir.exists():
                shutil.rmtree(str(item_dir))
            shutil.copytree(str(item_path(target_artifact / "items", item_id)), str(item_dir), symlinks=True)
            action = "installed" if not old else "updated"
        for old_link in old.get("links", []) if old else []:
            if old_link not in desired["links"] and link_matches(old_link):
                Path(old_link["path"]).unlink()
        for link in desired["links"]:
            if not link_matches(link):
                path = Path(link["path"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(link["to"])
        receipt["items"][item_id] = {"owner": "package", "baseline": desired["digest"],
                                      "artifact_id": manifest["artifact_id"], "links": desired["links"],
                                      "source_revision": revision}
        changes.append({"item": item_id, "action": action})
    # An item-only apply does not imply that all items match this artifact.
    receipt["last_applied_content_id"] = manifest["content_id"]
    receipt["last_applied_artifact_id"] = manifest["artifact_id"]
    receipt["updated_at"] = timestamp()
    save_json(receipt_path(target), receipt)
    return {"target": target["name"], "artifact_id": manifest["artifact_id"],
            "source_revision": revision, "changes": changes, "backup": str(backup) if backup else None}


def retire(target, item_id, archive_managed=False):
    """Archive an obsolete receipt, optionally taking its unchanged installation out of service."""
    _, selected = discover_items(target)
    if (any(item["id"] == item_id for item in selected)
            or (item_id == KNOWLEDGE_INDEX and knowledge_cards(selected))):
        raise WaystoneError("item is still enabled: " + item_id)
    receipt = read_receipt(target)
    item = receipt["items"].get(item_id)
    if not item or item["owner"] != "package":
        raise WaystoneError("expected an obsolete package-owned receipt item: " + item_id)
    remaining = [link for link in item["links"] if link_matches(link)]
    if remaining and not archive_managed:
        raise WaystoneError("obsolete item still owns entries: " + ", ".join(link["path"] for link in remaining))
    active = None
    if archive_managed:
        active = item_path(Path(target["root"]) / "items", item_id)
        if not exists(active):
            active = None
        elif active.is_symlink() or not active.is_dir() or tree_hash(active) != item.get("baseline"):
            raise WaystoneError("obsolete item has unmarked local changes: " + item_id)
    backup = Path(target["state"]) / "backups" / (timestamp() + "-retire") / "receipt.json"
    save_json(backup, receipt)
    archived_item = backup.parent / "item" if active is not None else None
    if archive_managed:
        save_json(backup.parent / "manifest.json", {
            "item": item_id, "original_item": str(active) if active is not None else None,
            "entries": remaining,
        })
    unlinked = []
    try:
        if active is not None:
            shutil.move(str(active), str(archived_item))
        for link in remaining:
            if link_matches(link):
                Path(link["path"]).unlink()
                unlinked.append(link["path"])
        del receipt["items"][item_id]
        save_json(receipt_path(target), receipt)
    except OSError as exc:
        raise WaystoneError("retirement interrupted; backup is at " + str(backup.parent) + ": " + str(exc)) from exc
    return {"target": target["name"], "retired": item_id, "receipt_backup": str(backup),
            "archived_item": str(archived_item) if archived_item is not None else None,
            "unlinked_entries": unlinked}


def mark_local(target, item_id, note):
    if item_id == KNOWLEDGE_INDEX:
        raise WaystoneError("edit the card sources and rebuild the generated knowledge index")
    receipt = read_receipt(target)
    item = receipt["items"].get(item_id)
    if not item:
        raise WaystoneError("item is not installed: " + item_id)
    path = item_path(Path(target["root"]) / "items", item_id)
    item["owner"] = "local"
    item["local_digest"] = tree_hash(path)
    item["changed_at"] = timestamp()
    item["note"] = note
    save_json(receipt_path(target), receipt)
    return {"target": target["name"], "item": item_id, "owner": "local",
            "baseline": item["baseline"], "local_digest": item["local_digest"]}


def mark_package(target, item_id):
    receipt = read_receipt(target)
    old = receipt["items"].get(item_id)
    if not old or old["owner"] != "local":
        raise WaystoneError("item is not locally maintained: " + item_id)
    with tempfile.TemporaryDirectory(prefix="waystone-plan-") as temp:
        stage = Path(temp) / "artifact"
        stage.mkdir()
        manifest = render(target, stage)
        if item_id not in manifest["items"]:
            raise WaystoneError("item is no longer in the target: " + item_id)
        desired = manifest["items"][item_id]
        path = item_path(Path(target["root"]) / "items", item_id)
        if tree_hash(path) != desired["digest"] or any(not link_matches(x) for x in desired["links"]):
            raise WaystoneError("local item or entries differ from the current package; review them first")
        receipt["items"][item_id] = {"owner": "package", "baseline": desired["digest"],
                                      "artifact_id": manifest["artifact_id"], "links": desired["links"],
                                      "source_revision": source_revision()}
        save_json(receipt_path(target), receipt)
        return {"target": target["name"], "item": item_id, "owner": "package"}


def status(target, manifest, *, receipt=None):
    if receipt is None:
        receipt = read_receipt(target)
    plan = inspect(target, manifest, receipt=receipt)
    entries = []
    for info in plan:
        item_id = info["item"]
        old = receipt["items"].get(item_id)
        value = dict(info)
        if old and old["owner"] == "local":
            path = item_path(Path(target["root"]) / "items", item_id)
            value["local_missing"] = not path.is_dir() or path.is_symlink()
            value["local_changed"] = None if value["local_missing"] else tree_hash(path) != old["baseline"]
            value["note"] = old.get("note", "")
            value["upstream_changed"] = manifest["items"][item_id]["digest"] != old["baseline"]
        entries.append(value)
    orphaned = sorted(set(receipt["items"]) - set(manifest["items"]))
    return {"target": target["name"], "desired_artifact": manifest["artifact_id"],
            "last_applied_artifact": receipt.get("last_applied_artifact_id"), "items": entries,
            "orphaned_items": orphaned}


def installed_digest(path):
    """Hash the file or tree an entry points at, following item-entry symlinks."""
    if not path.exists():
        return None
    real = path.resolve()
    try:
        return tree_hash(real) if real.is_dir() else file_hash(real)
    except (OSError, WaystoneError):
        return None


def package_orphans(receipt, orphaned_items):
    return [name for name in orphaned_items if receipt["items"][name]["owner"] != "local"]


def plan_report(target, manifest, chosen, *, check=False, takeover=False):
    receipt = read_receipt(target)
    rows = inspect(target, manifest, chosen, receipt=receipt)
    result = {"target": target["name"], "artifact_id": manifest["artifact_id"], "items": rows}
    if check:
        orphaned = sorted(set(receipt["items"]) - set(manifest["items"]))
        blocked = any(row["action"].startswith("conflict") or row["check_problems"]
                      or row.get("entry_problems") for row in rows)
        platform_ok = platform_matches(target)
        result.update(platform_ok=platform_ok, orphaned_items=orphaned,
                      ok=(platform_ok and not blocked and (takeover or not occupied_install_paths(rows))
                          and (chosen is not None or not package_orphans(receipt, orphaned))))
    return result


def verify(target, manifest):
    """An installed baseline can still be intact when a newer package is available."""
    receipt = read_receipt(target)
    result = status(target, manifest, receipt=receipt)
    broken = any(row["action"].startswith("conflict") or row["action"] == "install"
                 or row.get("local_missing") or row.get("entry_problems") for row in result["items"])
    result["ok"] = not broken and not package_orphans(receipt, result["orphaned_items"])
    return result


def doctor_item_problems(row):
    problems = []
    if row["action"] not in ("unchanged", "local: keep"):
        problems.append(row["action"])
    elif row["owner"] != "local" and row["at_requested_revision"] is False:
        problems.append("installed revision differs from requested revision")
    for path in row["check_problems"]:
        problems.append("required path unavailable: " + path)
    for check in row.get("configuration_checks", []):
        if not check["matches"]:
            problems.append("configuration mismatch: " + check["path"])
    reference = row.get("index_reference")
    if reference and not reference["matches"]:
        problems.append("knowledge index reference mismatch: " + reference["path"])
    for entry in row["entries"]:
        if not entry["matches"]:
            problems.append("installed entry mismatch: " + entry["path"])
        elif entry.get("path_matches") is False:
            problems.append("command on PATH differs from installed entry: " + entry["path"])
    return problems


def doctor(target, manifest):
    receipt = read_receipt(target)
    result = status(target, manifest, receipt=receipt)
    revision = source_revision()
    bin_paths = target["destinations"].get("bin", [])
    if isinstance(bin_paths, str):
        bin_paths = [bin_paths]
    bin_dirs = {Path(path) for path in bin_paths}
    policy_harness = {entry["path"]: entry["harness"] for entry in destination_entries(target, "policy")}
    skill_harness = {entry["path"]: entry["harness"] for entry in destination_entries(target, "skill")}

    def harness_of(path):
        if str(path) in policy_harness:
            return policy_harness[str(path)]
        return skill_harness.get(str(path.parent))

    problems = []
    if not platform_matches(target):
        problems.append("target platform does not match this machine")
    for row in result["items"]:
        item_id = row["item"]
        desired = manifest["items"][item_id]
        old = receipt["items"].get(item_id, {})
        installed_revision = old.get("source_revision")
        live_checks = [check for check in desired.get("checks", []) if check["as"] == "json-value"]
        if live_checks:
            row["configuration_checks"] = [
                {"path": check["path"], "keys": check["keys"], "matches": check_available(check)}
                for check in live_checks
            ]
        entry_links = old["links"] if old.get("owner") == "local" else desired["links"]
        entries = []
        for link in entry_links:
            path = Path(link["path"])
            present = path.exists()
            match = present and link_matches(link)
            entry = {"path": str(path), "actual": str(path.resolve()) if present else None,
                     "matches": match, "harness": harness_of(path),
                     "digest": installed_digest(path)}
            if path.parent in bin_dirs:
                found = shutil.which(path.name)
                entry["command_on_path"] = found
                entry["path_matches"] = bool(present and found and Path(found).resolve() == path.resolve())
            entries.append(entry)
        row.update({"owner": old.get("owner"), "installed_revision": installed_revision,
                    "entries": entries})
        if "local_source" in desired:
            row["local_source"] = desired["local_source"]
        if "guide" in desired:
            row["guide"] = desired["guide"]
        if item_id.startswith("knowledge:"):
            root = Path(target["root"]) / "items"
            filename = item_id.split(":", 1)[1] + ".md"
            installed = item_path(root, item_id) / filename
            reference = item_path(root, KNOWLEDGE_INDEX) / "references" / filename
            matches = (installed.is_file() and not installed.is_symlink()
                       and link_matches({"path": str(reference), "to": str(installed)}))
            row["index_reference"] = {"path": str(reference), "to": str(installed), "matches": matches}
        row["at_requested_revision"] = (row["action"] == "unchanged" and installed_revision == revision
                                         if revision is not None else None)
        problems.extend(item_id + ": " + reason for reason in doctor_item_problems(row))
    matrix = {harness: {"ok": True, "items": []} for harness in target_harnesses(target)}
    for row in result["items"]:
        for entry in row["entries"]:
            harness = entry.get("harness")
            if harness is None:
                continue
            cell = matrix.setdefault(harness, {"ok": True, "items": []})
            cell["items"].append({"item": row["item"], "path": entry["path"],
                                  "digest": entry["digest"], "ok": entry["matches"]})
            cell["ok"] = cell["ok"] and entry["matches"]
    result["matrix"] = matrix
    problems.extend("orphaned package item: " + name for name in package_orphans(receipt, result["orphaned_items"]))
    result.update({"desired_revision": revision, "observed_at": datetime.now(timezone.utc).isoformat(),
                   "ok": not problems, "problems": problems})
    return result


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "plan", "check", "apply", "status", "verify", "doctor", "retire",
                 "mark-local", "mark-package", "prune-artifacts"):
        p = sub.add_parser(name)
        p.add_argument("--target", required=True, help="target name or JSON path")
        if name in ("plan", "check", "apply", "retire", "mark-local", "mark-package"):
            p.add_argument("--item", required=name in ("retire", "mark-local", "mark-package"))
        if name == "retire":
            p.add_argument("--archive-managed", action="store_true",
                           help="archive the unchanged installed item and remove its still-managed entry points")
        if name in ("check", "apply"):
            p.add_argument("--takeover", action="store_true", help="back up existing named entries")
        if name == "mark-local":
            p.add_argument("--note", default="")
        if name == "prune-artifacts":
            p.add_argument("--dry-run", action="store_true", help="list old artifacts without deleting them")
    args = parser.parse_args()
    target = target_config(args.target)
    if args.command == "build":
        path, manifest = cache_build(target)
        result = {"target": target["name"], "artifact_id": manifest["artifact_id"],
                  "content_id": manifest["content_id"], "path": str(path)}
    elif args.command == "apply":
        result = apply(target, args.item, args.takeover)
    elif args.command == "mark-local":
        result = mark_local(target, args.item, args.note)
    elif args.command == "mark-package":
        result = mark_package(target, args.item)
    elif args.command == "retire":
        result = retire(target, args.item, args.archive_managed)
    elif args.command == "prune-artifacts":
        result = prune_artifacts(target, args.dry_run)
    else:
        with tempfile.TemporaryDirectory(prefix="waystone-plan-") as temp:
            stage = Path(temp) / "artifact"
            stage.mkdir()
            manifest = render(target, stage)
            if args.command in ("plan", "check"):
                result = plan_report(target, manifest, args.item, check=args.command == "check",
                                     takeover=getattr(args, "takeover", False))
            elif args.command == "doctor":
                result = doctor(target, manifest)
            elif args.command == "verify":
                result = verify(target, manifest)
            else:
                result = status(target, manifest)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command in ("check", "verify", "doctor") and not result["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except (WaystoneError, OSError, KeyError, ValueError) as exc:
        print("waystone: " + str(exc), file=sys.stderr)
        sys.exit(1)
