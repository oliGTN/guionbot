import requests
import json
import goutils
import golog
import os

import data


# Candidate reduced payload for profiling/equivalence tests only.
# Do not use this in load_player until its Crinolo output has been compared
# with the existing full PlayerProfileResponse payload for characters and ships.
CRINOLO_PLAYER_FIELDS = ("name", "playerId", "allyCode", "level")


def _protobuf_has_field(message, field_name):
    """Return whether an optional proto2 field is explicitly present."""
    try:
        return message.HasField(field_name)
    except (ValueError, AttributeError):
        return False


def _crinolo_unit_from_protobuf(unit, era_levels):
    """Convert only Crinolo inputs, avoiding MessageToDict on the full Unit."""
    from google.protobuf.json_format import MessageToDict

    result = {}
    for field_name in ("id", "definitionId", "currentRarity", "currentLevel", "currentTier"):
        if _protobuf_has_field(unit, field_name):
            result[field_name] = getattr(unit, field_name)

    # Match MessageToDict's default omission of empty repeated fields and
    # unset optional members, while keeping the native lowerCamelCase keys.
    # go.load_player() normalizes these repeated fields to [] before the
    # existing Crinolo call. Crinolo directly calls forEach/map on them.
    result["equipment"] = [
        {
            key: getattr(item, key)
            for key in ("equipmentId", "slot")
            if _protobuf_has_field(item, key)
        }
        for item in unit.equipment
    ]
    result["skill"] = [
        {
            key: getattr(item, key)
            for key in ("id", "tier")
            if _protobuf_has_field(item, key)
        }
        for item in unit.skill
    ]

    # StatMod contains nested Stat values (including int64 decimal fields).
    # Delegate only these relatively small nested messages to protobuf's JSON
    # formatter so int64 values retain the same string representation as the
    # former full MessageToDict conversion.
    result["equippedStatMod"] = []
    for mod in unit.equippedStatMod:
        mod_dict = MessageToDict(mod)
        mod_dict.setdefault("secondaryStat", [])
        result["equippedStatMod"].append(mod_dict)

    if _protobuf_has_field(unit, "relic"):
        result["relic"] = MessageToDict(unit.relic)

    # Crinolo's native roster adapter reads purchasedAbilityId (with a "d").
    if unit.purchaseAbilityId:
        result["purchasedAbilityId"] = list(unit.purchaseAbilityId)

    definition_id = result.get("definitionId", "").split(":")[0]
    if definition_id in era_levels:
        result["eraLevel"] = era_levels[definition_id]
    return result


def build_reduced_player_payload(player):
    """Build a Crinolo-only JSON candidate from a dict or Player protobuf.

    The full nested mod stat values are retained. The protobuf path traverses
    Unit fields directly and formats only nested StatMod messages, avoiding a
    full JSON conversion of every roster unit. This helper remains opt-in until
    its Crinolo output is proven equivalent to the full payload.
    """
    from google.protobuf.message import Message

    if isinstance(player, Message):
        payload = {
            field_name: getattr(player, field_name)
            for field_name in CRINOLO_PLAYER_FIELDS
            if _protobuf_has_field(player, field_name)
        }
        era_levels = {
            era_unit.unitBaseId: era_unit.eraLevel
            for era_unit in player.eraUnitStatus
            if _protobuf_has_field(era_unit, "unitBaseId")
            and _protobuf_has_field(era_unit, "eraLevel")
        }
        payload["rosterUnit"] = [
            _crinolo_unit_from_protobuf(unit, era_levels)
            for unit in player.rosterUnit
        ]
        return payload

    payload = {
        key: player[key] for key in CRINOLO_PLAYER_FIELDS
        if key in player
    }
    era_levels = {
        era_unit.get("unitBaseId"): era_unit.get("eraLevel", 0)
        for era_unit in player.get("eraUnitStatus", [])
        if era_unit.get("unitBaseId") is not None
    }
    roster = []
    for unit in player.get("rosterUnit", player.get("roster", [])):
        reduced_unit = {
            key: unit[key] for key in (
                "id", "definitionId", "currentRarity", "currentLevel",
                "currentTier", "equipment", "skill", "equippedStatMod",
                "relic", "purchaseAbilityId", "purchasedAbilityId", "eraLevel"
            ) if key in unit
        }
        definition_id = reduced_unit.get("definitionId", "").split(":")[0]
        if definition_id in era_levels:
            reduced_unit["eraLevel"] = era_levels[definition_id]
        if "purchaseAbilityId" in reduced_unit and "purchasedAbilityId" not in reduced_unit:
            reduced_unit["purchasedAbilityId"] = reduced_unit.pop("purchaseAbilityId")
        roster.append(reduced_unit)
    payload["rosterUnit"] = roster
    return payload


crinolo_url = 'http://localhost:3223/api?flags='
default_url_options = 'statIDs,unscaled,calcGP,gameStyle'
base_options = 'statIDs,unscaled,calcGP,withoutModCalc'


def compare_crinolo_payloads(player, url_options=default_url_options, max_differences=20):
    """Diagnostic A/B test: full protobuf JSON versus reduced Crinolo payload.

    This function is opt-in and does not alter the production add_stats path.
    It sends two requests to the local Crinolo service and compares the parsed
    responses recursively. The returned report intentionally includes only
    summary/difference information, not the potentially large player payloads.
    """
    import time
    from google.protobuf.json_format import MessageToDict

    started = time.perf_counter()
    full_payload = MessageToDict(player)
    # Reproduce the exact pre-Crinolo normalization currently performed by
    # go.load_player(), so the reference request matches production behavior.
    era_units = {
        item.get("unitBaseId"): item
        for item in full_payload.get("eraUnitStatus", [])
        if item.get("unitBaseId") is not None
    }
    for unit in full_payload.get("rosterUnit", []):
        unit.setdefault("equipment", [])
        unit.setdefault("skill", [])
        unit.setdefault("equippedStatMod", [])
        for mod in unit["equippedStatMod"]:
            mod.setdefault("secondaryStat", [])
        unit_id = unit.get("definitionId", "").split(":")[0]
        if unit_id in era_units:
            unit["eraLevel"] = era_units[unit_id].get("eraLevel", 0)
    full_build_seconds = time.perf_counter() - started

    started = time.perf_counter()
    reduced_payload = build_reduced_player_payload(player)
    reduced_build_seconds = time.perf_counter() - started

    full_json = json.dumps([full_payload], separators=(",", ":"), ensure_ascii=False)
    reduced_json = json.dumps([reduced_payload], separators=(",", ":"), ensure_ascii=False)

    def call_crinolo(payload_json):
        request_started = time.perf_counter()
        response = requests.post(
            crinolo_url + url_options,
            data=payload_json.encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        elapsed = time.perf_counter() - request_started
        if response.status_code != 200:
            raise RuntimeError(
                "Crinolo HTTP %s: %s" % (
                    response.status_code,
                    response.text[:1000],
                )
            )
        decoded = response.json()
        if not isinstance(decoded, list) or not decoded:
            raise RuntimeError("Unexpected Crinolo response: expected a non-empty list")
        return decoded[0], elapsed

    full_result, full_crinolo_seconds = call_crinolo(full_json)
    reduced_result, reduced_crinolo_seconds = call_crinolo(reduced_json)

    differences = []

    def short_value(value, limit=120):
        if isinstance(value, (dict, list)):
            summary = "<%s: %d items>" % (
                type(value).__name__, len(value)
            )
        else:
            summary = repr(value)
        return summary if len(summary) <= limit else summary[:limit - 3] + "..."

    def add_difference(path, left, right):
        if len(differences) < max_differences:
            differences.append({
                "path": path,
                "full": short_value(left),
                "reduced": short_value(right),
            })

    def compare_values(path, left, right):
        if len(differences) >= max_differences:
            return
        if isinstance(left, dict) and isinstance(right, dict):
            for key in sorted(set(left) | set(right)):
                if len(differences) >= max_differences:
                    break
                if key not in left:
                    add_difference(path + "." + key, "<missing>", right[key])
                elif key not in right:
                    add_difference(path + "." + key, left[key], "<missing>")
                else:
                    compare_values(path + "." + key, left[key], right[key])
        elif isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                add_difference(path + ".length", len(left), len(right))
            for index, (left_item, right_item) in enumerate(zip(left, right)):
                if len(differences) >= max_differences:
                    break
                compare_values("%s[%d]" % (path, index), left_item, right_item)
        elif left != right:
            add_difference(path, left, right)

    # Crinolo returns the input profile with calculated fields added. The
    # reduced request intentionally omits unrelated profile metadata, so
    # comparing whole responses would report expected echo differences.
    # Equivalence here means every unit receives identical calculated stats
    # and GP, which are the fields this integration consumes from Crinolo.
    full_roster = full_result.get("rosterUnit", full_result.get("roster", []))
    reduced_roster = reduced_result.get("rosterUnit", reduced_result.get("roster", []))
    if len(full_roster) != len(reduced_roster):
        add_difference("result.rosterUnit.length", len(full_roster), len(reduced_roster))
    for index, (full_unit, reduced_unit) in enumerate(zip(full_roster, reduced_roster)):
        if len(differences) >= max_differences:
            break
        unit_id = full_unit.get("definitionId", full_unit.get("defId", str(index)))
        if unit_id != reduced_unit.get("definitionId", reduced_unit.get("defId", str(index))):
            add_difference("result.rosterUnit[%d].definitionId" % index, unit_id,
                           reduced_unit.get("definitionId", reduced_unit.get("defId", str(index))))
            continue
        for field_name in ("stats", "gp"):
            compare_values("result.rosterUnit[%d].%s" % (index, field_name),
                           full_unit.get(field_name, "<missing>"),
                           reduced_unit.get(field_name, "<missing>"))
            if len(differences) >= max_differences:
                break

    def unit_count(result):
        roster = result.get("rosterUnit", result.get("roster", []))
        return len(roster) if isinstance(roster, list) else len(roster) if isinstance(roster, dict) else None

    return {
        "equivalent": not differences,
        "difference_count_reported": len(differences),
        "difference_limit": max_differences,
        "differences_truncated": len(differences) >= max_differences,
        "input_roster_units": len(getattr(player, "rosterUnit", [])),
        "full_result_roster_units": unit_count(full_result),
        "reduced_result_roster_units": unit_count(reduced_result),
        "payload_bytes": {
            "full": len(full_json.encode("utf-8")),
            "reduced": len(reduced_json.encode("utf-8")),
        },
        "build_seconds": {
            "full": round(full_build_seconds, 6),
            "reduced": round(reduced_build_seconds, 6),
        },
        "crinolo_seconds": {
            "full": round(full_crinolo_seconds, 6),
            "reduced": round(reduced_crinolo_seconds, 6),
        },
        "differences": differences,
    }


# IN: dict_player with "roster" as a list
def add_stats(dict_player):
    return add_stats_with_options(dict_player, default_url_options)

# IN: dict_player with "roster" as a list
def add_base_stats(dict_player):
    # connect to crinolo stat cmmputer
    ec, et, d_stats_base = add_stats_with_options(dict_player, base_options)
    if ec!=0:
        return ec, et, None

    # Keep only "base" and "gear" from the computed d_stats_base
    d_stats_base_dict = goutils.roster_from_list_to_dict(d_stats_base)
    new_unit_list = []
    for unit in dict_player["rosterUnit"]:
        unit_id = unit["definitionId"].split(":")[0]

        if "stats" in d_stats_base_dict["rosterUnit"][unit_id]:
            base_stats = d_stats_base_dict["rosterUnit"][unit_id]["stats"]
            for stat_type in ["base", "gear"]:
                if stat_type in base_stats:
                    unit["stats"][stat_type] = base_stats[stat_type]

            # units without stats are considered out of player roster
            # so only units with stats are aadded in the roster
            new_unit_list.append(unit)

    dict_player["rosterUnit"] = new_unit_list

    return 0, "", dict_player


# IN: dict_player with "roster" as a list
def add_stats_with_options(dict_player, url_options):
    dict_unitsList = data.get("unitsList_dict.json")

    try:
        r=requests.post(crinolo_url+url_options, json=[dict_player])
        golog.log('DBG', "crinolo_url: "+crinolo_url+url_options)
        golog.log('DBG', "r.status_code: "+str(r.status_code))
        if r.status_code != 200:
            golog.log('ERR', "Cannot connect to crinolo API")
            golog.log('ERR', "status_code: " +str(r.status_code))
            golog.log('ERR', "content: " + r.content.decode('utf-8').replace('\n', ' '))
            golog.log('ERR', "headers: " + str(r.headers))

            return 1, "Cannot connect to crinolo API", dict_player
            
    except requests.exceptions.ConnectionError as e:
        golog.log('ERR', "Cannot connect to Crinolo API")
        golog.log('ERR', e)
        return 1, "Cannot connect to crinolo API", dict_player

    except requests.exceptions.ChunkedEncodingError as e:
        golog.log('ERR', "Cannot read response from Crinolo API")
        golog.log('ERR', e)
        return 1, "Cannot read response from crinolo API", dict_player
    
    dict_player_with_stats = json.loads(r.content.decode('utf-8'))[0]
    
    return 0, "", dict_player_with_stats
