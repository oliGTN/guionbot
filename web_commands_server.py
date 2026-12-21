import asyncio
import os
import re
import time

import aiohttp
from aiohttp import web

from connect_mysql import init_async_pool, close_async_pool
import update_mysql
from web_commands import process_tbzone_order
import manage_mods
import go
import connect_rpc
import data as godata
import golog
from json import dumps as json_dumps


HOST = "127.0.0.1"
PORT = 9000
TOKEN = os.environ.get("GUIONBOT_WEB_COMMANDS_TOKEN")


# Cache guild snapshots shared by the API guild and TB-events endpoints.
# The account is part of the key because guild data is retrieved through an EA account.
API_GUILD_CACHE_TTL = 15 * 60
_api_guild_cache = {}
_api_guild_event_cache = {}


def _get_cached_api_guild(guild_id, ally_code):
    cache_entry = _api_guild_cache.get((guild_id, ally_code))
    if cache_entry is None:
        return None
    if time.monotonic() - cache_entry["cached_at"] >= API_GUILD_CACHE_TTL:
        _api_guild_cache.pop((guild_id, ally_code), None)
        return None
    return cache_entry["data"]


def _cache_api_guild(guild_id, ally_code, guild_data):
    _api_guild_cache[(guild_id, ally_code)] = {
        "cached_at": time.monotonic(),
        "data": guild_data,
    }


def _get_cached_api_guild_events(guild_id, ally_code):
    cache_entry = _api_guild_event_cache.get((guild_id, ally_code))
    if cache_entry is None:
        return None
    if time.monotonic() - cache_entry["cached_at"] >= API_GUILD_CACHE_TTL:
        _api_guild_event_cache.pop((guild_id, ally_code), None)
        return None
    return cache_entry["data"]


def _cache_api_guild_events(guild_id, ally_code, guild_data):
    _api_guild_event_cache[(guild_id, ally_code)] = {
        "cached_at": time.monotonic(),
        "data": guild_data,
    }


async def handle_tbzone_order(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")

    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response(
            {"err_code": 401, "err_txt": "Unauthorized"},
            status=401
        )

    try:
        order_dict = await request.json()
        result = await process_tbzone_order(
            order_dict,
            request.app["http_session"]
        )
        return web.json_response(result)

    except Exception as error:
        # Do not expose internal exception details to the web client.
        golog.log("ERR", "Web command service error: " + str(error))
        return web.json_response(
            {"err_code": 500, "err_txt": "Internal server error"},
            status=500
        )


async def handle_guild_connected_accounts(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")

    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response(
            {"err_code": 401, "err_txt": "Unauthorized"},
            status=401
        )

    try:
        payload = await request.json()
        guild_id = payload.get("guild_id") if isinstance(payload, dict) else None

        if (
            not isinstance(guild_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{22}", guild_id)
        ):
            return web.json_response(
                {"err_code": 400, "err_txt": "Invalid guild_id"},
                status=400
            )

        err_code, err_txt, data = (
            await connect_rpc.get_guild_connected_accounts(guild_id)
        )

        if err_code != 0:
            golog.log(
                "WAR",
                "Connected accounts RPC failed for guild "
                + guild_id
                + ": "
                + str(err_code)
                + " "
                + str(err_txt)
            )
            return web.json_response(
                {
                    "err_code": 502,
                    "err_txt": "Unable to retrieve connected-account data"
                },
                status=502
            )

        if not isinstance(data, (dict, list)):
            golog.log(
                "ERR",
                "Connected accounts RPC returned an unexpected data type "
                "for guild " + guild_id
            )
            return web.json_response(
                {
                    "err_code": 502,
                    "err_txt": "Invalid connected-account response"
                },
                status=502
            )

        return web.json_response({
            "success": True,
            "data": data
        })

    except Exception as error:
        golog.log(
            "ERR",
            "Guild connected accounts command error: " + str(error)
        )
        return web.json_response(
            {"err_code": 500, "err_txt": "Internal server error"},
            status=500
        )

async def handle_tb_mapstats(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")
    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response(
            {"err_code": 401, "err_txt": "Unauthorized"},
            status=401
        )

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return web.json_response(
                {"err_code": 400, "err_txt": "JSON body must be an object"},
                status=400
            )

        guild_id = payload.get("guild_id")
        if not isinstance(guild_id, str) or not guild_id.isdigit() or not 1 <= len(guild_id) <= 24:
            return web.json_response(
                {"err_code": 400, "err_txt": "Invalid guild_id"},
                status=400
            )

        # Fetch current TB mapstats through the existing RPC layer. Keep the
        # RPC mechanics and diagnostics behind this internal command endpoint.
        err_code, err_txt, mapstats = await connect_rpc.get_TBmapstats_data(
            guild_id, False
        )
        if err_code != 0:
            golog.log(
                "WAR",
                "Unable to retrieve TB mapstats for guild " + guild_id
                + "; internal_err_code=" + str(err_code)
                + "; internal_err_txt=" + str(err_txt)
            )
            return web.json_response(
                {"err_code": 502, "err_txt": "Unable to retrieve TB mapstats"},
                status=502
            )

        if not isinstance(mapstats, (dict, list)):
            golog.log("ERR", "TB mapstats RPC returned an unexpected data type for guild " + guild_id)
            return web.json_response(
                {"err_code": 502, "err_txt": "Invalid TB mapstats response"},
                status=502
            )

        return web.json_response({
            "success": True,
            "mapstats": mapstats
        })

    except Exception as error:
        golog.log("ERR", "TB mapstats command error: " + str(error))
        return web.json_response(
            {"err_code": 500, "err_txt": "Internal server error"},
            status=500
        )


async def _api_rpc_authorized(request):
    expected_token = request.app["token"]
    return bool(expected_token) and request.headers.get("Authorization", "") == "Bearer " + expected_token


def _validate_api_guild_account(payload):
    if not isinstance(payload, dict):
        return None, None, False
    guild_id = payload.get("guild_id")
    ally_code = payload.get("allyCode")
    if guild_id is not None and (
        not isinstance(guild_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,22}", guild_id)
    ):
        return None, None, False
    if ally_code is not None and (
        not isinstance(ally_code, str) or not re.fullmatch(r"[0-9]{9}", ally_code)
    ):
        return None, None, False
    return guild_id, ally_code, True


async def handle_api_tb_mapstats(request):
    if not await _api_rpc_authorized(request):
        return web.json_response({"err_code": 401, "err_txt": "Unauthorized"}, status=401)
    try:
        payload = await request.json()
        guild_id, ally_code, valid = _validate_api_guild_account(payload)
        if not valid:
            return web.json_response({"err_code": 400, "err_txt": "Invalid guild_id or allyCode"}, status=400)
        # Fetch the internal RPC response as protobuf. The public API remains
        # JSON; convert only at this boundary to preserve its existing contract.
        err_code, err_txt, mapstats_proto = await connect_rpc.get_TBmapstats_data(
            guild_id, True, allyCode=ally_code, output_format="protobuf"
        )
        if err_code != 0:
            golog.log("WAR", "API TB mapstats failed for guild " + guild_id + ": " + str(err_code) + " " + str(err_txt))
            return web.json_response({"err_code": 502, "err_txt": "Unable to retrieve TB mapstats"}, status=502)
        data = [
            connect_rpc.MessageToDict(stat, preserving_proto_field_name=False)
            for stat in mapstats_proto
        ]
        response = web.json_response({"success": True, "data": data})
        response.enable_compression()
        return response
    except Exception as error:
        golog.log("ERR", "API TB mapstats command error: " + str(error))
        return web.json_response({"err_code": 500, "err_txt": "Internal server error"}, status=500)


async def handle_api_guild(request):
    if not await _api_rpc_authorized(request):
        return web.json_response({"err_code": 401, "err_txt": "Unauthorized"}, status=401)
    try:
        payload = await request.json()
        guild_id, ally_code, valid = _validate_api_guild_account(payload)
        if not valid:
            return web.json_response({"err_code": 400, "err_txt": "Invalid guild_id or allyCode"}, status=400)
        # Fetch the complete guild snapshot as protobuf internally. The public
        # API remains JSON, and the in-memory cache keeps that same JSON shape.
        err_code, err_txt, _dict_guild, guild_proto = await connect_rpc.get_guild_data_from_id(
            guild_id, True, allyCode=ally_code, category="FULL",
            output_format="protobuf", return_proto=True
        )
        if err_code != 0:
            golog.log("WAR", "API guild retrieval failed for guild " + guild_id + ": " + str(err_code) + " " + str(err_txt))
            return web.json_response({"err_code": 502, "err_txt": "Unable to retrieve guild data"}, status=502)
        if guild_proto is None:
            golog.log("ERR", "API guild protobuf response was empty for guild " + guild_id)
            return web.json_response({"err_code": 502, "err_txt": "Unable to retrieve guild data"}, status=502)
        data = connect_rpc.MessageToDict(
            guild_proto,
            preserving_proto_field_name=False
        )
        _cache_api_guild(guild_id, ally_code, data)
        response = web.json_response({"success": True, "data": data})
        response.enable_compression()
        return response
    except Exception as error:
        golog.log("ERR", "API guild command error: " + str(error))
        return web.json_response({"err_code": 500, "err_txt": "Internal server error"}, status=500)


async def handle_api_tb_events(request):
    if not await _api_rpc_authorized(request):
        return web.json_response({"err_code": 401, "err_txt": "Unauthorized"}, status=401)
    try:
        payload = await request.json()
        guild_id, ally_code, valid = _validate_api_guild_account(payload)
        if not valid:
            return web.json_response({"err_code": 400, "err_txt": "Invalid guild_id or allyCode"}, status=400)
        earliest_timestamp = payload.get("earliest_timestamp")
        if earliest_timestamp is not None and (
            isinstance(earliest_timestamp, bool)
            or not isinstance(earliest_timestamp, int)
            or earliest_timestamp < 0
        ):
            return web.json_response({"err_code": 400, "err_txt": "Invalid earliest_timestamp"}, status=400)
        dict_guild = _get_cached_api_guild(guild_id, ally_code)
        if dict_guild is None:
            dict_guild = _get_cached_api_guild_events(guild_id, ally_code)
        if dict_guild is None:
            err_code, err_txt, dict_guild = await connect_rpc.get_guild_data_from_id(
                guild_id, True, allyCode=ally_code, category="EVENT_SYNC"
            )
            if err_code != 0:
                golog.log("WAR", "API TB events guild retrieval failed for guild " + guild_id + ": " + str(err_code) + " " + str(err_txt))
                return web.json_response({"err_code": 502, "err_txt": "Unable to retrieve guild data"}, status=502)
            # Keep the subset separate: the Guild endpoint's cache must always
            # contain the complete response contract.
            _cache_api_guild_events(guild_id, ally_code, dict_guild)
        # Fetch TB events as protobuf internally. get_event_data decodes
        # activity payloads into the existing event dictionary structure;
        # the public API response therefore remains backward-compatible JSON.
        err_code, err_txt, data = await connect_rpc.get_event_data(
            dict_guild, ["TB"], True, allyCode=ally_code,
            store_events=False, earliest_timestamp=earliest_timestamp,
            output_format="protobuf"
        )
        if err_code != 0:
            golog.log("WAR", "API TB events retrieval failed for guild " + guild_id + ": " + str(err_code) + " " + str(err_txt))
            return web.json_response({"err_code": 502, "err_txt": "Unable to retrieve TB events"}, status=502)
        response = web.json_response({"success": True, "data": data})
        response.enable_compression()
        return response
    except Exception as error:
        golog.log("ERR", "API TB events command error: " + str(error))
        return web.json_response({"err_code": 500, "err_txt": "Internal server error"}, status=500)


async def handle_sell_mods(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")

    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response(
            {"err_code": 401, "err_txt": "Unauthorized"},
            status=401
        )

    try:
        payload = await request.json()
        ally_code = str(payload.get("allyCode", ""))
        mod_ids = payload.get("mod_ids")

        if not ally_code.isdigit() or not isinstance(mod_ids, list) or not mod_ids:
            return web.json_response(
                {"err_code": 400, "err_txt": "Invalid allyCode or mod selection"},
                status=400
            )
        if len(mod_ids) > 500 or any(
            not isinstance(mod_id, str)
            or not mod_id
            or len(mod_id) > 128
            or not all(ch.isalnum() or ch in "_-" for ch in mod_id)
            for mod_id in mod_ids
        ):
            return web.json_response(
                {"err_code": 400, "err_txt": "Invalid mod selection"},
                status=400
            )

        # Remove selected mods through the same RPC-backed function used by the bot.
        err_code, err_txt = await manage_mods.sell_mods(mod_ids, ally_code)
        if err_code != 0:
            golog.log(
                "WAR",
                "Sell mods failed for allyCode "
                + ally_code
                + " ("
                + str(len(mod_ids))
                + " selected mods): "
                + str(err_txt)
            )
            return web.json_response(
                {"err_code": int(err_code), "err_txt": str(err_txt)},
                status=400
            )

        golog.log(
            "INFO",
            "Sold "
            + str(len(mod_ids))
            + " selected mods for allyCode "
            + ally_code
        )
        return web.json_response(
            {"err_code": 0, "err_txt": "Successfully sold " + str(len(mod_ids)) + " mods."}
        )

    except Exception as error:
        golog.log("ERR", "Sell mods command error: " + str(error))
        return web.json_response(
            {"err_code": 500, "err_txt": "Internal server error"},
            status=500
        )


async def handle_deploy_tw_teams(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")
    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response({"err_code": 401, "err_txt": "Unauthorized"}, status=401)

    try:
        payload = await request.json()
        guild_id = str(payload.get("guild_id", ""))
        ally_code = str(payload.get("allyCode", ""))
        teams = payload.get("teams")
        if not ally_code.isdigit():
            return web.json_response({"err_code": 400, "err_txt": "Invalid allyCode"}, status=400)
        if not isinstance(teams, list) or not teams or len(teams) > 50:
            return web.json_response({"err_code": 400, "err_txt": "Select between 1 and 50 proposed teams"}, status=400)

        valid_zones = {"B1", "T1", "B2", "T2", "B3", "T3", "B4", "T4", "F1", "F2"}
        validated_teams = []
        for team in teams:
            if not isinstance(team, dict):
                return web.json_response({"err_code": 400, "err_txt": "Invalid proposed team"}, status=400)
            zone_name = team.get("zone")
            unit_ids = team.get("units")
            datacron_id = team.get("datacronId") or ""
            if not isinstance(zone_name, str) or zone_name not in valid_zones:
                return web.json_response({"err_code": 400, "err_txt": "Invalid zone in proposed team"}, status=400)
            # SWGOH datacron IDs are 16-byte URL-safe Base64 values (22 chars, no padding).
            if not isinstance(datacron_id, str) or (datacron_id and
                    (len(datacron_id) != 22 or not all(ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for ch in datacron_id))):
                return web.json_response({"err_code": 400, "err_txt": "Invalid datacron ID in proposed team"}, status=400)
            if zone_name in {"F1", "F2"} and datacron_id:
                return web.json_response({"err_code": 400, "err_txt": "Datacrons cannot be deployed with fleet teams"}, status=400)
            zone_id = godata.dict_tw.get(zone_name)
            if not zone_id:
                return web.json_response({"err_code": 400, "err_txt": "Unknown TW zone: " + zone_name}, status=400)
            max_units = 8 if zone_name in {"F1", "F2"} else 5
            if not isinstance(unit_ids, list) or not 1 <= len(unit_ids) <= max_units:
                return web.json_response({"err_code": 400, "err_txt": "Invalid unit count in proposed team"}, status=400)
            if any(not isinstance(unit_id, str) or not unit_id or len(unit_id) > 64
                   or not all(ch.isalnum() or ch in "_-" for ch in unit_id)
                   for unit_id in unit_ids) or len(set(unit_ids)) != len(unit_ids):
                return web.json_response({"err_code": 400, "err_txt": "Invalid or duplicate unit ID in proposed team"}, status=400)
            validated_teams.append({
                "zone_id": zone_id,
                "requested_defIds": unit_ids,
                "datacron_id": datacron_id or None,
            })

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/x-ndjson; charset=utf-8",
                "Cache-Control": "no-cache, no-store",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)

        # Send a first body chunk immediately. Without this, the PHP proxy and
        # browser receive no bytes while player/guild data is being fetched.
        write_lock = asyncio.Lock()

        async def send_event(event):
            payload_bytes = (json_dumps(event) + "\n").encode("utf-8")
            async with write_lock:
                await response.write(payload_bytes)

        await send_event({
            "type": "stage", "completed": 0, "total": len(validated_teams),
            "message": "Connecting to the game and retrieving player data..."
        })

        heartbeat_stop = asyncio.Event()

        async def send_heartbeat():
            while not heartbeat_stop.is_set():
                try:
                    await asyncio.wait_for(heartbeat_stop.wait(), timeout=10)
                except asyncio.TimeoutError:
                    await send_event({
                        "type": "stage", "completed": 0, "total": len(validated_teams),
                        "message": "Still retrieving game data; please wait..."
                    })

        heartbeat_task = asyncio.create_task(send_heartbeat())

        async def report_preflight_complete():
            # Player and guild/TW data are now loaded and all teams are prepared.
            # Stop the game-data heartbeat before the per-team deployment RPCs.
            heartbeat_stop.set()
            await send_event({
                "type": "stage", "completed": 0, "total": len(validated_teams),
                "message": "Game data loaded; deploying teams...",
            })

        async def report_progress(completed_count, total_count, unit_name):
            await send_event({
                "type": "progress",
                "completed": int(completed_count),
                "total": int(total_count),
                "unit": str(unit_name),
            })

        try:
            try:
                err_code, err_txt, completed, latestTWstatus = await connect_rpc.deploy_tw(
                    guild_id, ally_code, validated_teams,
                    progress_callback=report_progress,
                    preflight_complete_callback=report_preflight_complete,
                )
            finally:
                heartbeat_stop.set()
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
            if err_code != 0:
                # A failed batch may still have deployed one or more teams.
                # Refresh/save from the latest successful RPC response before
                # returning the error, so the web page can reload consistent data.
                if completed > 0 and latestTWstatus:
                    await send_event({
                        "type": "stage",
                        "completed": int(completed),
                        "total": len(validated_teams),
                        "message": "Refreshing TW status after partial deployment...",
                    })
                    tw = latestTWstatus['territoryWarStatus'][0]
                    tw_id = tw['instanceId']
                    opp_guild_name = tw["awayGuild"]["profile"]["name"]
                    opp_guild_id = tw["awayGuild"]["profile"]["id"]
                    score = sum(int(x['zoneStatus']['score']) for x in tw['homeGuild']['conflictStatus'])
                    opp_score = sum(int(x['zoneStatus']['score']) for x in tw['awayGuild']['conflictStatus'])
                    currentRound = tw["currentRound"]
                    dict_guild = {'profile': {'id': guild_id}} | latestTWstatus
                    ret = await connect_rpc.get_tw_status(
                        guild_id, 0, dict_guild=dict_guild, dict_events={}
                    )
                    golog.log("INFO", "TW_DEPLOY_TIMING stage=db_update_start partial=true completed=%d" % int(completed))
                    await update_mysql.update_tw(
                        guild_id, tw_id, opp_guild_id, opp_guild_name,
                        score, opp_score, currentRound, ret['homeGuild'], ret['awayGuild'],
                        sides=("home",)
                    )
                    golog.log("INFO", "TW_DEPLOY_TIMING stage=db_update_complete partial=true")

                await send_event({
                    "type": "error", "err_code": int(err_code),
                    "err_txt": str(err_txt), "completed": int(completed),
                    "refreshed": bool(completed > 0 and latestTWstatus),
                })
                await response.write_eof()
                return response

            await send_event({
                "type": "stage",
                "completed": int(completed),
                "total": len(validated_teams),
                "message": "Refreshing and saving confirmed TW teams...",
            })

            tw = latestTWstatus['territoryWarStatus'][0]
            tw_id = tw['instanceId']
            opp_guild_name = tw["awayGuild"]["profile"]["name"]
            opp_guild_id = tw["awayGuild"]["profile"]["id"]
            score = sum([int(x['zoneStatus']['score']) for x in tw['homeGuild']['conflictStatus']])
            opp_score = sum([int(x['zoneStatus']['score']) for x in tw['awayGuild']['conflictStatus']])
            currentRound = tw["currentRound"]
            dict_guild = {'profile':{'id': guild_id}} | latestTWstatus
            ret = await connect_rpc.get_tw_status(
                guild_id, 0, dict_guild=dict_guild, dict_events={}
            )
            homeGuild = ret['homeGuild']
            awayGuild = ret['awayGuild']
            golog.log("INFO", "TW_DEPLOY_TIMING stage=db_update_start partial=false completed=%d" % int(completed))
            await update_mysql.update_tw(
                guild_id, tw_id, opp_guild_id, opp_guild_name,
                score, opp_score, currentRound, homeGuild, awayGuild,
                sides=("home",)
            )
            golog.log("INFO", "TW_DEPLOY_TIMING stage=db_update_complete partial=false")
            await send_event({
                "type": "complete", "err_code": 0,
                "err_txt": "Successfully deployed " + str(completed) + " proposed team(s).",
                "completed": int(completed),
            })
            await response.write_eof()
            return response
        except Exception as error:
            golog.log("ERR", "Deploy TW teams command error: " + str(error))
            try:
                await send_event({
                    "type": "error", "err_code": 500,
                    "err_txt": "Internal server error",
                    "completed": int(locals().get("completed", 0)),
                })
                await response.write_eof()
            except Exception:
                pass
            return response
    except Exception as error:
        golog.log("ERR", "Deploy TW teams command error: " + str(error))
        return web.json_response({"err_code": 500, "err_txt": "Internal server error"}, status=500)


async def handle_deploy_tb_platoons(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")
    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response({"err_code": 401, "err_txt": "Unauthorized"}, status=401)

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return web.json_response({"err_code": 400, "err_txt": "JSON body must be an object"}, status=400)
        phase = payload.get("phase")
        ally_code = payload.get("ally_code")
        planets = payload.get("planets")

        if type(phase) is not int or phase not in range(1, 7):
            return web.json_response({"err_code": 400, "err_txt": "Invalid phase"}, status=400)
        if not isinstance(ally_code, str) or not ally_code.isdigit() or len(ally_code) != 9:
            return web.json_response({"err_code": 400, "err_txt": "Invalid ally_code"}, status=400)
        if not isinstance(planets, dict) or not planets or len(planets) > 50:
            return web.json_response({"err_code": 400, "err_txt": "Invalid or empty planets object"}, status=400)

        # Build groups in input order. Ordered dict semantics preserve the first
        # occurrence of each (zone_id, squad_id), as well as each unit's order.
        groups = {}
        total_units = 0
        for planet_name, planet in planets.items():
            if not isinstance(planet_name, str) or not isinstance(planet, dict):
                return web.json_response({"err_code": 400, "err_txt": "Invalid planet entry"}, status=400)

            zone_id_input = planet.get("zone_id")
            zone_match = re.fullmatch(r"P([0-9]{1,2})-C([0-9]{1,2})(-B)?", zone_id_input) if isinstance(zone_id_input, str) else None
            if not zone_match:
                return web.json_response({"err_code": 400, "err_txt": "Invalid zone_id for " + planet_name}, status=400)
            phase_number, conflict_number = map(int, zone_match.groups()[:2])
            if phase_number < 1 or phase_number > 99 or conflict_number < 1 or conflict_number > 99:
                return web.json_response({"err_code": 400, "err_txt": "zone_id is out of range for " + planet_name}, status=400)
            zone_suffix = "bonus_recon01" if zone_match.group(3) == "-B" else "recon01"
            zone_id = "tb3_mixed_phase{:02d}_conflict{:02d}_{}".format(phase_number, conflict_number, zone_suffix)

            platoons = planet.get("platoons")
            if not isinstance(platoons, dict):
                return web.json_response({"err_code": 400, "err_txt": "Missing platoons object for " + planet_name}, status=400)

            platoon_strategies = planet.get("platoon_strategies")
            if not isinstance(platoon_strategies, dict):
                return web.json_response({"err_code": 400, "err_txt": "Missing platoon_strategies object for " + planet_name}, status=400)

            for platoon_number, assignments in platoons.items():
                platoon_strategy = platoon_strategies.get(str(platoon_number))
                if platoon_strategy not in ("FULL", "PRELOAD"):
                    return web.json_response({"err_code": 400, "err_txt": "Missing or invalid strategy for platoon " + str(platoon_number) + "; expected FULL or PRELOAD"}, status=400)
                if not isinstance(assignments, list):
                    return web.json_response({"err_code": 400, "err_txt": "Invalid platoon assignment list"}, status=400)
                for assignment in assignments:
                    if not isinstance(assignment, dict):
                        return web.json_response({"err_code": 400, "err_txt": "Invalid platoon assignment"}, status=400)
                    squad_id = assignment.get("squad_id")
                    unit_id = assignment.get("unit_id")
                    if not isinstance(squad_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", squad_id):
                        return web.json_response({"err_code": 400, "err_txt": "Invalid squad_id"}, status=400)
                    if not isinstance(unit_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", unit_id):
                        return web.json_response({"err_code": 400, "err_txt": "Invalid unit_id"}, status=400)

                    key = (zone_id, squad_id)
                    if key not in groups:
                        groups[key] = {
                            "zone_id": zone_id,
                            "squad_id": squad_id,
                            "planet": planet_name,
                            "platoon_strategy": platoon_strategy,
                            "requested_defIds": [],
                        }
                    elif groups[key]["platoon_strategy"] != platoon_strategy:
                        return web.json_response({"err_code": 400, "err_txt": "Conflicting platoon_strategy for the same platoon"}, status=400)
                    if unit_id in groups[key]["requested_defIds"]:
                        return web.json_response({"err_code": 400, "err_txt": "Duplicate unit_id in the same platoon"}, status=400)
                    groups[key]["requested_defIds"].append(unit_id)
                    total_units += 1
                    if total_units > 1000:
                        return web.json_response({"err_code": 413, "err_txt": "Too many unit assignments"}, status=413)

        if not groups:
            return web.json_response({"err_code": 400, "err_txt": "No platoon assignments found"}, status=400)
        if len(groups) > 200:
            return web.json_response({"err_code": 413, "err_txt": "Too many platoon groups"}, status=413)

        results = []
        succeeded = 0
        partial_count = 0
        failed_count = 0
        rpc_http_statuses = []
        dict_player = None
        for group in groups.values():
            err_code, err_txt, result = await connect_rpc.platoon_tb(
                ally_code,
                group["zone_id"],
                group["squad_id"],
                group["requested_defIds"],
                preload=(group["platoon_strategy"] == "PRELOAD"),
                round=phase,
                dict_player=dict_player,
                disable_rpc_call=False,
            )

            # Match mod-inventory's EA one-time-code response.
            if err_code == 100:
                return web.json_response(
                    {
                        "err_code": 100,
                        "action_required": "EA_ONE_TIME_CODE",
                        "message": (
                            "EA has sent a One-Time Code to the email address linked "
                            "to this account. Ask the user to check their email and "
                            "submit the 5- or 6-digit code in GuionBot using "
                            "/connect envoie-otc in the Discord channel where "
                            "GuionBot is configured. Retry this request after the "
                            "code has been accepted."
                        )
                    },
                    status=202
                )

            # Expose only the requested public outcome lists. Internal RPC
            # categories and diagnostics remain hidden from the remote client.
            if err_code in (502, 504):
                status_name = "ERROR"
                rpc_http_statuses.append(int(err_code))
                deployed_def_ids = []
                already_deployed_def_ids = []
                not_deployed_def_ids = []
            elif err_code == 2:
                golog.log("ERR", "Deploy TB platoons phase mismatch")
                return web.json_response({
                        "err_code": 409, 
                        "err_txt": "TB phase mismatch",
                        "requested_phase": phase,
                        "current_phase": result["currentRound"],
                    }, 
                    status=409)
            else:
                result_data = result if isinstance(result, dict) else {}
                deployed_set = {
                    unit_id for unit_id in result_data.get("deployed_defIds", [])
                    if isinstance(unit_id, str)
                } if isinstance(result_data.get("deployed_defIds", []), list) else set()
                already_deployed_set = {
                    unit_id for unit_id in result_data.get("alreadyDeployed_defIds", [])
                    if isinstance(unit_id, str)
                } if isinstance(result_data.get("alreadyDeployed_defIds", []), list) else set()
                not_deployed_set = {
                    unit_id for unit_id in result_data.get("playerUsed_defIds", [])
                    if isinstance(unit_id, str)
                } if isinstance(result_data.get("playerUsed_defIds", []), list) else set()

                requested_def_ids = list(group["requested_defIds"])
                deployed_def_ids = [
                    unit_id for unit_id in requested_def_ids if unit_id in deployed_set
                ]
                already_deployed_def_ids = [
                    unit_id for unit_id in requested_def_ids
                    if unit_id in already_deployed_set
                ]
                not_deployed_def_ids = [
                    unit_id for unit_id in requested_def_ids if unit_id in not_deployed_set
                ]

                confirmed_set = deployed_set | already_deployed_set
                if all(unit_id in confirmed_set for unit_id in requested_def_ids):
                    status_name = "SUCCESS"
                    succeeded += 1
                elif deployed_def_ids or already_deployed_def_ids:
                    status_name = "PARTIAL"
                    partial_count += 1
                else:
                    status_name = "FAILED"
                    failed_count += 1

                #prepare next iteration of the loop
                if "rpc" in result_data and "dict_player" in result_data["rpc"]:
                    dict_player = result_data["rpc"]["dict_player"]

            if status_name == "ERROR":
                failed_count += 1

            item = {
                "planet": group["planet"],
                "zone_id": group["zone_id"],
                "squad_id": group["squad_id"],
                "platoon_strategy": group["platoon_strategy"],
                "requested_defIds": list(group["requested_defIds"]),
                "status": status_name,
                "deployed_defIds": deployed_def_ids,
                "alreadyDeployed_defIds": already_deployed_def_ids,
                "notDeployed_defIds": not_deployed_def_ids,
            }
            results.append(item)

            if status_name != "SUCCESS":
                golog.log(
                    "WAR",
                    "TB platoon deployment outcome for allyCode " + ally_code
                    + ", zone " + group["zone_id"]
                    + ", platoon " + group["squad_id"]
                    + ": status=" + status_name
                    + ", deployed=" + str(deployed_def_ids)
                    + ", notDeployed=" + str(not_deployed_def_ids)
                    + ", internal_err_code=" + str(err_code)
                    + ", internal_err_txt=" + str(err_txt or "")
                )

        all_succeeded = succeeded == len(results)
        response = {
            "success": all_succeeded,
            "ally_code": ally_code,
            "completed": succeeded,
            "partial": partial_count,
            "failed": failed_count,
            "total": len(results),
            "results": results,
        }
        if rpc_http_statuses:
            # Prefer the gateway timeout status if any backend call timed out.
            http_status = 504 if 504 in rpc_http_statuses else 502
        else:
            http_status = 200 if all_succeeded else 207
        return web.json_response(response, status=http_status)

    except Exception as error:
        golog.log("ERR", "Deploy TB platoons command error: " + str(error))
        return web.json_response({"err_code": 500, "err_txt": "Internal server error"}, status=500)


async def handle_mod_inventory(request):
    expected_token = request.app["token"]
    authorization = request.headers.get("Authorization", "")
    if not expected_token or authorization != "Bearer " + expected_token:
        return web.json_response(
            {"err_code": 401, "err_txt": "Unauthorized"},
            status=401
        )

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return web.json_response(
                {"err_code": 400, "err_txt": "JSON body must be an object"},
                status=400
            )

        ally_code = payload.get("allycode")
        if (
            not isinstance(ally_code, str)
            or not re.fullmatch(r"[0-9]{9}", ally_code)
        ):
            return web.json_response(
                {"err_code": 400, "err_txt": "Invalid allycode"},
                status=400
            )

        # Always bypass cached initialdata: the caller expects the live mod inventory.
        err_code, err_txt, initialdata = await connect_rpc.get_player_initialdata(
            ac=ally_code,
            use_cache_data=False,
            category="MOD_INVENTORY"
        )
        if err_code == 100:
            # EA has emailed an OTC. The user must submit it through GuionBot's
            # /connect envoie-otc command; this API does not accept OTC values.
            return web.json_response(
                {
                    "err_code": 100,
                    "action_required": "EA_ONE_TIME_CODE",
                    "message": (
                        "EA has sent a One-Time Code to the email address linked "
                        "to this account. Ask the user to check their email and "
                        "submit the 5- or 6-digit code in GuionBot using "
                        "/connect envoie-otc in the Discord channel where "
                        "GuionBot is configured. Retry this request after the "
                        "code has been accepted."
                    )
                },
                status=202
            )

        if err_code != 0:
            golog.log(
                "WAR",
                "Mod inventory RPC failed for allyCode " + ally_code
                + "; internal_err_code=" + str(err_code)
                + "; internal_err_txt=" + str(err_txt)
            )
            return web.json_response(
                {"err_code": 502, "err_txt": "Unable to retrieve mod inventory"},
                status=502
            )

        inventory = initialdata.get("inventory") if isinstance(initialdata, dict) else None
        if not isinstance(inventory, dict) or "unequippedMod" not in inventory:
            golog.log(
                "ERR",
                "Mod inventory RPC response is missing inventory.unequippedMod "
                "for allyCode " + ally_code
            )
            return web.json_response(
                {"err_code": 502, "err_txt": "Invalid mod inventory response"},
                status=502
            )

        unequipped_mods = inventory["unequippedMod"]
        if not isinstance(unequipped_mods, (dict, list)):
            golog.log(
                "ERR",
                "Mod inventory RPC returned an unexpected unequippedMod type "
                "for allyCode " + ally_code
            )
            return web.json_response(
                {"err_code": 502, "err_txt": "Invalid mod inventory response"},
                status=502
            )

        return web.json_response({"unequippedMod": unequipped_mods})

    except Exception as error:
        golog.log("ERR", "Mod inventory command error: " + str(error))
        return web.json_response(
            {"err_code": 500, "err_txt": "Internal server error"},
            status=500
        )


async def on_startup(app):
    if not app["token"]:
        raise RuntimeError("GUIONBOT_WEB_COMMANDS_TOKEN is not configured")

    await init_async_pool()
    app["http_session"] = aiohttp.ClientSession()


def create_app():
    app = web.Application()
    app["token"] = TOKEN
    app.router.add_post("/GuildConnectedAccounts", handle_guild_connected_accounts)
    app.router.add_post("/TBmapstats", handle_tb_mapstats)
    app.router.add_post("/ApiTBMapstats", handle_api_tb_mapstats)
    app.router.add_post("/ApiGuild", handle_api_guild)
    app.router.add_post("/ApiTBEvents", handle_api_tb_events)
    app.router.add_post("/TBzoneOrder", handle_tbzone_order)
    app.router.add_post("/SellMods", handle_sell_mods)
    app.router.add_post("/DeployTWTeams", handle_deploy_tw_teams)
    app.router.add_post("/DeployTBPlatoons", handle_deploy_tb_platoons)
    app.router.add_post("/ModInventory", handle_mod_inventory)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


async def on_cleanup(app):
    session = app.get("http_session")
    if session is not None:
        await session.close()

    await close_async_pool()


if __name__ == "__main__":
    web.run_app(
        create_app(),
        host=HOST,
        port=PORT
    )
