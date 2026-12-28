#!/usr/bin/env python3
"""Generate the Clash Mini static mechanics reference and visual report.

The APK extraction is the source of truth for this script.  The generated
documents keep raw names and values visible, then add a small amount of
labeling to separate encoded facts from interpretation.  This is deliberately
stdlib-only so it can be rerun beside the extraction without installing a
second toolchain.
"""

from __future__ import annotations

import argparse
import collections
import html
import json
import re
from pathlib import Path
from typing import Any, Iterable


APP = Path(__file__).resolve().parent
GAMEPLAY = APP / "work" / "organized" / "gameplay"
NORMALIZED = GAMEPLAY / "normalized_tables"
RAW_LOGIC = APP / "work" / "organized" / "raw_assets" / "csv_logic"
REPORTS = APP / "work" / "organized" / "reports"
MARKDOWN_PATH = APP / "gameplay-mechanics.md"
HTML_PATH = APP / "gameplay-mechanics.html"
VALIDATION_PATH = REPORTS / "mechanics_validation.json"

DEFAULT_STRINGS = {"", "None", "Invalid", "null", "NULL"}
TAG_RE = re.compile(r"<[^>]+>")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def normalized_file(table_name: str) -> Path:
    return NORMALIZED / (table_name.replace("/", "__") + ".json")


def load_normalized(table_name: str) -> list[dict[str, Any]]:
    value = read_json(normalized_file(table_name))
    if not isinstance(value, list):
        raise TypeError(f"expected list in {normalized_file(table_name)}")
    return value


def raw_data(name: str) -> list[dict[str, Any]]:
    value = read_json(RAW_LOGIC / f"{name}.json")
    if isinstance(value, dict) and isinstance(value.get("data"), list):
        return value["data"]
    if isinstance(value, list):
        return value
    return []


def clean_text(value: Any) -> str:
    """Make localized markup readable without claiming it is runtime output."""

    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = TAG_RE.sub("", text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    return re.sub(r"\s+", " ", text).strip()


def is_default(value: Any) -> bool:
    if value is None or value is False or value == 0 or value == [] or value == {}:
        return True
    return isinstance(value, str) and value in DEFAULT_STRINGS


def compact(value: Any, depth: int = 0) -> str:
    if isinstance(value, dict):
        if depth > 2:
            return "{...}"
        parts = []
        for key, item in value.items():
            if is_default(item):
                continue
            parts.append(f"{key}:{compact(item, depth + 1)}")
        return "{" + ", ".join(parts) + "}" if parts else "{}"
    if isinstance(value, list):
        if depth > 2:
            return "[...]"
        return "[" + ", ".join(compact(item, depth + 1) for item in value) + "]"
    if isinstance(value, str):
        return clean_text(value)
    return str(value)


def field_summary(row: dict[str, Any], skip: Iterable[str] = ()) -> str:
    skip_set = set(skip)
    parts: list[str] = []
    for key, value in row.items():
        if key in skip_set or is_default(value):
            continue
        parts.append(f"{key}={compact(value)}")
    return "; ".join(parts) if parts else "(no non-default fields)"


def localize(value: Any, localization: dict[str, str]) -> str:
    if not isinstance(value, str):
        return compact(value)
    text = clean_text(value)
    if text.startswith("TID_") and text in localization:
        translated = clean_text(localization[text])
        return f"{text}: {translated}" if translated else text
    return text


def md_cell(value: Any) -> str:
    text = clean_text(value)
    return text.replace("|", "\\|")


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(md_cell(x) for x in headers) + " |"]
    lines.append("| " + " | ".join("---" for _ in headers) + " |")
    lines.extend("| " + " | ".join(md_cell(x) for x in row) + " |" for row in rows)
    return "\n".join(lines)


def html_cell(value: Any) -> str:
    return html.escape(clean_text(value), quote=True)


def search_text(values: Iterable[Any]) -> str:
    return clean_text(" ".join(clean_text(x) for x in values)).lower()


def html_table(
    table_id: str,
    headers: list[str],
    rows: list[list[Any]],
    *,
    searchable: bool = True,
    row_keys: list[str] | None = None,
) -> str:
    tools = ""
    if searchable:
        tools = (
            f'<div class="table-tools"><label for="filter-{table_id}">Filter this table</label>'
            f'<input id="filter-{table_id}" data-filter-table="{table_id}" '
            f'placeholder="name, effect, TID, or value" autocomplete="off">'
            f'<span class="table-count" data-count-for="{table_id}"></span></div>'
        )
    body: list[str] = []
    for index, row in enumerate(rows):
        key = (
            row_keys[index] if row_keys and index < len(row_keys) else search_text(row)
        )
        cells = "".join(f"<td>{html_cell(value)}</td>" for value in row)
        body.append(f'<tr data-search="{html.escape(key, quote=True)}">{cells}</tr>')
    head = "".join(f'<th scope="col">{html_cell(value)}</th>' for value in headers)
    return (
        f'<div class="table-block" data-table-block="{table_id}">{tools}'
        f'<div class="table-wrap"><table id="{table_id}" class="data-table searchable">'
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div></div>"
    )


def details(title: str, body: str, *, open_by_default: bool = False) -> str:
    opened = " open" if open_by_default else ""
    return f'<details class="appendix"{opened}><summary>{html.escape(title)}</summary>{body}</details>'


def md_details(title: str, body: str, *, open_by_default: bool = False) -> str:
    opened = " open" if open_by_default else ""
    return f"<details{opened}><summary>{title}</summary>\n\n{body}\n\n</details>"


def truthy(row: dict[str, Any], key: str) -> bool:
    value = row.get(key)
    return (
        value is True
        or (isinstance(value, (int, float)) and value != 0)
        or (isinstance(value, str) and value not in DEFAULT_STRINGS)
    )


def nonempty_count(rows: list[dict[str, Any]], key: str) -> int:
    return sum(1 for row in rows if truthy(row, key))


def carry_forward(
    rows: list[dict[str, Any]], key: str = "Name"
) -> list[tuple[str, dict[str, Any]]]:
    current = "(unnamed continuation)"
    output = []
    for row in rows:
        if row.get(key) not in (None, ""):
            current = clean_text(row[key])
        output.append((current, row))
    return output


def status_classes(row: dict[str, Any]) -> str:
    groups: list[str] = []
    damage_keys = [
        "InstantDamagePercent",
        "DamagePerHit",
        "DamagePercentPerHit",
        "ExtraDamagePercent",
        "ExtraDamageValue",
        "BonusDamageValue",
        "BonusDamagePercent",
        "CriticalDamageRate",
        "CriticalDamageValue",
    ]
    heal_keys = [
        "HealPerHit",
        "HealPercentPerHit",
        "BonusHealPercent",
        "AbsorbHPPercentOfDmg",
    ]
    stat_keys = [
        "ExtraHitSpeedPercent",
        "ExtraHitSpeedValueBaseOnHP",
        "ExtraMoveSpeedPercent",
        "BonusAttack",
        "BonusAttackMultiplier",
        "HitpointMultiplier",
        "BonusMaxHitpoint",
    ]
    control_keys = [
        "NormalHitDisable",
        "IsFreeze",
        "IsTaunt",
        "IsSilent",
        "IsDisarmed",
        "ControlLevel",
        "ForcedMoveDestinationType",
        "ForbidMove",
    ]
    defense_keys = [
        "DamageReductionRate",
        "DamageReductionValue",
        "DamageCapValue",
        "Shield",
        "IsInvulnerable",
        "HasDodge",
        "Invisible",
        "IsUntargetable",
        "IsUntouchable",
    ]
    lifecycle_keys = [
        "Clone",
        "IsRevive",
        "SpawnObject",
        "DeathSpawn",
        "DeathTriggerAreaEffect",
        "InstantDeath",
        "TransformUnit",
    ]
    energy_keys = [
        "InstantEnergyGained",
        "EnergyAddPerHit",
        "EnergySteal",
        "EnergyDisabled",
    ]
    economy_keys = [
        "GainElixirAmount",
        "GainElixirInterval",
        "StealElixirAmount",
        "StealElixirProbability",
    ]
    movement_keys = [
        "ForcedMoveDestinationType",
        "ForcedMoveSpeed",
        "ForcedMoveHeight",
        "KickDirection",
        "IgnorePushBack",
    ]
    for name, keys in (
        ("damage", damage_keys),
        ("healing", heal_keys),
        ("stat", stat_keys),
        ("control", control_keys),
        ("defense", defense_keys),
        ("lifecycle", lifecycle_keys),
        ("energy", energy_keys),
        ("economy", economy_keys),
        ("movement", movement_keys),
    ):
        if any(truthy(row, key) for key in keys):
            groups.append(name)
    if not groups:
        groups.append("other")
    return ", ".join(groups)


def operation_summary(modifier: dict[str, Any]) -> str:
    objects = modifier.get("objects")
    if not isinstance(objects, list) or not objects:
        return "(no object change encoded)"
    parts: list[str] = []
    for obj in objects:
        if not isinstance(obj, dict):
            parts.append(compact(obj))
            continue
        path = (
            ".".join(clean_text(x) for x in obj.get("path", []) if clean_text(x))
            or "root"
        )
        changes = obj.get("change", [])
        change_parts: list[str] = []
        if isinstance(changes, list):
            for change in changes:
                if not isinstance(change, dict):
                    change_parts.append(compact(change))
                    continue
                bits = [clean_text(change.get("param", "param"))]
                for key in ("values", "number", "delta", "array_index"):
                    if key in change and not is_default(change[key]):
                        bits.append(f"{key}={compact(change[key])}")
                change_parts.append(" ".join(bits))
        parts.append(f"{path}: {', '.join(change_parts) or 'no change detail'}")
    return " | ".join(parts)


def feature_summary(row: dict[str, Any], keys: list[str]) -> str:
    values = []
    for key in keys:
        value = row.get(key)
        if not is_default(value):
            values.append(f"{key}={compact(value)}")
    return "; ".join(values) if values else "(none encoded)"


def normalized_inventory(table_index: dict[str, dict[str, Any]]) -> list[list[Any]]:
    rows = []
    for table_name, meta in table_index.items():
        rows.append(
            [
                table_name,
                meta["rows"],
                meta["fields"],
                meta["path"],
                "normalized JSON present",
            ]
        )
    return rows


def raw_inventory() -> list[list[Any]]:
    rows: list[list[Any]] = []
    for path in sorted(RAW_LOGIC.glob("*.json")):
        value = read_json(path)
        if isinstance(value, dict) and isinstance(value.get("data"), list):
            count = len(value["data"])
            shape = "data array"
        elif isinstance(value, dict):
            count = len(value)
            shape = "object/config"
        elif isinstance(value, list):
            count = len(value)
            shape = "array"
        else:
            count = 0
            shape = type(value).__name__
        rows.append(
            [
                path.stem,
                count,
                shape,
                f"work/organized/raw_assets/csv_logic/{path.name}",
            ]
        )
    return rows


def validate() -> dict[str, Any]:
    table_index = read_json(GAMEPLAY / "table_index.json")
    summary = read_json(GAMEPLAY / "summary.json")
    schema = read_json(GAMEPLAY / "schema_documentation.json")
    normalized_paths = sorted(NORMALIZED.glob("*.json"))
    chars = read_json(GAMEPLAY / "characters.json")
    heroes = read_json(GAMEPLAY / "heroes.json")
    relations = read_json(GAMEPLAY / "character_relations.json")
    buffs = read_json(GAMEPLAY / "character_buffs.json")
    projectiles = read_json(GAMEPLAY / "projectiles.json")
    abilities = raw_data("abilities")
    modifiers = raw_data("character_modifiers")
    battle_traits = raw_data("battle_trait")
    autochess_buffs = load_normalized("csv_logic/autochess_buff")
    game_modes = load_normalized("csv_logic/game_modes")
    economy = load_normalized("csv_logic/autochess_economy")
    area_effects = load_normalized("csv_logic/area_effect_objects")
    board_elements = load_normalized("csv_logic/board_elements")
    ranges = load_normalized("csv_logic/ranges")
    localization = load_normalized("localization/texts")

    checks: list[dict[str, Any]] = []

    def check(name: str, expected: Any, actual: Any) -> None:
        item = {
            "name": name,
            "expected": expected,
            "actual": actual,
            "ok": expected == actual,
        }
        checks.append(item)
        if expected != actual:
            raise AssertionError(f"{name}: expected {expected!r}, got {actual!r}")

    check("decoded table count", 83, len(table_index))
    check("normalized table file count", 83, len(normalized_paths))
    check("schema documentation table count", 83, len(schema))
    check(
        "decoded row total",
        22237,
        sum(int(meta["rows"]) for meta in table_index.values()),
    )
    check(
        "decoded field total",
        1367,
        sum(int(meta["fields"]) for meta in table_index.values()),
    )
    check("curated character rows", 102, len(chars))
    check("curated hero rows", 17, len(heroes))
    check("character relation rows", 119, len(relations))
    check("character buff rows", 625, len(buffs))
    check("projectile rows", 119, len(projectiles))
    check("area effect rows", 157, len(area_effects))
    check("ability config rows", 340, len(abilities))
    check("character modifier rows", 704, len(modifiers))
    check("battle trait config rows", 18, len(battle_traits))
    check("localization rows", 4146, len(localization))
    check("named game modes", 54, sum(1 for row in game_modes if row.get("Name")))
    check("named economy rows", 31, sum(1 for row in economy if row.get("Name")))
    check("board element rows", 23, len(board_elements))
    check("range rows", 44, len(ranges))
    check("raw gameplay JSON config files", 36, len(list(RAW_LOGIC.glob("*.json"))))

    for table_name, meta in table_index.items():
        normalized = normalized_file(table_name)
        check(f"row count {table_name}", int(meta["rows"]), len(read_json(normalized)))

    tile_dimensions: dict[str, list[int]] = {}
    for name in (
        "tilemaps/tilemap_chess",
        "tilemaps/tilemap_chess_7x8",
        "tilemaps/tilemap_chess_7x10",
    ):
        rows = load_normalized(name)
        columns = [key for key in rows[0] if key.startswith("_column_")] if rows else []
        tile_dimensions[name] = [len(rows), len(columns)]
    check("7x8 map dimensions", [8, 7], tile_dimensions["tilemaps/tilemap_chess_7x8"])
    check(
        "7x10 map dimensions", [10, 7], tile_dimensions["tilemaps/tilemap_chess_7x10"]
    )

    projectile_features = {
        "homing": nonempty_count(projectiles, "Homing"),
        "trail_effect": nonempty_count(projectiles, "TrailEffect"),
        "target_buff": nonempty_count(projectiles, "TargetBuff"),
        "spawn_area_effect": nonempty_count(projectiles, "SpawnAreaEffectObject"),
        "chained_hit": nonempty_count(projectiles, "ChainedHitCount"),
    }
    check("homing projectiles", 88, projectile_features["homing"])
    check("projectiles with trails", 83, projectile_features["trail_effect"])
    check("projectiles with target buffs", 23, projectile_features["target_buff"])
    check(
        "projectiles spawning area effects",
        13,
        projectile_features["spawn_area_effect"],
    )
    check("projectiles with chained hits", 4, projectile_features["chained_hit"])

    buff_features = {
        "stacking": nonempty_count(buffs, "StackingBuff"),
        "revive": nonempty_count(buffs, "IsRevive"),
        "untargetable": nonempty_count(buffs, "IsUntargetable"),
        "untouchable": nonempty_count(buffs, "IsUntouchable"),
        "freeze": nonempty_count(buffs, "IsFreeze"),
        "dodge": nonempty_count(buffs, "HasDodge"),
        "forced_move": sum(
            1
            for row in buffs
            if row.get("ForcedMoveDestinationType") not in (None, "", "None")
        ),
        "control_level": sum(
            1 for row in buffs if row.get("ControlLevel") not in (None, "", "None")
        ),
        "energy_disabled": nonempty_count(buffs, "EnergyDisabled"),
    }

    named_example = next(
        row for row in economy if row.get("Name") == "Autochess_2_Player"
    )
    first_match = next(row for row in economy if row.get("Name") == "FirstMatch")
    check("ordinary two-player start elixir", 6, named_example["StartElixir"])
    check("ordinary two-player battle time", 60, named_example["BattleTime"])
    check("first-match prepare time", 4, first_match["PrepareTime"])
    check("first-match chess limit", 6, first_match["ChessLimit"])
    knight_desc = next(row for row in chars if row.get("Name") == "KnightB1")[
        "SkillDesc"
    ]
    localization_map = {row["Name"]: row.get("EN", "") for row in localization}
    check(
        "Knight localized skill description",
        "<ced7a1d>Taunt (2s)</c> all enemies in the front 12 tiles",
        localization_map[knight_desc],
    )

    counts = {
        "decoded_tables": len(table_index),
        "decoded_rows": sum(int(meta["rows"]) for meta in table_index.values()),
        "decoded_fields": sum(int(meta["fields"]) for meta in table_index.values()),
        "normalized_tables": len(normalized_paths),
        "characters": len(chars),
        "heroes": len(heroes),
        "character_relations": len(relations),
        "skins": len(read_json(GAMEPLAY / "skins.json")),
        "character_buffs": len(buffs),
        "projectiles": len(projectiles),
        "area_effect_objects": len(area_effects),
        "abilities": len(abilities),
        "character_modifiers": len(modifiers),
        "battle_traits": len(battle_traits),
        "autochess_trait_threshold_rows": len(autochess_buffs),
        "game_modes": len(game_modes),
        "economy_rows_including_continuations": len(economy),
        "board_elements": len(board_elements),
        "ranges": len(ranges),
        "localization_rows": len(localization),
        "raw_gameplay_json_configs": len(list(RAW_LOGIC.glob("*.json"))),
    }
    return {
        "schema_version": 1,
        "source": {
            "package": "com.supercell.clashmini",
            "apk_version": "1.2592.6",
            "apk_sha256": "95b97b40eae1668c8fa380356c91f9fb125c8e25a6f4c04a4e3e7900b4bc5c94",
            "table_index": "work/organized/gameplay/table_index.json",
        },
        "counts": counts,
        "projectile_features": projectile_features,
        "buff_features": buff_features,
        "tile_dimensions": tile_dimensions,
        "checks": checks,
        "all_checks_passed": all(item["ok"] for item in checks),
    }


def build_context() -> dict[str, Any]:
    localization_rows = load_normalized("localization/texts")
    localization = {
        row["Name"]: row.get("EN", "") for row in localization_rows if row.get("Name")
    }
    table_index = read_json(GAMEPLAY / "table_index.json")
    chars = read_json(GAMEPLAY / "characters.json")
    heroes = read_json(GAMEPLAY / "heroes.json")
    relations = read_json(GAMEPLAY / "character_relations.json")
    buffs = read_json(GAMEPLAY / "character_buffs.json")
    projectiles = read_json(GAMEPLAY / "projectiles.json")
    abilities = raw_data("abilities")
    modifiers = raw_data("character_modifiers")
    battle_traits = raw_data("battle_trait")
    context = {
        "localization": localization,
        "table_index": table_index,
        "characters": chars,
        "heroes": heroes,
        "relations": relations,
        "buffs": buffs,
        "projectiles": projectiles,
        "abilities": abilities,
        "modifiers": modifiers,
        "battle_traits": battle_traits,
        "game_modes": load_normalized("csv_logic/game_modes"),
        "economy": load_normalized("csv_logic/autochess_economy"),
        "autochess_buffs": load_normalized("csv_logic/autochess_buff"),
        "tags": load_normalized("csv_logic/character_tag"),
        "skill_types": load_normalized("csv_logic/skill_type"),
        "rarities": load_normalized("csv_logic/rarities"),
        "ranges": load_normalized("csv_logic/ranges"),
        "area_effects": load_normalized("csv_logic/area_effect_objects"),
        "board_elements": load_normalized("csv_logic/board_elements"),
        "board_rules": load_normalized("csv_logic/board_element_rules"),
        "board_arenas": load_normalized("csv_logic/board_element_arena"),
        "board_rotations": load_normalized("csv_logic/board_element_rotation"),
        "skin_count": len(read_json(GAMEPLAY / "skins.json")),
    }
    return context


def power_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    relation_by_name = {row["name"]: row for row in ctx["relations"]}
    rows = []
    for unit in ctx["characters"] + ctx["heroes"]:
        relation = relation_by_name.get(unit["Name"], {})
        refs = [
            unit.get("UpgradeModifier1"),
            unit.get("UpgradeModifier2"),
            unit.get("UpgradeModifier3"),
        ]
        refs = [clean_text(value) for value in refs if not is_default(value)]
        links = []
        for key, label in (
            ("AttackAbility", "attack"),
            ("StartupAbility", "startup"),
            ("Ability1", "super"),
            ("DeathAbility", "death"),
        ):
            value = relation.get(
                {
                    "AttackAbility": "attack_ability",
                    "StartupAbility": "startup_ability",
                    "Ability1": "ability_1",
                    "DeathAbility": "death_ability",
                }[key]
            ) or unit.get(key)
            if value:
                links.append(f"{label}:{value}")
        if unit.get("TransformUnit"):
            links.append(f"transform:{unit['TransformUnit']}")
        if unit.get("StartingBuff"):
            links.append(f"start buff:{unit['StartingBuff']}")
        power = (
            localize(unit.get("SkillDesc"), ctx["localization"])
            or "(no localized power text)"
        )
        stats = (
            f"HP {unit.get('Hitpoints', 0)}; ATK {unit.get('Attack', 0)}; "
            f"hit speed {unit.get('HitSpeed', 0)}; armor {unit.get('Armor', 0)}; "
            f"cost {unit.get('ManaCost', 0)}; deploy {unit.get('DeployTime', 0)}; "
            f"move {unit.get('CanMove', False)}; max energy {unit.get('MaxEnergy', 0)}"
        )
        stars = (
            f"+HP {unit.get('PerStarHitpoints', 0)}; +hit speed {unit.get('PerStarHitSpeed', 0)}; "
            f"+damage {unit.get('PerStarDamage', 0)}; levels "
            f"{unit.get('ModifierLevel1', 0)}/{unit.get('ModifierLevel2', 0)}/{unit.get('ModifierLevel3', 0)}"
        )
        rows.append(
            [
                unit["Name"],
                "Hero" if unit.get("IsHeroUnit") else "Mini / object",
                unit.get("Rarity") or "(none)",
                unit.get("CharacterTag") or "(none)",
                unit.get("SkillType") or "(none)",
                stats,
                power,
                ", ".join(refs) or "(none)",
                stars,
                "; ".join(links) or "(none)",
            ]
        )
    return rows


def modifier_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    refs: collections.defaultdict[str, list[str]] = collections.defaultdict(list)
    for unit in ctx["characters"] + ctx["heroes"]:
        for key in ("UpgradeModifier1", "UpgradeModifier2", "UpgradeModifier3"):
            value = unit.get(key)
            if value:
                refs[str(value)].append(unit["Name"])
    rows = []
    for modifier in ctx["modifiers"]:
        title = modifier.get("title")
        desc = modifier.get("description")
        rows.append(
            [
                modifier.get("name", "(unnamed)"),
                localize(title, ctx["localization"]) if title else "(no title TID)",
                localize(desc, ctx["localization"]) if desc else "(no description TID)",
                ", ".join(
                    clean_text(x) for x in modifier.get("keywords", []) if clean_text(x)
                )
                or "(none)",
                operation_summary(modifier),
                ", ".join(refs.get(modifier.get("name"), []))
                or "(not linked from character row)",
            ]
        )
    return rows


def ability_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows = []
    target_keys = [
        "range",
        "area_damage_range",
        "target_type",
        "target_scheme",
        "target_inheritance",
        "need_target",
        "target_limit",
        "target_buff",
        "target_buff_time",
    ]
    trigger_keys = [
        key
        for key in (ctx["abilities"][0].keys() if ctx["abilities"] else [])
        if any(
            token in key.lower()
            for token in (
                "energy",
                "hit",
                "time",
                "speed",
                "frequency",
                "cooldown",
                "interrupt",
                "cast",
                "wave",
                "end",
            )
        )
    ]
    effect_keys = [
        key
        for key in (ctx["abilities"][0].keys() if ctx["abilities"] else [])
        if any(
            token in key.lower()
            for token in (
                "damage",
                "buff",
                "projectile",
                "area",
                "spawn",
                "effect",
                "heal",
                "push",
                "clone",
                "shield",
                "move",
            )
        )
    ]
    for ability in ctx["abilities"]:
        rows.append(
            [
                ability.get("name", "(unnamed)"),
                ability.get("type", "(none)"),
                feature_summary(ability, target_keys),
                feature_summary(ability, trigger_keys),
                feature_summary(ability, effect_keys),
                field_summary(ability, skip=("name",)),
            ]
        )
    return rows


def buff_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    timing_keys = [
        "HitFrequency",
        "ExtraBuffWithPeriod",
        "ExtraBuffFrequency",
        "ExtraBuffTime",
        "PostAddDelayTime",
        "ReviveDelaySeconds",
        "ReviveHealth",
        "ReviveHealthPercent",
        "ForcedMoveFixedTimeLength",
        "ForcedMoveSpeed",
    ]
    lifecycle_keys = [
        "Clone",
        "IsRevive",
        "SpawnObject",
        "SpawnNumber",
        "SpawnInterval",
        "SpawnLimit",
        "DeathSpawn",
        "DeathSpawnCount",
        "DeathTriggerAreaEffect",
        "TransformUnit",
        "InstantDeath",
    ]
    rows = []
    for buff in ctx["buffs"]:
        rows.append(
            [
                buff.get("Name", "(unnamed)"),
                status_classes(buff),
                feature_summary(
                    buff,
                    [
                        "InstantDamagePercent",
                        "DamagePerHit",
                        "DamagePercentPerHit",
                        "HealPerHit",
                        "HealPercentPerHit",
                        "ExtraDamagePercent",
                        "ExtraDamageValue",
                        "BonusAttack",
                        "BonusAttackMultiplier",
                        "Shield",
                        "DamageReductionRate",
                        "DamageCapValue",
                    ],
                ),
                feature_summary(
                    buff,
                    [
                        "ExtraHitSpeedPercent",
                        "ExtraMoveSpeedPercent",
                        "EnergyDisabled",
                        "Invisible",
                        "IsUntargetable",
                        "IsUntouchable",
                        "IsTaunt",
                        "IsSilent",
                        "IsDisarmed",
                        "IsInvulnerable",
                        "HasDodge",
                        "ControlLevel",
                        "ForcedMoveDestinationType",
                        "ForcedMoveSpeed",
                    ],
                ),
                feature_summary(buff, timing_keys),
                feature_summary(buff, lifecycle_keys),
                field_summary(buff, skip=("Name",)),
            ]
        )
    return rows


def projectile_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for projectile in ctx["projectiles"]:
        rows.append(
            [
                projectile.get("Name", "(unnamed)"),
                feature_summary(
                    projectile,
                    [
                        "Speed",
                        "Homing",
                        "HomingTime",
                        "HomingMinDistance",
                        "ProjectileRadius",
                        "ProjectileRange",
                        "MinDistance",
                    ],
                ),
                feature_summary(
                    projectile,
                    [
                        "Damage",
                        "Heal",
                        "Pushback",
                        "PushbackAll",
                        "DragType",
                        "DragBackSpeed",
                        "DragSelfSpeed",
                        "ChainedHitRange",
                        "ChainedHitCount",
                    ],
                ),
                feature_summary(
                    projectile,
                    [
                        "TargetBuff",
                        "BuffTime",
                        "EndHitRange",
                        "TargetEnemies",
                        "TargetAllies",
                        "TargetSelf",
                        "TargetMini",
                        "TargetHero",
                        "TargetBuildings",
                    ],
                ),
                feature_summary(
                    projectile,
                    [
                        "SpawnAreaEffectObject",
                        "SpawnCharacter",
                        "SpawnCharacterCount",
                        "SpawnChain",
                        "SpawnProjectile",
                    ],
                ),
                field_summary(projectile, skip=("Name",)),
            ]
        )
    return rows


def area_effect_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for effect in ctx["area_effects"]:
        rows.append(
            [
                effect.get("Name", "(unnamed)"),
                feature_summary(
                    effect, ["LifeDuration", "AreaRange", "StartDelay", "HitSpeed"]
                ),
                feature_summary(
                    effect,
                    [
                        "Damage",
                        "PerHitExtraDmg",
                        "Buff",
                        "BuffTime",
                        "RandomBuff",
                        "ControlsBuff",
                    ],
                ),
                feature_summary(
                    effect,
                    [
                        "TargetEnemies",
                        "TargetAllies",
                        "TargetSelf",
                        "TargetMini",
                        "TargetHero",
                        "TargetBuildings",
                        "TargetLimitPerHit",
                        "TargetLimitSortType",
                    ],
                ),
                feature_summary(
                    effect,
                    [
                        "Projectile",
                        "SpawnCharacter",
                        "SpawnCount",
                        "SpawnsAEO",
                        "FollowOwner",
                        "DestroyedByOwner",
                        "KeepTarget",
                    ],
                ),
                field_summary(effect, skip=("Name",)),
            ]
        )
    return rows


def board_element_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for element in ctx["board_elements"]:
        rows.append(
            [
                element.get("Name", "(unnamed)"),
                element.get("Type", "(none)"),
                feature_summary(
                    element,
                    [
                        "StartTurn",
                        "EndTurn",
                        "MaxOnField",
                        "Passable",
                        "Persistent",
                        "LifetimeTicks",
                    ],
                ),
                feature_summary(
                    element,
                    [
                        "CharacterBuff",
                        "CharacterBuffTime",
                        "AreaEffectObject",
                        "AreaEffectObjectOwnedByUnit",
                    ],
                ),
                feature_summary(
                    element,
                    [
                        "ActivateUnit",
                        "TriggeredEffect",
                        "LoopEffect",
                        "RemoveEffect",
                        "CharacterEffect",
                    ],
                ),
                feature_summary(
                    element,
                    [
                        "GridXMin",
                        "GridXMax",
                        "GridYMin",
                        "GridYMax",
                        "ShowMirror",
                        "RandomReplaceChaType",
                    ],
                ),
                clean_text(element.get("RecommendedHeroes", "")) or "(none)",
                clean_text(element.get("RecommendedMinis", "")) or "(none)",
            ]
        )
    return rows


def mode_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for mode in ctx["game_modes"]:
        if not mode.get("Name"):
            continue
        flags = [
            key.removeprefix("Rule")
            for key, value in mode.items()
            if key.startswith("Rule") and value is True
        ]
        rows.append(
            [
                mode["Name"],
                mode.get("Players") or "(none)",
                mode.get("MaxPlayerCount") or "(none)",
                mode.get("LocationData") or "(none)",
                mode.get("AutoChessEconomyName") or "(none)",
                ", ".join(flags) or "(no true rule flags)",
                mode.get("DraftConfig") or "(none)",
            ]
        )
    return rows


def economy_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    keys = [
        "InitialTime",
        "BeforePrepareTime",
        "PrepareTime",
        "ReadyToBattleTime",
        "BattleTime",
        "BattlePreSuddenDeathTime",
        "BattleFrenzyTime",
        "StartElixir",
        "EachTurnElixir",
        "InterestRate",
        "InterestCap",
        "HpDamageCap",
        "StartRerollToken",
        "EachTurnRerollToken",
        "MaxRerollToken",
        "RerollElixirCost",
        "SellingRate",
        "MaxHp",
        "MaxRoundNum",
        "WinRoundReq",
        "PickListSize",
        "BuildingListSize",
        "ChessLimit",
        "MultiDamagePercent",
    ]
    rows = []
    current = "(unnamed continuation)"
    for entry in ctx["economy"]:
        if entry.get("Name"):
            current = entry["Name"]
        if not entry.get("Name"):
            continue
        rows.append(
            [current]
            + [
                entry.get(key) if entry.get(key) is not None else "(null)"
                for key in keys
            ]
        )
    return rows


def trait_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows = []
    current = "(unnamed continuation)"
    for entry in ctx["autochess_buffs"]:
        if entry.get("Name"):
            current = entry["Name"]
        rows.append(
            [
                current,
                entry.get("AmoutReq"),
                entry.get("ApplyBuffToAll") or False,
                entry.get("ApplyBuffToEnemy") or False,
                entry.get("ApplyBuffToRandom") or False,
                entry.get("ApplyBuffRandomCount")
                or entry.get("ApplyBuffToRandomCount")
                or 0,
                entry.get("ApplyBuffRule") or "(none)",
                entry.get("ExtraBoardElement") or "(none)",
                entry.get("ExtraBuff1") or "(none)",
                entry.get("ElixirBonusPerRound") or 0,
                entry.get("RerollTokenBonusPerRound") or 0,
                entry.get("StarBonusOnTroopCountPerRound") or 0,
                entry.get("DelayActivation") or False,
            ]
        )
    return rows


def lifecycle_rows(ctx: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for source_name, source_rows, keys in (
        (
            "character",
            ctx["characters"] + ctx["heroes"],
            [
                "DeathAbility",
                "SpawnEffect",
                "TransformUnit",
                "StartingBuff",
                "RedeployCount",
                "NoKOState",
            ],
        ),
        (
            "buff",
            ctx["buffs"],
            [
                "IsRevive",
                "ReviveDelaySeconds",
                "ReviveHealth",
                "ReviveHealthPercent",
                "ReviveBuff",
                "SpawnObject",
                "SpawnNumber",
                "DeathSpawn",
                "DeathSpawnCount",
                "DeathTriggerAreaEffect",
                "Clone",
                "InstantDeath",
            ],
        ),
        (
            "area effect",
            ctx["area_effects"],
            [
                "SpawnCharacter",
                "SpawnCount",
                "SpawnsAEO",
                "Projectile",
                "FollowOwner",
                "DestroyedByOwner",
            ],
        ),
        (
            "projectile",
            ctx["projectiles"],
            [
                "SpawnAreaEffectObject",
                "SpawnCharacter",
                "SpawnCharacterCount",
                "SpawnChain",
                "SpawnProjectile",
            ],
        ),
    ):
        for row in source_rows:
            if any(not is_default(row.get(key)) for key in keys):
                rows.append(
                    [
                        source_name,
                        row.get("Name", "(unnamed)"),
                        field_summary(row, skip=("Name",)),
                    ]
                )
    return rows


def generic_normalized_rows(table_name: str) -> list[list[Any]]:
    rows = load_normalized(table_name)
    carried = carry_forward(rows)
    output = []
    for index, (group, row) in enumerate(carried, start=1):
        summary = field_summary(row, skip=("Name",))
        output.append([index, group, summary])
    return output


def progression_tables() -> list[str]:
    return [
        "csv_logic/exp_levels",
        "csv_logic/trophy_road",
        "csv_logic/season_rewards",
        "csv_logic/usl_levels",
        "csv_logic/usl_unit_progressions",
        "csv_logic/usl_pool_chest_rewards",
        "csv_logic/battle_passes",
        "csv_logic/battle_task_rewards",
        "csv_logic/shop_modules",
        "csv_logic/shop_rotations",
        "csv_logic/login_calendars",
        "csv_logic/login_rewards",
        "csv_logic/collectible_progress_rewards",
        "csv_logic/clan_levels",
        "csv_logic/league_rank_point_curves",
        "csv_logic/card_rolls",
        "csv_logic/card_rerolls",
        "csv_logic/formations",
        "csv_logic/board_waves",
        "csv_logic/board_waves_guidance",
        "csv_logic/board_waves_pve",
        "csv_logic/board_waves_tutorial",
        "csv_logic/board_waves_testing",
    ]


def generic_table_label(table_name: str) -> str:
    return table_name.replace("/", " / ")


def make_markdown(ctx: dict[str, Any], validation: dict[str, Any]) -> str:
    counts = validation["counts"]
    projectile_features = validation["projectile_features"]
    buff_features = validation["buff_features"]
    md: list[str] = []
    md.append("# Clash Mini: what the game was really doing")
    md.append("")
    md.append(
        "The interesting part of Clash Mini is not the size of its stat sheets. It is how "
        "many decisions were already encoded before two Minis met on the board. Placement "
        "could choose a target, an attack could keep that target, a tile could change what "
        "a knockout meant, and a trait threshold could change who received its bonus."
    )
    md.append("")
    md.append(
        "This first part follows those mechanics as a player would encounter them. It is "
        "based on the authored data and English localization in the 1.2592.6 APK. The files "
        "do not contain the live server scheduler or enough runtime code to settle every "
        "tie, collision, or simultaneous event."
    )
    md.append("")

    md.append("## Placement is a targeting instruction")
    md.append("")
    md.append(
        "A Mini does not simply attack the nearest enemy forever. The data contains 340 "
        "ability records, and 95 of them inherit a previous target. Another 20 explicitly "
        "refresh their target. Other selectors ask for the farthest unit, the lowest or "
        "highest health, a building first, a random unit, or the nearest target other than "
        "the current one."
    )
    md.append("")
    md.append(
        "That makes the deployment screen part of the combat system. A front unit can "
        "capture attention and keep it, while a later effect may deliberately break that "
        "lock. The extracted rows show which selector is requested. They do not show how "
        "the runtime breaks a perfect distance or health tie."
    )
    md.append("")

    md.append("## An attack is a sequence, not one cooldown")
    md.append("")
    md.append(
        "Attack records separate their wind-up, wind-down, loop, range, target source, and "
        "effect links. Barbarian's ordinary attack stores wave-up and wave-down values of "
        "800 and 800. Pekka stores 1600 and 960. Both use Range1 and pull their previous "
        "target. A speed change can therefore touch a staged action rather than one simple "
        "timer."
    )
    md.append("")
    md.append(
        "The integers are useful for comparing records, but this extraction does not prove "
        "one universal conversion from every stored timer to seconds or animation frames."
    )
    md.append("")

    md.append("## Movement lives in the effect chain")
    md.append("")
    md.append(
        "There is no single base movement-speed column that explains how every troop walks. "
        "Movement is split across unit flags, collision radii, jump animation phases, ranges, "
        "abilities, and buffs. Hog Rider's dash is authored as a jump with distance 3 and "
        "Range4. It uses a straight ranged direction, carries a stun area, and ignores the "
        "speed modifier. Fisherman's opening hook instead targets an enemy Mini or Hero and "
        "pushes that target onward."
    )
    md.append("")
    md.append(
        "The same data distinguishes forbidden movement, pushback immunity, control immunity, "
        "jumps, pulls, and forced destinations. What it does not reveal is the runtime's exact "
        "path choice or collision resolution when several bodies compete for a tile."
    )
    md.append("")

    md.append("## Tiles can rewrite a round")
    md.append("")
    md.append(
        "The board-element rule is more deliberate than a random decoration. MultiTileRule "
        "chooses one element per game, uses the same element for eligible tiles, mirrors the "
        "positions for both players, and keeps those positions across rounds. Both sides are "
        "given the same problem, and they keep solving it in the same place."
    )
    md.append("")
    md.append(
        "Those tiles can revive a unit at 30 percent health, clone one at 30 percent health, "
        "pay one elixir after every seven hits, or transform a Mini into a random one costing "
        "one more elixir while preserving its stars. Other rows trade 40 percent health for "
        "5 attack damage, freeze allies and enemies, or make a unit unstoppable. A tile is a "
        "temporary rules engine attached to a board coordinate."
    )
    md.append("")

    md.append("## A knockout can help the opponent")
    md.append("")
    md.append(
        "Elixir Golem's death ability gives 3 elixir to both sides. Killing it is still useful, "
        "but the reward is not private. Skeleton King starts with a revive record that restores "
        "40 percent health. The ordinary revive base restores 30 percent. Sauna goes further: "
        "its localized rule returns the first knocked-out ally after five seconds with damage "
        "and attack speed doubled."
    )
    md.append("")
    md.append(
        "Sauna's implementation is especially revealing. It stores a spawn template, overrides "
        "the placed chess unit, limits the return to one, and starts that unit with a buff that "
        "adds 100 percent hit speed, move speed, and damage. The rows support a returned ally, "
        "not a claim that Sauna always creates a literal Knight."
    )
    md.append("")

    md.append("## Trait thresholds can change the recipient")
    md.append("")
    md.append(
        "A higher trait tier is not always the same buff with a larger number. Goblins at tier "
        "2 give 30 percent dodge to Goblin-tagged allies. At tier 4, the target group widens to "
        "all allied Minis and Heroes and the stored dodge value becomes 35 percent. Mage tiers "
        "also target the whole allied team with extra energy per hit, while Rogue tiers stay on "
        "Rogue-tagged allies and change their critical values."
    )
    md.append("")
    md.append(
        "This is why reading only the headline percentage misses part of a synergy. The target "
        "group can be the real upgrade."
    )
    md.append("")

    md.append("# Raw data")
    md.append("")
    md.append(
        "The rest of this report is the full reference: evidence labels, coverage, modes, unit "
        "rows, upgrades, abilities, effects, progression exports, and source paths."
    )
    md.append("")
    md.append("## Reading the evidence")
    md.append("")
    md.append(
        "- `[D]` A field, row, relationship, or localized string is present in the extracted data."
    )
    md.append(
        "- `[I]` A model supported by several direct references. It is not a replay result."
    )
    md.append(
        "- `[H]` A behavior suggested by names or values but not confirmed by static data."
    )
    md.append(
        "- `[U]` Not answered by this extraction, usually because it requires runtime or server behavior."
    )
    md.append("")
    md.append(
        "Compact tables omit null, false, zero, and sentinel values unless a section calls them out. "
        "The full normalized rows remain at the source paths listed near the end of the report."
    )
    md.append("")
    md.append("## Coverage")
    md.append("")
    md.append(
        md_table(
            ["Dataset", "Count", "What it covers", "Evidence"],
            [
                [
                    "Decoded and normalized packed tables",
                    f"{counts['decoded_tables']} / {counts['normalized_tables']}",
                    f"{counts['decoded_rows']:,} rows, {counts['decoded_fields']:,} declared fields",
                    "[D]",
                ],
                [
                    "Units and heroes",
                    f"{counts['characters']} + {counts['heroes']}",
                    "base stats, tags, skill types, energy, stars, hooks",
                    "[D]",
                ],
                [
                    "Abilities and upgrades",
                    f"{counts['abilities']} abilities; {counts['character_modifiers']} modifiers",
                    "attack/super/startup/death records and modifier operations",
                    "[D]",
                ],
                [
                    "Effects",
                    f"{counts['character_buffs']} buffs; {counts['area_effect_objects']} areas; {counts['projectiles']} projectiles",
                    "damage, healing, control, movement, targeting, lifecycle",
                    "[D]",
                ],
                [
                    "Board and match rules",
                    f"{counts['board_elements']} elements; {counts['game_modes']} modes; {counts['economy_rows_including_continuations']} economy rows",
                    "tiles, map geometry, round loop, elixir and rerolls",
                    "[D]",
                ],
                [
                    "Progression and content configs",
                    f"{counts['raw_gameplay_json_configs']} raw JSON configs",
                    "traits, battle tasks, PvE, drafts, rewards, shops, bots",
                    "[D]",
                ],
            ],
        )
    )
    md.append("")
    md.append(
        "The generator writes validation to `work/organized/reports/mechanics_validation.json`. It checks every normalized row count against `table_index.json`, including empty tables."
    )
    md.append("")
    md.append(
        "For a mechanic question, follow the references from mode and economy to board and formation, then to the character, ability, projectile or area effect, and finally any buff or lifecycle record. The appendices retain the stored fields needed to check each step."
    )
    md.append("")

    md.append("## Round model")
    md.append("")
    md.append("[I] The extracted rows support this layered round model:")
    md.append("")
    md.append(
        "1. `[D]` A named mode points to an economy row, location, player count, and rule flags."
    )
    md.append(
        "2. `[D]` The economy row provides preparation, battle, result delay, elixir, reroll, health, round, pick-list, and board-capacity values."
    )
    md.append(
        "3. `[D]` A deployment combines character base data, star modifier names, formation coordinates, and board-element rules."
    )
    md.append(
        "4. `[D]` An attack or special ability links to a range, target scheme, projectile or area effect, and optional buff or spawn."
    )
    md.append(
        "5. `[D]` Buffs carry state changes, control flags, timers, stacks, event hooks, and lifecycle actions."
    )
    md.append(
        "6. `[U]` The files do not give the authoritative order for simultaneous actions, target ties, timeout resolution, server validation, or random-number generation."
    )
    md.append("")
    md.append("### Stored timing values")
    md.append("")
    md.append(
        "`Autochess_2_Player` stores `BeforePrepareTime=3`, `PrepareTime=20`, `ReadyToBattleTime=3`, and `BattleTime=60`. It starts at 6 elixir, adds 6 each turn, starts with 2 reroll tokens, caps rerolls at 10, has 3 HP, allows 10 board units, and permits 36 rounds. `[D]` These are stored values. The field names and localized skill text support a phase and timer reading, but `[U]` this file set does not prove the unit of every raw timer."
    )
    md.append("")
    md.append(
        "`FirstMatch` stores `PrepareTime=4`, `BattleTime=30`, 4 starting elixir, 4 per-turn elixir, 3 HP, 3 rounds, and a 6-unit board limit in its localized and tutorial-facing configuration. `[D]` `KnightB1` separately has `DeployTime=1000`, while its localized Clash text says `Taunt (2s)`. The text gives a human-facing duration; `[U]` it does not prove that `1000` means one second in every field."
    )
    md.append("")
    md.append("## Match modes and economy")
    md.append("")
    md.append(
        "[D] Named mode rows cover PvE tutorials and PvP configurations. `FirstMatch` is PvE with a maximum player count of 2. `Autochess_2_Player` is PvP with 2 players and `RuleChess=true`. `Autochess_8_Player` is PvP with 8 players and `RuleChess=true`. Blank-name economy rows continue the preceding named row; they are not extra modes."
    )
    md.append("")
    md.append(
        md_table(
            [
                "Mode",
                "Players",
                "Max players",
                "Location",
                "Economy",
                "True rule flags",
                "Draft",
            ],
            mode_rows(ctx),
        )
    )
    md.append("")
    economy_headers = [
        "Economy",
        "Initial",
        "Before prepare",
        "Prepare",
        "Ready",
        "Battle",
        "Pre sudden death",
        "Frenzy",
        "Start elixir",
        "Turn elixir",
        "Interest rate",
        "Interest cap",
        "HP damage cap",
        "Start rerolls",
        "Turn rerolls",
        "Max rerolls",
        "Reroll cost",
        "Sell rate",
        "Max HP",
        "Max rounds",
        "Win rounds",
        "Pick list",
        "Building list",
        "Chess limit",
        "Multi damage %",
    ]
    md.append(md_table(economy_headers, economy_rows(ctx)))
    md.append("")
    md.append(
        "[D] The ordinary two-player economy stores `MultiDamagePercent=200` for `MultiDamagePlayerNum=1`, `HpDamageCap=2`, and `RerollElixirCost=-1`. `[U]` The static row does not say how a draw, timeout, or multiple surviving units converts into health damage. Interest is explicitly zero in these named rows, so an interest formula cannot be inferred from them."
    )
    md.append("")

    md.append("## Board geometry and board elements")
    md.append("")
    md.append(
        "[D] The normalized maps include 7 columns by 8 rows and 7 columns by 10 rows. Cells store side values `1` and `2`; `[I]` the extracted interpretation treats them as the two deployment regions. The legacy `tilemap_chess` export has 8 rows and 5 populated column fields, so it stays separate rather than being treated as a 7-column map. The tilemap CSV does not encode a world-unit scale."
    )
    md.append("")
    md.append(
        md_table(
            [
                "Name",
                "Type",
                "Lifetime and capacity",
                "Attached state",
                "Triggers and removal",
                "Placement",
                "Recommended heroes",
                "Recommended minis",
            ],
            board_element_rows(ctx),
        )
    )
    md.append("")
    md.append(
        "[D] `MultiTileRule` has `VisibleTurn=1` and `StartTurn=1`, chooses a random element per game, uses the same element on eligible tiles, mirrors positions for both sides, and retains positions across rounds. Named arena sets cover Clone, Charge, Jumppad, Healing, Undying, Invisible, Spotlight, ElectroPower, DevilTrade, Frozen, SPDSurround, Dark, Growing, Collector, Dedication, Transform, Unstoppable, Curse, and RandomBuff."
    )
    md.append("")
    md.append(
        "[I] The rows support reading a tile as a combat-state source rather than scenery alone. `ClonePad1` attaches `CloneBuff1` for stored time `50000`; `ChargingEnergyPad` attaches `ChargingEnergy1` and a `tile_charge` trigger; `UndyingPad` attaches `ReviveBase`; and `InvisibleTile` attaches `InvisibleTileBuff` for stored time `6000`. `[U]` The row schema does not identify the activation event for every tile."
    )
    md.append("")
    md.append(
        md_details(
            "All 26 board arena-set rows",
            md_table(
                ["Arena set", "Rule", "Board element"],
                [
                    [
                        group,
                        row.get("BoardElementsRules") or "(continuation)",
                        row.get("BoardElements") or "(none)",
                    ]
                    for group, row in carry_forward(ctx["board_arenas"])
                ],
            ),
        )
    )
    md.append("")
    md.append(
        md_details(
            "All 4 board-element rules",
            md_table(
                [
                    "Rule",
                    "Visible",
                    "Start",
                    "End",
                    "Random per game",
                    "Same element",
                    "Mirror",
                    "Keep position",
                ],
                [
                    [
                        row.get("Name") or "(continuation)",
                        row.get("VisibleTurn"),
                        row.get("StartTurn"),
                        row.get("EndTurn") or "(none)",
                        row.get("RandomBoardElementPerGame"),
                        row.get("SameElementForAllTiles"),
                        row.get("SamePositionForBoth"),
                        row.get("SamePositionForAllRounds"),
                    ]
                    for row in ctx["board_rules"]
                ],
            ),
        )
    )
    md.append("")

    md.append("## Units, heroes, and every localized base power")
    md.append("")
    md.append(
        "[D] The curated export has 102 character rows and 17 hero rows. It keeps live-looking units, tutorial duplicates, buildings, summons, dummy objects, and special-mode content instead of filtering by `IsInUse`."
    )
    md.append("")
    md.append(
        "[D] Skill types are Common, Clash, KO, Super, and Passive. Rarity values are Common 0, Uncommon 1, Rare 2, Epic 3, Legendary 4, and Mythic 5. The 12 non-null character tags are Ranger, Mage, Rogue, Goblins, Undead, Royal, Rider, Sea, Specialist, Elixir, Clan, and Saint."
    )
    md.append("")
    md.append(
        md_table(
            [
                "Unit",
                "Role",
                "Rarity",
                "Tag",
                "Skill type",
                "Base stats",
                "Localized power text",
                "Upgrade modifier slots",
                "Per-star fields",
                "Ability and lifecycle links",
            ],
            power_rows(ctx),
        )
    )
    md.append("")
    md.append(
        "The unit table stays literal. `[D]` Descriptions such as `Spear Goblin: Throw a 10 DMG spear`, `HeroMonk: Palm Strike deals 100 DMG to 1 enemy`, and `HeroSkeletonKing: ... REVIVE! with 40% HP` come from English localization. `[I]` The character and relation rows provide a reasonable static mapping from those descriptions to named skill hooks. `[U]` The descriptions do not establish server order, target tie-breaking, or whether an outdated or special-mode row is live."
    )
    md.append("")
    md.append("### Energy, movement, stars, and deployment")
    md.append("")
    md.append(
        "[D] All hero rows store `CanMove=true` and `RedeployCount=1` in this export. Fifteen of the 17 hero rows store `ManaCost=4`; `BossLavaGolem` and `HeroGoldenKnight` store 0. `HeroBarbarian` stores max energy 9, startup energy 1, +1 energy on attack, and +1 energy when taking damage. `HeroSkeletonKing` stores max energy 8 and starts with `HeroSKReviveBase`."
    )
    md.append(
        "[D] Ordinary unit rows expose three modifier slots and level fields, commonly at levels 2, 3, and 4. Per-star stat deltas are separate fields. For example, `KnightB1` has +10 hitpoints and +100 hit speed per star, while `HeroBarbarian` has +15 hitpoints and +300 hit speed per star. `[U]` The client data does not show how duplicate purchases, level caps, or server-side inventory checks are enforced."
    )
    md.append("")

    md.append("## Ability records and triggers")
    md.append("")
    md.append(
        f"[D] The raw `abilities.json` export contains {len(ctx['abilities'])} records. Character relations point to attack, startup, optional, and death ability names. Ability rows expose target schemes, ranges, target inheritance, hit and wave timing, energy flags, projectiles, buffs, area effects, spawn hooks, pushback, and visual references. A row without direct damage can still describe an event or state transition."
    )
    md.append("")
    md.append(
        "[I] To trace one mechanic, use `character -> ability -> projectile or area effect -> buff or spawn`. This is a static reference graph, not proof that an animation event is authoritative. `[U]` The extraction does not contain the complete runtime scheduler, interrupt queue, or random target algorithm."
    )
    md.append("")
    md.append(
        md_details(
            "All 340 ability records",
            md_table(
                [
                    "Ability",
                    "Type",
                    "Target and range",
                    "Timing and trigger fields",
                    "Effect and link fields",
                    "All other non-default fields",
                ],
                ability_rows(ctx),
            ),
        )
    )
    md.append("")

    md.append("## Every character modifier and upgrade operation")
    md.append("")
    md.append(
        f"[D] `character_modifiers.json` contains {len(ctx['modifiers'])} modifier records. This exhaustive upgrade appendix keeps records with no title, no description, no object operation, or opaque generated names. Character and hero rows reference modifier names through three upgrade slots. Localized titles and descriptions appear when an English TID is available."
    )
    md.append("")
    md.append(
        "Each modifier is shown as a path and parameter operation, such as `ab:AttackAbility -> projectile_count delta=1` or `StartupAbility values=[...]`. `[D]` This is the encoded patch operation. `[I]` It provides a usable model of the intended upgrade effect. `[U]` Applying nested operations exactly as the game does, especially array indexes and repeated modifiers, requires runtime or client implementation evidence."
    )
    md.append("")
    md.append(
        md_details(
            "All 704 character modifier records",
            md_table(
                [
                    "Modifier",
                    "Localized title",
                    "Localized description",
                    "Keywords",
                    "Encoded operation",
                    "Direct character links",
                ],
                modifier_rows(ctx),
            ),
        )
    )
    md.append("")
    md.append(
        md_details(
            "Raw support-unit upgrade rows",
            md_table(
                ["Name", "Target character", "Per-level effect"],
                [
                    [
                        row.get("name"),
                        row.get("targetCharacter"),
                        compact(row.get("effectPerLevel")),
                    ]
                    for row in raw_data("support_unit_upgrades")
                ],
            ),
        )
    )
    md.append("")
    md.append(
        md_details(
            "Raw hero skill-upgrade cost configs",
            md_table(
                ["Name", "Config"],
                [
                    [row.get("name"), field_summary(row, skip=("name",))]
                    for row in raw_data("skill_upgrades")
                ],
            ),
        )
    )
    md.append("")

    md.append("## Buffs, debuffs, control, stacks, and timers")
    md.append("")
    md.append(
        f"[D] The buff export contains {len(ctx['buffs'])} rows and 200 columns. Its fields cover stat deltas, damage and healing, shields, damage caps, invisibility, taunt, silence, disarm, invulnerability, dodge, forced movement, energy and elixir actions, cloning, spawning, revival, conditional buffs, periodic buffs, and event hooks."
    )
    md.append("")
    md.append(
        md_table(
            [
                "Feature",
                "Rows with encoded value",
                "What the field family contains",
                "Evidence boundary",
            ],
            [
                [
                    "Stacking",
                    buff_features["stacking"],
                    "`StackingBuff` and often `StackingBuffCount`",
                    "[D] Count is a schema value, not a guarantee that every stack path is active.",
                ],
                [
                    "Revival",
                    buff_features["revive"],
                    "`IsRevive`, delay, fixed or percentage health, energy, start effect, optional revive buff",
                    "[D]",
                ],
                [
                    "Untargetable / untouchable",
                    buff_features["untargetable"],
                    "Separate state flags",
                    "[D] They are not one generic immunity.",
                ],
                ["Freeze", buff_features["freeze"], "`IsFreeze`", "[D]"],
                ["Dodge", buff_features["dodge"], "`HasDodge` and `DodgeRate`", "[D]"],
                [
                    "Forced movement",
                    buff_features["forced_move"],
                    "destination, speed, height, fixed time, pushback checks",
                    "[D]",
                ],
                [
                    "Energy disabled",
                    buff_features["energy_disabled"],
                    "`EnergyDisabled` and related energy fields",
                    "[D]",
                ],
            ],
        )
    )
    md.append("")
    md.append(
        "Examples: `[D]` `IceWizardSlowDown` stores -35% hit speed and -35% move speed. `WizardFireDebuff` stores 2 damage per hit and stacking count 1. `SkeletonReviveBase` stores a 2500 delay and 6 fixed revive health. `ReviveBase` stores a 2500 delay and 30% revive health. `HeroSKReviveBase` stores a 2500 delay and 40% revive health. These values remain raw unless the localized text itself gives seconds."
    )
    md.append("")
    md.append(
        md_details(
            "All 625 character buff records",
            md_table(
                [
                    "Buff",
                    "Effect classes",
                    "Damage / healing / defense values",
                    "State and control values",
                    "Timing values",
                    "Lifecycle values",
                    "All other non-default fields",
                ],
                buff_rows(ctx),
            ),
        )
    )
    md.append("")

    md.append("## Projectiles and area effects")
    md.append("")
    md.append(
        f"[D] The projectile export has {len(ctx['projectiles'])} rows. {projectile_features['homing']} have homing enabled, {projectile_features['trail_effect']} link a trail effect, {projectile_features['target_buff']} apply a target buff, {projectile_features['spawn_area_effect']} spawn an area-effect object, and {projectile_features['chained_hit']} store a nonzero chained-hit count."
    )
    md.append("")
    md.append(
        "Examples: `[D]` `WizardB3ProjectileSpecal` stores speed 1500, homing, damage 3, `EndHitRange=Cross1`, `WizardFireDebuff`, and buff time 4500. `ElectroDragonB1Projectile` stores damage 85, `ChainedHitRange=Range3`, and chained-hit count 4. `HeroRoyalChampionSuperProjectile` stores `Manhattan3` and chained-hit count 3. `[I]` These fields let a projectile carry damage, state, movement, or another effect."
    )
    md.append("")
    md.append(
        md_details(
            "All 119 projectile records",
            md_table(
                [
                    "Projectile",
                    "Motion and range",
                    "Damage and movement",
                    "Targets and buffs",
                    "Spawns and chains",
                    "All other non-default fields",
                ],
                projectile_rows(ctx),
            ),
        )
    )
    md.append("")
    md.append(
        f"[D] The area-effect table contains {len(ctx['area_effects'])} rows. It exposes life duration, area range, start delay, hit speed, per-hit damage, buffs, self buffs, target roles, target limits and sorting, projectile creation, character spawning, cloning, follow-owner behavior, owner destruction, task hooks, and interruption fields. `MegaKnightStun` stores `Manhattan2`, life duration 1500, damage 2, and `AirStun1` for 2000."
    )
    md.append("")
    md.append(
        md_details(
            "All 157 area-effect records",
            md_table(
                [
                    "Area effect",
                    "Lifetime and range",
                    "Damage and buffs",
                    "Target rules",
                    "Spawns and ownership",
                    "All other non-default fields",
                ],
                area_effect_rows(ctx),
            ),
        )
    )
    md.append("")

    md.append("## Ranges, targeting, and movement")
    md.append("")
    md.append(
        "[D] The range table contains 44 definitions. It uses chessboard, Manhattan, cross, line, x-axis, y-axis, reversed-line, and dynamic-offset forms. A nonzero minimum range records an inner exclusion in the stored geometry; rectangle variants use a line range plus a parameter. `[I]` Read geometry separately from target role. A projectile can select enemies, allies, heroes, minis, or buildings while an area effect supplies a different range and target limit."
    )
    md.append("")
    md.append(
        md_table(
            ["Range", "Type", "Min stored range", "Max stored range", "Parameter"],
            [
                [
                    row.get("Name"),
                    row.get("RangeType"),
                    row.get("MinRange"),
                    row.get("MaxRange"),
                    row.get("RangeParam"),
                ]
                for row in ctx["ranges"]
            ],
        )
    )
    md.append("")
    md.append(
        "[D] Character rows include `CanMove`, collision radius, board jump segments, deploy time, projectile start offsets, facing, pushback immunity, and optional row transforms. Ability records include target inheritance and whether a target is required. Projectile rows include homing, projectile range, collision checks, height, gravity, drag, pushback, and chained-hit range. `[U]` These tables do not encode the full target tie-break order or pathfinding cost function."
    )
    md.append("")
    md.append(
        md_details(
            "All 172 board-element rotation rows",
            md_table(
                ["Row", "Rotation group", "Rotation"],
                [
                    [index, group, row.get("Rotation")]
                    for index, (group, row) in enumerate(
                        carry_forward(ctx["board_rotations"]), start=1
                    )
                ],
            ),
        )
    )
    md.append("")

    md.append("## Summons, death abilities, revival, and transformation")
    md.append("")
    md.append(
        "[D] The lifecycle inventory below is built from character, buff, area-effect, and projectile fields. It includes `Giant Skeleton` and `Lumberjack` death abilities, death-spawn rows, object spawns, clone flags, revive delays and health, owner-follow behavior, and Natureborn's transform link to `HeroNatureBornDeer` for stored front rows 2 through 3."
    )
    md.append("")
    md.append(
        md_table(["Source type", "Record", "Lifecycle fields"], lifecycle_rows(ctx))
    )
    md.append("")
    md.append(
        "Examples: `[D]` Witch's localized power says it summons 2 Skeletons. Skeleton King has a direct `HeroSKReviveBase` starting buff and a 40% localized revive description. `[D]` Buff rows also encode `DeathSpawn=LavaSoldierB1` with count 1, `SpawnObject=KnightB1` or `SkeletonB1`, and `Clone` on the clone buff. `[U]` Static rows do not settle whether a death ability, revive, death spawn, and board tile resolve in a fixed order when they share a timestamp."
    )
    md.append("")

    md.append("## Traits and battle tags")
    md.append("")
    md.append(
        "[D] `character_tag.csv` supplies tag identity, icon references, description IDs, and thresholds at 2 and 4 units. `autochess_buff.csv` supplies threshold rows with extra buffs, extra board elements, target scope, random target counts, tag hooks, delayed activation, and optional per-round elixir, reroll-token, and star bonuses. `battle_trait.json` adds 18 task-based trait configs with actions and target schemes."
    )
    md.append("")
    md.append(
        md_table(
            [
                "Trait threshold",
                "Required amount",
                "All",
                "Enemy",
                "Random",
                "Random count",
                "Rule",
                "Extra board element",
                "Extra buff",
                "Elixir / reroll / star bonus",
                "Delayed",
            ],
            trait_rows(ctx),
        )
    )
    md.append("")
    md.append(
        md_details(
            "All 18 raw battle-trait configs",
            md_table(
                ["Trait", "Task config"],
                [
                    [row.get("name"), field_summary(row, skip=("name",))]
                    for row in ctx["battle_traits"]
                ],
            ),
        )
    )
    md.append("")
    md.append(
        "`Bruiser` stores requirement rows 2 and 3 and selects a random unit by star in its extra-board-element fields. `Tank` and `Support` also have requirement rows at 2 and 3. `[D]` Tag identity and threshold effects are separate records in these exports. `[I]` That supports a reusable trait layer. `[U]` The stacking order when multiple trait rows and unit buffs overlap is runtime-only."
    )
    md.append("")

    md.append("## Progression, drafts, PvE, and shops")
    md.append("")
    md.append(
        "[D] Progression data is split across experience levels, trophy road, unit progression, season rewards, battle passes, battle tasks, shop rotations, login calendars, collectible rewards, league curves, and chest pools. `[I]` These rows describe content graphs and grant recipes. They do not establish server-side inventory validation or grant timing."
    )
    md.append("")
    md.append(
        md_table(
            ["Export", "Rows", "Directly visible mechanic"],
            [
                [
                    "exp_levels",
                    len(load_normalized("csv_logic/exp_levels")),
                    "level-to-next-level XP and player level reward references",
                ],
                [
                    "trophy_road",
                    len(load_normalized("csv_logic/trophy_road")),
                    "trophy thresholds and reward chest IDs",
                ],
                [
                    "usl_unit_progressions",
                    len(load_normalized("csv_logic/usl_unit_progressions")),
                    "gold, fragment, required USL, XP, emote-slot, and announcer unlock fields",
                ],
                [
                    "season_rewards",
                    len(load_normalized("csv_logic/season_rewards")),
                    "star thresholds and reset reward chest IDs",
                ],
                [
                    "battle_passes",
                    len(load_normalized("csv_logic/battle_passes")),
                    "free and paid tier chest IDs, skip costs, repeating tiers",
                ],
                [
                    "battle_task_rewards",
                    len(load_normalized("csv_logic/battle_task_rewards")),
                    "event ability triggers, instant/permanent buffs, max triggers, thresholds",
                ],
                [
                    "shop_rotations",
                    len(load_normalized("csv_logic/shop_rotations")),
                    "named rotations and collectible IDs",
                ],
                [
                    "board_waves_pve",
                    len(load_normalized("csv_logic/board_waves_pve")),
                    "PVE content, modifiers, hero levels, coordinates, and board elements",
                ],
                [
                    "draft_configs / draft_pools",
                    f"{len(raw_data('draft_configs'))} / {len(raw_data('draft_pools'))}",
                    "round choices, pool unit types, copies, stars, and ability levels",
                ],
                [
                    "raid_bosses",
                    len(raw_data("raid_bosses")),
                    "cooldown, party size, progress points, modifier pools, timeout, and rewards",
                ],
            ],
        )
    )
    md.append("")
    md.append(
        "Examples: `[D]` the first experience rows use `ExpToNextLevel=5`; the base trophy road begins at trophy 0 with a Barbarian King fragment chest and continues at trophy 20 with a Spear Goblin fragment chest; `s1_s2` season rewards include a 30-star threshold and `reset_gold_4000`; the Lava Golem raid row stores a 43200 player cooldown and a 172800 beginner timeout. `[U]` These integers are not converted into hours or days unless a field name or localized text provides that unit."
    )
    md.append("")

    md.append("## Modes, randomness, AI, and animation limits")
    md.append("")
    md.append(
        "[D] Card rolls and rerolls list candidate cards and deck-choice indexes. Board waves can carry content, hero level, ability levels, coordinates, board elements, and a `RandomSeed` field, often blank. Bot configs and decks contain named behavior presets such as `BotNewBieLowCost`, `BotTraitFirst`, `BotStarFirst`, `BotDynamicDifficulty`, and `BotNoMercy`."
    )
    md.append(
        "[H] The names suggest cost, trait, star, and difficulty priorities, but they do not prove decision order or show that every preset is active in a shipped mode. `[U]` Static lists do not establish matchmaking, server randomization, target ties, anti-cheat validation, or the runtime bot tree."
    )
    md.append("")
    md.append(
        "[D] Character relations connect 119 characters and heroes to skins and ability names. The content graph inventory reports 198 normalized animation JSON files and 5,426 animation references. `[U]` Animation and FX names do not prove damage timing or server execution order."
    )
    md.append("")

    md.append("## Normalized-table audit")
    md.append("")
    md.append(
        "The index below covers every packed table in `table_index.json`. The generator checks each count against its normalized JSON file and keeps empty tables as empty audit results."
    )
    md.append("")
    md.append(
        md_table(
            ["Table", "Rows", "Fields", "Decoded path", "Normalized status"],
            normalized_inventory(ctx["table_index"]),
        )
    )
    md.append("")
    md.append(
        md_details(
            "Raw gameplay JSON config inventory",
            md_table(["Config", "Rows or entries", "Shape", "Path"], raw_inventory()),
        )
    )
    md.append("")
    md.append("### Content appendices")
    md.append("")
    md.append(
        "These appendices summarize the normalized progression, wave, draft, and economy exports. A compact row may omit default fields, but the normalized JSON keeps them and validation counts every row."
    )
    md.append("")
    for table_name in progression_tables():
        rows = generic_normalized_rows(table_name)
        md.append(
            md_details(
                f"{generic_table_label(table_name)}: {len(rows)} rows",
                md_table(["Row", "Continuation group", "Non-default fields"], rows),
            )
        )
        md.append("")
    md.append("## Source paths")
    md.append("")
    md.append("Paths below are relative to `apps/clash-mini`.")
    md.append("")
    md.append(
        "- Counts and every packed-table row check: `work/organized/gameplay/summary.json`, `table_index.json`, `schema_documentation.json`, and `work/organized/reports/mechanics_validation.json`."
    )
    md.append(
        "- Units and relations: `work/organized/gameplay/characters.json`, `heroes.json`, `character_relations.json`, and normalized `csv_logic__characters.json` / `csv_logic__characters_heroes.json`."
    )
    md.append(
        "- Every ability and upgrade: `work/organized/raw_assets/csv_logic/abilities.json`, `character_modifiers.json`, `support_unit_upgrades.json`, `skill_upgrades.json`, plus normalized character rows."
    )
    md.append(
        "- Buffs, projectiles, areas, and ranges: `work/organized/gameplay/character_buffs.json`, `projectiles.json`, normalized `csv_logic__character_buffs.json`, `csv_logic__projectiles.json`, `csv_logic__area_effect_objects.json`, and `csv_logic__ranges.json`."
    )
    md.append(
        "- Board and match: normalized `csv_logic__board_elements.json`, `board_element_rules.json`, `board_element_rotation.json`, `board_element_arena.json`, `game_modes.json`, `autochess_economy.json`, and the three tilemap exports."
    )
    md.append(
        "- Traits and progression: normalized `character_tag.json`, `autochess_buff.json`, `battle_task_rewards.json`, `exp_levels.json`, `trophy_road.json`, `usl_unit_progressions.json`, `season_rewards.json`, `battle_passes.json`, and the raw `battle_trait.json` config."
    )
    md.append(
        "- English localization: `work/organized/data/csv_decoded/localization/texts.csv` and normalized `localization__texts.json`."
    )
    md.append(
        "- Animation graph limit: `work/organized/reports/content_graphs.json` and `work/organized/content_graphs/relationships.jsonl`."
    )
    md.append("")
    md.append("## Limits of static APK data")
    md.append("")
    md.append(
        "- `[U]` Server authority, anti-cheat checks, matchmaking, hidden balance values, and protocol validation."
    )
    md.append(
        "- `[U]` Exact units for every raw timer, speed, height, radius, and damage field."
    )
    md.append(
        "- `[U]` The order of simultaneous projectile, area, buff, death, revive, and tile events."
    )
    md.append(
        "- `[U]` Target tie-breaking, pathfinding, collision resolution, and random-number seeding at runtime."
    )
    md.append(
        "- `[U]` Whether unused, tutorial, outdated, special-mode, or duplicated rows were active in the captured build."
    )
    md.append("")
    md.append(
        "Treat the evidence label as part of each result. A row in this report describes the captured client data; it does not prove that the row was active in a particular match."
    )
    md.append("")
    return "\n".join(md)


def stat_card(value: Any, label: str, note: str) -> str:
    return f'<div class="stat-card"><strong>{html.escape(str(value))}</strong><span>{html.escape(label)}</span><small>{html.escape(note)}</small></div>'


def html_section(
    number: str, title: str, intro: str, body: str, section_id: str
) -> str:
    return (
        f'<section id="{section_id}" class="report-section">'
        f'<div class="section-heading"><span>{number}</span><h2>{html.escape(title)}</h2></div>'
        f'<p class="section-intro">{html.escape(intro)}</p>{body}</section>'
    )


def make_html(ctx: dict[str, Any], validation: dict[str, Any]) -> str:
    counts = validation["counts"]
    projectile_features = validation["projectile_features"]
    buff_features = validation["buff_features"]
    powers = power_rows(ctx)
    modifiers = modifier_rows(ctx)
    abilities = ability_rows(ctx)
    buffs = buff_rows(ctx)
    projectiles = projectile_rows(ctx)
    areas = area_effect_rows(ctx)

    mode_table = html_table(
        "modes",
        ["Mode", "Players", "Max", "Location", "Economy", "Rules", "Draft"],
        mode_rows(ctx),
    )
    economy_table = html_table(
        "economy",
        [
            "Economy",
            "Initial",
            "Before",
            "Prepare",
            "Ready",
            "Battle",
            "Pre sudden",
            "Frenzy",
            "Start elixir",
            "Turn elixir",
            "Interest",
            "Interest cap",
            "HP cap",
            "Start rerolls",
            "Turn rerolls",
            "Max rerolls",
            "Reroll cost",
            "Sell rate",
            "Max HP",
            "Max rounds",
            "Win rounds",
            "Pick list",
            "Building list",
            "Chess limit",
            "Multi damage %",
        ],
        economy_rows(ctx),
    )
    board_table = html_table(
        "board-elements",
        [
            "Element",
            "Type",
            "Lifetime / capacity",
            "Attached state",
            "Triggers",
            "Placement",
            "Heroes",
            "Minis",
        ],
        board_element_rows(ctx),
    )
    power_table = html_table(
        "powers",
        [
            "Unit",
            "Role",
            "Rarity",
            "Tag",
            "Skill",
            "Base stats",
            "Localized power",
            "Upgrade slots",
            "Per-star",
            "Ability links",
        ],
        powers,
    )
    modifier_table = html_table(
        "modifiers",
        [
            "Modifier",
            "Title",
            "Description",
            "Keywords",
            "Encoded operation",
            "Character links",
        ],
        modifiers,
    )
    ability_table = html_table(
        "abilities",
        [
            "Ability",
            "Type",
            "Target / range",
            "Timing / triggers",
            "Effects / links",
            "All non-default fields",
        ],
        abilities,
    )
    buff_table = html_table(
        "buffs",
        [
            "Buff",
            "Classes",
            "Damage / healing / defense",
            "State / control",
            "Timing",
            "Lifecycle",
            "All non-default fields",
        ],
        buffs,
    )
    projectile_table = html_table(
        "projectiles",
        [
            "Projectile",
            "Motion / range",
            "Damage / movement",
            "Targets / buffs",
            "Spawns / chains",
            "All non-default fields",
        ],
        projectiles,
    )
    area_table = html_table(
        "areas",
        [
            "Area effect",
            "Lifetime / range",
            "Damage / buffs",
            "Target rules",
            "Spawns / ownership",
            "All non-default fields",
        ],
        areas,
    )
    range_table = html_table(
        "ranges",
        ["Range", "Type", "Min", "Max", "Parameter"],
        [
            [
                row.get("Name"),
                row.get("RangeType"),
                row.get("MinRange"),
                row.get("MaxRange"),
                row.get("RangeParam"),
            ]
            for row in ctx["ranges"]
        ],
    )
    lifecycle_table = html_table(
        "lifecycle",
        ["Source", "Record", "Encoded lifecycle fields"],
        lifecycle_rows(ctx),
    )
    trait_table = html_table(
        "traits",
        [
            "Trait",
            "Required",
            "All",
            "Enemy",
            "Random",
            "Random count",
            "Rule",
            "Board element",
            "Buff",
            "Elixir / reroll / star",
            "Delayed",
        ],
        trait_rows(ctx),
    )
    audit_table = html_table(
        "table-audit",
        ["Table", "Rows", "Fields", "Decoded path", "Normalized"],
        normalized_inventory(ctx["table_index"]),
    )
    raw_table = html_table(
        "raw-configs", ["Config", "Rows / entries", "Shape", "Path"], raw_inventory()
    )

    progression_html: list[str] = []
    for table_name in progression_tables():
        rows = generic_normalized_rows(table_name)
        table_id = "appendix-" + re.sub(r"[^a-z0-9]+", "-", table_name.lower()).strip(
            "-"
        )
        progression_html.append(
            details(
                f"{generic_table_label(table_name)}: {len(rows)} rows",
                html_table(
                    table_id, ["Row", "Continuation group", "Non-default fields"], rows
                ),
            )
        )

    flow_svg = """
<div class="diagram-panel">
<svg viewBox="0 0 960 220" role="img" aria-labelledby="flow-title flow-desc">
  <title id="flow-title">Static mechanics resolution path</title>
  <desc id="flow-desc">A mode selects economy and board rules, unit hooks select an ability, effects apply buffs or lifecycle changes, and the result is resolved by runtime authority.</desc>
  <defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0 L10 5 L0 10 Z" fill="var(--muted-foreground)"/></marker></defs>
  <g class="svg-node svg-hot"><rect x="20" y="70" width="145" height="70" rx="10"/><text x="92" y="98" text-anchor="middle">Mode</text><text x="92" y="119" text-anchor="middle" class="svg-sub">economy + flags</text></g>
  <g class="svg-node"><rect x="205" y="70" width="145" height="70" rx="10"/><text x="277" y="98" text-anchor="middle">Board state</text><text x="277" y="119" text-anchor="middle" class="svg-sub">tiles + formation</text></g>
  <g class="svg-node svg-hot"><rect x="390" y="70" width="145" height="70" rx="10"/><text x="462" y="98" text-anchor="middle">Unit hook</text><text x="462" y="119" text-anchor="middle" class="svg-sub">attack / Clash / Super</text></g>
  <g class="svg-node"><rect x="575" y="70" width="145" height="70" rx="10"/><text x="647" y="98" text-anchor="middle">Effect</text><text x="647" y="119" text-anchor="middle" class="svg-sub">projectile / area</text></g>
  <g class="svg-node svg-warn"><rect x="760" y="70" width="180" height="70" rx="10"/><text x="850" y="98" text-anchor="middle">Runtime result</text><text x="850" y="119" text-anchor="middle" class="svg-sub">order remains unknown</text></g>
  <path class="svg-arrow" d="M165 105 H205" marker-end="url(#arrow)"/><path class="svg-arrow" d="M350 105 H390" marker-end="url(#arrow)"/><path class="svg-arrow" d="M535 105 H575" marker-end="url(#arrow)"/><path class="svg-arrow" d="M720 105 H760" marker-end="url(#arrow)"/>
  <text x="480" y="184" text-anchor="middle" class="svg-caption">[D] authored links are visible through Effect. [U] scheduler, target ties, and server authority are not.</text>
</svg><span class="diagram-caption">This graph is a map of references, not a replay engine.</span></div>"""

    evidence_html = """
<div class="legend-grid">
  <div class="legend direct"><b>[D] Direct</b><span>Field, relationship, or localized string present in the extraction.</span></div>
  <div class="legend inference"><b>[I] Inference</b><span>Strong model built from several direct references.</span></div>
  <div class="legend hypothesis"><b>[H] Hypothesis</b><span>Suggested by names or patterns, not proven by static data.</span></div>
  <div class="legend unknown"><b>[U] Unknown</b><span>Runtime, server, or missing-schema behavior.</span></div>
</div>"""

    hero_stats = (
        '<div class="stats">'
        + "".join(
            [
                stat_card(
                    f"{counts['decoded_tables']} / {counts['normalized_tables']}",
                    "packed tables",
                    f"{counts['decoded_rows']:,} rows checked",
                ),
                stat_card(
                    f"{counts['characters']} + {counts['heroes']}",
                    "units + heroes",
                    "every curated row shown",
                ),
                stat_card(
                    f"{counts['abilities']}", "ability records", "raw authored config"
                ),
                stat_card(
                    f"{counts['character_modifiers']}",
                    "upgrade records",
                    "every modifier listed",
                ),
                stat_card(
                    f"{counts['character_buffs']}", "buff records", "200-column schema"
                ),
                stat_card(
                    f"{counts['projectiles']} / {counts['area_effect_objects']}",
                    "projectiles / areas",
                    "effect carriers",
                ),
            ]
        )
        + "</div>"
    )

    story_html = """
<div class="story" aria-label="Player field notes">
  <section id="targeting" class="field-note field-note-wide">
    <div class="note-index">Field note 01</div>
    <div class="note-copy"><h2>Placement is a targeting instruction</h2><p>A Mini does not simply attack the nearest enemy forever. Of 340 ability records, 95 inherit a previous target and 20 explicitly refresh it. Other selectors ask for the farthest unit, the lowest or highest health, a building first, a random unit, or the nearest target other than the current one.</p><p>That makes deployment part of combat. A front unit can capture attention and keep it, while a later effect may deliberately break that lock. The rows show which selector is requested. They do not show how the runtime breaks a perfect distance or health tie.</p></div>
    <aside class="margin-mark"><span>95</span> abilities pull their previous target</aside>
  </section>
  <section id="attack-phases" class="field-note">
    <div class="note-index">Field note 02</div>
    <div class="note-copy"><h2>An attack is a sequence, not one cooldown</h2><p>Attack records separate wind-up, wind-down, loop, range, target source, and effect links. Barbarian stores wave values of 800 and 800. Pekka stores 1600 and 960. Both use Range1 and retain their previous target.</p><p>A speed change can touch a staged action rather than one simple timer. The integers compare records, but they do not establish one universal conversion to seconds or animation frames.</p></div>
  </section>
  <section id="movement" class="field-note field-note-shift">
    <div class="note-index">Field note 03</div>
    <div class="note-copy"><h2>Movement lives in the effect chain</h2><p>There is no single base movement-speed column that explains how every troop walks. Movement is split across unit flags, collision radii, jump animation phases, ranges, abilities, and buffs.</p><p>Hog Rider's dash is a jump with distance 3 and Range4. It travels in a straight ranged direction, carries a stun area, and ignores the speed modifier. Fisherman's opening hook instead moves its target. The data distinguishes jumps, pulls, forced destinations, forbidden movement, and pushback immunity. Runtime path choice and collision resolution remain unknown.</p></div>
    <aside class="margin-mark"><span>7</span> columns on both named chess maps</aside>
  </section>
  <section id="tiles" class="field-note field-note-wide">
    <div class="note-index">Field note 04</div>
    <div class="note-copy"><h2>Tiles can rewrite a round</h2><p>MultiTileRule chooses one board element per game, mirrors its positions for both players, and keeps those positions across rounds. Both sides receive the same problem in the same place.</p><p>The tile can revive a unit at 30 percent health, clone one at 30 percent, pay one elixir after every seven hits, or transform a Mini into a random one costing one more elixir while preserving its stars. Other rows trade health for damage, freeze allies and enemies, or grant control immunity. A tile is a small rules engine attached to a coordinate.</p></div>
  </section>
  <section id="knockouts" class="field-note">
    <div class="note-index">Field note 05</div>
    <div class="note-copy"><h2>A knockout can help the opponent</h2><p>Elixir Golem gives 3 elixir to both sides when knocked out. Skeleton King starts with a revive record that restores 40 percent health. The ordinary revive base restores 30 percent.</p><p>Sauna returns the first knocked-out ally after five seconds. Its starting buff adds 100 percent hit speed, move speed, and damage. A Knight object appears as the spawn template, but another field overrides the placed chess unit. The rows support a returned ally, not a guaranteed literal Knight.</p></div>
    <aside class="margin-mark danger"><span>+3</span> elixir to each side from Elixir Golem</aside>
  </section>
  <section id="traits" class="field-note field-note-shift">
    <div class="note-index">Field note 06</div>
    <div class="note-copy"><h2>Trait thresholds can change the recipient</h2><p>Goblins at tier 2 give 30 percent dodge to Goblin-tagged allies. At tier 4, the target group widens to every allied Mini and Hero and the stored value rises to 35 percent.</p><p>Mage tiers also target the whole allied team with extra energy per hit. Rogue tiers remain on Rogue-tagged allies and change their critical values. The headline percentage is only half the synergy. The target group can be the real upgrade.</p></div>
  </section>
</div>"""

    sections = []
    sections.append(
        html_section(
            "R01",
            "Reading the report",
            "The extraction exposes authored data, not the server scheduler.",
            evidence_html
            + '<div class="callout"><b>Scope</b><p>All counts and examples refer to the com.supercell.clashmini 1.2592.6 extraction. Compact rows omit null, false, zero, and sentinel values. Source paths are listed in the audit section.</p></div>',
            "evidence",
        )
    )
    sections.append(
        html_section(
            "R02",
            "Round loop, modes, and economy",
            "A mode row points to an economy row, location, player count, and rule flags.",
            flow_svg
            + mode_table
            + economy_table
            + '<p class="note"><b>[D]</b> Autochess_2_Player stores 6 starting elixir, 6 per turn, 60 battle time, 3 HP, 36 rounds, and a 10-unit chess limit. FirstMatch stores 4 preparation time, 30 battle time, 4 starting elixir, 3 rounds, and a 6-unit limit. Raw timer units are not generalized here.</p>',
            "round-loop",
        )
    )
    sections.append(
        html_section(
            "R03",
            "Board geometry and tiles",
            "Both named chess maps have seven columns. Tile rows attach state, area effects, triggers, or lifecycle buffs.",
            board_table
            + '<div class="two-col"><div class="ve-card"><h3>Map shapes</h3><p><b>[D]</b> tilemap_chess_7x8 is 8 rows x 7 columns. tilemap_chess_7x10 is 10 rows x 7 columns. The legacy tilemap_chess export is 8 rows with 5 populated column fields.</p></div><div class="ve-card"><h3>Rule model</h3><p><b>[D]</b> MultiTileRule starts on turn 1, randomizes per game, mirrors positions, and keeps positions across rounds. Activation timing is <b>[U]</b>.</p></div></div>',
            "board",
        )
    )
    sections.append(
        html_section(
            "R04",
            "Unit powers and hero skills",
            "The index keeps 102 character rows and 17 hero rows, including objects, tutorials, and special-mode records.",
            power_table
            + '<p class="note"><b>[D]</b> Localized descriptions include concrete values such as Knight taunting the front 12 tiles for 2s, Monk dealing 100 damage to one enemy, and Skeleton King reviving with 40% HP. The text records authored intent, not live server behavior.</p>',
            "powers",
        )
    )
    sections.append(
        html_section(
            "R05",
            "Every upgrade operation",
            "Character modifiers pair localized descriptions with the encoded patch operations behind star choices.",
            modifier_table
            + '<p class="note"><b>[D]</b> 704 modifier rows are listed. A row can have no title, no localized description, no object operation, or an opaque generated name. The report keeps that absence instead of filling it with a guess.</p>',
            "upgrades",
        )
    )
    sections.append(
        html_section(
            "R06",
            "Abilities, timing, and targeting",
            "Ability records connect unit hooks to target schemes, ranges, timers, energy events, and effect links.",
            ability_table
            + range_table
            + '<p class="note"><b>[I]</b> To trace one mechanic, follow character to ability to projectile or area to buff or lifecycle action. <b>[U]</b> Interrupt ordering, target ties, and animation authority are not encoded.</p>',
            "abilities",
        )
    )
    sections.append(
        html_section(
            "R07",
            "Buffs, control, and stacks",
            "Buff rows keep control, defense, movement, energy, and lifecycle fields separate.",
            '<div class="stats compact">'
            + "".join(
                [
                    stat_card(
                        buff_features["stacking"],
                        "stacking rows",
                        "StackingBuff is present",
                    ),
                    stat_card(
                        buff_features["revive"],
                        "revive rows",
                        "delay and health fields",
                    ),
                    stat_card(
                        buff_features["forced_move"],
                        "forced movement",
                        "destination or motion fields",
                    ),
                    stat_card(
                        buff_features["energy_disabled"],
                        "energy disabled",
                        "explicit flag",
                    ),
                    stat_card(
                        buff_features["dodge"], "dodge rows", "HasDodge is present"
                    ),
                ]
            )
            + "</div>"
            + buff_table
            + '<p class="note"><b>[D]</b> IceWizardSlowDown stores -35% hit speed and -35% move speed. ReviveBase stores a 2500 delay and 30% health. HeroSKReviveBase stores 2500 and 40%. These raw values stay unconverted.</p>',
            "buffs",
        )
    )
    sections.append(
        html_section(
            "R08",
            "Projectiles and area effects",
            "Projectile and area rows can deal damage, apply buffs, move targets, chain, spawn, or follow an owner.",
            projectile_table
            + area_table
            + '<p class="note"><b>[D]</b> 88 projectiles are homing, 23 apply a target buff, 13 spawn an area effect, and 4 store a chained-hit count. MegaKnightStun stores Manhattan2, life 1500, damage 2, and AirStun1 for 2000.</p>',
            "effects",
        )
    )
    sections.append(
        html_section(
            "R09",
            "Lifecycle and traits",
            "Death, revive, clone, transform, summon, and trait threshold records sit beside combat effects.",
            lifecycle_table
            + trait_table
            + '<p class="note"><b>[D]</b> Natureborn links to HeroNatureBornDeer for stored transform rows 2 through 3. Witch localizes a 2-Skeleton summon. Static data does not prove the order of simultaneous death and revive triggers.</p>',
            "lifecycle",
        )
    )
    sections.append(
        html_section(
            "R10",
            "Progression and content exports",
            "Reward and mode data is split across named tables. The appendices preserve their row counts and non-default fields.",
            '<div class="ve-card"><p><b>[D]</b> The first XP rows use 5 XP to next level. Trophy road begins at trophy 0 with a Barbarian King fragment chest and has a continuation at trophy 20 with a Spear Goblin fragment chest. Season rewards include a 30-star reset row. The Lava Golem raid config stores a 43200 player cooldown and a 172800 beginner timeout.</p></div>'
            + "".join(progression_html),
            "progression",
        )
    )
    sections.append(
        html_section(
            "R11",
            "Audit and provenance",
            "Every packed table and raw gameplay JSON config has a count and source path.",
            audit_table
            + raw_table
            + '<div class="callout"><b>Runtime questions</b><p>Timer units, target tie-breaking, pathfinding, simultaneous event order, server authority, random seeds, and whether tutorial or outdated rows are live in a selected mode.</p></div><p class="source-note">Relative source roots: work/organized/gameplay, work/organized/raw_assets/csv_logic, work/organized/data/csv_decoded/localization. Validation: work/organized/reports/mechanics_validation.json.</p>',
            "audit",
        )
    )

    nav = "".join(
        f'<a href="#{section_id}">{number} <span>{title}</span></a>'
        for number, title, section_id in [
            ("01", "Targeting", "targeting"),
            ("02", "Attack phases", "attack-phases"),
            ("03", "Movement", "movement"),
            ("04", "Tiles", "tiles"),
            ("05", "Knockouts", "knockouts"),
            ("06", "Traits", "traits"),
            ("--", "Raw data", "raw-data"),
            ("R01", "Reading", "evidence"),
            ("R02", "Round loop", "round-loop"),
            ("R03", "Board", "board"),
            ("R04", "Powers", "powers"),
            ("R05", "Upgrades", "upgrades"),
            ("R06", "Abilities", "abilities"),
            ("R07", "Buffs", "buffs"),
            ("R08", "Effects", "effects"),
            ("R09", "Lifecycle", "lifecycle"),
            ("R10", "Progression", "progression"),
            ("R11", "Sources", "audit"),
        ]
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="plannotator-theme" content="host">
<meta name="description" content="A player-focused field guide to Clash Mini's hidden targeting, movement, tile, knockout, and trait mechanics, followed by the complete APK data reference.">
<link rel="icon" href="data:,">
<title>Clash Mini: what the game was really doing</title>
<style>
:root {{
  --background:#11130f; --foreground:#e8e1cf; --card:#1a1d16; --card-foreground:#f3ecd9;
  --muted:#25291f; --muted-foreground:#aaa893; --primary:#c9ff46; --primary-foreground:#11130f;
  --secondary:#87d8c3; --accent:#f4b84b; --accent-foreground:#11130f; --destructive:#ff745f;
  --success:#9fe58b; --warning:#f4b84b; --border:#3b4031; --code-bg:#24271e; --ring:#c9ff46; --radius:2px;
  --font-body:Charter,'Bitstream Charter','Iowan Old Style','Palatino Linotype',serif;
  --font-display:Haettenschweiler,'Franklin Gothic Condensed','Aptos Display',sans-serif;
  --font-mono:'IBM Plex Mono','Fira Code','Courier New',monospace;
}}
*,*::before,*::after{{box-sizing:border-box}} html{{scroll-behavior:smooth}} body{{margin:0;background:var(--background);color:var(--foreground);font:17px/1.7 var(--font-body);-webkit-font-smoothing:antialiased}}
a{{color:var(--primary)}} .shell{{display:grid;grid-template-columns:230px minmax(0,1fr);max-width:1440px;margin:0 auto}} .sidebar{{position:sticky;top:0;height:100dvh;padding:30px 18px;border-right:1px solid var(--border);background:var(--background);overflow:auto}}
.brand{{font:600 .68rem/1.5 var(--font-mono);letter-spacing:.1em;text-transform:uppercase;color:var(--muted-foreground);margin-bottom:26px}} .brand strong{{display:block;color:var(--primary);font:400 1.8rem/.9 var(--font-display);letter-spacing:.04em;margin-bottom:8px}} .toc{{display:grid;gap:1px}} .toc a{{color:var(--muted-foreground);text-decoration:none;padding:7px 8px;border-left:2px solid transparent;font:600 .61rem var(--font-mono);letter-spacing:.03em}} .toc a:hover,.toc a:focus-visible{{border-left-color:var(--primary);color:var(--foreground);background:var(--muted)}} .toc span{{font:400 .72rem var(--font-mono);margin-left:4px}}
.content{{min-width:0;padding:52px clamp(22px,5vw,72px) 100px}} .hero{{max-width:920px;border-bottom:1px solid var(--border);padding:52px 0 60px}}
.eyebrow,.note-index,.section-heading>span,.stat-card span,.table-tools label,.source-note,.raw-kicker{{font:600 .66rem var(--font-mono);letter-spacing:.08em;text-transform:uppercase;color:var(--muted-foreground)}} h1,h2,h3{{font-family:var(--font-display);font-weight:400;letter-spacing:.01em}} h1{{max-width:780px;margin:14px 0 22px;font-size:clamp(3rem,6vw,5.5rem);line-height:.95}} h2{{margin:0;font-size:clamp(1.9rem,3.5vw,3rem);line-height:1.05}} h3{{margin:0 0 8px;font-size:1.45rem}} .lede{{max-width:690px;color:#cbc5b3;font-size:1.12rem;line-height:1.6}} .hero-meta{{display:flex;flex-wrap:wrap;gap:9px 22px;margin-top:24px;color:var(--muted-foreground);font:600 .66rem var(--font-mono);text-transform:uppercase;letter-spacing:.05em}} .jump-link{{display:inline-block;margin-top:28px;width:max-content;padding:9px 12px;border:1px solid var(--primary);color:var(--primary);font:600 .7rem var(--font-mono);text-decoration:none;text-transform:uppercase;letter-spacing:.06em}}
.story{{max-width:920px;padding:30px 0 20px}} .field-note,.field-note-wide{{display:grid;grid-template-columns:110px minmax(0,700px);gap:22px;margin:72px 0;scroll-margin-top:24px;position:relative}} .field-note-shift{{margin-left:0}} .note-index{{padding-top:5px;color:var(--primary)}} .note-copy{{border-top:1px solid var(--border);padding-top:16px}} .note-copy h2{{margin-bottom:20px}} .note-copy p{{max-width:680px;margin:0 0 1.05em;color:#cbc5b3;font-size:1.03rem}} .margin-mark{{grid-column:2;width:max-content;border-top:1px solid var(--accent);padding-top:7px;color:var(--muted-foreground);font:600 .64rem/1.45 var(--font-mono);text-transform:uppercase}} .margin-mark span{{display:inline;color:var(--accent);font:600 1rem var(--font-mono);margin-right:6px}} .margin-mark.danger{{border-color:var(--destructive)}} .margin-mark.danger span{{color:var(--destructive)}}
.raw-portal{{max-width:920px;margin:100px 0 80px;padding:32px; border:1px solid var(--primary);background:var(--card);color:var(--foreground);scroll-margin-top:20px}} .raw-portal h2{{font-size:clamp(2.5rem,5vw,4rem);line-height:1;margin:10px 0 20px}} .raw-portal>p{{max-width:730px;font-size:1.05rem;color:#cbc5b3}} .raw-kicker{{color:var(--primary)}} .raw-tools{{display:flex;align-items:end;flex-wrap:wrap;gap:10px;margin:24px 0 18px}} .raw-tools label{{color:var(--muted-foreground)}} .raw-tools input{{display:block;margin-top:6px}} .raw-tools button,.raw-tools input{{border:1px solid var(--border);background:var(--background);color:var(--foreground);padding:9px 11px;font:600 .72rem var(--font-mono)}} .raw-tools button{{cursor:pointer}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:8px;margin:22px 0 4px;max-width:1120px}} .stat-card{{min-width:0;border:1px solid var(--border);background:var(--card);padding:14px}} .raw-portal .stat-card{{border-color:var(--border);background:var(--background);color:var(--foreground)}} .stat-card strong{{display:block;font:400 1.75rem/1.1 var(--font-display);color:inherit}} .stat-card span{{display:block;margin-top:7px}} .raw-portal .stat-card span,.raw-portal .stat-card small{{color:var(--muted-foreground)}} .stat-card small{{display:block;margin-top:5px;color:var(--muted-foreground);font-size:.76rem}}
.report-section{{max-width:1120px;margin-top:76px;scroll-margin-top:22px}} .section-heading{{display:flex;align-items:baseline;gap:14px;border-bottom:1px solid var(--border);padding-bottom:12px;margin-bottom:16px}} .section-heading>span{{color:var(--primary)}} .section-heading h2{{font-size:clamp(1.9rem,3vw,2.75rem)}} .section-intro{{max-width:720px;margin:0 0 24px;color:var(--muted-foreground)}} .legend-grid,.two-col{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}} .legend,.ve-card,.callout{{border:1px solid var(--border);background:var(--card);padding:16px}} .legend{{display:flex;gap:12px;align-items:baseline}} .legend b{{font:.72rem var(--font-mono);white-space:nowrap}} .legend span{{color:var(--muted-foreground);font-size:.85rem}} .legend.direct b{{color:var(--success)}} .legend.inference b{{color:var(--primary)}} .legend.hypothesis b{{color:var(--warning)}} .legend.unknown b{{color:var(--destructive)}}
.callout{{border-left:3px solid var(--primary);margin:18px 0}} .callout b{{font:.72rem var(--font-mono);text-transform:uppercase;letter-spacing:.06em;color:var(--primary)}} .callout p,.ve-card p{{margin:7px 0 0;color:var(--muted-foreground)}} .note{{border-left:2px solid var(--accent);padding:10px 14px;color:var(--muted-foreground);background:rgba(244,184,75,.06)}} .source-note{{margin-top:22px;overflow-wrap:anywhere}}
.diagram-panel{{margin:20px 0;padding:18px;border:1px solid var(--border);background:var(--card);overflow:hidden}} .diagram-panel svg{{width:100%;min-width:620px;height:auto}} .diagram-caption{{display:block;text-align:center;color:var(--muted-foreground);font:.68rem var(--font-mono);margin-top:8px}} .svg-node rect{{fill:var(--card);stroke:var(--border);stroke-width:1.5}} .svg-node text{{fill:var(--foreground);font:600 14px var(--font-mono)}} .svg-node .svg-sub,.svg-caption{{fill:var(--muted-foreground);font:10px var(--font-mono)}} .svg-hot rect{{fill:rgba(201,255,70,.07);stroke:var(--primary)}} .svg-warn rect{{fill:rgba(244,184,75,.09);stroke:var(--warning)}} .svg-arrow{{stroke:var(--muted-foreground);stroke-width:1.5;fill:none}}
.table-block{{margin:18px 0}} .table-tools{{display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin:0 0 8px}} .table-tools input,#global-search{{min-width:220px;border:1px solid var(--border);background:var(--card);color:var(--foreground);padding:8px 10px;font:.78rem var(--font-mono)}} .table-count{{color:var(--muted-foreground);font:.68rem var(--font-mono)}} .table-wrap{{overflow:auto;border:1px solid var(--border);background:var(--card);max-height:580px}} table{{width:100%;border-collapse:collapse;min-width:680px}} th,td{{padding:9px 11px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top;overflow-wrap:anywhere}} th{{position:sticky;top:0;z-index:1;background:var(--muted);color:var(--muted-foreground);font:600 .67rem var(--font-mono);text-transform:uppercase;letter-spacing:.055em}} td{{font:400 .76rem/1.45 var(--font-mono)}} tr:last-child td{{border-bottom:0}} tbody tr:nth-child(even){{background:rgba(255,255,255,.018)}} tbody tr:hover{{background:rgba(201,255,70,.055)}} .appendix{{margin:13px 0;border:1px solid var(--border);background:var(--card);overflow:hidden}} .appendix summary{{cursor:pointer;padding:13px 15px;font:600 .78rem var(--font-mono);color:var(--foreground);list-style:none}} .appendix summary::before{{content:'+';color:var(--primary);display:inline-block;width:18px}} .appendix[open] summary::before{{content:'-'}} .appendix>.table-block{{margin:0;padding:0 12px 12px}} .compact .stat-card strong{{font-size:1.7rem}} .compact{{margin-top:12px}}
@media(max-width:900px){{.shell{{display:block}} .sidebar{{position:relative;height:auto;border-right:0;border-bottom:1px solid var(--border);padding:16px 20px}} .brand{{margin-bottom:10px}} .toc{{display:flex;overflow:auto;gap:3px;padding-bottom:2px}} .toc a{{white-space:nowrap}} .content{{padding-top:25px}} .field-note,.field-note-wide{{grid-template-columns:92px minmax(0,1fr)}}}}
@media(max-width:620px){{body{{font-size:16px}} h1{{font-size:2.8rem}} .content{{padding-left:15px;padding-right:15px}} .hero{{padding:36px 0 44px}} .field-note,.field-note-wide{{display:block;margin:58px 0}} .note-index{{margin-bottom:9px}} .margin-mark{{margin:16px 0 0}} .raw-portal{{padding:24px 18px}} .raw-portal h2{{font-size:2.5rem}} .legend-grid,.two-col{{grid-template-columns:1fr}} .diagram-panel{{overflow:auto}} .table-tools{{align-items:flex-start;flex-direction:column}} .table-tools input{{width:100%;min-width:0}}}}
@media(prefers-reduced-motion:reduce){{html{{scroll-behavior:auto}}}}
</style>
</head>
<body>
<div class="shell">
<aside class="sidebar"><div class="brand"><strong>Clash Mini</strong>field notes and raw mechanics<br>APK 1.2592.6</div><nav class="toc" aria-label="Report sections">{nav}</nav></aside>
<main class="content">
<header class="hero"><div class="eyebrow">A field guide recovered from the final APK</div><h1>What the game was really doing</h1><p class="lede">Placement chose more than a starting square. Targets could persist, tiles could alter death, and a trait upgrade could quietly change who received the bonus. This is the readable route through those mechanics.</p><div class="hero-meta"><span>Package com.supercell.clashmini</span><span>Source APK 1.2592.6</span><span>Authored client data</span></div><a class="jump-link" href="#targeting">Open the field notes</a></header>
{story_html}
<section id="raw-data" class="raw-portal"><div class="raw-kicker">Part II / complete reference</div><h2>Raw data</h2><p>Every decoded mode, unit, upgrade, ability, buff, projectile, area, lifecycle record, progression export, and source path follows. Evidence labels separate stored values from inference and runtime unknowns.</p><div class="raw-tools"><label for="global-search">Search the reference<input id="global-search" placeholder="unit, effect, TID, value" autocomplete="off"></label><button id="expand-all" type="button">Expand appendices</button></div>{hero_stats}</section>
{"".join(sections)}
</main></div>
<script>
(function() {{
  const tables = Array.from(document.querySelectorAll('[data-filter-table]'));
  function updateTable(input) {{
    const id = input.dataset.filterTable;
    const table = document.getElementById(id);
    if (!table) return;
    const query = input.value.trim().toLowerCase();
    let visible = 0;
    table.querySelectorAll('tbody tr').forEach(row => {{
      const show = !query || (row.dataset.search || '').includes(query);
      row.hidden = !show;
      if (show) visible++;
    }});
    const count = document.querySelector('[data-count-for="' + id + '"]');
    if (count) count.textContent = visible + ' / ' + table.querySelectorAll('tbody tr').length + ' rows';
  }}
  tables.forEach(input => {{ input.addEventListener('input', () => updateTable(input)); updateTable(input); }});
  const global = document.getElementById('global-search');
  if (global) global.addEventListener('input', () => {{
    const query = global.value.trim().toLowerCase();
    document.querySelectorAll('.appendix').forEach(detail => {{ if (query) detail.open = true; }});
    document.querySelectorAll('table.searchable tbody tr').forEach(row => {{ row.hidden = !!query && !(row.dataset.search || '').includes(query); }});
  }});
  const expand = document.getElementById('expand-all');
  if (expand) expand.addEventListener('click', () => {{
    const details = Array.from(document.querySelectorAll('.appendix'));
    const open = details.some(item => !item.open);
    details.forEach(item => item.open = open);
    expand.textContent = open ? 'Collapse appendices' : 'Expand appendices';
  }});
}})();
</script>
</body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="run all checks without rewriting reports",
    )
    args = parser.parse_args()
    validation = validate()
    REPORTS.mkdir(parents=True, exist_ok=True)
    VALIDATION_PATH.write_text(
        json.dumps(validation, indent=2) + "\n", encoding="utf-8"
    )
    if not args.validate_only:
        context = build_context()
        MARKDOWN_PATH.write_text(make_markdown(context, validation), encoding="utf-8")
        HTML_PATH.write_text(make_html(context, validation), encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": validation["all_checks_passed"],
                "validation": str(VALIDATION_PATH),
                "markdown": str(MARKDOWN_PATH),
                "html": str(HTML_PATH),
            }
        )
    )


if __name__ == "__main__":
    main()
