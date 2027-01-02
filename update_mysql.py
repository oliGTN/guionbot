import os
import config
import sys
from urllib.parse import uses_netloc, urlparse
import datetime
import time
import re
from wcwidth import wcswidth
import asyncio
from decimal import Decimal
from hashlib import md5
from json import dumps as json_dumps

import goutils
import golog
import data

from mysql.connector import Error
from connect_mysql import (
    adb_connect,
    release_async_connection,
    get_value_async,
    get_table_async,
    get_column_async,
    simple_execute_async,
    executemany_async,
)
from statq import get_player_statq
from portraits import download_texture

async def update_guild_teams(guild_id, dict_team):
#         dict_team {
#             team_name:{
#                 "rarity": unlocking rarity of GV character
#                 "categories": [
#                     [catégorie, nombre nécessaire, {
#                         nom:[id, étoiles min, gear min, étoiles reco,
#                              gear reco, liste zeta, vitesse, nom court]
#                         }
#                     ], ...
#                 ]
#             }
#         }
    # Manage the SQL case where guild_id=null
    if guild_id==None:
        guild_id_test = 'isnull(guild_id)'
        guild_id_txt = 'NULL'
    else:
        guild_id_test = "guild_id='"+guild_id+"'"
        guild_id_txt = "'"+guild_id+"'"

    # Get all team names, in order to delete the teams
    # that are not defined anymore
    query = "SELECT name FROM guild_teams "\
            "WHERE "+guild_id_test+" "
    golog.log("DBG", query)
    teams_to_remove = await get_column_async(query)

    for team_name in dict_team:
        # Note the team as existing, so not to be removed
        if team_name in teams_to_remove:
            teams_to_remove.remove(team_name)

        # team md5
        team_dict = dict_team[team_name]
        team_txt = json_dumps(team_dict, sort_keys=True)
        team_unicode = team_txt.encode('utf-8')
        team_md5 = md5(team_unicode).hexdigest()

        # Check if team exists
        query = "SELECT md5 FROM guild_teams "\
                "WHERE "+guild_id_test+" "\
                "AND name='"+team_name+"' "
        golog.log("DBG", query)
        existing_md5 = await get_value_async(query)

        if existing_md5 == team_md5:
            # the team exists and is unchanged
            continue
        else:
            # delete team
            query = "DELETE FROM guild_teams "\
                    "WHERE "+guild_id_test+" "\
                    "AND name='"+team_name+"' "
            golog.log("DBG", query)
            await simple_execute_async(query)

        # create team
        team_rarity = dict_team[team_name]["rarity"]
        if team_rarity == '':
            team_rarity = 0
        query = "INSERT INTO guild_teams(guild_id, name, GVrarity, md5) "\
                "VALUES("+guild_id_txt+", '"+team_name+"', "+str(team_rarity)+", '"+team_md5+"') "
        golog.log("DBG", query)
        await simple_execute_async(query)

        # get team ID
        query = "SELECT id FROM guild_teams "\
                "WHERE "+guild_id_test+" "\
                "AND name='"+team_name+"' "
        golog.log("DBG", query)
        team_id = await get_value_async(query)

        subteam_list = dict_team[team_name]["categories"]
        for sub_team in subteam_list:
            subteam_name = sub_team[0]
            subteam_min = sub_team[1]
            subteam_toons = sub_team[2]
            
            # create team
            query = "INSERT INTO guild_subteams(team_id, name, minimum) "\
                    "VALUES("+str(team_id)+", '"+subteam_name+"', "+str(subteam_min)+") "
            golog.log("DBG", query)
            await simple_execute_async(query)

            # get subteam ID
            query = "SELECT id FROM guild_subteams "\
                    "WHERE team_id="+str(team_id)+" "\
                    "AND name='"+subteam_name+"' "
            golog.log("DBG", query)
            subteam_id = await get_value_async(query)

            for toon_id in subteam_toons:
                toon = subteam_toons[toon_id]
                toon_rarity_min = toon[1]
                toon_gear_min = str(toon[2])
                toon_rarity_reco = toon[3]
                toon_gear_reco = str(toon[4])
                
                # create roster element of subteam
                query = "INSERT INTO guild_team_roster(subteam_id, unit_id, "\
                        "rarity_min, gear_min, rarity_reco, gear_reco) "\
                        "VALUE("+str(subteam_id)+", '"+toon_id+"', "\
                        ""+str(toon_rarity_min)+", '"+toon_gear_min+"', "\
                        ""+str(toon_rarity_reco)+", '"+toon_gear_reco+"') "
                golog.log("DBG", query)
                await simple_execute_async(query)

                # get roster ID
                query = "SELECT id FROM guild_team_roster "\
                        "WHERE subteam_id="+str(subteam_id)+" "\
                        "AND unit_id='"+toon_id+"' "
                golog.log("DBG", query)
                roster_id = await get_value_async(query)

                for zeta in toon[5].split(","):
                    zeta_id = goutils.get_capa_id_from_short(toon_id, zeta)
                    query = "INSERT INTO guild_team_roster_zetas(roster_id, name) "\
                            "VALUES("+str(roster_id)+", '"+zeta_id+"') "
                    golog.log("DBG", query)
                    await simple_execute_async(query)

                for omicron in toon[6].split(","):
                    omicron_id = goutils.get_capa_id_from_short(toon_id, omicron)
                    query = "INSERT INTO guild_team_roster_omicrons(roster_id, name) "\
                            "VALUES("+str(roster_id)+", '"+omicron_id+"') "
                    golog.log("DBG", query)
                    await simple_execute_async(query)

        # delete not existing teams that were existing before
        if len(teams_to_remove) > 0:
            query = "DELETE FROM guild_teams "\
                    "WHERE "+guild_id_test+" "\
                    "AND name IN "+ str(tuple(teams_to_remove)).replace(",)", ")")
            golog.log("DBG", query)
            await simple_execute_async(query)
            

async def insert_roster_evo(allyCode, defId, evo_txt):
        #adapt syntax ty MYSQL
        evo_txt = evo_txt.replace("'","''")

        if defId!=None:
            query = "INSERT INTO roster_evolutions(allyCode, defId, description) "\
                   +"VALUES("+str(allyCode)+", '"+str(defId)+"', '"+evo_txt+"')"
        else:
            query = "INSERT INTO roster_evolutions(allyCode, description) "\
                   +"VALUES("+str(allyCode)+", '"+evo_txt+"')"
        golog.log("DBG", query)
        await simple_execute_async(query)

    
#####################################################################
# START of update_player and associated functions
#####################################################################
PLAYER_STATS = ['1', '5', '6', '7', '8', '14', '15', '16', '17', '18', '28']

#MYSQL helpers to support the shared cursor
async def cursor_get_value(cursor, query):
    await cursor.execute(query)
    row = await cursor.fetchone()
    return row[0] if row else None


async def cursor_get_column(cursor, query):
    await cursor.execute(query)
    rows = await cursor.fetchall()
    return [row[0] for row in rows]


async def update_player(dict_player, profile_timings=None):
    """Update a complete player using one shared DB connection.

    Optional profile_timings records the major DB phases without changing
    query order, transaction boundaries, or behavior for existing callers.
    """
    mysql_db = None
    cursor = None

    def mark_profile(stage, started):
        if profile_timings is not None:
            profile_timings[stage] = time.perf_counter() - started

    try:
        stage_started = time.perf_counter() if profile_timings is not None else None
        mysql_db = await adb_connect()
        cursor = await mysql_db.cursor()
        mark_profile("db_connect_cursor", stage_started)

        stage_started = time.perf_counter() if profile_timings is not None else None
        player_data = await update_player_general(cursor, dict_player)
        mark_profile("db_general", stage_started)

        stage_started = time.perf_counter() if profile_timings is not None else None
        roster_details = {} if profile_timings is not None else None
        ec, et = await update_player_roster(
            cursor, dict_player, player_data,
            profile_timings=roster_details
        )
        mark_profile("db_roster", stage_started)
        if profile_timings is not None:
            profile_timings.update(roster_details)
        if ec != 0:
            return ec, et

        stage_started = time.perf_counter() if profile_timings is not None else None
        datacron_details = {} if profile_timings is not None else None
        await update_player_datacrons(
            cursor, dict_player, profile_timings=datacron_details
        )
        mark_profile("db_datacrons", stage_started)
        if profile_timings is not None:
            profile_timings.update(datacron_details)

        stage_started = time.perf_counter() if profile_timings is not None else None
        p_modq, p_statq = await update_player_quality(
            cursor, player_data
        )
        mark_profile("db_quality_statq", stage_started)

        stage_started = time.perf_counter() if profile_timings is not None else None
        await update_player_gp_history(
            cursor, player_data, p_modq, p_statq
        )
        mark_profile("db_gp_history", stage_started)

        stage_started = time.perf_counter() if profile_timings is not None else None
        await mysql_db.commit()
        mark_profile("db_commit", stage_started)

    except Error as error:
        golog.log("ERR", error)
        return 1, error

    finally:
        if cursor is not None:
            await cursor.close()
        if mysql_db is not None:
            await release_async_connection(mysql_db)

    return 0, ""


async def update_player_general(cursor, dict_player):
    """Update the players table and return shared player information."""

    allyCode = dict_player["allyCode"]
    playerId = dict_player["playerId"]

    if "guildId" in dict_player:
        guildId = dict_player["guildId"]
        guildName = dict_player["guildName"]
    else:
        guildId = ""
        guildName = ""

    lastActivity_player = int(dict_player["lastActivityTime"])
    lastActivity_ts = datetime.datetime.fromtimestamp(
        lastActivity_player / 1000
    )
    lastActivity = lastActivity_ts.strftime("%Y-%m-%d %H:%M:%S")

    level = dict_player["level"]
    name = dict_player["name"]

    arena_char_rank = None
    arena_ship_rank = None

    for arena in dict_player.get("pvpProfile", []):
        if not "type" in arena:
            #robustness
            continue
        if arena["type"] == "SQUADARENA":
            arena_char_rank = arena["rank"]
        elif arena["type"] == "FLEETARENA":
            arena_ship_rank = arena["rank"]

    arena_char_rank_txt = (
        "NULL" if arena_char_rank is None else str(arena_char_rank)
    )
    arena_ship_rank_txt = (
        "NULL" if arena_ship_rank is None else str(arena_ship_rank)
    )

    if (
        "playerRating" in dict_player
        and "playerRankStatus" in dict_player["playerRating"]
    ):
        rank_status = dict_player["playerRating"]["playerRankStatus"]
        grand_arena_league = rank_status["leagueId"]
        grand_arena_division = 6 - int(rank_status["divisionId"] / 5)

        if "skillRating" in dict_player["playerRating"]["playerSkillRating"]:
            grand_arena_rating = int(
                dict_player["playerRating"]["playerSkillRating"]["skillRating"]
            )
        else:
            grand_arena_rating = 0
    else:
        grand_arena_league = ""
        grand_arena_division = 0
        grand_arena_rating = 0

    grand_arena_rank = grand_arena_league + str(grand_arena_division)

    char_gp = 0
    ship_gp = 0

    for stat in dict_player["profileStat"]:
        if stat["nameKey"] == "STAT_CHARACTER_GALACTIC_POWER_ACQUIRED_NAME":
            char_gp = stat["value"]
        elif stat["nameKey"] == "STAT_SHIP_GALACTIC_POWER_ACQUIRED_NAME":
            ship_gp = stat["value"]

    poUTCOffsetMinutes = dict_player["localTimeZoneOffsetMinutes"]

    query = (
        "INSERT IGNORE INTO players(allyCode) "
        "VALUES(" + str(allyCode) + ")"
    )
    await cursor.execute(query)

    query = (
        "UPDATE players "
        "SET guildId = '" + guildId + "', "
        "guildName = '" + guildName.replace("'", "''") + "', "
        "playerId = '" + playerId + "', "
        "lastActivity = '" + lastActivity + "', "
        "level = " + str(level) + ", "
        "name = '" + str(name).replace("'", "''") + "', "
        "char_gp = " + str(char_gp) + ", "
        "ship_gp = " + str(ship_gp) + ", "
        "arena_char_rank = " + arena_char_rank_txt + ", "
        "arena_ship_rank = " + arena_ship_rank_txt + ", "
        "grand_arena_rank = '" + grand_arena_rank + "', "
        "grand_arena_rating = " + str(grand_arena_rating) + ", "
        "poUTCOffsetMinutes = " + str(poUTCOffsetMinutes) + ", "
        "lastUpdated = CURRENT_TIMESTAMP "
        "WHERE allyCode = " + str(allyCode)
    )
    await cursor.execute(query)

    return {
        "allyCode": allyCode,
        "playerId": playerId,
        "guildName": guildName,
        "arena_char_rank_txt": arena_char_rank_txt,
        "arena_ship_rank_txt": arena_ship_rank_txt,
        "grand_arena_rank": grand_arena_rank,
        "grand_arena_rating": grand_arena_rating,
        "char_gp": char_gp,
        "ship_gp": ship_gp,
        "poUTCOffsetMinutes": poUTCOffsetMinutes,
    }

async def get_roster_ids(cursor, allyCode: int):
    query = "SELECT id, defId FROM roster " \
            "WHERE allyCode="+str(allyCode)
    golog.log("DBG", query)

    await cursor.execute(query)
    roster_rows = await cursor.fetchall()

    return {
        row[1]: row[0]
        for row in roster_rows
    }

async def update_player_roster(
    cursor, dict_player, player_data, profile_timings=None
):
    """Update all characters, mods and abilities.

    Optional timings split the roster phase into its existing sequential
    operations. They do not alter SQL, transaction boundaries, or ordering.
    """
    profile_enabled = profile_timings is not None

    def add_profile(stage, elapsed):
        if profile_enabled:
            profile_timings[stage] = (
                profile_timings.get(stage, 0.0) + elapsed
            )

    dict_unitsList = data.get("unitsList_dict.json")
    dict_modList = data.get("modList_dict.json")
    dict_capas = data.get("unit_capa_list.json")
    dict_stats = data.get("dict_stats.json")

    allyCode = player_data["allyCode"]
    playerId = player_data["playerId"]

    # Prepare character writes in memory, then execute them in batches.
    character_count = len(dict_player["rosterUnit"])
    character_prepare_started = time.perf_counter() if profile_enabled else None
    character_insert_rows = []
    character_update_groups = {}
    for character_id, character in dict_player["rosterUnit"].items():
        if "gp" not in character:
            message = "ERR no gp for " + playerId + ":" + character_id
            golog.log("ERR no gp for ", playerId + ":" + character_id)
            return 1, message

        character_insert_rows.append((allyCode, character_id))
        query, values = build_character_update(
            allyCode, character_id, character, dict_unitsList
        )
        character_update_groups.setdefault(query, []).append(values)
        await asyncio.sleep(0)

    character_prepare_seconds = (
        time.perf_counter() - character_prepare_started
        if profile_enabled else 0.0
    )

    # Keep INSERT IGNORE separate from UPDATE: this preserves the original
    # behavior for columns omitted when a character has no stats payload.
    character_sql_started = time.perf_counter() if profile_enabled else None
    if character_insert_rows:
        await cursor.executemany(
            "INSERT IGNORE INTO roster(allyCode, defId) VALUES(%s, %s)",
            character_insert_rows
        )
    for query, rows in character_update_groups.items():
        await cursor.executemany(query, rows)

    character_batch_write_seconds = (
        time.perf_counter() - character_sql_started
        if profile_enabled else 0.0
    )
    if profile_enabled:
        profile_timings["roster_character_count"] = character_count
        profile_timings["roster_character_prepare"] = character_prepare_seconds
        profile_timings["roster_character_batch_write"] = character_batch_write_seconds
        profile_timings["roster_character_update_groups"] = len(character_update_groups)
        profile_timings["roster_character_upsert"] = (
            character_prepare_seconds + character_batch_write_seconds
        )

    # Get all existing roster IDs for this player in one query.
    stage_started = time.perf_counter() if profile_enabled else None
    roster_ids = await get_roster_ids(cursor, allyCode)
    if profile_enabled:
        add_profile("roster_get_ids", time.perf_counter() - stage_started)
        profile_timings["roster_existing_count"] = len(roster_ids)

    # Get all existing mods
    query = (
        "SELECT id, roster_id "
        "FROM mods "
        "WHERE roster_id IN (" +
        ",".join(str(roster_id) for roster_id in roster_ids.values()) +
        ")"
    )

    golog.log("DBG", query)

    stage_started = time.perf_counter() if profile_enabled else None
    rowcount = await cursor.execute(query)
    golog.log("DBG", "rowcount="+str(rowcount))
    mod_rows = await cursor.fetchall()
    if profile_enabled:
        add_profile("roster_mod_lookup", time.perf_counter() - stage_started)
        profile_timings["roster_existing_mod_count"] = len(mod_rows)

    previous_mods_by_roster = {}

    for mod_id, mod_roster_id in mod_rows:
        previous_mods_by_roster.setdefault(
            mod_roster_id, []
        ).append(mod_id)

    # 2nd Loop on characters, for mods and skills, once roster IDs exist.
    mod_update_seconds = 0.0
    mod_prepare_seconds = 0.0
    skill_update_seconds = 0.0
    skill_prepare_seconds = 0.0
    equipped_mod_count = 0
    skill_count = 0
    mod_rows_to_upsert = []
    obsolete_mod_ids = []
    skill_rows_to_upsert = []
    for character_id, character in dict_player["rosterUnit"].items():
        #Get the roster ID for this character
        roster_id = roster_ids.get(character_id)

        if roster_id is None:
            message = (
                "ERR roster ID not found for "
                + str(allyCode) + ":" + character_id
            )
            golog.log("ERR", message)
            return 1, message

        # update mods
        if roster_id is None:
            message = (
                "ERR roster ID not found for "
                + str(allyCode) + ":" + character_id
            )
            golog.log("ERR", message)
            return 1, message

        previous_mods_ids = previous_mods_by_roster.get(
            roster_id, []
        )

        unit_started = time.perf_counter() if profile_enabled else None
        await update_character_mods(
            cursor,
            roster_id,
            character,
            dict_modList,
            dict_stats,
            previous_mods_ids,
            batch_rows=mod_rows_to_upsert,
            obsolete_mod_ids=obsolete_mod_ids
        )
        if profile_enabled:
            elapsed = time.perf_counter() - unit_started
            mod_update_seconds += elapsed
            mod_prepare_seconds += elapsed
            equipped_mod_count += len(character.get("equippedStatMod", []))

        # Collect skill rows; persist them together after the roster loop.
        unit_started = time.perf_counter() if profile_enabled else None
        await update_character_skills(
            cursor, roster_id, character_id, character, dict_capas,
            batch_rows=skill_rows_to_upsert
        )
        if profile_enabled:
            elapsed = time.perf_counter() - unit_started
            skill_prepare_seconds += elapsed
            skill_count += len(character["skill"])

        #breathe
        await asyncio.sleep(0)

    # Persist all roster skills in one bulk upsert instead of two SQL
    # statements per ability. The unique (roster_id, name) key preserves
    # the previous INSERT IGNORE followed by UPDATE behavior.
    skill_sql_started = time.perf_counter() if profile_enabled else None
    if skill_rows_to_upsert:
        await cursor.executemany(
            "INSERT INTO roster_skills "
            "(roster_id, name, level, omicron_type) "
            "VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "level=VALUES(level), omicron_type=VALUES(omicron_type)",
            skill_rows_to_upsert
        )
    skill_batch_write_seconds = (
        time.perf_counter() - skill_sql_started
        if profile_enabled else 0.0
    )
    skill_update_seconds = skill_prepare_seconds + skill_batch_write_seconds

    # Persist all equipped mods in one bulk upsert instead of two SQL
    # statements per mod. Obsolete mods are deleted in one statement.
    mod_sql_started = time.perf_counter() if profile_enabled else None
    if mod_rows_to_upsert:
        await cursor.executemany(
            "INSERT INTO mods ("
            "id, roster_id, defId, level, pips, mod_set, slot, tier, "
            "prim_stat, prim_value, "
            "sec1_stat, sec1_value, sec2_stat, sec2_value, "
            "sec3_stat, sec3_value, sec4_stat, sec4_value"
            ") VALUES ("
            "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s"
            ") ON DUPLICATE KEY UPDATE "
            "roster_id=VALUES(roster_id), defId=VALUES(defId), "
            "level=VALUES(level), pips=VALUES(pips), "
            "mod_set=VALUES(mod_set), slot=VALUES(slot), "
            "tier=VALUES(tier), prim_stat=VALUES(prim_stat), "
            "prim_value=VALUES(prim_value), "
            "sec1_stat=VALUES(sec1_stat), sec1_value=VALUES(sec1_value), "
            "sec2_stat=VALUES(sec2_stat), sec2_value=VALUES(sec2_value), "
            "sec3_stat=VALUES(sec3_stat), sec3_value=VALUES(sec3_value), "
            "sec4_stat=VALUES(sec4_stat), sec4_value=VALUES(sec4_value)",
            mod_rows_to_upsert
        )
    if obsolete_mod_ids:
        placeholders = ",".join(["%s"] * len(obsolete_mod_ids))
        await cursor.execute(
            "DELETE FROM mods WHERE id IN (" + placeholders + ")",
            tuple(obsolete_mod_ids)
        )
    mod_batch_write_seconds = (
        time.perf_counter() - mod_sql_started
        if profile_enabled else 0.0
    )
    if profile_enabled:
        mod_update_seconds += mod_batch_write_seconds
        profile_timings["roster_mod_prepare"] = mod_prepare_seconds
        profile_timings["roster_mod_batch_write"] = mod_batch_write_seconds
        profile_timings["roster_mod_upsert_count"] = len(mod_rows_to_upsert)
        profile_timings["roster_mod_delete_count"] = len(obsolete_mod_ids)

    if profile_enabled:
        profile_timings["roster_mod_updates"] = mod_update_seconds
        profile_timings["roster_skill_prepare"] = skill_prepare_seconds
        profile_timings["roster_skill_batch_write"] = skill_batch_write_seconds
        profile_timings["roster_skill_upsert_count"] = len(skill_rows_to_upsert)
        profile_timings["roster_skill_updates"] = skill_update_seconds
        profile_timings["roster_equipped_mod_count"] = equipped_mod_count
        profile_timings["roster_skill_count"] = skill_count

    return 0, ""


def build_character_update(
    allyCode, character_id, character, dict_unitsList
):
    """Build the parameterized UPDATE for one roster character.

    Dynamic stat columns are retained exactly as in the original update path:
    absent stats/mods keys do not overwrite existing database values.
    """
    assignments = [
        "allyCode = %s",
        "defId = %s",
        "combatType = %s",
        "forceAlignment = %s",
        "gear = %s",
        "gp = %s",
        "level = %s",
        "eraLevel = %s",
        "rarity = %s",
        "relic_currentTier = %s",
    ]
    values = [
        allyCode,
        character_id,
        dict_unitsList[character_id]["combatType"],
        dict_unitsList[character_id]["forceAlignment"],
        character["currentTier"],
        character["gp"],
        character["currentLevel"],
        character.get("eraLevel"),
        character["currentRarity"],
        character.get("relic", {}).get("currentTier", 0),
    ]

    equipment = [False] * 6
    for eqpt in character.get("equipment", []):
        equipment[eqpt["slot"]] = True
    assignments.append("equipment = %s")
    values.append("".join("1" if value else "0" for value in equipment))

    if "stats" in character:
        for stat_id in PLAYER_STATS:
            assignments.append("stat" + stat_id + " = %s")
            values.append(character["stats"]["final"].get(stat_id, 0))

        if "mods" in character["stats"]:
            for stat_id in PLAYER_STATS:
                if stat_id in ["14", "15"]:
                    stat_mod_id = str(int(stat_id) + 7)
                elif stat_id in ["39", "40"]:
                    stat_mod_id = str(int(stat_id) - 4)
                else:
                    stat_mod_id = stat_id
                assignments.append("mod" + stat_id + " = %s")
                values.append(character["stats"]["mods"].get(stat_mod_id, 0))

    query = (
        "UPDATE roster SET " + ", ".join(assignments) +
        " WHERE allyCode = %s AND defId = %s"
    )
    values.extend((allyCode, character_id))
    return query, tuple(values)


async def update_character(
    cursor, allyCode, character_id, character, dict_unitsList
):
    """Compatibility wrapper: insert/update one roster character."""
    await cursor.execute(
        "INSERT IGNORE INTO roster(allyCode, defId) VALUES(%s, %s)",
        (allyCode, character_id)
    )
    query, values = build_character_update(
        allyCode, character_id, character, dict_unitsList
    )
    await cursor.execute(query, values)


async def update_character_mods(
    cursor,
    roster_id,
    character,
    dict_modList,
    dict_stats,
    previous_mods_ids,
    batch_rows=None,
    obsolete_mod_ids=None
):
    """Collect equipped mod rows and identify mods no longer equipped.

    When batch lists are supplied, SQL is deferred to the caller so all
    equipped mods can be persisted with one executemany operation.
    """
    current_mods_ids = []

    for mod in character.get("equippedStatMod", []):
        row = build_mod_row(
            roster_id, mod, dict_modList, dict_stats
        )
        if batch_rows is None:
            await update_mod(
                cursor, roster_id, mod, dict_modList, dict_stats
            )
        else:
            batch_rows.append(row)
        current_mods_ids.append(mod["id"])

    to_be_removed = set(previous_mods_ids) - set(current_mods_ids)

    if obsolete_mod_ids is not None:
        obsolete_mod_ids.extend(to_be_removed)
    elif to_be_removed:
        placeholders = ",".join(["%s"] * len(to_be_removed))
        await cursor.execute(
            "DELETE FROM mods WHERE id IN (" + placeholders + ")",
            tuple(to_be_removed)
        )


def build_mod_row(roster_id, mod, dict_modList, dict_stats):
    """Build the database values for one equipped mod."""
    mod_id = mod["id"]
    definition = dict_modList[mod["definitionId"]]

    primary_id = mod["primaryStat"]["stat"]["unitStatId"]
    primary_raw = int(
        mod["primaryStat"]["stat"]["statValueDecimal"]
    )

    if dict_stats[str(primary_id)]["isDecimal"]:
        primary_value = primary_raw / 100
    else:
        primary_value = primary_raw / 10000

    secondary = []
    for sec_stat in mod["secondaryStat"]:
        stat_id = sec_stat["stat"]["unitStatId"]
        raw_value = int(sec_stat["stat"]["statValueDecimal"])

        if dict_stats[str(stat_id)]["isDecimal"]:
            value = raw_value / 100
        else:
            value = raw_value / 10000

        secondary.append((stat_id, value))

    while len(secondary) < 4:
        secondary.append((0, 0))

    return (
        mod_id, roster_id, mod["definitionId"], mod["level"],
        definition["rarity"], definition["setId"], definition["slot"],
        mod["tier"], primary_id, primary_value,
        secondary[0][0], secondary[0][1],
        secondary[1][0], secondary[1][1],
        secondary[2][0], secondary[2][1],
        secondary[3][0], secondary[3][1]
    )


async def update_mod(cursor, roster_id, mod, dict_modList, dict_stats):
    """Compatibility wrapper: insert/update one mod."""
    row = build_mod_row(roster_id, mod, dict_modList, dict_stats)
    await cursor.execute(
        "INSERT INTO mods ("
        "id, roster_id, defId, level, pips, mod_set, slot, tier, "
        "prim_stat, prim_value, "
        "sec1_stat, sec1_value, sec2_stat, sec2_value, "
        "sec3_stat, sec3_value, sec4_stat, sec4_value"
        ") VALUES ("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "%s, %s, %s, %s, %s, %s, %s, %s"
        ") ON DUPLICATE KEY UPDATE "
        "roster_id=VALUES(roster_id), defId=VALUES(defId), "
        "level=VALUES(level), pips=VALUES(pips), "
        "mod_set=VALUES(mod_set), slot=VALUES(slot), "
        "tier=VALUES(tier), prim_stat=VALUES(prim_stat), "
        "prim_value=VALUES(prim_value), "
        "sec1_stat=VALUES(sec1_stat), sec1_value=VALUES(sec1_value), "
        "sec2_stat=VALUES(sec2_stat), sec2_value=VALUES(sec2_value), "
        "sec3_stat=VALUES(sec3_stat), sec3_value=VALUES(sec3_value), "
        "sec4_stat=VALUES(sec4_stat), sec4_value=VALUES(sec4_value)",
        row
    )


async def update_character_skills(
    cursor, roster_id, character_id, character, dict_capas, batch_rows=None
):
    """Update normal abilities and ultimate.

    When batch_rows is supplied, collect the same values for one bulk upsert
    by update_player_roster. Without it, retain the original per-row SQL path
    for compatibility with any external callers.
    """
    rows = []

    for capa in character["skill"]:
        capa_name = capa["id"]
        capa_level = capa["tier"] + 2

        if capa_level >= dict_capas[character_id][capa_name]["omicronTier"]:
            capa_omicron_type = dict_capas[character_id][capa_name]["omicronMode"]
        else:
            capa_omicron_type = ""

        capa_shortname = dict_capas[character_id][capa_name]["shortname"]

        if capa_name == "uniqueskill_GALACTICLEGEND01":
            capa_shortname = "GL"

        rows.append((
            roster_id, capa_shortname, capa_level, capa_omicron_type
        ))

    if any(
        ability.startswith("ultimate")
        for ability in character.get("purchaseAbilityId", [])
    ):
        rows.append((roster_id, "ULTI", 1, ""))

    if batch_rows is not None:
        batch_rows.extend(rows)
        return

    # Compatibility path: preserve the previous INSERT IGNORE + UPDATE
    # sequence for callers that do not request batching.
    for skill_roster_id, skill_name, skill_level, omicron_type in rows:
        await cursor.execute(
            "INSERT IGNORE INTO roster_skills(roster_id, name) "
            "VALUES(%s, %s)",
            (skill_roster_id, skill_name)
        )
        await cursor.execute(
            "UPDATE roster_skills SET level = %s, omicron_type = %s "
            "WHERE roster_id = %s AND name = %s",
            (skill_level, omicron_type, skill_roster_id, skill_name)
        )


async def update_character_ultimate(cursor, roster_id, character):
    """Update ultimate marker."""

    if not any(
        ability.startswith("ultimate")
        for ability in character.get("purchaseAbilityId", [])
    ):
        return

    query = (
        "INSERT IGNORE INTO roster_skills(roster_id, name) "
        "VALUES(" + str(roster_id) + ", 'ULTI')"
    )
    await cursor.execute(query)

    query = (
        "UPDATE roster_skills SET level = 1, omicron_type = '' "
        "WHERE roster_id = " + str(roster_id) +
        " AND name = 'ULTI'"
    )
    await cursor.execute(query)


async def update_player_datacrons(
    cursor, dict_player, profile_timings=None
):
    """Update datacrons and remove old datacrons.

    Datacron icon mappings are shared globally. Collect and deduplicate them
    first, then write only mappings that are new or have actually changed.
    """

    def mark_profile(stage, started):
        if profile_timings is not None:
            profile_timings[stage] = time.perf_counter() - started

    if "datacron" not in dict_player:
        return

    dict_rules = data.get("targetrules_dict.json")
    allyCode = dict_player["allyCode"]

    query = (
        "SELECT id FROM datacrons WHERE allyCode = " + str(allyCode)
    )
    previous_ids = await cursor_get_column(cursor, query)

    current_ids = []
    icon_mappings = {}
    texture_download_seconds = 0.0

    for datacron_id, datacron in dict_player["datacron"].items():
        texture_seconds = await update_datacron(
            cursor, datacron_id, datacron, dict_rules, allyCode,
            icon_mappings=icon_mappings
        )
        texture_download_seconds += texture_seconds
        current_ids.append(datacron_id)

    if profile_timings is not None:
        profile_timings["datacron_texture_download"] = texture_download_seconds
        profile_timings["datacron_icon_mapping_count"] = len(icon_mappings)

    # Read the shared mappings once. Avoid repeated upserts for the same
    # targetRule and avoid taking unnecessary write locks for unchanged icons.
    icon_select_started = time.perf_counter()
    if icon_mappings:
        target_rules = list(icon_mappings)
        placeholders = ", ".join(["%s"] * len(target_rules))
        query = (
            "SELECT targetRule, scopeIcon FROM datacron_icons "
            "WHERE targetRule IN (" + placeholders + ")"
        )
        await cursor.execute(query, tuple(target_rules))
        existing_icons = {
            row[0]: row[1] for row in await cursor.fetchall()
        }
    else:
        existing_icons = {}

    mark_profile("datacron_icon_select", icon_select_started)

    icon_write_seconds = 0.0
    icon_write_count = 0
    icon_unchanged_count = 0
    for target_rule, scope_icon in icon_mappings.items():
        if existing_icons.get(target_rule) == scope_icon:
            icon_unchanged_count += 1
            continue

        query = (
            "INSERT INTO datacron_icons(targetRule, scopeIcon) "
            "VALUES(%s, %s) "
            "ON DUPLICATE KEY UPDATE scopeIcon=VALUES(scopeIcon)"
        )
        write_started = time.perf_counter()
        await cursor.execute(query, (target_rule, scope_icon))
        elapsed = time.perf_counter() - write_started
        icon_write_seconds += elapsed
        icon_write_count += 1
        golog.log(
            "DBG",
            "DATACRON_ICON_WRITE targetRule=" + str(target_rule) +
            " seconds=" + str(round(elapsed, 3))
        )

    if profile_timings is not None:
        profile_timings["datacron_icon_write"] = icon_write_seconds
        profile_timings["datacron_icon_write_count"] = icon_write_count
        profile_timings["datacron_icon_unchanged_count"] = icon_unchanged_count

    to_be_removed = tuple(set(previous_ids) - set(current_ids))

    if to_be_removed:
        query = (
            "DELETE FROM datacrons WHERE id IN " +
            str(to_be_removed).replace(",)", ")")
        )
        await cursor.execute(query)


async def update_datacron(
    cursor, datacron_id, datacron, dict_rules, allyCode,
    icon_mappings=None
):
    """Insert/update one datacron and collect its shared icon mappings."""

    levels = {}
    texture_download_seconds = 0.0

    for level, index in ((3, 2), (6, 5), (9, 8), (12, 11), (15, 14)):
        if len(datacron.get("affix", [])) >= level:
            affix = datacron["affix"][index]
            target = dict_rules[affix["targetRule"]][0]
            levels[level] = affix["abilityId"] + ":" + target

            # Ensure textures from this datacron are downloaded.
            if "scopeIcon" in affix:
                texture_started = time.perf_counter()
                download_texture(affix["scopeIcon"], "IMAGES/DATACRONS")
                texture_download_seconds += (
                    time.perf_counter() - texture_started
                )

                # Preserve the old last-write-wins behavior when several
                # affixes map the same targetRule to different textures.
                if icon_mappings is not None:
                    icon_mappings[target] = affix["scopeIcon"]

    query = (
        "INSERT IGNORE INTO datacrons(id) VALUES('" +
        datacron_id + "')"
    )
    await cursor.execute(query)

    query = (
        "UPDATE datacrons SET "
        "allyCode = " + str(allyCode) + ", "
        "setId = " + str(datacron["setId"]) + " "
    )

    for level in (3, 6, 9, 12, 15):
        if level in levels:
            query += (
                ", level_" + str(level) + " = '" +
                str(levels[level]) + "' "
            )

    query += "WHERE id = '" + datacron_id + "'"
    await cursor.execute(query)

    return texture_download_seconds


async def update_player_quality(cursor, player_data):
    """Compute ModQ and StatQ, then update players."""

    allyCode = player_data["allyCode"]

    query = (
        "SELECT count(mods.id)/(char_gp/100000) "
        "FROM mods "
        "JOIN roster ON mods.roster_id = roster.id "
        "JOIN players ON players.allyCode = roster.allyCode "
        "WHERE roster.allyCode=" + str(allyCode) + " "
        "AND ("
        "(sec1_stat=5 AND sec1_value>=15) OR "
        "(sec2_stat=5 AND sec2_value>=15) OR "
        "(sec3_stat=5 AND sec3_value>=15) OR "
        "(sec4_stat=5 AND sec4_value>=15))"
    )
    p_modq = await cursor_get_value(cursor, query)

    if p_modq is None:
        p_modq = "NULL"

    ec, et, p_statq, l_statq = await get_player_statq(str(allyCode))
    if ec != 0:
        p_statq = "NULL"

    query = (
        "UPDATE players SET "
        "modq = GREATEST(" + str(p_modq) + ", modq), "
        "statq = GREATEST(" + str(p_statq) + ", statq) "
        "WHERE allyCode = " + str(allyCode)
    )
    await cursor.execute(query)

    return p_modq, p_statq


async def update_player_gp_history(
    cursor, player_data, p_modq, p_statq
):
    """Update today's GP history."""

    allyCode = player_data["allyCode"]
    guildName = player_data["guildName"]
    poUTCOffsetMinutes = player_data["poUTCOffsetMinutes"]

    time_now = datetime.datetime.now()

    time_po_char_std = time_now.replace(
        hour=20, minute=0, second=0, microsecond=0
    )
    time_po_char_player = (
        time_po_char_std -
        datetime.timedelta(0, poUTCOffsetMinutes * 60)
    )
    delta_time_po_char = abs(
        (time_now - time_po_char_player).seconds / 60
    )

    time_po_ship_std = time_now.replace(
        hour=21, minute=0, second=0, microsecond=0
    )
    time_po_ship_player = (
        time_po_ship_std -
        datetime.timedelta(0, poUTCOffsetMinutes * 60)
    )
    delta_time_po_ship = abs(
        (time_now - time_po_ship_player).seconds / 60
    )

    query = (
        "INSERT IGNORE INTO gp_history(date, allyCode) "
        "VALUES(CURDATE(), " + str(allyCode) + ")"
    )
    await cursor.execute(query)

    query = (
        "UPDATE gp_history SET "
        "guildName = '" + guildName.replace("'", "''") + "', "
        "arena_char_rank = " + player_data["arena_char_rank_txt"] + ", "
        "arena_char_po_delta_minutes = " + str(delta_time_po_char) + ", "
        "arena_ship_rank = " + player_data["arena_ship_rank_txt"] + ", "
        "arena_ship_po_delta_minutes = " + str(delta_time_po_ship) + ", "
        "grand_arena_rank = '" + player_data["grand_arena_rank"] + "', "
        "grand_arena_rating = " + str(player_data["grand_arena_rating"]) + ", "
        "char_gp = " + str(player_data["char_gp"]) + ", "
        "ship_gp = " + str(player_data["ship_gp"]) + ", "
        "modq = " + str(p_modq) + ", "
        "statq = " + str(p_statq) + " "
        "WHERE date = CURDATE() "
        "AND allyCode = " + str(allyCode)
    )
    await cursor.execute(query)
    
#####################################################################
# END of update_player and associated functions
#####################################################################

#####################################################################
# update_gv_history
# IN: txt_alllyCOde - allyCode of the player
# IN: character - character_id or character name
#IN: is_ID - Trus if character_id, False if character name
#IN: progress - value of progress between 0 and 100
#IN: completed - True if the GV is completed (even if not 100%)
#IN: source - name of the bot which has computed the progress
#OUT: 0 if no error
#####################################################################
async def update_gv_history(txt_allyCode, player_name, character, is_ID, progress, completed, source):

    if txt_allyCode == '':
        query = "SELECT allyCode FROM players WHERE name = '"+player_name.replace("'", "''")+"'"
        golog.log("DBG", query)
        list_players = await get_column_async(query)
        if len(list_players) != 1:
            return -1
        txt_allyCode = str(list_players[0])
        golog.log("DBG", "allyCode="+txt_allyCode)

    if is_ID:
        character_id = character
    else:
        list_character_ids, dict_id_name, txt = await goutils.get_characters_from_alias([character])
        character_id = list_character_ids[0]
    golog.log("DBG", "character_id="+character_id)

    #Look if the GV already has a date for completed
    if completed:
        query = "SELECT COUNT(*) FROM gv_history " \
              + "WHERE allyCode="+txt_allyCode+" " \
              + "AND defId='"+character_id+"' " \
              + "AND complete=1 " \
              + "AND source='"+source+"'"
        golog.log("DBG", query)
        count_completed = await get_value_async(query)
        already_complete = (count_completed >= 1)
    else:
        already_complete = False

    if not already_complete and progress>0:
        query = "INSERT IGNORE INTO gv_history(date, allyCode, defId, source) "\
               +"VALUES(CURDATE(), '"+txt_allyCode+"', '"+character_id+"', '"+source+"')"
        golog.log("DBG", query)
        await simple_execute_async(query)

        query = "UPDATE gv_history "\
               +"SET progress = "+str(progress)+", "\
               +"complete = "+str(int(completed))+" "\
               +"WHERE date = CURDATE() "\
               +"AND allyCode = '"+txt_allyCode+"' " \
               +"AND defId = '"+character_id+"' " \
               +"AND source = '"+source+"' "
        golog.log("DBG", query)
        await simple_execute_async(query)


######################################
# update the TB history
# update all zones, even past ones, as te volume is acceptable
# update player data only if something has changed, for performance reasons
async def update_tb_round(guild_id, tb_id, tb_round, dict_phase, dict_zones, dict_strike_zones, list_open_zones, dict_tb_players):
    dict_tb = data.get("tb_definition.json")

    ##################################
    # Whole TB data
    ##################################
    # Check / Create the TB in DB
    query = "SELECT id FROM tb_history " \
            "WHERE tb_id='"+tb_id+"' "\
            "AND guild_id='"+guild_id+"' "
    golog.log("DBG", query)
    db_data = await get_value_async(query)

    if db_data==None:
        #############################################
        # Creation of the TB
        #############################################
        tb_ts = int(tb_id.split(":")[1][1:-3])
        tb_date = datetime.datetime.fromtimestamp(tb_ts).strftime("%Y/%m/%d %H:%M:%S")
        query = "INSERT INTO tb_history(tb_id, tb_name, "\
                "start_date, guild_id, current_round) " \
                "VALUES('"+tb_id+"', '"+dict_phase["name"].replace("'", "''")+"', "\
                "'"+tb_date+"', '"+guild_id+"', "\
                ""+str(tb_round)+") "
        golog.log("DBG", query)
        await simple_execute_async(query)

        # Get the id of the new TB
        query = "SELECT id FROM tb_history " \
                "WHERE tb_id='"+tb_id+"' "\
                "AND guild_id='"+guild_id+"' "
        golog.log("DBG", query)
        tb_db_id = str(await get_value_async(query))

        #############################################
        # Delete all platoon allocations
        #############################################
        query = (
            "DELETE FROM platoon_allocations "
            "WHERE config_id IN ( "
            "SELECT id FROM platoon_config WHERE guild_id = '" + guild_id + "'"
            ")"
        )
        golog.log("DBG", query)
        await simple_execute_async(query)

        query = "DELETE FROM platoon_config WHERE guild_id = '"+guild_id+"'"
        golog.log("DBG", query)
        await simple_execute_async(query)


    else:
        tb_db_id = str(db_data)
        query = "UPDATE tb_history "\
                "SET lastUpdated=CURRENT_TIMESTAMP(), "\
                "current_round="+str(tb_round)+" "\
                "WHERE id="+str(tb_db_id)
        golog.log("DBG", query)
        await simple_execute_async(query)

    ##################################
    # TB phase / day / round
    ##################################
    # Check / Create the TB phase in DB
    query = "SELECT id FROM tb_phases " \
            "WHERE tb_id='"+tb_db_id+"' "\
            "AND round="+str(tb_round)
    golog.log("DBG", query)
    db_data = await get_value_async(query)

    if db_data==None:
        query = "INSERT INTO tb_phases(tb_id, round, prev_stars) " \
                "VALUES("\
                ""+str(tb_db_id)+", "\
                ""+str(tb_round)+", "\
                ""+str(dict_phase["prev_stars"])+") "
        golog.log("DBG", query)
        await simple_execute_async(query)

        # Get the id of the new TB phase
        query = "SELECT id FROM tb_phases " \
                "WHERE tb_id='"+tb_db_id+"' "\
                "AND round="+str(tb_round)
        golog.log("DBG", query)
        phase_id = str(await get_value_async(query))
    else:
        phase_id = str(db_data)

    totalPlayers = dict_phase["TotalPlayers"]
    deploymentType = 0 # mix
    if "chars" in dict_phase["deployment_types"]:
        deploymentType = 1 # chars only
    if "ships" in dict_phase["deployment_types"]:
        deploymentType = 2 # chars and ships

    availableShipDeploy  = dict_phase["availableShipDeploy"]
    availableCharDeploy = dict_phase["availableCharDeploy"]
    availableMixDeploy = dict_phase["availableMixDeploy"]
    remainingShipDeploy = dict_phase["remainingShipDeploy"]
    remainingCharDeploy = dict_phase["remainingCharDeploy"]
    remainingMixDeploy = dict_phase["remainingMixDeploy"]
    remainingShipPlayers = dict_phase["shipPlayers"]
    remainingCharPlayers = dict_phase["charPlayers"]
    remainingMixPlayers = dict_phase["mixPlayers"]

    query = "UPDATE tb_phases "\
            "SET "\
            "totalPlayers = "+str(totalPlayers)+", "\
            "deploymentType = "+str(deploymentType)+", "\
            "availableShipDeploy  = "+str(availableShipDeploy)+", "\
            "availableCharDeploy = "+str(availableCharDeploy)+", "\
            "availableMixDeploy = "+str(availableMixDeploy)+", "\
            "remainingShipDeploy = "+str(remainingShipDeploy)+", "\
            "remainingCharDeploy = "+str(remainingCharDeploy)+", "\
            "remainingMixDeploy = "+str(remainingMixDeploy)+", "\
            "remainingShipPlayers = "+str(remainingShipPlayers)+", "\
            "remainingCharPlayers = "+str(remainingCharPlayers)+", "\
            "remainingMixPlayers = "+str(remainingMixPlayers)+" "\
            "WHERE id="+str(phase_id)
    golog.log("DBG", query)
    await simple_execute_async(query)

    ##################################
    # TB zones
    ##################################
    i_zone = 0
    zone_updates = []
    for zone_fullname in dict_zones:
        zone = dict_zones[zone_fullname]
        zone_shortname = dict_tb[zone_fullname]["name"]

        if zone_fullname.endswith("_bonus"):
            zone_round = zone_fullname[-18]
            is_bonus = "1"
        else:
            zone_round = zone_fullname[-12]
            is_bonus = "0"

        round = str(dict_phase["round"])

        # Check / Create the zone in DB
        if zone_fullname in list_open_zones:
            #look for the zone in current round
            query = "SELECT id FROM tb_zones " \
                    "WHERE tb_id="+tb_db_id+" "\
                    "AND zone_id='"+zone_fullname+"' "\
                    "AND round="+round+" "
        else:
            #look for the latest round of this zone
            query = "SELECT id FROM tb_zones " \
                    "WHERE tb_id="+tb_db_id+" "\
                    "AND zone_id='"+zone_fullname+"' "\
                    "ORDER BY round DESC "\
                    "LIMIT 1 "

        golog.log("DBG", query)
        db_data = await get_value_async(query)

        score_step1 = str(dict_tb[zone_fullname]["scores"][0])
        score_step2 = str(dict_tb[zone_fullname]["scores"][1])
        score_step3 = str(dict_tb[zone_fullname]["scores"][2])

        if db_data==None:
            if not zone_fullname in list_open_zones:
                #past zone not yet recorded, possible for guilds with manual updates
                # allow it
                pass

            query = "INSERT INTO tb_zones(tb_id, zone_id, zone_name, zone_phase, round, "\
                    "score_step1, score_step2, score_step3, is_bonus) "\
                    "VALUES("+tb_db_id+", '"+zone_fullname+"', '"+zone_shortname+"', "+zone_round+", "+round+", "\
                    ""+score_step1+", "+score_step2+", "+score_step3+", "+is_bonus+") "
            golog.log("DBG", query)
            await simple_execute_async(query)

            # Get the id of the new Zone
            query = "SELECT id FROM tb_zones " \
                    "WHERE tb_id="+tb_db_id+" "\
                    "AND zone_id='"+zone_fullname+"' "\
                    "AND round="+round+" "
            golog.log("DBG", query)
            zone_db_id = str(await get_value_async(query))
        else:
            zone_db_id = str(db_data)

        # Update current status of the zone
        #zone stars
        if "stars" in zone:
            zone_stars = zone["stars"]
        else:
            zone_stars = zone["completed_stars"]

        #zone scores (for the graph)
        score = min(int(score_step3), zone["score"])

        estimatedStrikeScore = 0
        if "estimatedStrikeScore" in zone:
            estimatedStrikeScore=zone["estimatedStrikeScore"]

        deployment=0
        if "deployment" in zone:
            deployment=zone["deployment"]

        maxStrikeScore=0
        if "maxStrikeScore" in zone:
            maxStrikeScore=zone["maxStrikeScore"]

        cmdMsg=zone["cmdMsg"]
        cmdCmd=zone["cmdCmd"]

        recon1_filled=zone["platoons"]["filling"][1]
        recon2_filled=zone["platoons"]["filling"][2]
        recon3_filled=zone["platoons"]["filling"][3]
        recon4_filled=zone["platoons"]["filling"][4]
        recon5_filled=zone["platoons"]["filling"][5]
        recon6_filled=zone["platoons"]["filling"][6]

        recon_cmdMsg=zone["platoons"]["cmdMsg"]
        recon_cmdCmd=zone["platoons"]["cmdCmd"]

        # Store current status of the zone for the batch UPDATE
        zone_updates.append((
            int(zone_db_id),
            score,
            estimatedStrikeScore,
            deployment,
            maxStrikeScore,
            cmdMsg,
            cmdCmd,
            recon1_filled,
            recon2_filled,
            recon3_filled,
            recon4_filled,
            recon5_filled,
            recon6_filled,
            recon_cmdMsg,
            recon_cmdCmd
        ))

        # breathe
        await asyncio.sleep(0)

    # Update all zones in one SQL statement
    if zone_updates:
        fields = [
            "score",
            "estimated_strikes",
            "estimated_deployments",
            "max_fights",
            "cmdMsg",
            "cmdCmd",
            "recon1_filled",
            "recon2_filled",
            "recon3_filled",
            "recon4_filled",
            "recon5_filled",
            "recon6_filled",
            "recon_cmdMsg",
            "recon_cmdCmd"
        ]

        cases = []

        for field_index, field in enumerate(fields, start=1):
            case = "CASE id "
            for update in zone_updates:
                zone_id = update[0]
                value = update[field_index]

                if field in ("cmdMsg", "recon_cmdMsg"):
                    value = (
                        str(value)
                        .replace("\\", "\\\\")
                        .replace("'", "''")
                    )
                    case += (
                        "WHEN " + str(zone_id) +
                        " THEN '" + value + "' "
                    )
                else:
                    case += (
                        "WHEN " + str(zone_id) +
                        " THEN " + str(value) + " "
                    )

            case += "END"
            cases.append(field + "=" + case)

        zone_ids = ",".join(str(update[0]) for update in zone_updates)

        query = (
            "UPDATE tb_zones SET "
            + ", ".join(cases)
            + " WHERE id IN (" + zone_ids + ")"
        )

        golog.log(
            "DBG",
            "Batch update of " + str(len(zone_updates)) + " TB zones"
        )
        rowcount = await simple_execute_async(query)
        golog.log("INFO", "Row count="+str(rowcount), identifier=guild_id)


    ## players
    # Get DB data
    query = "SELECT round, player_id, gp, deployed_gp, score_strikes, score_platoons, "\
            "score_deployed, strikes, waves "\
            "FROM tb_player_score "\
            "WHERE tb_id="+str(tb_db_id)
    golog.log("DBG", query)
    db_data = await get_table_async(query)
    if db_data == None:
        db_data = []
    dict_db_players = {}
    for line in db_data:
        round = line[0]
        p_id = line[1]
        p_data = line[3:] # gp is not included to prevent updating previous rounds when only gp moves
        dict_db_players[p_id+":"+str(round)] = p_data

    for player_name in dict_tb_players:
        player = dict_tb_players[player_name]
        id = player["id"]
        gp = player["mix_gp"]
        char_gp = player["char_gp"]
        ship_gp = player["ship_gp"]
        for round in range(1, len(player["rounds"])+1): # round from 1 to 6
            player_round = player["rounds"][round-1]
            deployed_gp = player_round["score"]["deployedMix"]
            score_strikes = player_round["score"]["strikes"]
            score_platoons = player_round["score"]["Platoons"]
            score_deployed = player_round["score"]["deployed"]
            strikes = player_round["strike_attempts"]
            waves = player_round["strike_waves"]

            player_key = id+":"+str(round)
            if not player_key in dict_db_players:
                #need to create player/round in DB
                query = "INSERT INTO tb_player_score(tb_id, round, player_id, "\
                        "gp, char_gp, ship_gp, deployed_gp, score_strikes, score_platoons, "\
                        "score_deployed, strikes, waves) "\
                        "VALUES("+str(tb_db_id)+", "+str(round)+", '"+id+"', "\
                        ""+str(gp)+", "+str(char_gp)+", "+str(ship_gp)+", "\
                        ""+str(deployed_gp)+", "+str(score_strikes)+", "\
                        ""+str(score_platoons)+", "+str(score_deployed)+", "\
                        ""+str(strikes)+", "+str(waves)+") "
                golog.log("DBG", query)
                await simple_execute_async(query)

            else:
                # player/round already exists
                #  need to see if necessary to update
                player_data = [deployed_gp, score_strikes, score_platoons, 
                               score_deployed, strikes, waves]
                if player_data != list(dict_db_players[player_key]):
                    query = "UPDATE tb_player_score "\
                            "SET gp="+str(gp)+", "\
                            "char_gp="+str(char_gp)+", "\
                            "ship_gp="+str(ship_gp)+", "\
                            "deployed_gp="+str(deployed_gp)+", "\
                            "score_strikes="+str(score_strikes)+", "\
                            "score_platoons="+str(score_platoons)+", "\
                            "score_deployed="+str(score_deployed)+", "\
                            "strikes="+str(strikes)+", "\
                            "waves="+str(waves)+" "\
                            "WHERE tb_id="+str(tb_db_id)+" "\
                            "AND player_id='"+id+"' "\
                            "AND round="+str(round)+" "
                    golog.log("DBG", query)
                    await simple_execute_async(query)

        #breathe
        await asyncio.sleep(0)

    return 0, ""

# Update tb_events table from list of events
# list_events my be actually a dictionary
async def store_tb_events(guild_id, tb_id, list_events):
    # Get the DB tb_id from the game tb_id and the guild_id
    query = (
        "SELECT id FROM tb_history "
        "WHERE tb_id=%s AND guild_id=%s"
    )

    tb_db_id = await get_value_async(
        query,
        (tb_id, guild_id)
    )

    if tb_db_id is None:
        return

    values = []

    for event in list_events:
        # Manage the case where list_events is a dict
        if isinstance(event, str):
            event = list_events[event]

        event_ts = int(event["timestamp"])
        author_id = event["authorId"]

        data = event["data"][0]
        activity = data["activity"]
        zone_data = activity["zoneData"]
        activity_log = zone_data["activityLogMessage"]

        event_type = activity_log["key"]
        zone_id = zone_data["zoneId"]
        params = activity_log.get("param", [])
        if "sourceZoneId" in zone_data:
            sourceZoneId = zone_data["sourceZoneId"]
        else:
            sourceZoneId = None

        if "CONFLICT_CONTRIBUTION" in event_type:
            param0 = params[0]["paramValue"][0]
            param2 = params[2]["paramValue"][0]
            param3 = params[3]["paramValue"][0]

            values.append((
                tb_db_id,
                event_ts,
                "CONFLICT_CONTRIBUTION",
                zone_id,
                author_id,
                param0,
                param2,
                param3,
                sourceZoneId
            ))

        elif "COVERT_COMPLETE" in event_type:

            values.append((
                tb_db_id,
                event_ts,
                "COVERT_COMPLETE",
                zone_id,
                author_id,
                None,
                None,
                None,
                sourceZoneId
            ))

        elif "CONFLICT_DEPLOY" in event_type:
            param0 = params[0]["paramValue"][0]

            values.append((
                tb_db_id,
                event_ts,
                "CONFLICT_DEPLOY",
                zone_id,
                author_id,
                param0,
                None,
                None,
                sourceZoneId
            ))

        elif "RECON_CONTRIBUTION" in event_type:
            param0 = params[0]["paramValue"][0]
            param2 = params[2]["paramValue"][0]
            param3 = params[3]["paramValue"][0]

            values.append((
                tb_db_id,
                event_ts,
                "RECON_CONTRIBUTION",
                zone_id,
                author_id,
                param0,
                param2,
                param3,
                sourceZoneId
            ))

        # Give other asyncio tasks a chance to run
        await asyncio.sleep(0)

    if not values:
        return

    query = """
        INSERT IGNORE INTO tb_events
        (
            tb_id,
            timestamp,
            event_type,
            zone_id,
            author_id,
            param0,
            param2,
            param3,
            source_zone_id
        )
        VALUES (
            %s,
            FROM_UNIXTIME(%s * 0.001),
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s
        )
    """
    golog.log("INFO", query.replace('\n', ' '), identifier=guild_id)

    rowcount = await executemany_async(query, values)

    golog.log("INFO", "Row count="+str(rowcount), identifier=guild_id)

# store patoon progress
# this helps checking platoons in case same player has to put
#  same toon in same platoon 2 days in a row
async def update_tb_platoons(guild_id, tb_id, tb_round, dict_platoons_done):
    ##################################
    # Whole TB data
    ##################################
    # Get the TB in DB
    query = "SELECT id FROM tb_history " \
            "WHERE tb_id='"+tb_id+"' "\
            "AND guild_id='"+guild_id+"' "
    golog.log("DBG", query)
    db_data = await get_value_async(query)

    if db_data==None:
        #wait for TB to be created
        golog.log("WAR", "TB "+tb_id+" does not exist for guild "+guild_id)
        return

    tb_db_id = db_data

    ##################################
    # Get stored platoons
    ##################################
    query = "SELECT platoon_name, unit_name, player_name "\
            "FROM tb_platoons "\
            "WHERE tb_id="+str(tb_db_id)
    golog.log("DBG", query)
    db_data = await get_table_async(query)
    if db_data is None:
        db_data = []

    # Store existing combinations so we can quickly detect new ones.
    existing_platoons = {
        (line[0], line[1], line[2])
        for line in db_data
    }

    ##################################
    # Build rows to insert
    ##################################

    values = []

    for platoon_name, units in dict_platoons_done.items():
        for unit_name, player_names in units.items():
            for player_name in player_names:

                # Do not store empty player names.
                if player_name == "":
                    continue

                key = (platoon_name, unit_name, player_name)

                if key in existing_platoons:
                    continue

                values.append((
                    tb_db_id,
                    tb_round[-1],
                    platoon_name,
                    unit_name,
                    player_name
                ))

                # Also add it locally so duplicate entries in
                # dict_platoons_done cannot generate duplicate INSERTs.
                existing_platoons.add(key)

    ##################################
    # Insert all new platoons at once
    ##################################

    if values:
        query = """
            INSERT INTO tb_platoons
                (tb_id, round, platoon_name, unit_name, player_name)
            VALUES (%s, %s, %s, %s, %s)
        """
        golog.log("DBG", query.replace('\n', ' '), identifier=guild_id)

        golog.log(
            "DBG",
            "Inserting " + str(len(values)) + " new platoon assignments"
        )

        rowcount = await executemany_async(query, values)

        golog.log("INFO", "Row count="+str(rowcount), identifier=guild_id)

    return


async def import_rotecodex_tb_platoons(plan_data, filename):
    """
    Replace one ROTE phase in platoon_config/platoon_allocations using a
    ROTECODEX plan JSON file, preserving assignment priorities.
    """
    filename_match = re.fullmatch(
        r"rote_phase([1-6])_([A-Za-z0-9_-]+)\.json",
        filename or "",
        re.IGNORECASE
    )
    if filename_match is None:
        return 1, "Invalid ROTECODEX filename", 0

    if not isinstance(plan_data, dict):
        return 1, "ROTECODEX JSON root must be an object", 0

    phase = plan_data.get("phase")
    plan_id = plan_data.get("plan_id")
    guild_name = plan_data.get("guild")
    planets = plan_data.get("planets")

    if type(phase) is not int or phase not in range(1, 7):
        return 1, "Invalid phase in ROTECODEX JSON", 0
    if phase != int(filename_match.group(1)):
        return 1, "Filename phase does not match JSON phase", 0
    if not isinstance(plan_id, str) or plan_id != filename_match.group(2):
        return 1, "Filename plan ID does not match JSON plan_id", 0
    if not isinstance(guild_name, str) or not guild_name.strip():
        return 1, "Missing guild name in ROTECODEX JSON", 0
    if not isinstance(planets, dict) or not planets:
        return 1, "Missing or empty planets object in ROTECODEX JSON", 0

    # Find the internal tb_history row for the ongoing TB of this guild.
    query = """
        SELECT tb_history.id, tb_history.guild_id
        FROM tb_history
        JOIN guilds ON guilds.id = tb_history.guild_id
        WHERE guilds.name = %s
          AND tb_history.stars_final IS NULL
        ORDER BY tb_history.start_date DESC
        LIMIT 1
    """
    tb_row = await get_table_async(query, (guild_name,))
    if not tb_row:
        golog.log(
            "ERR",
            "ROTECODEX import rejected: no ongoing TB found in tb_history "
            "for guild '" + guild_name + "'"
        )
        return 1, "No ongoing TB found for guild '" + guild_name + "'", 0

    tb_db_id, guild_id = tb_row[0]

    # Build the current guild's allyCode -> player name lookup once.
    query = "SELECT allyCode, name FROM players WHERE guildId = %s"
    player_rows = await get_table_async(query, (guild_id,))
    players_by_ally_code = {
        str(row[0]): row[1]
        for row in (player_rows or [])
    }

    dict_tb = data.get("tb_definition.json")
    dict_units = data.get("unitsList_dict.json")
    if not isinstance(dict_tb, dict) or not isinstance(dict_units, dict):
        return 1, "Unable to load TB or unit definitions", 0

    allocation_values = []
    zone_strategy_updates = []
    seen_rows = set()
    skipped_players = 0

    # Resolve every planet and assignment before touching the existing rows.
    for planet_name, planet in planets.items():
        if not isinstance(planet, dict):
            return 1, "Invalid planet entry in ROTECODEX JSON", 0

        zone_id_input = planet.get("zone_id")
        zone_match = (
            re.fullmatch(r"P([0-9]{1,2})-C([0-9]{1,2})(-B)?", zone_id_input)
            if isinstance(zone_id_input, str) else None
        )
        if zone_match is None:
            return 1, "Invalid zone_id for planet '" + str(planet_name) + "'", 0

        phase_number, conflict_number = map(int, zone_match.groups()[:2])
        if not (1 <= phase_number <= 6 and 1 <= conflict_number <= 3):
            return 1, "zone_id out of range for planet '" + str(planet_name) + "'", 0

        # Keep the same Comlink zone-ID construction as
        # web_commands_server.handle_deploy_tb_platoons().
        zone_suffix = (
            "bonus_recon01" if zone_match.group(3) == "-B" else "recon01"
        )
        comlink_zone_id = "tb3_mixed_phase{:02d}_conflict{:02d}_{}".format(
            phase_number, conflict_number, zone_suffix
        )

        # connect_rpc.get_actual_tb_platoons_from_dict() removes the final
        # recon identifier before looking up the display name.
        zone_definition_id = "_".join(comlink_zone_id.split("_")[:-1])
        zone_definition = dict_tb.get(zone_definition_id)
        if not isinstance(zone_definition, dict) or not zone_definition.get("name"):
            return 1, "Unknown TB zone definition '" + zone_definition_id + "'", 0
        zone_name = zone_definition["name"]

        # ROTECODEX strategies are stored separately from tb_zones.
        # An omitted strategy stays NULL; only explicitly supplied strategies
        # are stored as FULL (1) or PRELOAD (0).
        planet_strategy = planet.get("planet_strategy")
        platoon_strategies = planet.get("platoon_strategies")

        if "planet_strategy" in planet and planet_strategy is not None and not isinstance(planet_strategy, str):
            return 1, "Invalid planet_strategy for planet '" + str(planet_name) + "'", 0
        if "platoon_strategies" in planet and not isinstance(platoon_strategies, dict):
            return 1, "Invalid platoon_strategies for planet '" + str(planet_name) + "'", 0

        zone_full = (
            1 if planet_strategy == "FULL" else 0
        ) if isinstance(planet_strategy, str) and planet_strategy else None

        recon_full_values = []
        for n in range(1, 7):
            strategy = (
                platoon_strategies.get(str(n))
                if isinstance(platoon_strategies, dict)
                else None
            )
            recon_full_values.append(
                (1 if strategy == "FULL" else 0)
                if isinstance(strategy, str) and strategy
                else None
            )

        strategy_values = [zone_full] + recon_full_values
        if any(value is not None for value in strategy_values):
            zone_strategy_updates.append((
                *strategy_values,
                tb_db_id,
                zone_definition_id,
                phase
            ))

        platoons = planet.get("platoons")
        if not isinstance(platoons, dict):
            return 1, "Missing platoons object for planet '" + str(planet_name) + "'", 0

        for platoon_number, assignments in platoons.items():
            if not re.fullmatch(r"[1-6]", str(platoon_number)):
                return 1, "Invalid platoon number for planet '" + str(planet_name) + "'", 0
            if not isinstance(assignments, list):
                return 1, "Invalid platoon assignment list for planet '" + str(planet_name) + "'", 0

            # squad_id is the Comlink platoon identifier; the generic
            # allocation reader converts it back to the display number.
            for assignment in assignments:
                if not isinstance(assignment, dict):
                    return 1, "Invalid assignment in planet '" + str(planet_name) + "'", 0

                unit_id = assignment.get("unit_id")
                if not isinstance(unit_id, str) or unit_id not in dict_units:
                    return 1, "Unknown unit_id in ROTECODEX assignment: " + str(unit_id), 0

                unit_definition = dict_units[unit_id]
                if not isinstance(unit_definition, dict) or not unit_definition.get("name"):
                    return 1, "Missing unit name for unit_id " + unit_id, 0
                unit_name = unit_definition["name"]

                ally_code_value = assignment.get("ally_code")
                if isinstance(ally_code_value, bool) or ally_code_value is None:
                    return 1, "Invalid ally_code for unit_id " + unit_id, 0
                ally_code = str(ally_code_value)
                if not re.fullmatch(r"[0-9]{9}", ally_code):
                    return 1, "Invalid ally_code for unit_id " + unit_id, 0

                player_name = players_by_ally_code.get(ally_code)
                if not player_name:
                    skipped_players += 1
                    continue

                priority_value = assignment.get("priority")
                if type(priority_value) is not int:
                    return 1, "Invalid priority for unit_id " + unit_id, 0
                if priority_value not in range(1, 16):  # Values are from A to 15
                    return 1, "Invalid priority for unit_id " + unit_id, 0
                priority = priority_value

                squad_id = assignment.get("squad_id")
                if not isinstance(squad_id, str) or not re.fullmatch(r"tb3-platoon-[1-6]", squad_id):
                    return 1, "Invalid squad_id for unit_id " + unit_id, 0
                expected_squad_id = "tb3-platoon-" + str(7 - int(platoon_number))
                if squad_id != expected_squad_id:
                    return 1, "squad_id does not match platoon number for unit_id " + unit_id, 0

                row = (
                    int(ally_code),
                    unit_id,
                    comlink_zone_id,
                    squad_id,
                    priority
                )
                if row not in seen_rows:
                    allocation_values.append(row)
                    seen_rows.add(row)

    # Replace the stored allocation config for this ROTE phase and update
    # zone strategies atomically. Phase 1 starts a new TB and clears older
    # guild configs, matching the existing EchoBot storage convention.
    connection = await adb_connect()
    cursor = None
    try:
        await connection.start_transaction()
        cursor = await connection.cursor()

        # delete allocations from same phase if existing
        await cursor.execute(
            """
            DELETE FROM platoon_allocations
            WHERE config_id IN (
                SELECT id FROM platoon_config
                WHERE guild_id = %s AND tb_name = 'ROTE' AND phases = %s
            )
            """,
            (guild_id, str(phase))
        )
        await cursor.execute(
            """
            DELETE FROM platoon_config
            WHERE guild_id = %s AND tb_name = 'ROTE' AND phases = %s
            """,
            (guild_id, str(phase))
        )

        # Create NEW platoon config
        await cursor.execute(
            """
            INSERT INTO platoon_config (guild_id, tb_name, phases)
            VALUES (%s, 'ROTE', %s)
            """,
            (guild_id, str(phase))
        )
        config_id = cursor.lastrowid

        if allocation_values:
            allocation_insert_query = """
                INSERT INTO platoon_allocations
                    (config_id, allyCode, unit_id, zone_id, platoon_id, priority)
                VALUES (%s, %s, %s, %s, %s, %s)
            """
            await cursor.executemany(
                allocation_insert_query,
                [(config_id, *allocation) for allocation in allocation_values]
            )

        if zone_strategy_updates:
            strategy_update_query = """
                UPDATE tb_strategy
                SET zone_full = %s,
                    recon1_full = %s,
                    recon2_full = %s,
                    recon3_full = %s,
                    recon4_full = %s,
                    recon5_full = %s,
                    recon6_full = %s
                WHERE tb_id = %s
                  AND zone_id = %s
                  AND round = %s
            """
            strategy_insert_query = """
                INSERT INTO tb_strategy
                    (tb_id, zone_id, round, zone_full,
                     recon1_full, recon2_full, recon3_full,
                     recon4_full, recon5_full, recon6_full)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            strategy_rows_updated = 0
            strategy_rows_inserted = 0

            for strategy_update in zone_strategy_updates:
                strategy_values_only = strategy_update[:7]
                strategy_tb_id = strategy_update[7]
                strategy_zone_id = strategy_update[8]
                strategy_round = strategy_update[9]

                await cursor.execute(
                    """
                    SELECT id FROM tb_strategy
                    WHERE tb_id = %s AND zone_id = %s AND round = %s
                    LIMIT 1
                    """,
                    (strategy_tb_id, strategy_zone_id, strategy_round)
                )
                existing_strategy = await cursor.fetchone()

                if existing_strategy:
                    await cursor.execute(
                        strategy_update_query,
                        (*strategy_values_only, strategy_tb_id, strategy_zone_id, strategy_round)
                    )
                    strategy_rows_updated += 1
                else:
                    await cursor.execute(
                        strategy_insert_query,
                        (
                            strategy_tb_id,
                            strategy_zone_id,
                            strategy_round,
                            *strategy_values_only
                        )
                    )
                    strategy_rows_inserted += 1

            golog.log(
                "INFO",
                "ROTECODEX strategy rows: "
                + str(strategy_rows_updated) + " updated, "
                + str(strategy_rows_inserted) + " inserted"
            )

        await connection.commit()

    except Exception:
        try:
            await connection.rollback()
        except Exception:
            pass
        raise

    finally:
        if cursor is not None:
            try:
                await cursor.close()
            except Exception:
                pass
        await release_async_connection(connection)

    golog.log(
        "INFO",
        "ROTECODEX import completed for guild '" + guild_name
        + "', phase " + str(phase)
        + ": inserted " + str(len(allocation_values))
        + ", skipped unknown players " + str(skipped_players),
        identifier=str(guild_id)
    )
    if skipped_players:
        golog.log(
            "WAR",
            "ROTECODEX import skipped " + str(skipped_players)
            + " assignments because allyCode was not found in guild '"
            + guild_name + "'",
            identifier=str(guild_id)
        )

    return 0, "", len(allocation_values)


#################################
# update TW in DB
async def update_tw(
        guild_id, 
        tw_id, 
        opp_guild_id, 
        opp_guild_name, 
        score, 
        opp_score,
        currentRound,
        homeGuild,
        awayGuild,
        sides=("home", "away")):
    timing_start = time.perf_counter()
    golog.log("INFO", "TW_UPDATE_TIMING stage=start guild=%s tw_id=%s" % (guild_id, tw_id))
    dict_tw = data.dict_tw

    # Check / Create the TW in DB
    query = "SELECT id FROM tw_history " \
            "WHERE tw_id='"+tw_id+"' "\
            "AND guild_id='"+guild_id+"' "
    golog.log("DBG", query)
    db_data = await get_value_async(query)

    if db_data==None:
        # Create TW in tw_history
        tw_ts = int(tw_id.split(":")[1][1:-3])
        tw_date = datetime.datetime.fromtimestamp(tw_ts).strftime("%Y/%m/%d %H:%M:%S")
        query = "INSERT INTO tw_history(tw_id, start_date, guild_id, " \
                "away_guild_id, away_guild_name, " \
                "currentRound, " \
                "homeScore, awayScore) " \
                "VALUES('"+tw_id+"', '"+tw_date+"', '"+guild_id+"', " \
                "'"+opp_guild_id+"', '"+opp_guild_name.replace("'", "''")+"', "\
                ""+str(currentRound)+", "\
                ""+str(score)+", "+str(opp_score)+") "
        golog.log("DBG", query)
        await simple_execute_async(query)

        # Get TB id
        query = "SELECT id FROM tw_history " \
                "WHERE tw_id='"+tw_id+"' "\
                "AND guild_id='"+guild_id+"' "
        golog.log("DBG", query)
        tw_db_id = await get_value_async(query)
    else:
        # Update existing TW
        tw_db_id = str(db_data)
        query = "UPDATE tw_history "\
                "SET lastUpdated=CURRENT_TIMESTAMP(), "\
                "    currentRound="+str(currentRound)+", "\
                "    homeScore="+str(score)+", "\
                "    awayScore="+str(opp_score)+" "\
                "WHERE id="+str(tw_db_id)
        golog.log("DBG", query)
        await simple_execute_async(query)

    golog.log("INFO", "TW_UPDATE_TIMING stage=history_ready tw_db_id=%s seconds=%.3f" % (str(tw_db_id), time.perf_counter() - timing_start))

    # Get DB TW zones
    query = "SELECT id, side, zone_name, size, filled, victories, fails FROM tw_zones " \
            "WHERE tw_id="+str(tw_db_id)
    golog.log("DBG", query)
    db_data = await get_table_async(query)
    if db_data==None:
        db_data=[]

    # Transform into dictionary
    dict_tw_zones = {'home': {}, 'away': {}}
    for line in db_data:
        zone_id = line[0]
        side = line[1]
        zone_name = line[2]
        size = line[3]
        filled = line[4]
        victories = line[5]
        fails = line[6]
        if not zone_name in dict_tw_zones[side]:
            dict_tw_zones[side][zone_name] = [zone_id, size, filled, victories, fails]

    guilds_by_side = {"home": homeGuild, "away": awayGuild}
    for side in sides:
        guild = guilds_by_side[side]
        side_start = time.perf_counter()
        squads_processed = 0
        cells_processed = 0
        zone_insert_rows = []
        squad_insert_rows = []
        squad_update_rows = []
        cell_insert_rows = []
        zones = guild['list_territories']
        for zone in zones:
            zone_name = zone[0]
            size = zone[1]
            filled = zone[2]
            victories = zone[3]
            fails = zone[4]
            commandMsg = zone[5]
            status = zone[6]
            zoneState = zone[7]
            zone_id = dict_tw[zone_name]

            if commandMsg == None:
                cmdMsg_txt = "NULL"
            else:
                cmdMsg_txt = "'"+commandMsg.replace("'", "''")+"'"
            if status == None:
                status_txt = "NULL"
            else:
                status_txt = "'"+status+"'"
            if zoneState == None:
                zoneState_txt = "NULL"
            else:
                zoneState_txt = "'"+zoneState+"'"

            if not zone_name in dict_tw_zones[side]:
                zone_insert_rows.append((
                    tw_db_id, side, zone_id, zone_name, size,
                    filled, victories, fails, commandMsg, status, zoneState
                ))
            else:
                zone_db_id = dict_tw_zones[side][zone_name][0]
                # Update current status of the zone
                query = "UPDATE tw_zones "\
                        "SET filled="+str(filled)+",  "\
                        "    victories="+str(victories)+", "\
                        "    fails="+str(fails)+", "\
                        "    commandMsg="+cmdMsg_txt+", "\
                        "    status="+status_txt+", "\
                        "    zoneState="+zoneState_txt+" "\
                        "WHERE id="+str(zone_db_id)+" "
                golog.log("DBG", query)
                await simple_execute_async(query)

            # breathe
            await asyncio.sleep(0)

        # Get squads in DB
        query = "SELECT id, zone_name, player_name, is_beaten, fights, gp, datacron_id "\
                "FROM tw_squads "\
                "WHERE tw_id="+str(tw_db_id)+" "\
                "AND side='"+side+"'"
        golog.log("DBG", query)
        db_data = await get_table_async(query)
        if db_data == None:
            db_data = []

        dict_tw_squads = {}
        for line in db_data:
            squad_id = line[0]
            zone_name = line[1]
            player_name = line[2]
            is_beaten = line[3]
            fights = line[4]
            gp = line[5]
            datacron_id = line[6]
            dict_tw_squads[squad_id] = [zone_name, player_name, 
                                        is_beaten, fights, gp,
                                        datacron_id]

        golog.log("INFO", "TW_UPDATE_TIMING stage=zones_ready side=%s zones=%d seconds=%.3f total_seconds=%.3f" % (side, len(zones), time.perf_counter() - side_start, time.perf_counter() - timing_start))

        # Now get RPC data and compare with DB, create/insert if necessary
        squads = guild['list_defenses']
        for squad in squads:
            squads_processed += 1
            zone_name = squad["zone_short_name"]
            player_name = squad["player_name"]
            player_id = squad["player_id"]
            cells = squad["list_defId"]
            is_beaten = squad["is_beaten"]
            fights = squad["fights"]
            squad_gp = squad["team_gp"]
            squad_id = squad["squad_id"]
            datacron_id = squad["datacron_id"]
            if datacron_id==None:
                datacron_id_txt="NULL"
            else:
                datacron_id_txt="'"+datacron_id+"'"

            # Check / create squads in DB
            if not squad_id in dict_tw_squads:
                squad_insert_rows.append((
                    squad_id, tw_db_id, side, zone_name, player_name,
                    player_id, is_beaten, fights, squad_gp, datacron_id
                ))
            else:
                # update
                if [is_beaten, fights] != dict_tw_squads[squad_id][2:4]:
                    squad_update_rows.append((is_beaten, fights, squad_id))

            # Check / create squad cells in DB
            cellIndex = 0
            for cell in cells:
                cells_processed += 1
                defId = cell["unitDefId"]
                level = cell["level"]
                tier = cell["gear"]
                unitRelicTier = cell["relic"]
                zetaCount = cell["zetaCount"]
                omicronCount = cell["omicronCount"]

                if not squad_id in dict_tw_squads:
                    cell_insert_rows.append((
                        tw_db_id, squad_id, defId, cellIndex, level, tier,
                        unitRelicTier, zetaCount, omicronCount
                    ))

                cellIndex += 1

            if squads_processed % 25 == 0:
                golog.log("INFO", "TW_UPDATE_TIMING stage=squads_progress side=%s squads=%d/%d cells=%d seconds=%.3f" % (side, squads_processed, len(squads), cells_processed, time.perf_counter() - side_start))

            # breathe
            await asyncio.sleep(0)

        # Persist newly-created zones, squads and cells in batches to reduce
        # per-row database round trips during a full TW refresh.
        if zone_insert_rows:
            await executemany_async(
                "INSERT INTO tw_zones "
                "(tw_id, side, zone_id, zone_name, size, filled, victories, fails, commandMsg, status, zoneState) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                zone_insert_rows
            )
        if squad_insert_rows:
            await executemany_async(
                "INSERT INTO tw_squads "
                "(id, tw_id, side, zone_name, player_name, player_id, is_beaten, fights, gp, datacron_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                squad_insert_rows
            )
        if squad_update_rows:
            await executemany_async(
                "UPDATE tw_squads SET is_beaten=%s, fights=%s WHERE id=%s",
                squad_update_rows
            )
        if cell_insert_rows:
            await executemany_async(
                "INSERT INTO tw_squad_cells "
                "(tw_id, squad_id, defId, cellIndex, level, tier, unitRelicTier, zetaCount, omicronCount) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                cell_insert_rows
            )

        golog.log(
            "INFO",
            "TW_UPDATE_TIMING stage=bulk_writes side=%s zones=%d squads_inserted=%d squads_updated=%d cells=%d seconds=%.3f"
            % (side, len(zone_insert_rows), len(squad_insert_rows),
               len(squad_update_rows), len(cell_insert_rows),
               time.perf_counter() - side_start)
        )
        golog.log("INFO", "TW_UPDATE_TIMING stage=side_complete side=%s squads=%d cells=%d seconds=%.3f total_seconds=%.3f" % (side, squads_processed, cells_processed, time.perf_counter() - side_start, time.perf_counter() - timing_start))

    golog.log("INFO", "TW_UPDATE_TIMING stage=complete seconds=%.3f" % (time.perf_counter() - timing_start))
    return 0, ""

###########################################
# Update tw_events table from list of events
# list_events my be actually a dictionary
async def store_tw_events(guild_id, tw_id, list_events):
    # Get the DB tw_id from the game tw_id and the guild_id
    query = (
        "SELECT id FROM tw_history "
        "WHERE tw_id=%s AND guild_id=%s"
    )

    tw_db_id = await get_value_async(
        query,
        (tw_id, guild_id)
    )

    if tw_db_id==None:
        # TW not registered yet, wait for next time
        return

    values = []

    for event in list_events:
        #Manage the case where list_events is a dict
        if isinstance(event, str):
            event = list_events[event]

        event_ts = int(event["timestamp"]) # to prevent values like 1737416568.6330001
        author_id = event["authorId"]

        data=event["data"][0]
        activity=data["activity"]
        zone_data = activity["zoneData"]
        activity_log = zone_data["activityLogMessage"]

        event_type = activity_log["key"]
        zone_id = zone_data["zoneId"]

        if "DEPLOY" in activity_log["key"]:
            if zone_data["instanceType"] == "ZONEINSTANCEHOME":
                warSquad = activity["warSquad"]
                squad_id = warSquad["squadId"]
                leader_id = warSquad["squad"]["cell"][0]["unitDefId"]
                squad_size = len(warSquad["squad"]["cell"])

                values.append((
                    tw_db_id,
                    event_ts,
                    "DEPLOY",
                    zone_id,
                    author_id,
                    squad_id,
                    None,
                    leader_id,
                    squad_size,
                    None,
                    None,
                    None,
                    None
                ))

                """
                query = "INSERT IGNORE INTO tw_events(tw_id, timestamp, event_type, zone_id, "\
                        "author_id, squad_id, squad_leader) "\
                        "VALUES("+str(tw_db_id)+", "\
                        "FROM_UNIXTIME("+str(event_ts*0.001)+"), "\
                        "'DEPLOY', "\
                        "'"+zone_id+"', "\
                        "'"+author_id+"', "\
                        "'"+squad_id+"', "\
                        "'"+leader_id+"') "
                golog.log("DBG", query)
                await simple_execute_async(query)
                """

        elif "warSquad" in activity:
            warSquad = activity["warSquad"]
            squad_id = warSquad["squadId"]
            event_type = warSquad["squadStatus"]
            if "squad" in warSquad:
                squad_player_id=warSquad["playerId"]
                leader_id = warSquad["squad"]["cell"][0]["unitDefId"]
                squad_size = len(warSquad["squad"]["cell"])
                
                count_dead=0
                remaining_tm=False
                for cell in warSquad["squad"]["cell"]:
                    if cell["unitState"]["healthPercent"] == "0":
                        count_dead+=1
                    if cell["unitState"]["turnPercent"] != "0":
                        remaining_tm=True

                values.append((
                    tw_db_id,
                    event_ts,
                    event_type,
                    zone_id,
                    author_id,
                    squad_id,
                    squad_player_id,
                    leader_id,
                    squad_size,
                    count_dead,
                    remaining_tm,
                    None,
                    None
                ))

                """
                query = "INSERT IGNORE INTO tw_events(tw_id, timestamp, event_type, zone_id, "\
                        "author_id, squad_id, squad_player_id, squad_leader, "\
                        "squad_size, squad_dead, squad_tm) "\
                        "VALUES("+str(tw_db_id)+", "\
                        "FROM_UNIXTIME("+str(event_ts*0.001)+"), "\
                        "'"+event_type+"', "\
                        "'"+zone_id+"', "\
                        "'"+author_id+"', "\
                        "'"+squad_id+"', "\
                        "'"+squad_player_id+"', "\
                        "'"+leader_id+"', "\
                        ""+str(squad_size)+", "\
                        ""+str(count_dead)+", "\
                        ""+str(int(remaining_tm))+") "
                golog.log("DBG", query)
                await simple_execute_async(query)
                """

            else: # no squad, only squad_id
                values.append((
                    tw_db_id,
                    event_ts,
                    event_type,
                    zone_id,
                    author_id,
                    squad_id,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None
                ))

                """
                query = "INSERT IGNORE INTO tw_events(tw_id, timestamp, event_type, zone_id, "\
                        "author_id, squad_id) "\
                        "VALUES("+str(tw_db_id)+", "\
                        "FROM_UNIXTIME("+str(event_ts*0.001)+"), "\
                        "'"+event_type+"', "\
                        "'"+zone_id+"', "\
                        "'"+author_id+"', "\
                        "'"+squad_id+"') "
                golog.log("DBG", query)
                await simple_execute_async(query)
                """


        else: # no warSquad > score event
            if not "scoreDelta" in activity["zoneData"]:
                golog.log("WAR", "no scoreDelta in "+str(event))
            scoreDelta = 0
            scoreTotal = activity["zoneData"]["scoreTotal"]

            values.append((
                tw_db_id,
                event_ts,
                "SCORE",
                zone_id,
                author_id,
                None,
                None,
                None,
                None,
                None,
                None,
                scoreDelta,
                scoreTotal
            ))

            """
            query = "INSERT IGNORE INTO tw_events(tw_id, timestamp, event_type, zone_id, "\
                    "author_id, scoreDelta, scoreTotal) "\
                    "VALUES("+str(tw_db_id)+", "\
                    "FROM_UNIXTIME("+str(event_ts*0.001)+"), "\
                    "'SCORE', "\
                    "'"+zone_id+"', "\
                    "'"+author_id+"', "\
                    ""+scoreDelta+", "\
                    ""+scoreTotal+") "
            golog.log("DBG", query)
            await simple_execute_async(query)
            """

        # breathe
        await asyncio.sleep(0)

    if not values:
        return

    query = """
        INSERT IGNORE INTO tw_events
        (
            tw_id,
            timestamp,
            event_type,
            zone_id,
            author_id,
            squad_id,
            squad_player_id,
            squad_leader,
            squad_size,
            squad_dead,
            squad_tm,
            scoreDelta,
            scoreTotal
        )
        VALUES (
            %s,
            FROM_UNIXTIME(%s * 0.001),
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s
        )
    """
    golog.log("DBG", query.replace("\n", " "), identifier=guild_id)

    rowcount = await executemany_async(query, values)

    golog.log("INFO", "Row count="+str(rowcount), identifier=guild_id)

async def update_guild(dict_guild):
    guild_id = dict_guild["profile"]["id"]
    if "territoryBattleResult" in dict_guild:
        for tbr in dict_guild["territoryBattleResult"]:
            tb_id = tbr["instanceId"]
            tb_stars = tbr["totalStars"]
            query = "UPDATE tb_history SET stars_final="+tb_stars+" "\
                    "WHERE guild_id='"+guild_id+"' "\
                    "AND tb_id='"+tb_id+"' "
            golog.log("DBG", query)
            await simple_execute_async(query)

async def update_extguild(dict_guild):
    guild_id = dict_guild["profile"]["id"]
    if "recentTerritoryWarResult" in dict_guild:
        for twr in dict_guild["recentTerritoryWarResult"]:
            tw_endtime = twr["endTimeSeconds"]
            tw_warid = twr["territoryWarId"]
            tw_round = 2
            tw_score = twr["score"]
            tw_oppscore = twr["opponentScore"]

            tw_starttime = int(tw_endtime)-24*3600
            tw_starttime = round(tw_starttime/3600)*3600 #because some end times are 19:01 instaed of 19:00, but start time are always right
            tw_letter = tw_warid[-1]
            tw_id = "TERRITORY_WAR_EVENT_"+tw_letter+":O"+str(tw_starttime)+"000"

            query = "UPDATE tw_history SET currentRound="+str(tw_round)+", "\
                    "homeScore="+tw_score+", "\
                    "awayScore="+tw_oppscore+" "\
                    "WHERE guild_id='"+guild_id+"' "\
                    "AND tw_id='"+tw_id+"' "
            golog.log("DBG", query)
            await simple_execute_async(query)


