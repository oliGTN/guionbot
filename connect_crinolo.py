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
CRINOLO_UNIT_FIELDS = (
    "id", "definitionId", "currentRarity", "currentLevel", "currentTier",
    "equipment", "skill", "equippedStatMod", "relic", "purchaseAbilityId",
    "purchasedAbilityId", "eraLevel",
)


def build_reduced_player_payload(player):
    """Build a Crinolo-only JSON candidate from a dict or Player protobuf.

    The full nested equipment, skill, mod and relic values are deliberately
    retained: Crinolo uses them to calculate character/ship stats and GP.
    This helper is intentionally not wired into add_stats yet; compare its
    output against the full payload before enabling it in production.
    """
    from google.protobuf.message import Message
    from google.protobuf.json_format import MessageToDict

    if isinstance(player, Message):
        payload = {}
        for field_name in CRINOLO_PLAYER_FIELDS:
            field = player.DESCRIPTOR.fields_by_name.get(field_name)
            if field is not None and player.HasField(field_name):
                payload[field_name] = getattr(player, field_name)

        era_levels = {}
        if hasattr(player, "eraUnitStatus"):
            for era_unit in player.eraUnitStatus:
                if era_unit.HasField("unitBaseId") and era_unit.HasField("eraLevel"):
                    era_levels[era_unit.unitBaseId] = era_unit.eraLevel

        roster = []
        for unit in player.rosterUnit:
            unit_dict = MessageToDict(unit)
            reduced_unit = {
                key: value for key, value in unit_dict.items()
                if key in CRINOLO_UNIT_FIELDS
            }
            definition_id = reduced_unit.get("definitionId", "").split(":")[0]
            if definition_id in era_levels:
                reduced_unit["eraLevel"] = era_levels[definition_id]
            roster.append(reduced_unit)
        payload["rosterUnit"] = roster
        return payload

    payload = {
        key: player[key] for key in CRINOLO_PLAYER_FIELDS
        if key in player
    }
    era_levels = {}
    for era_unit in player.get("eraUnitStatus", []):
        unit_base_id = era_unit.get("unitBaseId")
        if unit_base_id is not None:
            era_levels[unit_base_id] = era_unit.get("eraLevel", 0)

    roster = []
    for unit in player.get("rosterUnit", player.get("roster", [])):
        reduced_unit = {
            key: value for key, value in unit.items()
            if key in CRINOLO_UNIT_FIELDS
        }
        definition_id = reduced_unit.get("definitionId", "").split(":")[0]
        if definition_id in era_levels:
            reduced_unit["eraLevel"] = era_levels[definition_id]
        roster.append(reduced_unit)
    payload["rosterUnit"] = roster
    return payload


crinolo_url = 'http://localhost:3223/api?flags='
default_url_options = 'statIDs,unscaled,calcGP,gameStyle'
base_options = 'statIDs,unscaled,calcGP,withoutModCalc'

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
