from subprocess import run as subprocess_run
import os
import sys
from json import load as json_load, loads as json_loads, dumps as json_dumps
import re
import threading
import time
import datetime
import inspect
import asyncio
import aiohttp
import random
import traceback
import performance_monitor
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message

# Keep Rpc_pb2.py synchronized with Rpc.proto in oliGTN/swgoh_rpc_server.
import Rpc_pb2 as Rpc

# Trace RPC requests to the local RPC server. Metrics capture request-to-response-headers.
async def _rpc_trace_start(session, trace_ctx, params):
    trace_ctx.started = time.perf_counter()
    trace_ctx.metric_name = "rpc." + str(params.url.path).strip("/").replace("/", "_")[:60]

async def _rpc_trace_end(session, trace_ctx, params):
    started = getattr(trace_ctx, "started", None)
    if started is not None:
        performance_monitor.record_duration(
            getattr(trace_ctx, "metric_name", "rpc.unknown"),
            time.perf_counter() - started,
            error=params.response.status >= 400,
        )

async def _rpc_trace_error(session, trace_ctx, params):
    started = getattr(trace_ctx, "started", None)
    if started is not None:
        performance_monitor.record_duration(
            getattr(trace_ctx, "metric_name", "rpc.unknown"),
            time.perf_counter() - started, error=True,
        )

_rpc_trace_config = aiohttp.TraceConfig()
_rpc_trace_config.on_request_start.append(_rpc_trace_start)
_rpc_trace_config.on_request_end.append(_rpc_trace_end)
_rpc_trace_config.on_request_exception.append(_rpc_trace_error)


import emojis
import golog
import data as godata
import connect_mysql
import update_mysql
import get_mysql
import go
import manage_events
import connect_gsheets
import connect_mysql
from semaphores import acquire_sem, release_sem

#GLOBAL variables for previous statuses
prev_dict_guild = {} #key=guild_id
prev_mapstats = {} #key=guild_id

async def get_dict_bot_accounts():
    query = "SELECT guild_bots.guild_id, guild_bots.allyCode, "\
            "locked_since, guild_bots.priority_cache, lock_when_played, force_auth,"\
            "twChanOut_id, tbChanOut_id, tbChanEnd_id, " \
            "guilds.name, tbFightEstimationType "\
            "FROM guild_bots "\
            "LEFT JOIN guild_bot_infos ON guild_bots.guild_id=guild_bot_infos.guild_id "\
            "JOIN guilds ON guilds.id=guild_bots.guild_id "\
            "WHERE NOT isnull(guild_bots.allyCode) "
    #golog.log("DBG", query)
    db_data = await connect_mysql.get_table_async(query)

    ret_dict = {}
    if db_data != None:
        for line in db_data:
            ret_dict[line[0]] = {"allyCode": str(line[1]),
                                 "locked_since": line[2],
                                 "priority_cache":line[3],
                                 "lock_when_played":line[4],
                                 "force_auth":line[5],
                                 "tw_channel_out":line[6],
                                 "tb_channel_out":line[7],
                                 "tb_channel_end":line[8],
                                 "guildName":line[9],
                                 "tbFightEstimationType":line[10]}

    return ret_dict

async def lock_bot_account(guild_id):
    dict_bot_accounts = await get_dict_bot_accounts()
    if not guild_id in dict_bot_accounts:
        return 1, "Ce serveur discord n'a pas de warbot"

    locked_since_txt = datetime.datetime.fromtimestamp(int(time.time())).strftime("%Y-%m-%d %H:%M:%S")
    query = "UPDATE guild_bots SET locked_since='"+locked_since_txt+"' WHERE guild_id='"+guild_id+"'"
    golog.log("DBG", query)
    await connect_mysql.simple_execute_async(query)

    #Reset all reminder events
    query = "DELETE FROM events WHERE guild_id='"+guild_id+"' AND type='bot_locked_reminder'"
    golog.log("DBG", query)
    await connect_mysql.simple_execute_async(query)

    return 0, ""

async def unlock_bot_account(guild_id):
    query = "UPDATE guild_bots SET locked_since=NULL, force_auth=1 WHERE guild_id='"+guild_id+"'"
    golog.log("DBG", query)
    await connect_mysql.simple_execute_async(query)

    #Reset all reminder events
    query = "DELETE FROM events WHERE guild_id='"+guild_id+"' AND type='bot_locked_reminder'"
    golog.log("DBG", query)
    await connect_mysql.simple_execute_async(query)

    return 0, ""

async def islocked_bot_account(bot_allyCode):
    query = "SELECT NOT isnull(locked_since) FROM guild_bots WHERE allyCode="+str(bot_allyCode)
    golog.log("DBG", query)
    db_data = await connect_mysql.get_value_async(query)
    if db_data == None:
        return 0
    else:
        return db_data

async def ispriority_cache_bot_account(bot_allyCode):
    query = "SELECT guild_bots.priority_cache "\
            "FROM guild_bots "\
            "JOIN guild_bot_infos ON guild_bot_infos.guild_id=guild_bots.guild_id "\
            "WHERE allyCode="+str(bot_allyCode)
    golog.log("DBG", query)
    db_data = await connect_mysql.get_value_async(query)
    if db_data == None:
        return 0
    else:
        return db_data

########################################################
#force_update: -1=always use cache / 0=depends on bot priority_cache option / 1=never use cache
#event_type: []/None, ["TB"], ["TW", CHAT"], ...
async def get_guild_rpc_data(
        guild_id,
        event_types,
        force_update,
        allyCode=None,
        dict_guild=None,
        dict_TBmapstats=None,
        dict_events=None,
        guild_bots=None,
        guild_category="EVENT_SYNC",
        event_output_format="json",
        guild_output_format="json",
        return_guild_proto=False,
        return_event_proto=False):

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+guild_id \
            +", "+str(event_types) \
            +", "+str(force_update) \
            +", "+str(allyCode) \
            +", "+str(dict_guild is None) \
            +", "+str(dict_TBmapstats is None) \
            +", "+str(dict_events is None) \
            +", "+str(guild_bots is None)+")" \
            +" from "+str(calling_func))

    ### guild
    guild_proto = None
    if dict_guild==None:
        if guild_output_format == "protobuf":
            guild_result = await get_guild_data_from_id(
                guild_id,
                force_update,
                allyCode=allyCode,
                guild_bots=guild_bots,
                category=guild_category,
                output_format="protobuf",
                return_proto=True)
            if len(guild_result) == 4:
                ec, et, dict_guild, guild_proto = guild_result
            else:
                ec, et, dict_guild = guild_result
        else:
            ec, et, dict_guild = await get_guild_data_from_id(
                guild_id,
                force_update,
                allyCode=allyCode,
                guild_bots=guild_bots,
                category=guild_category)

        if ec!=0:
            golog.log("WAR", [ec, et])
            return ec, et, None

    # Only request the separate TB mapstats endpoint when the guild snapshot
    # confirms that a TB is actually selected/active. The key may be absent
    # entirely when no TB is running.
    if guild_proto is not None:
        selected_tb_proto = next(
            (status for status in guild_proto.territoryBattleStatus
             if status.selected),
            None)
        selected_tb = selected_tb_proto is not None
        active_tw = len(guild_proto.territoryWarStatus) > 0
    else:
        selected_tb = any(
            status.get("selected", False)
            for status in dict_guild.get("territoryBattleStatus", [])
        )
        active_tw = bool(dict_guild.get("territoryWarStatus", []))
    active_territory_event = selected_tb or active_tw

    ### TBmapstats
    tb_mapstats_proto = None
    if dict_TBmapstats==None:
        if selected_tb:
            ec, et, fetched_mapstats = await get_TBmapstats_data(
                guild_id,
                force_update,
                allyCode=allyCode,
                output_format=("protobuf" if guild_output_format == "protobuf" else "json")
            )
            if ec!=0:
                golog.log("WAR", [ec, et])
                return ec, et, None
            if guild_output_format == "protobuf":
                # Keep the typed response as the primary mapstats payload.
                # get_tb_status consumes it directly; JSON callers retain the
                # existing dictionary contract.
                tb_mapstats_proto = fetched_mapstats
                dict_TBmapstats = None
            else:
                dict_TBmapstats = fetched_mapstats
        else:
            dict_TBmapstats={}

    ### events
    if dict_events==None:
        # Channel events are deliberately kept separate from GetGuild.
        # CHAT is always retrieved; TW/TB channel events are conditional on
        # the active territory events confirmed by the guild snapshot.
        active_event_types = []
        if event_types and "CHAT" in event_types:
            active_event_types.append("CHAT")
        if active_tw and event_types and "TW" in event_types:
            active_event_types.append("TW")
        if selected_tb and event_types and "TB" in event_types:
            active_event_types.append("TB")

        if active_event_types:
            # Territory-event payloads use the typed protobuf transport
            # whenever the guild snapshot is protobuf. get_event_data keeps
            # the existing JSON event-store contract at its persistence
            # boundary; CHAT and legacy callers retain their configured format.
            selected_event_format = (
                "protobuf"
                if guild_output_format == "protobuf"
                and any(event_type in ("TB", "TW") for event_type in active_event_types)
                else event_output_format
            )
            event_result = await get_event_data(
                dict_guild, active_event_types, force_update,
                allyCode=allyCode, output_format=selected_event_format,
                return_event_proto=return_event_proto
            )
            if event_result[0] != 0:
                golog.log("WAR", [event_result[0], event_result[1]])
                return event_result[0], event_result[1], None
            ec, et, dict_events = event_result[:3]
            dict_event_protos = event_result[3] if len(event_result) > 3 else None
        else:
            dict_events = {}
            dict_event_protos = {} if return_event_proto else None
    else:
        dict_event_protos = None

    ### coliseum
    ec, et, coliseum_leaderboard = await get_coliseum_guild_status(guild_id, allyCode=allyCode)
    if ec!=0:
        golog.log("WAR", [ec, et])
        return ec, et, None

    # store coliseum scores
    # TO-DO

    golog.log("DBG", "END get_guild_rpc_data")
    result_data = [
        dict_guild,
        tb_mapstats_proto
        if guild_output_format == "protobuf" and tb_mapstats_proto is not None
        else dict_TBmapstats,
        dict_events
    ]
    if return_guild_proto:
        result_data.append(guild_proto)
        result_data.append(tb_mapstats_proto)
        if return_event_proto:
            result_data.append(dict_event_protos)
    return 0, "", result_data

#########################################
# Get connection data
async def get_connection_parameters(
        guild_id,
        force_update,
        allyCode,
        guild_bots=None):

    if allyCode == None:
        if guild_bots is None:
            guild_bots = await get_dict_bot_accounts()

        if not guild_id in guild_bots:
            return 1, "Ce serveur discord n'a pas de warbot", None, None, None

        bot_allyCode = guild_bots[guild_id]["allyCode"]

        # retry Auth is allowed if the account is a real bot account,
        # or if the played account if trying to re-auth after a pause
        retryAuth = (not guild_bots[guild_id]["lock_when_played"]) | guild_bots[guild_id]["force_auth"]

    else:
        bot_allyCode = allyCode
        retryAuth = 1
    golog.log("DBG", "connected account for "+str(guild_id)+" is "+str(bot_allyCode))

    #locking bot has priority. Cannot be overriden
    if await islocked_bot_account(bot_allyCode):
        use_cache_data = True
        golog.log("WAR", "the connected account is being used... using cached data")
    else:
        if force_update == 1:
            use_cache_data = False
        elif force_update == -1:
            use_cache_data = True
        else: #force_update==0
            use_cache_data = await ispriority_cache_bot_account(bot_allyCode)

    if allyCode==None and use_cache_data==0:
        # cancel the force_auth if an actual auth is required
        query = "UPDATE guild_bots SET force_auth=0 WHERE guild_id='"+guild_id+"'"
        golog.log("DBG", query)
        await connect_mysql.simple_execute_async(query)

    return 0, "", bot_allyCode, use_cache_data, retryAuth

#########################################
# Get full guild data, using the bot account
async def get_guild_data_from_id(
        guild_id,
        force_update,
        allyCode=None,
        guild_bots=None,
        category="FULL", output_format="json", return_proto=False):

    err_c, err_t, \
    bot_allyCode, \
    use_cache_data, \
    retryAuth = await get_connection_parameters(
            guild_id,
            force_update,
            allyCode,
            guild_bots=guild_bots)

    if err_c != 0:
        return err_c, err_t, None

    return await get_guild_data_from_ac(
        bot_allyCode, use_cache_data, retryAuth=retryAuth,
        category=category, output_format=output_format,
        return_proto=return_proto
    )

##############################################
# AUTH functions
##############################################
async def _auth_rpc_call(rpc_path, params):
    """Call an authentication RPC endpoint that may return an empty HTTP 200 body."""
    url = "http://localhost:8000/" + rpc_path
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", rpc_path + " status=" + str(resp.status))
                response_text = await resp.text()
                if resp.status != 200:
                    return 1, "Erreur durant la requête " + rpc_path + " - code " + str(resp.status)

    except asyncio.exceptions.TimeoutError:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ServerDisconnectedError:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ClientConnectorError:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"

    if response_text.strip():
        try:
            resp_json = json_loads(response_text)
        except Exception:
            return 1, "Réponse invalide du serveur RPC (" + rpc_path + ")"
        if "err_code" in resp_json:
            return resp_json["err_code"], resp_json.get("err_txt", "Erreur RPC")
    return 0, ""


async def auth_ea_connect(txt_allyCode, email):
    return await _auth_rpc_call(
        "auth_ea_connect",
        {"allyCode": str(txt_allyCode), "email": email}
    )


async def auth_reload():
    return await _auth_rpc_call("auth_reload", {})


async def send_ea_otc(txt_allyCode, otc):
    # RPC REQUEST for sending OTC
    url = "http://localhost:8000/auth_ea_otc"
    params = {"allyCode": txt_allyCode, "otc": otc}
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "auth_ea_otc status="+str(resp.status))
                if resp.status==200:
                    resp_json = await(resp.json())
                else:
                    return 1, "Cannot send otc from RPC"

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"

    if "err_code" in resp_json:
        return 1, resp_json["err_txt"]

    return 0, ""

#########################################
# Get full guild data, using the allyCode
async def get_guild_data_from_ac(
        txt_allyCode, use_cache_data, retryAuth=1,
        category="FULL", persist=True,
        output_format="json", return_proto=False, return_dict=True):
    # RPC REQUEST for guild
    url = "http://localhost:8000/guild"
    params = {"allyCode": txt_allyCode, "use_cache_data":use_cache_data,
              "retryAuth": retryAuth, "category": category,
              "output_format": output_format}
    req_data = json_dumps(params)
    timing_start = time.perf_counter()
    golog.log("INFO", "stage=guild_rpc_request_start url=%s" % url)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("INFO", "stage=guild_rpc_response_headers seconds=%.3f status=%s" % (time.perf_counter() - timing_start, resp.status))
                golog.log("DBG", "POST guild status="+str(resp.status))
                if resp.status==200:
                    guild_proto = None
                    if output_format == "protobuf" and resp.content_type == "application/x-protobuf":
                        response_bytes = await resp.read()
                        guild_response = Rpc.GetGuildResponse()
                        guild_response.ParseFromString(response_bytes)
                        if not guild_response.HasField("guild"):
                            return 1, "Aucune info de guilde disponible pour "+txt_allyCode, None
                        guild_proto = guild_response.guild
                        guild_json = None
                    else:
                        if output_format == "protobuf":
                            response_text = await resp.text()
                            guild_json = json_loads(response_text)
                        elif use_cache_data:
                            cache_json = await(resp.json())
                            cache_ts = cache_json["timestamp"]
                            guild_json = cache_json["data"]
                        else:
                            guild_json = await(resp.json())
                    golog.log("INFO", "stage=guild_rpc_body_complete seconds=%.3f" % (time.perf_counter() - timing_start))
                elif resp.status==401:
                    return 401, "authentication failed", None
                else:
                    try:
                        error_json = await resp.json(content_type=None)
                    except (ValueError, aiohttp.ContentTypeError):
                        error_json = {}
                    error_txt = error_json.get("err_txt") if isinstance(error_json, dict) else None
                    if not error_txt:
                        if resp.status == 504:
                            error_txt = "Délai dépassé lors de la communication avec le serveur SWGOH (timeout)."
                        elif resp.status == 502:
                            error_txt = "Erreur de communication avec le serveur SWGOH (passerelle)."
                        else:
                            error_txt = "Erreur HTTP " + str(resp.status) + " du serveur RPC."
                    return 1, error_txt + " Merci de ré-essayer.", None

    except asyncio.exceptions.TimeoutError as e:
        golog.log("ERR", "stage=guild_rpc_timeout seconds=%.3f error=%s" % (time.perf_counter() - timing_start, str(e)))
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    if guild_proto is not None:
        # Native protobuf callers can skip the compatibility dictionary entirely.
        dict_guild = (
            MessageToDict(guild_proto, preserving_proto_field_name=True)
            if return_dict else None
        )
    else:
        if isinstance(guild_json, dict) and "err_code" in guild_json:
            rpc_err_code = guild_json["err_code"]
            return (100 if rpc_err_code == 100 else 1), guild_json["err_txt"], None

        if isinstance(guild_json, dict) and "guild" in guild_json:
            dict_guild = guild_json["guild"]
        else:
            return 1, "Aucune info de guilde disponible pour "+txt_allyCode, None

    # Persist guild metadata for normal callers. TW team deployment only
    # needs the returned snapshot and skips this unrelated database write.
    if persist:
        db_start = time.perf_counter()
        golog.log("INFO", "stage=guild_db_update_start")
        await update_mysql.update_guild(dict_guild)
        golog.log("INFO", "stage=guild_db_update_complete seconds=%.3f total_seconds=%.3f" % (time.perf_counter() - db_start, time.perf_counter() - timing_start))

    if return_proto:
        return 0, "", dict_guild, guild_proto
    return 0, "", dict_guild

async def get_TBmapstats_data(guild_id, force_update, allyCode=None,
                              output_format="json"):
    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+str(guild_id) \
            +", "+str(allyCode)+", format="+output_format+")" \
            +" from "+str(calling_func))

    err_c, err_t, \
    bot_allyCode, \
    use_cache_data, \
    retryAuth = await get_connection_parameters(guild_id, force_update, allyCode)

    if err_c != 0:
        return err_c, err_t, None

    # RPC REQUEST for TBmapstats
    url = "http://localhost:8000/TBmapstats"
    params = {"allyCode": bot_allyCode,
              "guild_id": guild_id,
              "use_cache_data":use_cache_data,
              "retryAuth":retryAuth,
              "output_format":output_format}
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "POST TBmapstats status="+str(resp.status))
                if resp.status==200:
                    if output_format == "protobuf" and resp.headers.get(
                            "Content-Type", "").split(";")[0].strip() == "application/x-protobuf":
                        response_bytes = await resp.read()
                        mapstats_response = Rpc.GetMapStatsResponse()
                        mapstats_response.ParseFromString(response_bytes)
                        mapstats_proto = list(mapstats_response.currentStat)
                        golog.log(
                            "INFO",
                            "TBMAPSTATS_CLIENT format=protobuf entries=%s bytes=%s"
                            % (len(mapstats_proto), len(response_bytes))
                        )
                        return 0, "", mapstats_proto
                    if use_cache_data:
                        cache_json = await(resp.json())
                        TBmapstats_json = cache_json["data"]
                    else:
                        TBmapstats_json = await(resp.json())
                elif resp.status==201:
                    TBmapstats_json = {}
                elif resp.status==204:
                    TBmapstats_json = {}
                elif resp.status==401:
                    return 401, "authentication failed", None
                else:
                    return 1, "Cannot get TBmapstats data from RPC", None

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    if "err_code" in TBmapstats_json:
        return 1, TBmapstats_json["err_txt"], None

    if "currentStat" in TBmapstats_json:
        dict_TBmapstats = TBmapstats_json["currentStat"]
    else:
        dict_TBmapstats = {}

    return 0, "", dict_TBmapstats

# This function is a helper for get_event_data
async def _get_event_events(
        session, event_type, guild_id, bot_allyCode, list_channels,
        earliest_ts, use_cache_data, retryAuth, output_format="json"):
    url = "http://localhost:8000/events"

    params = {
        "allyCode": bot_allyCode,
        "eventType": event_type,
        "guild_id": guild_id,
        "list_channels": list_channels,
        "earliest_ts": earliest_ts,
        "use_cache_data": use_cache_data,
        "retryAuth": retryAuth,
        "output_format": output_format
    }

    req_data = json_dumps(params)

    try:
        t0 = time.perf_counter()
        async with session.post(url, data=req_data) as resp:
            golog.log(
                "DBG",
                "POST " + event_type + " events status=" + str(resp.status)
            )

            t_headers = time.perf_counter()
            if resp.status == 200:
                # Separate network/body transfer from synchronous JSON parsing.
                # aiohttp transparently decompresses the body by default, so
                # len(resp_body) is the decoded payload size seen by json_loads.
                resp_body = await resp.read()
                t_body = time.perf_counter()

                content_type = resp.headers.get("Content-Type", "").lower()
                if (
                    output_format == "protobuf"
                    and "application/x-protobuf" in content_type
                ):
                    # The RPC server returns the canonical SWGOH message. Keep
                    # it typed here; workflow-specific activity decoding is
                    # performed by GuionBot below, not by the transport server.
                    response_proto = Rpc.GetChannelEventsResponse()
                    response_proto.ParseFromString(resp_body)
                    t_decode = time.perf_counter()
                    golog.log(
                        "INFO",
                        f"{event_type} events "
                        f"HTTP headers={t_headers-t0:.3f}s, "
                        f"body read={t_body-t_headers:.3f}s, "
                        f"protobuf decode={t_decode-t_body:.3f}s, "
                        f"size={len(resp_body)} bytes, "
                        f"content_length={resp.headers.get('Content-Length')}, "
                        f"content_encoding={resp.headers.get('Content-Encoding', 'identity')}"
                    )
                    return 0, "", response_proto

                resp_data = json_loads(resp_body)
                t_json = time.perf_counter()

                golog.log(
                    "INFO",
                    f"{event_type} events "
                    f"HTTP headers={t_headers-t0:.3f}s, "
                    f"body read={t_body-t_headers:.3f}s, "
                    f"JSON decode={t_json-t_body:.3f}s, "
                    f"size={len(resp_body)} bytes, "
                    f"content_length={resp.headers.get('Content-Length')}, "
                    f"content_encoding={resp.headers.get('Content-Encoding', 'identity')}"
                )

                if use_cache_data:
                    cache_json = resp_data["data"]
                    return 0, "", cache_json

                return 0, "", resp_data

            if resp.status == 204:
                # No cached events exist for this event type. Treat this as
                # an empty result so one missing channel cache does not abort
                # the complete guild refresh.
                if output_format == "protobuf":
                    return 0, "", Rpc.GetChannelEventsResponse()

                return 0, "", {"event": []}

            if resp.status == 401:
                return 401, "authentication failed", None

            return 1, "Cannot get events data from RPC", None

    except asyncio.exceptions.TimeoutError:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None

    except (
        aiohttp.client_exceptions.ServerDisconnectedError,
        aiohttp.client_exceptions.ClientConnectorError
    ):
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

def _event_proto_to_legacy_dict(response_proto):
    """Adapt typed SWGOH events to the existing persistence/file dictionary shape.

    RPC transport stays schema-oriented. This conversion is deliberately on
    the GuionBot side because activity interpretation belongs to the workflow
    consumer; it also keeps the current MariaDB and JSON event-file contracts.
    """
    activity_message_types = {
        "TERRITORY_WAR_CONFLICT_ACTIVITY":
            Rpc.TerritoryWarConflictActivityData,
        "TERRITORY_CONFLICT_ACTIVITY":
            Rpc.TerritoryBattleConflictActivityData,
        "MESSAGE_PARAM":
            Rpc.MessageParamData,
        "CHAT_SOCIAL_STATUS":
            Rpc.ChatSocialStatus,
        "CHAT_SEASON_LEAGUE_STATUS":
            Rpc.ChatSeasonLeagueStatus,
        "TERRITORY_MAP_ACTIVITY":
            Rpc.TerritoryMapActivityData,
    }

    decoded_activities = []
    for event_proto in response_proto.event:
        event_activities = []
        for data_proto in event_proto.data:
            message_class = activity_message_types.get(data_proto.activityType)
            if message_class is None or not data_proto.HasField("payload"):
                event_activities.append(None)
                data_proto.ClearField("payload")
                continue

            activity = message_class()
            activity.ParseFromString(data_proto.payload)
            event_activities.append(MessageToDict(activity))
            data_proto.ClearField("payload")

        decoded_activities.append(event_activities)

    response_dict = MessageToDict(response_proto)
    events = response_dict.get("event", [])

    for event_dict, event_proto, event_activities in zip(
        events, response_proto.event, decoded_activities
    ):
        event_dict["timestamp_txt"] = datetime.datetime.fromtimestamp(
            int(event_proto.timestamp / 1000)
        ).strftime("%d/%m %H:%M")

        for data_dict, activity_dict in zip(
            event_dict.get("data", []), event_activities
        ):
            if activity_dict is not None:
                data_dict["activity"] = activity_dict

    return {"event": events}


##########################
#IN store_events: used for web api calls
async def get_event_data(
        dict_guild, event_types, force_update, allyCode=None,
        store_events=True, earliest_timestamp=None, output_format="json",
        return_event_proto=False):
    guild_id = dict_guild["profile"]["id"]

    calling_func = inspect.stack()[1][3]
    golog.log(
        "INFO",
        "START (" + str(guild_id)
        + ", " + str(event_types)
        + ", " + str(force_update)
        + ", " + str(allyCode) + ")"
        + " from " + str(calling_func)
    )

    err_c, err_t, \
    bot_allyCode, \
    use_cache_data, \
    retryAuth = await get_connection_parameters(
        guild_id,
        force_update,
        allyCode
    )

    if err_c != 0:
        return err_c, err_t, None

    if event_types is None or len(event_types) == 0:
        return 0, "", {}

    # ------------------------------------------------------------
    # Prepare channels for TB / TW / CHAT
    # ------------------------------------------------------------

    tb_channels = []
    tb_id = None

    if (
        "territoryBattleStatus" in dict_guild
        and "TB" in event_types
    ):
        for tb_status in dict_guild["territoryBattleStatus"]:
            if not tb_status["selected"]:
                continue

            tb_id = tb_status["instanceId"]

            if "channelId" in tb_status:
                tb_channels.append(tb_status["channelId"])

            for conflict_zone in tb_status["conflictZoneStatus"]:
                zone_status = conflict_zone["zoneStatus"]

                if zone_status["zoneState"] != "ZONELOCKED":
                    if "channelId" in zone_status:
                        tb_channels.append(
                            zone_status["channelId"]
                        )

    tw_channels = []
    tw_id = None

    if (
        "territoryWarStatus" in dict_guild
        and "TW" in event_types
    ):
        for tw_status in dict_guild["territoryWarStatus"]:
            tw_id = tw_status["instanceId"]

            for guild_type in ["homeGuild", "awayGuild"]:
                if guild_type not in tw_status:
                    continue

                guild_status = tw_status[guild_type]

                for conflict_zone in guild_status["conflictStatus"]:
                    zone_status = conflict_zone["zoneStatus"]

                    if "channelId" in zone_status:
                        tw_channels.append(
                            zone_status["channelId"]
                        )

    chat_channels = []

    if (
        "roomAvailable" in dict_guild
        and "CHAT" in event_types
    ):
        for room in dict_guild["roomAvailable"]:
            if room["type"] == "GUILDDEFAULT":
                chat_channels.append(room["roomId"])

    # Bot workflow: use the DB synchronization timestamp. API workflow:
    # use its caller-supplied timestamp and never query/update this DB value.
    if not store_events:
        # API workflow: no implicit filtering.
        eventLatest_ts = earliest_timestamp
    elif earliest_timestamp is None:
        query = (
            "SELECT eventLatest_ts "
            "FROM guild_bot_infos "
            "WHERE guild_id='" + guild_id + "'"
        )
        golog.log("DBG", query)
        event_latest_task = asyncio.create_task(
            connect_mysql.get_value_async(query)
        )
        eventLatest_ts = await event_latest_task
    else:
        eventLatest_ts = earliest_timestamp

    golog.log("INFO", "eventLatest_ts="+str(eventLatest_ts))

    # ------------------------------------------------------------
    # RPC requests
    #
    # TB / TW / CHAT are independent, so execute them concurrently.
    # ------------------------------------------------------------

    async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:

        tasks = []

        if len(tb_channels) > 0:
            tasks.append(
                (
                    "TB",
                    _get_event_events(
                        session,
                        "TB",
                        guild_id,
                        bot_allyCode,
                        tb_channels,
                        eventLatest_ts,
                        use_cache_data,
                        retryAuth,
                        output_format
                    )
                )
            )

        if len(tw_channels) > 0:
            tasks.append(
                (
                    "TW",
                    _get_event_events(
                        session,
                        "TW",
                        guild_id,
                        bot_allyCode,
                        tw_channels,
                        eventLatest_ts,
                        use_cache_data,
                        retryAuth,
                        output_format
                    )
                )
            )

        if len(chat_channels) > 0:
            tasks.append(
                (
                    "CHAT",
                    _get_event_events(
                        session,
                        "CHAT",
                        guild_id,
                        bot_allyCode,
                        chat_channels,
                        eventLatest_ts,
                        use_cache_data,
                        retryAuth,
                        output_format
                    )
                )
            )

        if len(tasks) > 0:
            results = await asyncio.gather(
                *(task[1] for task in tasks)
            )
        else:
            results = []

    # ------------------------------------------------------------
    # Process RPC responses
    # ------------------------------------------------------------

    resp_events_by_type = {}
    resp_events_proto_by_type = {}

    for index, (event_type, _) in enumerate(tasks):
        err_c, err_t, resp_events = results[index]

        if err_c != 0:
            return err_c, err_t, None

        if resp_events is not None:
            if isinstance(resp_events, Rpc.GetChannelEventsResponse):
                if return_event_proto and event_type in ("TB", "TW"):
                    resp_events_proto_by_type[event_type] = resp_events
                    # Convert a copy: retain the original typed payloads for
                    # protobuf-native consumers while preserving the legacy
                    # dictionary representation used by persistence.
                    legacy_response = Rpc.GetChannelEventsResponse()
                    legacy_response.CopyFrom(resp_events)
                else:
                    legacy_response = resp_events
                resp_events = _event_proto_to_legacy_dict(legacy_response)

            if "err_code" in resp_events:
                return 1, resp_events["err_txt"], None

            resp_events_by_type[event_type] = resp_events

    # ------------------------------------------------------------
    # Build complete event list and store TB/TW events
    # ------------------------------------------------------------

    list_rpc_events = []

    resp_events = resp_events_by_type.get("TB")

    if resp_events is not None:
        events = resp_events["event"]

        list_rpc_events.extend(events)

        if store_events:
            await update_mysql.store_tb_events(
                guild_id,
                tb_id,
                events
            )

    resp_events = resp_events_by_type.get("TW")

    if resp_events is not None:
        events = resp_events["event"]

        list_rpc_events.extend(events)

        if store_events:
            await update_mysql.store_tw_events(
                guild_id,
                tw_id,
                events
            )

    resp_events = resp_events_by_type.get("CHAT")

    if resp_events is not None:
        list_rpc_events.extend(resp_events["event"])

    # ------------------------------------------------------------
    # Process events
    # ------------------------------------------------------------

    golog.log("DBG", "start loop list_rpc_events")

    max_event_ts = 0

    dict_new_events = {}

    dict_event_counts = {
        "chat": 0,
        "tb": 0,
        "tw": 0
    }

    # Sets are considerably faster than repeatedly searching lists.
    chat_file_ids = set()
    tb_file_ids = set()
    tw_file_ids = set()

    for event in list_rpc_events:
        channel_id = event["channelId"]
        event_ts = int(event["timestamp"])

        # --------------------------------------------------------
        # CHAT
        # --------------------------------------------------------

        if channel_id.startswith("guild-{"):
            event_day_ts = (
                int(event_ts / 1000 / 86400)
                * 86400
                * 1000
            )

            event_file_id = "GUILD_CHAT:" + str(event_day_ts)

            chat_file_ids.add(event_file_id)

            event_type = "chat"

        # --------------------------------------------------------
        # TB
        # --------------------------------------------------------

        elif "TB_EVENT" in channel_id:
            ret_re = re.search(
                ".*\\-\\{.*\\}\\-(.*)\\-.*",
                channel_id
            )

            if ret_re is None:
                continue

            event_file_id = ret_re.group(1)

            tb_file_ids.add(event_file_id)

            event_type = "tb"

        # --------------------------------------------------------
        # TW
        # --------------------------------------------------------

        elif "TERRITORY_WAR" in channel_id:
            ret_re = re.search(
                ".*\\-\\{.*\\}\\-(.*)\\-.*",
                channel_id
            )

            if ret_re is None:
                continue

            event_file_id = ret_re.group(1)

            tw_file_ids.add(event_file_id)

            event_type = "tw"

        else:
            continue

        if event_ts > max_event_ts:
            max_event_ts = event_ts

        dict_event_counts[event_type] += 1

        dict_new_events.setdefault(
            event_file_id,
            []
        ).append(event)

    golog.log("DBG", "end loop list_rpc_events")

    # ------------------------------------------------------------
    # Update latest timestamp
    # ------------------------------------------------------------

    if store_events and max_event_ts != 0 and eventLatest_ts is not None:
        query = (
            "UPDATE guild_bot_infos "
            "SET eventLatest_ts=" + str(max_event_ts) + " "
            "WHERE guild_id='" + guild_id + "'"
        )

        golog.log(
            "INFO",
            query,
            identifier=guild_id
        )

        await connect_mysql.simple_execute_async(query)

    golog.log(
        "INFO",
        "New events: " + str(dict_event_counts),
        identifier=guild_id
    )

    # ------------------------------------------------------------
    # Prepare dict_events
    # ------------------------------------------------------------

    golog.log("DBG", "start loop dict_new_events")

    dict_events = {}

    # ------------------------------------------------------------
    # Helper functions for file I/O
    #
    # They run in a worker thread so that JSON/file operations do
    # not block the asyncio event loop.
    # ------------------------------------------------------------

    def read_events_file(filename):
        if not os.path.exists(filename):
            return {}

        try:
            with open(filename, "r") as f:
                return json_load(f)

        except Exception:
            return None

    def write_events_file(filename, events):
        with open(filename, "w") as f:
            f.write(
                json_dumps(
                    events,
                    indent=4
                )
            )

    # ------------------------------------------------------------
    # Prepare returned events / read-write event files
    # ------------------------------------------------------------

    if not store_events:
        # API calls are read-only: return only events fetched in this
        # request, using the same event_file_id -> event_id mapping as
        # the bot workflow, without touching the local event files.
        for event_type, file_ids in [
            ("CHAT", chat_file_ids),
            ("TB", tb_file_ids),
            ("TW", tw_file_ids)
        ]:

            if event_type not in event_types:
                continue

            for event_file_id in file_ids:
                dict_events[event_file_id] = {
                    event["id"]: event
                    for event in dict_new_events.get(event_file_id, [])
                }

    else:
        for event_type, file_ids in [
            ("CHAT", chat_file_ids),
            ("TB", tb_file_ids),
            ("TW", tw_file_ids)
        ]:

            if event_type not in event_types:
                continue

            for event_file_id in file_ids:

                fevents = (
                    "EVENTS/"
                    + guild_id
                    + "_"
                    + event_file_id
                    + "_events.json"
                )

                await acquire_sem(fevents)

                try:
                    # ------------------------------------------------
                    # Read previous events without blocking the
                    # asyncio event loop.
                    # ------------------------------------------------

                    file_events = await asyncio.to_thread(
                        read_events_file,
                        fevents
                    )

                    if file_events is None:
                        golog.log(
                            "WAR",
                            "error while reading "
                            + fevents
                            + " ... ignoring",
                            identifier=guild_id
                        )

                        file_events = {}

                    # ------------------------------------------------
                    # Add new events
                    # ------------------------------------------------

                    if event_file_id in dict_new_events:

                        for event in dict_new_events[event_file_id]:
                            event_id = event["id"]
                            file_events[event_id] = event

                        # --------------------------------------------
                        # Write without blocking the event loop.
                        # --------------------------------------------

                        await asyncio.to_thread(
                            write_events_file,
                            fevents,
                            file_events
                        )

                    # ------------------------------------------------
                    # Add all events to returned dictionary
                    # ------------------------------------------------

                    dict_events[event_file_id] = file_events

                finally:
                    await release_sem(fevents)


    golog.log("DBG", "end loop dict_new_events")

    # Keep raw typed territory events alongside the legacy event-file result.
    # Historical events loaded from JSON files remain available through
    # dict_events; only newly fetched events are represented here as protobuf.
    dict_event_protos = {}
    if return_event_proto:
        tb_response_proto = resp_events_proto_by_type.get("TB")
        if tb_response_proto is not None:
            for event_proto in tb_response_proto.event:
                ret_re = re.search(
                    ".*\\-\\{.*\\}\\-(.*)\\-.*",
                    event_proto.channelId
                )
                if ret_re is None:
                    continue
                event_file_id = ret_re.group(1)
                dict_event_protos.setdefault(event_file_id, {})[
                    event_proto.id
                ] = event_proto

        golog.log(
            "INFO",
            "TB_EVENTS_PROTO count=%s groups=%s"
            % (
                sum(len(events) for events in dict_event_protos.values()),
                len(dict_event_protos)
            )
        )
        return 0, "", dict_events, dict_event_protos

    return 0, "", dict_events

async def get_extguild_data_from_ac(
        txt_allyCode, use_cache_data, category="FULL", output_format="json"):
    ec, et, dict_player = await get_extplayer_data(txt_allyCode)
    if ec != 0:
        return 1, et, None

    if not "guildId" in dict_player:
        return 1, "ERR: ce joueur n'a pas de guilde", None

    guild_id = dict_player["guildId"]
    if guild_id == None or guild_id == "":
        return 1, "ERR: ce joueur n'a pas de guilde", None

    ec, et, dict_guild = await get_extguild_data_from_id(
        guild_id, use_cache_data, category=category,
        output_format=output_format
    )

    return ec, et, dict_guild

async def get_extguild_data_from_id(
        guild_id, use_cache_data, category="FULL", output_format="json",
        return_proto=False):
    url = "http://localhost:8000/extguild"
    params = {
        "guild_id": guild_id,
        "category": category,
        "output_format": output_format,
    }
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "getextguild status="+str(resp.status))
                if resp.status==200:
                    guild_proto = None
                    if output_format == "protobuf" and resp.headers.get(
                            "Content-Type", "").split(";")[0].strip() == "application/x-protobuf":
                        guild_response = Rpc.GetGuildResponse()
                        guild_response.ParseFromString(await resp.read())
                        if not guild_response.HasField("guild"):
                            return 1, "Aucune info de guilde disponible", None
                        guild_proto = guild_response.guild
                        guild_json = None
                    else:
                        guild_json = await resp.json()
                else:
                    return 1, "Cannot player data from RPC", None

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    if guild_proto is not None:
        dict_guild = MessageToDict(
            guild_proto,
            preserving_proto_field_name=True
        )
    else:
        if "err_code" in guild_json:
            return 1, guild_json["err_txt"], None
        dict_guild = guild_json["guild"]

    # Keep the existing database update and dictionary return contract. TW
    # callers that need typed access can additionally request the parsed proto.
    await update_mysql.update_extguild(dict_guild)

    if return_proto:
        return 0, "", dict_guild, guild_proto
    return 0, "", dict_guild

async def get_extplayer_data(ac_or_id, category="FULL", output_format="json"):
    timing_start = time.perf_counter()
    url = "http://localhost:8000/extplayer"
    params = {
        "player_id": ac_or_id,
        "category": category,
        "output_format": output_format,
    }
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "extplayer status="+str(resp.status))
                if resp.status == 200:
                    response_body = await resp.read()
                    content_type = resp.headers.get("Content-Type", "").lower()
                    if (
                        output_format == "protobuf"
                        and "application/x-protobuf" in content_type
                    ):
                        # PlayerProfileResponse is the reduced, wire-compatible
                        # player schema maintained in Rpc.proto. Both FULL and
                        # PROFILE category responses use this same wire layout.
                        player_proto = Rpc.PlayerProfileResponse()
                        player_proto.ParseFromString(response_body)
                        # Keep protobuf callers typed; legacy callers retain dicts.
                        dict_player = player_proto
                    else:
                        dict_player = json_loads(response_body)
                else:
                    return 1, "Cannot player data from RPC", None

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    golog.log(
        "INFO",
        "stage=extplayer_client_complete seconds=%.3f category=%s format=%s"
        % (time.perf_counter() - timing_start, category, output_format)
    )
    if output_format != "protobuf" and "err_code" in dict_player:
        return 1, dict_player["err_txt"], None

    return 0, "", dict_player

async def get_player_initialdata(ac, use_cache_data=False, category="FULL", output_format="json"):
    """Fetch player initial data.

    JSON remains the default for existing callers. Protobuf callers receive an
    Rpc.InitialDataResponse message and can keep the inventory typed end-to-end.
    """
    golog.log("INFO", "START ac="+ac)

    url = "http://localhost:8000/initialdata"
    params = {
        "allyCode": ac,
        "use_cache_data": use_cache_data,
        "category": category,
        "output_format": output_format,
    }
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "initialdata status="+str(resp.status))
                if resp.status == 200:
                    response_body = await resp.read()
                    content_type = resp.headers.get("Content-Type", "").lower()
                    if output_format == "protobuf":
                        if "application/x-protobuf" not in content_type:
                            golog.log(
                                "ERR",
                                "initialdata requested protobuf but RPC returned content-type=%s"
                                % content_type
                            )
                            return 1, "RPC initialdata protobuf response expected, received %s" % content_type, None
                        initialdata_player = Rpc.InitialDataResponse()
                        initialdata_player.ParseFromString(response_body)
                    else:
                        response_json = json_loads(response_body)
                        if use_cache_data:
                            initialdata_player = response_json["data"]
                        else:
                            initialdata_player = response_json
                else:
                    return 1, "Cannot get initialdata from RPC", None

    except asyncio.exceptions.TimeoutError:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    golog.log("RETURN", "START ac="+ac)

    if output_format != "protobuf" and "err_code" in initialdata_player:
        return initialdata_player["err_code"], initialdata_player["err_txt"], None

    return 0, "", initialdata_player

async def get_player_data(txt_allyCode, use_cache_data, output_format="json"):
    timing_start = time.perf_counter()
    #get playerId
    query = "SELECT playerId FROM players WHERE allyCode="+txt_allyCode
    golog.log("DBG", query)
    golog.log("INFO", "stage=player_db_lookup_start")
    db_data = await connect_mysql.get_value_async(query)
    golog.log("INFO", "stage=player_db_lookup_complete seconds=%.3f found=%s" % (time.perf_counter() - timing_start, db_data is not None))
    if db_data == None:
        return 1, "Le joueur "+txt_allyCode+" est inconnu du bot", None
        return 0

    player_id = db_data


    # prepare actual server request
    url = "http://localhost:8000/player"
    params = {
        "allyCode": txt_allyCode,
        "player_id": player_id,
        "use_cache_data": use_cache_data,
        "output_format": output_format,
    }
    req_data = json_dumps(params)
    try:
        rpc_start = time.perf_counter()
        golog.log("INFO", "stage=player_rpc_request_start url=%s" % url)
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("INFO", "stage=player_rpc_response_headers seconds=%.3f status=%s" % (time.perf_counter() - rpc_start, resp.status))
                golog.log("DBG", "player status="+str(resp.status))
                if resp.status==200:
                    response_body = await resp.read()
                    content_type = resp.headers.get("Content-Type", "").lower()
                    if output_format == "protobuf":
                        if "application/x-protobuf" not in content_type:
                            return 1, "RPC player protobuf response expected, received %s" % content_type, None
                        player_proto = Rpc.PlayerProfileResponse()
                        player_proto.ParseFromString(response_body)
                        dict_player = player_proto
                    else:
                        response_json = json_loads(response_body)
                        if use_cache_data:
                            cache_ts = response_json["timestamp"]
                            dict_player = response_json["data"]
                        else:
                            dict_player = response_json
                    golog.log("INFO", "stage=player_rpc_body_complete seconds=%.3f total_seconds=%.3f format=%s" % (time.perf_counter() - rpc_start, time.perf_counter() - timing_start, output_format))
                else:
                    return 1, "Cannot get player data from RPC", None

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    if output_format != "protobuf" and "err_code" in dict_player:
        return dict_player["err_code"], dict_player["err_txt"], None

    return 0, "", dict_player

async def join_tw(guild_id):
    dict_bot_accounts = await get_dict_bot_accounts()
    if not guild_id in dict_bot_accounts:
        return 1, "Ce serveur discord n'a pas de warbot", None

    err_code, err_txt, dict_guild = await get_guild_data_from_id(
        guild_id, -1, category="TW_COMMAND", output_format="protobuf"
    )
    if err_code != 0:
        golog.log("ERR", err_txt)
        return 1, "Erreur en se connectant au bot"

    if "territoryWarStatus" in dict_guild:
        if "playerStatus" in dict_guild["territoryWarStatus"][0]:
            return 0, "Le bot a déjà rejoint la GT"
    else:
        return 0, "Aucune GT en cours"

    bot_allyCode = dict_bot_accounts[guild_id]["allyCode"]
    golog.log("DBG", "bot account for "+guild_id+" is "+bot_allyCode)

    # RPC REQUEST for joinTW
    url = "http://localhost:8000/joinTW"
    params = {"allyCode": bot_allyCode}
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "POST joinTW status="+str(resp.status))
                if resp.status==200:
                    #normale case
                    rpc_response = await(resp.json())
                elif resp.status==202:
                    return 0, "Aucune GT en cours"
                else:
                    return 1, "Erreur en rejoignant la GT - code="+str(resp.status)

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"

    if rpc_response!=None and "err_code" in rpc_response:
        err_txt = rpc_response["err_txt"]
        return 1, "Erreur en rejoignant la GT - "+err_txt

    return 0, "Le bot a rejoint la GT"

##################################################
# OUT: platoons_actual_strategy = {"GLS1-mid-2": {"filled": 14, strategy_full: True}...}
##################################################
async def get_platoon_actual_strategy(guild_id, force_update, allyCode=None):
    err_code, err_txt, dict_guild = await get_guild_data_from_id(
        guild_id, force_update, allyCode=allyCode, category="TB_COMMAND"
    )

    if err_code != 0:
        golog.log("ERR", err_txt)
        return err_code, err_txt, None

    err_code, err_txt, ret_data = await get_platoon_actual_strategy_from_dict(dict_guild)
    return err_code, err_txt, ret_data

async def get_platoon_actual_strategy_from_dict(dict_guild):
    dict_tb = godata.get("tb_definition.json")

    guildId = dict_guild["profile"]["id"]
    guildName = dict_guild["profile"]["name"]

    if not "territoryBattleStatus" in dict_guild:
        golog.log("WAR", "["+guildName+"] no TB in progress")
        return 2, "["+guildName+"] no TB in progress", {}

    open_zone_count = 0
    for battleStatus in dict_guild["territoryBattleStatus"]:
        if battleStatus["selected"]:
            tb_defId = battleStatus["definitionId"]
            if not tb_defId in dict_tb:
                golog.log("WAR", "["+guildName+"] TB inconnue du bot")
                return 1, "["+guildName+"] TB inconnue du bot", {}

            tb_name = dict_tb[tb_defId]["shortname"]
            tb_id = battleStatus["instanceId"]
            active_round = battleStatus["currentRound"]

            if active_round == 0:
                return 2, "TB in preparation phase", {}

    query = "SELECT zone_name, " \
          + "recon1_filled, recon2_filled, recon3_filled, " \
          + "recon4_filled, recon5_filled, recon6_filled, " \
          + "recon1_full, recon2_full, recon3_full, " \
          + "recon4_full, recon5_full, recon6_full " \
          + "FROM tb_zones " \
          + "JOIN tb_history ON tb_history.id=tb_zones.tb_id " \
          + "JOIN tb_strategy ON tb_strategy.tb_id=tb_zones.tb_id AND  tb_strategy.zone_id=tb_zones.zone_id AND  tb_strategy.round=tb_zones.round " \
          + "WHERE tb_history.tb_id='"+str(tb_id)+"' " \
          + "AND guild_id='"+guildId+"' " \
          + "AND tb_zones.round="+str(active_round)
    golog.log("INFO", query)
    db_data = await connect_mysql.get_table_async(query)

    if db_data is None or len(db_data)==0:
        return 1, "["+guildName+"] aucune donnée de peloton", {}

    platoon_actual_strategy = {}
    for line in db_data:
        platoon_actual_strategy[line[0]+"-1"] = {"filled": line[1],
                                                 "strategy": bool(line[7])}
        platoon_actual_strategy[line[0]+"-2"] = {"filled": line[2],
                                                 "strategy": bool(line[8])}
        platoon_actual_strategy[line[0]+"-3"] = {"filled": line[3],
                                                 "strategy": bool(line[9])}
        platoon_actual_strategy[line[0]+"-4"] = {"filled": line[4],
                                                 "strategy": bool(line[10])}
        platoon_actual_strategy[line[0]+"-5"] = {"filled": line[5],
                                                 "strategy": bool(line[11])}
        platoon_actual_strategy[line[0]+"-6"] = {"filled": line[6],
                                                 "strategy": bool(line[12])}

    return 0, "", platoon_actual_strategy


##################################################
# OUT: dict_platoons = {} #key="GLS1-mid-2", value={key=perso, value=[player, player...]}
##################################################
async def get_actual_tb_platoons(guild_id, force_update, allyCode=None):
    err_code, err_txt, dict_guild = await get_guild_data_from_id(
        guild_id, force_update, allyCode=allyCode, category="TB_COMMAND"
    )

    if err_code != 0:
        golog.log("ERR", err_txt)
        return '', None, None

    err_code, err_txt, ret_data = await get_actual_tb_platoons_from_dict(dict_guild)
    return err_code, err_txt, ret_data

##################################################
# OUT: dict_platoons = {} #key="GLS1-mid-2", value={key=perso, value=[player, player...]}
##################################################
async def get_actual_tb_platoons_from_dict(dict_guild):
    dict_tb = godata.get("tb_definition.json")

    active_round = "" # "GLS4"
    dict_platoons = {} #key="GLS1-mid-2", value={key=perso, value=[player, player...]}
    list_open_territories = [] # [{"phase":4, "cmdMsg": "3 étoiles", "cmdState":"FOCUSED"}, ...]

    guild_id = dict_guild["profile"]["id"]
    guildName = dict_guild["profile"]["name"]

    dict_member_by_id = {}
    for member in dict_guild["member"]:
        dict_member_by_id[member["playerId"]] = member["playerName"]

    dict_unitsList = godata.get("unitsList_dict.json")

    if not "territoryBattleStatus" in dict_guild:
        golog.log("WAR", "["+guildName+"] no TB in progress")
        return 2, "["+guildName+"] no TB in progress", {}

    open_zone_count = 0
    for battleStatus in dict_guild["territoryBattleStatus"]:
        if battleStatus["selected"]:
            tb_defId = battleStatus["definitionId"]
            if not tb_defId in dict_tb:
                golog.log("WAR", "["+guildName+"] TB inconnue du bot")
                return 1, "["+guildName+"] TB inconnue du bot", {}

            tb_name = dict_tb[tb_defId]["shortname"]
            tb_id = battleStatus["instanceId"]
            active_round = tb_name + str(battleStatus["currentRound"])

            if active_round == 0:
                return 2, "TB in preparation phase", {}

            # Recon zones are needed for platoon assignments and open-zone
            # monitoring. Keep the JSON snapshot as the source here because
            # this helper still consumes the legacy dictionary representation.
            tb_recon_zones = battleStatus.get("reconZoneStatus", [])

            #Get strategy from DB
            query = "SELECT s.zone_id, s.zone_full " + \
                    ", s.recon1_full " + \
                    ", s.recon2_full " + \
                    ", s.recon3_full " + \
                    ", s.recon4_full " + \
                    ", s.recon5_full " + \
                    ", s.recon6_full " + \
                    "FROM tb_strategy AS s " + \
                    "JOIN tb_history AS h ON h.id = s.tb_id " + \
                    "WHERE h.guild_id='"+guild_id+"' " + \
                    "AND h.tb_id='"+tb_id+"' "
            golog.log("INFO", query)
            db_data = await connect_mysql.get_table_async(query)
            dict_strategy = {}
            if not db_data is None and len(db_data)>0:
                for line in db_data:
                    dict_strategy[line[0]] = {"zone": line[1],
                                              "platoons": [
                                                  line[2],
                                                  line[3],
                                                  line[4],
                                                  line[5],
                                                  line[6],
                                                  line[7],
                                                  ]
                                             }

            for zone in tb_recon_zones:
                recon_name = zone["zoneStatus"]["zoneId"]
                zone_name = "_".join(recon_name.split("_")[:-1])

                if zone["zoneStatus"]["zoneState"] == "ZONEOPEN":
                    ret_re = re.search(".*phase0(\d)_conflict0(\d)", zone_name)
                    zone_phase = int(ret_re.group(1))
                    list_open_territories.append( {"phase": zone_phase,
                                                   "zone_name": dict_tb[zone_name]["name"]})
                    if "commandMessage" in zone["zoneStatus"]:
                        list_open_territories[-1]["cmdMsg"] = zone["zoneStatus"]["commandMessage"]
                    if "commandState" in zone["zoneStatus"]:
                        list_open_territories[-1]["cmdState"] = zone["zoneStatus"]["commandState"]

                    if recon_name in dict_strategy:
                        pass

                    open_zone_count += 1

                if not "platoon" in zone:
                    continue

                for platoon in zone["platoon"]:
                    platoon_num = int(platoon["id"][-1])
                    if tb_name == "ROTE":
                        platoon_num_corrected = 7 - platoon_num
                    else:
                        platoon_num_corrected = platoon_num

                    platoon_num_txt = str(platoon_num_corrected)
                    platoon_name = dict_tb[zone_name]["name"] + "-" + platoon_num_txt
                    dict_platoons[platoon_name] = {}

                    for squad in platoon["squad"]:
                        for unit in squad["unit"]:
                            unit_id = unit["unitIdentifier"]
                            unit_defId = unit_id.split(":")[0]
                            unit_name = dict_unitsList[unit_defId]["name"]

                            if not unit_name in dict_platoons[platoon_name]:
                                dict_platoons[platoon_name][unit_name] = []

                            player_id = unit["memberId"]
                            if player_id != '':
                                if player_id in dict_member_by_id:
                                    player_name = dict_member_by_id[player_id]
                                else:
                                    # player with platoons but not in the guild: has left
                                    player_name = "Joueur Inconnu"
                                dict_platoons[platoon_name][unit_name].append(player_name)
                            else:
                                dict_platoons[platoon_name][unit_name].append('')

    if open_zone_count == 0:
        return 3, "No open territory", {}

    return 0, "", {"tb_id": tb_id,
                   "round": active_round,
                   "platoons": dict_platoons,
                   "open_territories": list_open_territories}

##################################################
async def get_logs_from_database(guild_id, text_filter=""):
    """
    Load historical TW and TB log events from their normalized SQL tables.

    The event collector stores TW/TB activity in these tables, so historical
    log display does not depend on the currently active game status or RPC
    channel availability. Only the latest 100 rows per event family are
    needed because go.logs displays at most 100 combined entries.
    """
    dict_units = godata.get("unitsList_dict.json")
    dict_tw = godata.dict_tw
    dict_tb = godata.get("tb_definition.json")

    # Apply the text predicate in SQL, before ORDER BY/LIMIT. Include the
    # stored identifiers and player names used by the TW/TB formatter.
    tw_params = [guild_id]
    tb_params = [guild_id]
    tw_filter_sql = ""
    tb_filter_sql = ""
    if text_filter:
        pattern = "%" + text_filter.lower() + "%"
        tw_static_types = {
            "defense@": ("DEPLOY",),
            "a posé une team": ("DEPLOY",),
            "defaite@": ("SQUADAVAILABLE",),
            "a perdu contre": ("SQUADAVAILABLE",),
            "victoire@": ("SQUADDEFEATED",),
            "a gagné contre": ("SQUADDEFEATED",),
            "debut@": ("SQUADLOCKED",),
            "commence un combat": ("SQUADLOCKED",),
            "score en": ("SCORE",),
        }
        tb_static_types = {
            "combat:": ("CONFLICT_CONTRIBUTION",),
            "special:": ("COVERT_COMPLETE",),
            "victoire en": ("COVERT_COMPLETE",),
            "deploiement:": ("CONFLICT_DEPLOY",),
            "déploie": ("CONFLICT_DEPLOY",),
            "pelotons:": ("RECON_CONTRIBUTION",),
            "termine un peloton": ("RECON_CONTRIBUTION",),
        }
        tw_types = sorted({event_type for label, types in tw_static_types.items()
                           if label in text_filter.lower() for event_type in types})
        tb_types = sorted({event_type for label, types in tb_static_types.items()
                           if label in text_filter.lower() for event_type in types})
        tw_type_sql = ""
        tb_type_sql = ""
        if tw_types:
            tw_type_sql = " OR e.event_type IN (" + ",".join(["%s"] * len(tw_types)) + ")"
            tw_params.extend(tw_types)
        if tb_types:
            tb_type_sql = " OR e.event_type IN (" + ",".join(["%s"] * len(tb_types)) + ")"
            tb_params.extend(tb_types)

        # The rendered output uses display names rather than stored IDs for
        # zones and TW squad leaders. Include matching IDs in the SQL source
        # predicate so searching by a displayed name still retrieves 100 rows.
        matching_tw_zones = [
            zone_id for zone_id, zone_name in dict_tw.items()
            if text_filter.lower() in str(zone_name).lower()
        ]
        matching_tb_zones = [
            zone_id for zone_id, zone_data in dict_tb.items()
            if text_filter.lower() in str(zone_data.get("name", "")).lower()
        ]
        matching_leaders = [
            unit_id for unit_id, unit_data in dict_units.items()
            if text_filter.lower() in str(unit_data.get("name", "")).lower()
        ]
        if matching_tw_zones:
            tw_filter_sql_extra = " OR e.zone_id IN (" + ",".join(["%s"] * len(matching_tw_zones)) + ")"
            tw_params.extend(matching_tw_zones)
        else:
            tw_filter_sql_extra = ""
        if matching_leaders:
            tw_filter_sql_extra += " OR e.squad_leader IN (" + ",".join(["%s"] * len(matching_leaders)) + ")"
            tw_params.extend(matching_leaders)
        if matching_tb_zones:
            tb_filter_sql_extra = " OR e.zone_id IN (" + ",".join(["%s"] * len(matching_tb_zones)) + ")"
            tb_params.extend(matching_tb_zones)
        else:
            tb_filter_sql_extra = ""
        tw_filter_sql = """
          AND (
            LOWER(CONCAT_WS(' ',
                e.event_type, e.zone_id, e.author_id, author.name,
                e.squad_player_id, opponent.name, e.squad_leader,
                e.squad_size, e.squad_dead, e.squad_tm,
                e.scoreDelta, e.scoreTotal
            )) LIKE %s
        """ + tw_type_sql + tw_filter_sql_extra + ")"
        tb_filter_sql = """
          AND (
            LOWER(CONCAT_WS(' ',
                e.event_type, e.zone_id, e.author_id, p.name,
                e.param0, e.param2, e.param3
            )) LIKE %s
        """ + tb_type_sql + tb_filter_sql_extra + ")"
        tw_params.insert(1, pattern)
        tb_params.insert(1, pattern)

    tw_query = """
        SELECT e.id, UNIX_TIMESTAMP(e.timestamp) * 1000,
               e.event_type, e.zone_id, e.author_id,
               COALESCE(author.name, e.author_id), author.guildId,
               e.squad_id, e.squad_player_id,
               COALESCE(opponent.name, e.squad_player_id),
               e.squad_leader, e.squad_size, e.squad_dead,
               e.squad_tm, e.scoreDelta, e.scoreTotal
        FROM tw_events AS e
        INNER JOIN tw_history AS h ON h.id=e.tw_id
        LEFT JOIN players AS author ON author.playerId=e.author_id
        LEFT JOIN players AS opponent ON opponent.playerId=e.squad_player_id
        WHERE h.guild_id=%s
    """ + tw_filter_sql + """
        ORDER BY e.timestamp DESC, e.id DESC
        LIMIT 100
    """
    tb_query = """
        SELECT UNIX_TIMESTAMP(e.timestamp) * 1000,
               e.event_type, e.zone_id, e.author_id,
               COALESCE(p.name, e.author_id),
               e.param0, e.param2, e.param3
        FROM tb_events AS e
        INNER JOIN tb_history AS h ON h.id=e.tb_id
        LEFT JOIN players AS p ON p.playerId=e.author_id
        WHERE h.guild_id=%s
    """ + tb_filter_sql + """
        ORDER BY e.timestamp DESC, e.id DESC
        LIMIT 100
    """

    tw_rows, tb_rows = await asyncio.gather(
        connect_mysql.get_table_async(tw_query, tuple(tw_params)),
        connect_mysql.get_table_async(tb_query, tuple(tb_params))
    )

    # Build the shared TW squad-label index from persisted SQUADLOCKED events.
    # The caller merges these labels with live RPC labels before rendering either source.
    dict_squad_labels = {}
    for row in tw_rows or []:
        # Only our guild's authors attack the away zone; do not let labels
        # from opponent-authored events overwrite the matching attack labels.
        if row[2] == "SQUADLOCKED" and row[6] == guild_id and row[7] and row[10]:
            leader_name = dict_units.get(str(row[10]).split(":")[0], {}).get("name", row[10])
            dict_squad_labels[row[7]] = str(leader_name) + "@" + str(row[9] or "UNKNOWN_PLAYER")

    list_tw_logs = []
    for row in tw_rows or []:
        (event_id, event_ts, event_type, zone_id, author_id, author, author_guild_id,
         squad_id, squad_player_id, opponent, leader_id, squad_size,
         squad_dead, squad_tm, score_delta, score_total) = row
        # twz.php maps the event author's guild to the opposite zone side:
        # our-guild authors act in the away zone; opponent authors act in home.
        if not author_guild_id:
            continue
        if event_type == "DEPLOY":
            if author_guild_id == guild_id:
                continue
        elif author_guild_id != guild_id:
            continue
        zone_name = dict_tw.get(zone_id, zone_id)
        leader = dict_units.get(str(leader_id).split(":")[0], {}).get("name", leader_id)
        squad_label = dict_squad_labels.get(squad_id)
        if event_type in ("SQUADAVAILABLE", "SQUADDEFEATED") and not squad_label:
            # Never render an end-of-fight event without its matching start.
            continue
        if event_type in ("SQUADAVAILABLE", "SQUADDEFEATED") and (squad_player_id is None or leader_id is None):
            leader, opponent = squad_label.split("@", 1)
        elif event_type == "SQUADLOCKED":
            opponent = opponent or "UNKNOWN_PLAYER"
        if event_type == "DEPLOY":
            activity_txt = "DEFENSE@" + zone_name + ": " + str(author) + " a posé une team " + str(leader)
        elif event_type == "SQUADAVAILABLE":
            activity_txt = "DEFAITE@" + zone_name + " : " + str(author) + " a perdu contre " + str(leader) + "@" + str(opponent)
            if squad_player_id is None or leader_id is None:
                activity_txt += " (abandon)"
                activity_txt = "❌" + activity_txt
            else:
                activity_txt += " (" + str(squad_dead or 0) + " morts)"
                if squad_dead == 0 and squad_tm:
                    activity_txt = "💥" + activity_txt + " >>> TM !!!"
                else:
                    activity_txt = "❌" + activity_txt
        elif event_type == "SQUADDEFEATED":
            activity_txt = "✅VICTOIRE@" + zone_name + ": " + str(author) + " a gagné contre " + str(leader) + "@" + str(opponent)
        elif event_type == "SQUADLOCKED":
            activity_txt = "👉DEBUT@" + zone_name + "   : " + str(author) + " commence un combat contre " + str(leader) + "@" + str(opponent)
        elif event_type == "SCORE":
            activity_txt = "Score en " + zone_name + " : " + str(score_total) + " (+" + str(score_delta or 0) + ")"
            if int(score_delta or 0) > 100:
                activity_txt += " > zone terminée 👍"
        else:
            continue
        list_tw_logs.append([int(event_ts), activity_txt])

    list_tb_logs = []
    for row in tb_rows or []:
        event_ts, event_type, zone_id, author_id, author, param0, param2, param3 = row
        zone_name = dict_tb.get(zone_id, {}).get("name", zone_id)
        if event_type == "CONFLICT_CONTRIBUTION":
            activity_txt = "COMBAT: " + str(author) + " " + str(param2) + "/" + str(param3) + " en " + zone_name
        elif event_type == "COVERT_COMPLETE":
            activity_txt = "SPECIAL: " + str(author) + " victoire en " + zone_name
        elif event_type == "CONFLICT_DEPLOY":
            activity_txt = "DEPLOIEMENT: " + str(author) + " déploie " + str(param0) + " en " + zone_name
        elif event_type == "RECON_CONTRIBUTION":
            activity_txt = "PELOTONS: " + str(author) + " termine un peloton en " + zone_name + " (" + str(param2) + "/" + str(param3) + " remplis)"
        else:
            continue
        list_tb_logs.append([int(event_ts), activity_txt])

    return list_tw_logs, list_tb_logs, dict_squad_labels


async def get_guildLog_messages(
        guild_id, onlyLatest, force_update, allyCode=None, dict_guild=None,
        dict_events=None, guild_output_format="json", event_output_format="json",
        text_filter=""):

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+str(guild_id) \
            +", "+str(onlyLatest) \
            +", "+str(force_update) \
            +", "+str(allyCode) \
            +", "+str(dict_guild is None) \
            +", "+str(dict_events is None)+")" \
            +" from "+str(calling_func))

    query = "SELECT chatChan_id, twlogChan_id, tblogChan_id, chatLatest_ts "\
            "FROM guild_bot_infos "\
            "WHERE guild_id='"+guild_id+"'"
    golog.log("INFO", query)
    line = await connect_mysql.get_line_async(query)

    if line == None:
        golog.log("WAR", "INFO: no DB data for guild... creating default")
        query = "INSERT INTO guild_bot_infos(guild_id) VALUES('"+guild_id+"')"
        golog.log("INFO", query)
        await connect_mysql.simple_execute_async(query)

        chatChan_id = 0
        twlogChan_id = 0
        tblogChan_id = 0
        chatLatest_ts = 0
    else:
        chatChan_id = line[0]
        twlogChan_id = line[1]
        tblogChan_id = line[2]

        if onlyLatest:
            chatLatest_ts = line[3]
        else:
            chatLatest_ts = 0

    golog.log("INFO", chatLatest_ts, identifier=guild_id)

    if dict_guild==None:
        err_code, err_txt, dict_guild = await get_guild_data_from_id(
            guild_id, force_update, allyCode=allyCode, category="EVENT_SYNC",
            output_format=guild_output_format
        )
        if err_code != 0:
            golog.log("ERR", err_txt)
            return 1, err_txt, None

    golog.log("INFO", "twlogChan_id="+str(twlogChan_id))
    # Get latest events only if the discord channel is defined
    if onlyLatest:
        eventTypes = []
        if chatChan_id != 0:
            eventTypes.append("CHAT")
        if twlogChan_id != 0:
            eventTypes.append("TW")
        if tblogChan_id != 0:
            eventTypes.append("TB")
    else:
        eventTypes = ["CHAT", "TW", "TB"]

    golog.log("INFO", "onlyLatest="+str(onlyLatest))
    golog.log(
        "INFO",
        "GO_LOGS_EVENT_TYPES requested=%s channels={CHAT:%s,TW:%s,TB:%s}"
        % (eventTypes, chatChan_id, twlogChan_id, tblogChan_id),
        identifier=guild_id
    )
    # Get data from RPC
    if dict_events==None:
        err_code, err_txt, dict_events = await get_event_data(
            dict_guild, eventTypes, force_update, allyCode=allyCode,
            output_format=event_output_format
        )
        if err_code != 0:
            golog.log("ERR", err_txt)
            return 1, err_txt, None

    if not onlyLatest:
        # CHAT history is stored in daily files whose suffix is the UTC
        # day-start timestamp in milliseconds. Read newest days first and stop
        # as soon as 100 historical events have been collected.
        def read_chat_history_files():
            selected = []
            events_dir = "EVENTS"
            if not os.path.isdir(events_dir):
                return {}
            # Activity text is rendered from FRE_FR templates, which are not
            # present in the raw event payload. Resolve matching template keys
            # so those historical events are not skipped before formatting.
            matching_activity_keys = set()
            if text_filter:
                translations = godata.get("FRE_FR.json")
                for activity_key, template in translations.items():
                    if text_filter.lower() in str(template).lower():
                        matching_activity_keys.add(activity_key)

            prefix = guild_id + "_GUILD_CHAT:"
            suffix = "_events.json"
            filenames = []
            for filename in os.listdir(events_dir):
                if not filename.startswith(prefix) or not filename.endswith(suffix):
                    continue
                day_token = filename[len(prefix):-len(suffix)]
                try:
                    day_ts = int(day_token)
                except (TypeError, ValueError):
                    continue
                filenames.append((day_ts, filename))

            for _, filename in sorted(filenames, reverse=True):
                try:
                    with open(os.path.join(events_dir, filename), "r") as event_file:
                        file_events = json_load(event_file)
                    if not isinstance(file_events, dict):
                        continue
                    for event_id, event in file_events.items():
                        if not isinstance(event, dict):
                            continue
                        if text_filter:
                            raw_event = json_dumps(event, ensure_ascii=False).lower()
                            matches_raw = text_filter.lower() in raw_event
                            matches_template = any(
                                ('"key": "' + activity_key.lower() + '"') in raw_event
                                for activity_key in matching_activity_keys
                            )
                            if not (matches_raw or matches_template):
                                continue
                        selected.append((int(event.get("timestamp", 0)), event_id, event))
                    selected.sort(key=lambda item: item[0], reverse=True)
                    if len(selected) > 100:
                        selected = selected[:100]
                    if len(selected) >= 100:
                        break
                except Exception as error:
                    golog.log(
                        "WAR",
                        "GO_LOGS_CHAT_FILE_ERROR file=%s error=%s" % (filename, error),
                        identifier=guild_id
                    )

            return {event_id: event for _, event_id, event in selected}

        chat_history = await asyncio.to_thread(read_chat_history_files)
        for event_group_id, events in dict_events.items():
            if event_group_id.startswith("GUILD_CHAT"):
                chat_history.update(events)
        for event_group_id in list(dict_events):
            if event_group_id.startswith("GUILD_CHAT"):
                del dict_events[event_group_id]

        # RPC CHAT events are live candidates too. Keep only the newest 100
        # across the file history and the current RPC response.
        chat_history = dict(
            sorted(
                chat_history.items(),
                key=lambda item: int(item[1].get("timestamp", 0)),
                reverse=True
            )[:100]
        )
        if chat_history:
            dict_events["GUILD_CHAT:HISTORY"] = chat_history

        event_group_count = len(dict_events)
        event_count = sum(len(events) for events in dict_events.values())
        golog.log(
            "INFO",
            "GO_LOGS_EVENT_STORE groups=%s events=%s chatLatest_ts=%s"
            % (event_group_count, event_count, chatLatest_ts),
            identifier=guild_id
        )
        # Read persisted TW/TB rows first so the same squad-label index can be
        # shared with live events before either source renders fight-end entries.
        db_tw_logs, db_tb_logs, db_squad_labels = await get_logs_from_database(guild_id, text_filter)
        list_chat_events, list_tw_logs, list_tb_logs = await get_logs_from_events(
            dict_events, guild_id, chatLatest_ts, external_squad_labels=db_squad_labels
        )
        list_tw_logs.extend(db_tw_logs)
        list_tb_logs.extend(db_tb_logs)

        # Live RPC events may already have been persisted to SQL. Deduplicate the
        # combined live + historical results before the command applies its 100 cap.
        list_tw_logs = list({(item[0], item[1]): item for item in list_tw_logs}.values())
        list_tb_logs = list({(item[0], item[1]): item for item in list_tb_logs}.values())
        list_chat_events = list({(item[0], item[1]): item for item in list_chat_events}.values())

        # Final exact-text check against the rendered log line. Source-side
        # predicates above ensure each source can retrieve its newest 100
        # candidates matching the searchable stored fields.
        if text_filter:
            needle = text_filter.lower()
            list_chat_events = [item for item in list_chat_events if needle in item[1].lower()]
            list_tw_logs = [item for item in list_tw_logs if needle in item[1].lower()]
            list_tb_logs = [item for item in list_tb_logs if needle in item[1].lower()]
    else:
        # Preserve the incremental Discord-log workflow used by background
        # TW/TB notifications. Historical file/SQL loading is for go.logs.
        list_chat_events, list_tw_logs, list_tb_logs = await get_logs_from_events(
            dict_events, guild_id, chatLatest_ts
        )

    golog.log("INFO", len(list_chat_events), identifier=guild_id)
    golog.log("INFO", len(list_tw_logs), identifier=guild_id)
    golog.log("INFO", len(list_tb_logs), identifier=guild_id)
    list_all_logs = list_chat_events + list_tw_logs + list_tb_logs
    if len(list_all_logs) > 0:
        # Apply the global limit after combining live RPC, CHAT files and SQL.
        # Deduplicate across sources, select the newest 100, then restore
        # chronological order for display.
        list_all_logs = list({
            (int(item[0]), item[1]): item for item in list_all_logs
        }.values())
        list_all_logs = sorted(
            list_all_logs,
            key=lambda item: int(item[0]),
            reverse=True
        )[:100]
        list_all_logs.sort(key=lambda item: int(item[0]))

        # Keep each category aligned with the same global 100-event selection.
        selected_keys = {(int(item[0]), item[1]) for item in list_all_logs}
        list_chat_events = [
            item for item in list_chat_events
            if (int(item[0]), item[1]) in selected_keys
        ]
        list_tw_logs = [
            item for item in list_tw_logs
            if (int(item[0]), item[1]) in selected_keys
        ]
        list_tb_logs = [
            item for item in list_tb_logs
            if (int(item[0]), item[1]) in selected_keys
        ]

        max_ts = list_all_logs[-1][0]

        #chatLatest_ts is the date of the latest log, including CHAT, TB, TW
        query = "UPDATE guild_bot_infos SET chatLatest_ts="+str(max_ts)+" WHERE guild_id='"+guild_id+"'"
        golog.log("INFO", query)
        rowcount=await connect_mysql.simple_execute_async(query)
        golog.log("INFO", "rowcount="+str(rowcount))

    return 0, "", {"CHAT": [chatChan_id, list_chat_events],
                   "TW":   [twlogChan_id, list_tw_logs],
                   "TB":   [tblogChan_id, list_tb_logs],
                   "rpc":  {"guild": dict_guild, "events": dict_events}}

async def get_logs_from_events(dict_events, guild_id, chatLatest_ts, phases=[], external_squad_labels=None):
    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+str(guild_id) \
            +", "+str(chatLatest_ts)+")" \
            +" from "+str(calling_func))

    FRE_FR = godata.get('FRE_FR.json')
    dict_unitsList = godata.get("unitsList_dict.json")
    dict_tw = godata.dict_tw
    dict_tb = godata.get("tb_definition.json")

    list_chat_events = []
    list_tw_logs = []
    list_tb_logs = []
    dict_squads = {}
    # Build a label index before rendering logs. RPC event groups are not
    # guaranteed to be chronological, and a SQUADAVAILABLE event may omit the
    # squad payload while its matching SQUADLOCKED/SQUADDEFEATED event has it.
    dict_squad_labels = dict(external_squad_labels or {})
    dict_squad_label_sources = {}

    # Resolve live TW event authors to guilds. This mirrors twz.php, which
    # classifies SQUAD events using players_author.guildId rather than zoneData.guildId.
    tw_author_ids = set()
    for author_group_id, author_events in dict_events.items():
        if not author_group_id.startswith("TERRITORY_WAR_EVENT"):
            continue
        for author_event in author_events.values():
            author_id = author_event.get("authorId")
            if author_id:
                tw_author_ids.add(author_id)
    dict_tw_author_guilds = {}
    if tw_author_ids:
        author_placeholders = ",".join(["%s"] * len(tw_author_ids))
        author_rows = await connect_mysql.get_table_async(
            "SELECT playerId, guildId FROM players WHERE playerId IN (" + author_placeholders + ")",
            tuple(tw_author_ids)
        )
        for author_row in author_rows or []:
            dict_tw_author_guilds[author_row[0]] = author_row[1]
    for label_group_id, label_events in dict_events.items():
        if not label_group_id.startswith("TERRITORY_WAR_EVENT"):
            continue
        for label_event_id, label_event in label_events.items():
            try:
                label_activity = label_event["data"][0]["activity"]
                label_zone_data = label_activity.get("zoneData", {})
                # twz.php classifies the event side from the attacker's guild:
                # our-guild authors correspond to events in the away zone.
                label_author_guild_id = dict_tw_author_guilds.get(label_event.get("authorId"))
                if label_author_guild_id != guild_id:
                    continue
                label_war_squad = label_activity.get("warSquad", {})
                label_squad_id = label_war_squad.get("squadId")
                label_cells = label_war_squad.get("squad", {}).get("cell", [])
                label_status = label_war_squad.get("squadStatus", "UNKNOWN_STATUS")
                if label_squad_id and label_cells:
                    label_unit_id = label_cells[0].get("unitDefId", "").split(":")[0]
                    label_unit = dict_unitsList.get(label_unit_id, {})
                    label_leader = label_unit.get("name") or "UNKNOWN_LEADER"
                    label_player = label_war_squad.get("playerName") or "UNKNOWN_PLAYER"
                    label_value = label_leader + "@" + label_player
                    previous_label = dict_squad_labels.get(label_squad_id)
                    if previous_label and previous_label != label_value:
                        golog.log(
                            "WAR",
                            "TW_LOG_LABEL_CONFLICT squad_id=%s previous=%s current=%s previous_source=%s current_source=%s"
                            % (label_squad_id, previous_label, label_value,
                               dict_squad_label_sources.get(label_squad_id),
                               {"event_id": label_event_id, "status": label_status}),
                            identifier=guild_id
                        )
                    dict_squad_labels[label_squad_id] = label_value
                    dict_squad_label_sources[label_squad_id] = {
                        "event_id": label_event_id, "status": label_status
                    }
            except (KeyError, IndexError, TypeError, AttributeError):
                continue

    event_phase = ""
    phases_work = list(phases)
    for event_group_id in dict_events:
        event_group = dict_events[event_group_id]
        for event_id in event_group:
            event = event_group[event_id]
            event_ts = int(event["timestamp"])

            # Manage optional phases
            if phases != []:
                if event_ts >= phases_work[0][0]:
                    event_phase = phases_work[0][1]
                    phases_work = phases_work[1:]

            # Processing depends on event type
            if event_group_id.startswith("GUILD_CHAT"):
                if "message" in event:
                    author = event["authorName"]
                    message = event["message"]
                    if event_ts > chatLatest_ts:
                        list_chat_events.append([event_ts, "\N{SPEECH BALLOON} "+author+" : "+message])
                else:
                    for data in event["data"]:
                        activity = data["activity"]
                        txt_activity = FRE_FR[activity["key"]].replace("\\n", "\n")

                        #remove formating tags
                        while "[" in txt_activity:
                            pos_open = txt_activity.find("[")
                            pos_close = txt_activity.find("]")
                            txt_activity = txt_activity[:pos_open] + txt_activity[pos_close+1:]

                        #add parameters
                        if "param" in activity:
                            for i_param in range(len(activity["param"])):
                                tag_param="{"+str(i_param)+"}"
                                if tag_param in txt_activity:
                                    pos_open = txt_activity.find(tag_param)
                                    pos_close = pos_open + len(tag_param) - 1
                                    param = activity["param"][i_param]
                                    if "paramValue" in param:
                                        val_param = param["paramValue"][0]
                                    else:
                                        val_param = FRE_FR[param["key"]]
                                    txt_activity = txt_activity[:pos_open] + val_param + txt_activity[pos_close+1:]

                        if "UNIT_PROMOTED" in activity["key"]:
                            txt_activity = "\N{WHITE MEDIUM STAR} "+txt_activity
                        if "UNIT_ACTIVATED" in activity["key"]:
                            txt_activity = "\N{OPEN LOCK} "+txt_activity
                        if activity["key"].endswith("_JOIN") or "_PROMOTE_TO_" in activity["key"]:
                            txt_activity = "\N{SLIGHTLY SMILING FACE} @here "+txt_activity
                        if activity["key"].endswith("_JOIN"):
                            #new player in guild, fetch its info
                            #First update guild infos
                            ec, et, dict_guild = await go.load_guild_from_id(guild_id, False, False, load_rosters=False, force_update=True)
                            if ec==0:
                                #Then look for the latest arrived player
                                # with the right name
                                player_name = activity["param"][0]["paramValue"][0]
                                player_id = None
                                player_join_ts = 0
                                for member in dict_guild["member"]:
                                    if member["playerName"] == player_name:
                                        if int(member["guildJoinTime"]) > player_join_ts:
                                            player_id = member["playerId"]
                                            player_join_ts = int(member["guildJoinTime"])

                                if player_id != None:
                                    #Load the player
                                    ec, et, dict_player = await go.load_player(player_id, True, False)
                                    if ec==0:
                                        #Display the link to swgoh.gg
                                        player_ac = dict_player["allyCode"]
                                        txt_activity = txt_activity + " https://swgoh.gg/p/"+str(player_ac)+"/"

                                    else:
                                        golog.log("WAR", "load_player error: "+et)
                                else:
                                    golog.log("WAR", "no player found with name = "+player_name+" within "+str(dict_guild["member"]))

                            else:
                                golog.log("WAR", "load_guild error: "+et)

                        if activity["key"].endswith("_LEFT") or activity["key"].endswith("_REMOVED") \
                           or activity["key"].endswith("_DEMOTE"):
                            txt_activity = "\N{SLIGHTLY FROWNING FACE} @here "+txt_activity

                        if event_ts > chatLatest_ts:
                            list_chat_events.append([event_ts, txt_activity])
                            golog.log("INFO", "New log "+str([event_ts, txt_activity, chatLatest_ts]), identifier=guild_id)

            elif event_group_id.startswith("TERRITORY_WAR_EVENT"):
                author = event["authorName"]
                data=event["data"][0]
                activity=data["activity"]
                zone_data = activity.get("zoneData", {})
                # Match twz.php: the author's guild determines the zone side.
                # Opponent authors deploy in our home zone; our authors attack
                # the opponent's away zone. Do not infer the side from zoneData.guildId.
                is_defense_event = "DEPLOY" in zone_data["activityLogMessage"]["key"]
                author_guild_id = dict_tw_author_guilds.get(event.get("authorId"))
                if not author_guild_id:
                    continue
                if is_defense_event:
                    if author_guild_id == guild_id:
                        continue
                elif author_guild_id != guild_id:
                    continue
                zone_id=zone_data["zoneId"]
                zone_name = dict_tw[zone_id]
                if is_defense_event:
                    if zone_data["instanceType"] == "ZONEINSTANCEHOME":
                        leader_id = activity["warSquad"]["squad"]["cell"][0]["unitDefId"].split(":")[0]
                        leader = dict_unitsList[leader_id]["name"]
                        activity_txt = "DEFENSE@"+zone_name+": "+author+" a posé une team "+leader

                        if event_ts > chatLatest_ts:
                            list_tw_logs.append([event_ts, activity_txt])
                else:
                    if "warSquad" in activity:
                        squad_id = activity["warSquad"].get("squadId")
                        war_squad = activity["warSquad"]
                        squad_status = war_squad.get("squadStatus", "UNKNOWN_STATUS")
                        leader_opponent = dict_squad_labels.get(squad_id, "UNKNOWN_LEADER@UNKNOWN_PLAYER")
                        if not squad_id:
                            golog.log(
                                "WAR",
                                "TW_LOG_MISSING_SQUAD_ID status=%s author=%s warSquad_fields=%s data_fields=%s"
                                % (squad_status, author, sorted(war_squad.keys()),
                                   sorted(activity.keys())),
                                identifier=guild_id
                            )
                        if war_squad.get("squad", {}).get("cell"):
                            cells = war_squad["squad"]["cell"]
                            opponent = war_squad.get("playerName") or "UNKNOWN_PLAYER"
                            leader_id = cells[0].get("unitDefId", "").split(":")[0]
                            leader = dict_unitsList.get(leader_id, {}).get("name") or "UNKNOWN_LEADER"
                            leader_opponent = leader + "@" + opponent
                            indexed_label = dict_squad_labels.get(squad_id)
                            if indexed_label and indexed_label != leader_opponent:
                                golog.log(
                                    "WAR",
                                    "TW_LOG_EVENT_LABEL_MISMATCH squad_id=%s indexed=%s event=%s status=%s indexed_source=%s"
                                    % (squad_id, indexed_label, leader_opponent,
                                       squad_status, dict_squad_label_sources.get(squad_id)),
                                    identifier=guild_id
                                )
                            if squad_id:
                                dict_squad_labels[squad_id] = leader_opponent
                                dict_squad_label_sources[squad_id] = {
                                    "event_id": event_id, "status": squad_status
                                }

                            count_dead = sum(
                                1 for cell in cells
                                if cell.get("unitState", {}).get("healthPercent") == "0"
                            )
                            if squad_id not in dict_squads:
                                dict_squads[squad_id] = {}
                                delta_dead = 0
                                squad_size = len(cells)
                            else:
                                delta_dead = count_dead - dict_squads[squad_id].get("dead", 0)
                                if delta_dead < 0:
                                    # Some snapshots temporarily report fewer dead units.
                                    count_dead = dict_squads[squad_id].get("dead", count_dead)
                                    squad_size = len(cells) - delta_dead
                                else:
                                    squad_size = len(cells)
                            dict_squads[squad_id].update({
                                "leader": leader_opponent,
                                "size": squad_size,
                                "dead": count_dead
                            })
                        elif squad_id in dict_squads and dict_squads[squad_id].get("leader"):
                            leader_opponent = dict_squads[squad_id]["leader"]
                        if leader_opponent == "UNKNOWN_LEADER@UNKNOWN_PLAYER" or "None@" in leader_opponent or "@None" in leader_opponent:
                            golog.log(
                                "WAR",
                                "TW_LOG_UNRESOLVED_SQUAD squad_id=%s status=%s author=%s fields=%s"
                                % (squad_id, war_squad.get("squadStatus"), author,
                                   sorted(war_squad.keys())),
                                identifier=guild_id
                            )

                        if activity["warSquad"]["squadStatus"] in ("SQUADAVAILABLE", "SQUADDEFEATED") and not dict_squad_labels.get(squad_id):
                            # End events without a matching start event are intentionally omitted.
                            continue

                        if activity["warSquad"]["squadStatus"]=="SQUADAVAILABLE":
                            activity_txt = "DEFAITE@"+zone_name+" : "+author+" a perdu contre "+leader_opponent
                            if "squad" in activity["warSquad"]:
                                count_dead=0
                                squad_size = len(activity["warSquad"]["squad"]["cell"])
                                remaining_tm=False
                                for cell in activity["warSquad"]["squad"]["cell"]:
                                    if cell["unitState"]["healthPercent"] == "0":
                                        count_dead+=1
                                    if cell["unitState"]["turnPercent"] != "0":
                                        remaining_tm=True
                                #activity_txt += " (reste "+str(squad_size-count_dead)+")"
                                activity_txt += " ("+str(delta_dead)+" morts)"

                                if count_dead==0 and remaining_tm:
                                    if "tm_ts" in dict_squads[squad_id]:
                                        #already a TM registered for this squad
                                        if dict_squads[squad_id]["tm_ts"] < event_ts:
                                            #this is a 2nd TM, not critical
                                            activity_txt = "\N{CROSS MARK}"+activity_txt+" (TM sur un TM)"
                                        else:
                                            #This is the first TM (should not happen if events are ordered by time)
                                            activity_txt = "\U0001F4A5"+activity_txt+" >>> TM !!!" #Collision
                                    else:
                                        #no TM registered yet, this is the first TM
                                        activity_txt = "\U0001F4A5"+activity_txt+" >>> TM !!!" #Collision

                                    #register TM timestamp
                                    dict_squads[squad_id]["tm_ts"] = event_ts
                                else:
                                    activity_txt = "\N{CROSS MARK}"+activity_txt

                            else:
                                activity_txt += " (abandon)"
                                activity_txt = "\N{CROSS MARK}"+activity_txt


                        elif activity["warSquad"]["squadStatus"]=="SQUADDEFEATED":
                            if "squad" in activity["warSquad"]:
                                activity_txt = "VICTOIRE@"+zone_name+": "+author+" a gagné contre "+leader_opponent
                                activity_txt = "\N{WHITE HEAVY CHECK MARK}"+activity_txt

                        elif activity["warSquad"]["squadStatus"]=="SQUADLOCKED":
                            if "squad" in activity["warSquad"]:
                                activity_txt = "DEBUT@"+zone_name+"   : "+author+" commence un combat contre "+leader_opponent
                                activity_txt = "\N{White Right Pointing Backhand Index}"+activity_txt
                        else:
                            activity_txt = activity["warSquad"]["squadStatus"]

                    else:
                        scoreDelta = activity["zoneData"]["scoreDelta"]
                        scoretotal = activity["zoneData"]["scoreTotal"]
                        activity_txt = "Score en "+zone_name+" : "+scoretotal+" (+"+scoreDelta+")"
                        if int(scoreDelta)>100:
                            activity_txt += " > zone terminée \N{THUMBS UP SIGN}"

                    if event_ts > chatLatest_ts:
                        list_tw_logs.append([event_ts, activity_txt])

            elif event_group_id.startswith("TB_EVENT"):
                author = event["authorName"]
                data=event["data"][0]
                activity=data["activity"]
                if "CONFLICT_CONTRIBUTION" in activity["zoneData"]["activityLogMessage"]["key"]:
                    zone_data = activity["zoneData"]
                    zone_id = zone_data["zoneId"]
                    zone_name = dict_tb[zone_id]["name"]
                    phases_ok = zone_data["activityLogMessage"]["param"][2]["paramValue"][0]
                    phases_tot = zone_data["activityLogMessage"]["param"][3]["paramValue"][0]

                    if event_phase!="":
                        activity_txt = event_phase + " - "
                    else:
                        activity_txt = ""
                        activity_txt += "COMBAT: "+author+" "+str(phases_ok)+"/"+str(phases_tot)+" en "+zone_name
                        if event_ts > chatLatest_ts:
                            list_tb_logs.append([event_ts, activity_txt])

                elif "COVERT_COMPLETE" in activity["zoneData"]["activityLogMessage"]["key"]:
                    zone_data = activity["zoneData"]
                    zone_id = zone_data["zoneId"]
                    zone_name = dict_tb[zone_id]["name"]

                    activity_txt = "SPECIAL: "+author+" victoire en "+zone_name
                    if event_ts > chatLatest_ts:
                        list_tb_logs.append([event_ts, activity_txt])

                elif "CONFLICT_DEPLOY" in activity["zoneData"]["activityLogMessage"]["key"]:
                    zone_data = activity["zoneData"]
                    zone_id = zone_data["zoneId"]
                    if zone_id in dict_tb:
                        zone_name = dict_tb[zone_id]["name"]
                    else:
                        zone_name = zone_id
                    points = zone_data["activityLogMessage"]["param"][0]["paramValue"][0]

                    activity_txt = "DEPLOIEMENT: "+author+" déploie "+str(points)+" en "+zone_name

                    if event_ts > chatLatest_ts:
                        list_tb_logs.append([event_ts, activity_txt])

                elif "RECON_CONTRIBUTION" in activity["zoneData"]["activityLogMessage"]["key"]:
                    zone_data = activity["zoneData"]
                    zone_id = zone_data["zoneId"]
                    if zone_id in dict_tb:
                        zone_name = dict_tb[zone_id]["name"]
                    else:
                        zone_name = zone_id
                    points = zone_data["activityLogMessage"]["param"][0]["paramValue"][0]
                    done_platoons = zone_data["activityLogMessage"]["param"][2]["paramValue"][0]
                    total_platoons = zone_data["activityLogMessage"]["param"][3]["paramValue"][0]

                    activity_txt = "PELOTONS: "+author+" termine un peloton en "+zone_name+" ("+str(done_platoons)+"/"+str(total_platoons)+" remplis)"

                    if event_ts > chatLatest_ts:
                        list_tb_logs.append([event_ts, activity_txt])

    return list_chat_events, list_tw_logs, list_tb_logs

    ##################################################
async def tag_tb_undeployed_players(guild_id, force_update, allyCode=None,
                                    ignored_allyCodes=[], tb_data=None):
    dict_tb=godata.get("tb_definition.json")
    if tb_data is None:
        ec, et, tb_data = await get_tb_status(guild_id, "", force_update,
                                              ignored_allyCodes=ignored_allyCodes,
                                              allyCode=allyCode)
        if ec!=0:
            return ec, et, None
    else:
        ec, et = 0, ""

    dict_phase = tb_data["phase"]
    dict_strike_zones = tb_data["strike_zones"]
    dict_tb_players = tb_data["players"]
    list_open_zones = tb_data["open_zones"]
    dict_zones = tb_data["zones"]

    tb_round = dict_phase["round"]

    dict_deployment_types = {}
    for zone_name in list_open_zones:
        zone = dict_zones[zone_name]
        zone_deployment_type = dict_tb[zone_name]["type"]
        if zone["score"] < dict_tb[zone_name]["scores"][2]:
            zone_deployment_useful = True
        else:
            zone_deployment_useful = False
        if not zone_deployment_type in dict_deployment_types:
            dict_deployment_types[zone_deployment_type] = zone_deployment_useful
        elif dict_deployment_types[zone_deployment_type] == False:
            dict_deployment_types[zone_deployment_type] = zone_deployment_useful

    #count remaining players
    lines_player = []
    players_count = 0
    officers_count = 0
    total_remainingMix = [0, 0] #total, officers only
    total_remainingChars = [0, 0] #total, officers only
    total_remainingShips = [0, 0] #total, officers only
    for playerName in dict_tb_players:
        await asyncio.sleep(0)

        player = dict_tb_players[playerName]
        player_score = player["rounds"][tb_round-1]["score"]
        player_isOff = (player["role"]>2)
        undeployed_player = False

        ret_print_player = ""

        if dict_tb[dict_phase["type"]]["shortname"] == "ROTE":
            if "mix" in dict_deployment_types and dict_deployment_types["mix"]:
                ratio_deploy_mix = player_score["deployedMix"] / player["mix_gp"]
                if ratio_deploy_mix < 0.99:
                    undeployed_player = True
                    ret_print_player += "{:,}".format(player_score["deployedMix"]) \
                                       +"/" + "{:,}".format(player["mix_gp"]) + " "

                    total_remainingMix[0] += player["mix_gp"]-player_score["deployedMix"]
                    if player_isOff:
                        total_remainingMix[1] += player["mix_gp"]-player_score["deployedMix"]
        else:
            if "ships" in dict_deployment_types and dict_deployment_types["ships"]:
                if dict_tb_players[playerName]["ship_gp"] == 0:
                    ratio_deploy_ships = 1.0
                else:
                    ratio_deploy_ships = player_score["deployedShips"] / player["ship_gp"]
                if ratio_deploy_ships < 0.99:
                    undeployed_player = True
                    ret_print_player += "Fleet: {:,}".format(player_score["deployedShips"]) \
                                       +"/" + "{:,}".format(player["ship_gp"]) + " "

                    total_remainingShips[0] += player["ship_gp"]-player_score["deployedShips"]
                    if player_isOff:
                        total_remainingShips[1] += player["ship_gp"]-player_score["deployedShips"]

            if "chars" in dict_deployment_types and dict_deployment_types["chars"]:
                ratio_deploy_chars = player_score["deployedChars"] / player["char_gp"]
                if ratio_deploy_chars < 0.99:
                    undeployed_player = True
                    ret_print_player += "Squad: {:,}".format(player_score["deployedChars"]) \
                                       +"/" + "{:,}".format(player["char_gp"]) + " "

                    total_remainingChars[0] += player["char_gp"]-player_score["deployedChars"]
                    if player_isOff:
                        total_remainingChars[1] += player["char_gp"]-player_score["deployedChars"]

        if undeployed_player:
            lines_player.append([playerName, ret_print_player])
            players_count += 1
            if player_isOff:
                officers_count += 1

        total = ""
        if total_remainingMix[0] > 0:
            total += "{:,}".format(total_remainingMix[0]) \
                    +" (officiers : " + "{:,}".format(total_remainingMix[1]) + ") "
        if total_remainingChars[0] > 0:
            total += "Chars: {:,}".format(total_remainingChars[0]) \
                    +" (officiers : " + "{:,}".format(total_remainingChars[1]) + ") "
        if total_remainingShips[0] > 0:
            total += "Ships: {:,}".format(total_remainingShips[0]) \
                    +" (officiers : " + "{:,}".format(total_remainingShips[1]) + ") "

    return 0, "", {"lines_player": lines_player,
                   "players_count": players_count,
                   "officers_count": officers_count,
                   "remaining_total": total_remainingMix[0] + total_remainingChars[0] + total_remainingShips[0],
                   "officers_remaining_total": total_remainingMix[1] + total_remainingChars[1] + total_remainingShips[1],
                   "round_endTime": dict_phase["round_endTime"],
                   "total": total}

##################################################
def add_fake_tb_zone(battleStatus, zone_id, score, zoneState):
    dict_tb = godata.get("tb_definition.json")

    zoneStatus = {"zoneStatus": {
                    "zoneId": zone_id,
                    "zoneState": zoneState,
                    "score": score}
                 }
    battleStatus["conflictZoneStatus"].append(zoneStatus)

    #Add strike zones
    for strike_id in dict_tb[zone_id]["strikes"]: #'strike02'
        strikeStatus = {"playersParticipated": 0,
                        "zoneStatus": {
                            "zoneId": zone_id+"_"+strike_id,
                            "zoneState": zoneState,
                            "score": 0}
                       }
        battleStatus["strikeZoneStatus"].append(strikeStatus)

    #Add covert zones
    for covert_id in dict_tb[zone_id]["coverts"]: #'covert02'
        covertStatus = {"playersParticipated": 0,
                        "zoneStatus": {
                            "zoneId": zone_id+"_"+covert_id,
                            "zoneState": zoneState,
                            "score": 0}
                       }
        battleStatus["covertZoneStatus"].append(covertStatus)

    #Add platoon zone
    reconStatus = {"zoneStatus": {
                       "zoneId": zone_id+"_recon01",
                       "zoneState": zoneState},
                   "platoon": []
                  }
    battleStatus["reconZoneStatus"].append(reconStatus)

##############################################################
async def get_tb_status(guild_id, list_target_zone_steps, force_update,
                        simulated_tb=None,
                        compute_estimated_platoons=False,
                        compute_estimated_fights=True,
                        fight_estimation_type=0,
                        targets_fights=None,
                        targets_platoons=None,
                        allyCode=None,
                        my_tb_round=None, my_list_open_zones=None,
                        dict_guild=None, dict_TBmapstats=None,
                        dict_all_events=None,
                        prev_round=None,
                        ignored_allyCodes=[],
                        update_db=False):
    global prev_dict_guild
    global prev_mapstats

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+str(guild_id) \
            +", "+str(list_target_zone_steps) \
            +", "+str(simulated_tb) \
            +", "+str(update_db) \
            +") from "+str(calling_func))

    dict_tb = godata.get("tb_definition.json")

    ##################
    # Get guild current data from RPC
    tb_timing_start = time.perf_counter()
    ec, et, rpc_data = await get_guild_rpc_data(
        guild_id, ["TB"], force_update,
        allyCode=allyCode,
        dict_guild=dict_guild,
        dict_TBmapstats=dict_TBmapstats,
        dict_events=dict_all_events,
        guild_output_format="protobuf",
        return_guild_proto=True,
        return_event_proto=True)
    if ec!=0:
        return 1, et, None

    if dict_guild==None:
        dict_guild=rpc_data[0]
    if dict_TBmapstats==None:
        mapstats=rpc_data[1]
    else:
        mapstats=dict_TBmapstats
    mapstats_proto = rpc_data[4] if len(rpc_data) > 4 else None
    event_protos = rpc_data[5] if len(rpc_data) > 5 else None
    if event_protos is not None:
        golog.log(
            "INFO",
            "TB_STATUS_TIMING stage=events_ready count=%s protobuf=True"
            % sum(len(events) for events in event_protos.values())
        )
    if mapstats_proto is not None:
        golog.log(
            "INFO",
            "TB_STATUS_TIMING stage=mapstats_ready count=%s protobuf=True"
            % len(mapstats_proto)
        )
    else:
        golog.log(
            "INFO",
            "TB_STATUS_TIMING stage=mapstats_ready count=%s protobuf=False"
            % len(mapstats)
        )
    if dict_all_events==None:
        dict_all_events=rpc_data[2]
    guild_proto = rpc_data[3] if len(rpc_data) > 3 else None
    guildName = (
        guild_proto.profile.name
        if guild_proto is not None
        else dict_guild["profile"]["name"]
    )
    guild_id = (
        guild_proto.profile.id
        if guild_proto is not None
        else dict_guild["profile"]["id"]
    )
    golog.log(
        "INFO",
        "TB_STATUS_TIMING stage=guild_data_ready seconds=%.3f protobuf=%s"
        % (time.perf_counter() - tb_timing_start, guild_proto is not None)
    )

    # Get only the guild-member fields required by TB calculations.
    # Read them directly from protobuf when available; retain the JSON fallback
    # for callers that supply a legacy guild snapshot.
    dict_members_by_id = {}
    if guild_proto is not None:
        for member in guild_proto.member:
            dict_members_by_id[member.playerId] = {
                "playerName": member.playerName,
                "guildJoinTime": member.guildJoinTime
            }
        golog.log(
            "INFO",
            "TB_STATUS_TIMING stage=members_ready count=%s protobuf=True"
            % len(dict_members_by_id)
        )
    else:
        for member in dict_guild["member"]:
            dict_members_by_id[member["playerId"]] = member
        golog.log(
            "INFO",
            "TB_STATUS_TIMING stage=members_ready count=%s protobuf=False"
            % len(dict_members_by_id)
        )

    # Get TB id, basic infos and TB events
    selected_tb_proto = None
    tb_ongoing=False
    if simulated_tb!=None:

        #######################
        # Case of simulated TB - from the beginning
        # In that case the TB is initialized from scratch
        # independent from the fact if there is a TB ongoing or not
        #######################

        tb_ongoing = True
        tb_round = 1
        tb_type = dict_tb[simulated_tb]["id"]
        tb_name = simulated_tb
        tb_instanceDefId = dict_tb[simulated_tb]["instanceDefId"]
        tb_startTime = int(time.time())*1000 #use current time by default
        tb_round_endTime = tb_startTime + tb_round*dict_tb[tb_type]["phaseDuration"]
        tb_round_startTime = tb_round_endTime - dict_tb[tb_type]["phaseDuration"]
        battle_id = tb_instanceDefId+':O'+str(tb_startTime)

        #Initialize fake battleStatus
        battleStatus = {"instanceId": battle_id,
                        "definitionId": tb_type,
                        "conflictZoneStatus": [],
                        "strikeZoneStatus": [],
                        "covertZoneStatus": [],
                        "reconZoneStatus": [],
                        "currentRound": tb_round,
                        "currentStat": {},
                        "selected": True}
        zone_prefix = dict_tb[tb_type]["prefix"]

        #Add conflit zones
        for conflict_id in ['01', '02', '03']:
            zone_id = zone_prefix+"_phase01_conflict"+conflict_id
            if not zone_id in dict_tb:
                continue

            add_fake_tb_zone(battleStatus, zone_id, 0, "ZONEOPEN")

        #Add fake data to dict_guild
        dict_guild["territoryBattleStatus"]=[battleStatus]

        #Initialize empty list of events
        dict_events={}

    elif prev_round!=None:
        #######################
        # Case of simulated TB - ongoing (2nd or more round)
        # In that case the TB is initialized from a previous round
        # What was estimation is condered a fact
        # Then the TB moves to the next round, and opens zones if possible
        #######################

        dict_phase = prev_round["phase"]
        list_open_zones = prev_round["open_zones"]
        dict_zones = prev_round["zones"]
        tb_ongoing = True
        battle_id = dict_phase["id"]
        tb_startTime = int(battle_id.split(':')[1][1:])
        tb_type = dict_phase["type"]
        tb_name = dict_tb[tb_type]["shortname"]

        #1- increase round and Initialize fake battleStatus
        tb_round = dict_phase["round"]+1
        tb_round_endTime = dict_phase["round_endTime"]+dict_tb[tb_type]["phaseDuration"]
        battleStatus = {"instanceId": battle_id,
                        "definitionId": tb_type,
                        "conflictZoneStatus": [],
                        "strikeZoneStatus": [],
                        "covertZoneStatus": [],
                        "reconZoneStatus": [],
                        "currentRound": tb_round,
                        "currentStat": {},
                        "selected": True}

        #2- transform estimations into reality
        for zone_id in dict_zones:
            score = dict_zones[zone_id]["score"]
            if "remainingPlatoonScore" in dict_zones[zone_id]:
                remainingPlatoonScore = dict_zones[zone_id]["remainingPlatoonScore"]
            else:
                remainingPlatoonScore = 0
            if "estimatedStrikeScore" in dict_zones[zone_id]:
                estimatedStrikeScore = dict_zones[zone_id]["estimatedStrikeScore"]
            else:
                estimatedStrikeScore = 0
            if "deployment" in dict_zones[zone_id]:
                deployment = dict_zones[zone_id]["deployment"]
            else:
                deployment = 0
            end_score = score+remainingPlatoonScore+estimatedStrikeScore+deployment

            if "estimatedStars" in dict_zones[zone_id]:
                end_stars = dict_zones[zone_id]["estimatedStars"]
            else:
                end_stars = dict_zones[zone_id]["completed_stars"]

            if zone_id in list_open_zones:
                if end_stars>0:
                    zoneState = "ZONECOMPLETE"

                    for unlocked_zone_id in dict_tb[zone_id]["unlocks"]:
                        add_fake_tb_zone(battleStatus, unlocked_zone_id, 0, "ZONEOPEN")
                else:
                    zoneState = "ZONEOPEN"
            else:
                zoneState = "ZONECOMPLETE"

            add_fake_tb_zone(battleStatus, zone_id, end_score, zoneState)


        #Initialize empty list of events
        dict_events={}

    elif guild_proto is not None or "territoryBattleStatus" in dict_guild:
        #######################
        # Real guild TB status. Select the active battle from protobuf when
        # available; retain the JSON snapshot as a compatibility bridge for
        # the remaining legacy calculations in this incremental migration.
        #######################
        selected_tb_proto = None
        if guild_proto is not None:
            selected_tb_proto = next(
                (status for status in guild_proto.territoryBattleStatus
                 if status.selected),
                None
            )
            if selected_tb_proto is not None:
                battleStatus = next(
                    (status for status in dict_guild.get("territoryBattleStatus", [])
                     if status.get("instanceId") == selected_tb_proto.instanceId),
                    None
                )
                if battleStatus is None:
                    return 1, "Active TB protobuf/JSON snapshot mismatch", None
                golog.log(
                    "INFO",
                    "TB_STATUS_TIMING stage=active_tb_selected instance=%s round=%s zones=%s"
                    % (
                        selected_tb_proto.instanceId,
                        selected_tb_proto.currentRound,
                        len(selected_tb_proto.conflictZoneStatus)
                        + len(selected_tb_proto.strikeZoneStatus)
                        + len(selected_tb_proto.covertZoneStatus)
                        + len(selected_tb_proto.reconZoneStatus)
                    )
                )
        else:
            battleStatus = next(
                (status for status in dict_guild["territoryBattleStatus"]
                 if status["selected"]),
                None
            )

        if battleStatus is not None:
            battle_id = (
                selected_tb_proto.instanceId
                if selected_tb_proto is not None
                else battleStatus["instanceId"]
            )
            tb_ongoing=True
            tb_type = (
                selected_tb_proto.definitionId
                if selected_tb_proto is not None
                else battleStatus["definitionId"]
            )
            if not tb_type in dict_tb:
                return 1, "TB inconnue du bot", None
            tb_name = dict_tb[tb_type]["shortname"]
            golog.log("DBG", "Selected TB = "+battle_id+"/"+tb_type)

            if my_tb_round == None:
                tb_round = (
                    selected_tb_proto.currentRound
                    if selected_tb_proto is not None
                    else battleStatus["currentRound"]
                )
                if tb_round==7:
                    golog.log("INFO", battle_id)
                    golog.log("INFO", tb_type)
                    golog.log("INFO", battleStatus["conflictZoneStatus"])
                    golog.log("INFO", tb_round)
            else:
                tb_round = my_tb_round

            if tb_round > dict_tb[tb_type]["maxRound"]:
                # Synthesis round, very short duration after end of TB
                tb_ongoing=False

            tb_startTime = int(battle_id.split(':')[1][1:])
            tb_round_endTime = tb_startTime + tb_round*dict_tb[tb_type]["phaseDuration"]
            tb_round_startTime = tb_round_endTime - dict_tb[tb_type]["phaseDuration"]

            if battle_id in dict_all_events:
                dict_events=dict_all_events[battle_id]
            else:
                dict_events={}

    if not tb_ongoing:
        #########################################
        # TB has ended
        # Check if previous TB has ended properly, with associated actions
        #########################################

        latest_tb_end_ts = 0
        latest_tb_id = ""

        #Get the latest (=max) TB timestamp in known TB results
        if "territoryBattleResult" in dict_guild:
            for battleResult in dict_guild["territoryBattleResult"]:
                tb_end_ts = int(battleResult["endTime"])
                if tb_end_ts > latest_tb_end_ts:
                    latest_tb_end_ts = tb_end_ts
                    latest_tb_id = battleResult["instanceId"]

        tb_summary = None
        if latest_tb_end_ts > 0:
            if not await manage_events.exists("tb_end", guild_id, latest_tb_id):
                # the closure is not done yet
                golog.log("INFO", "Close TB "+latest_tb_id+" for guild "+guild_id)

                # Save the last in-memory guild snapshot when available.
                if guild_id in prev_dict_guild:
                    guild_filename = "EVENTS/"+guild_id+"_"+latest_tb_id+"_guild.json"
                    fjson = open(guild_filename, 'w')
                    fjson.write(json_dumps(prev_dict_guild[guild_id], indent=4))
                    fjson.close()

                # Mapstats are persisted during the TB. Keep this fallback for
                # snapshots held in memory by older/long-running bot processes.
                mapstats_filename = "EVENTS/"+guild_id+"_"+latest_tb_id+"_mapstats.json"
                if not os.path.exists(mapstats_filename) \
                and guild_id in prev_mapstats and prev_mapstats[guild_id]:
                    fjson = open(mapstats_filename, 'w')
                    fjson.write(json_dumps(prev_mapstats[guild_id], indent=4))
                    fjson.close()

                # Get TB summary stats
                err_code, csv, image = await go.print_tb_strike_stats(
                                                guild_id, [], [],
                                                allyCode=allyCode)

                # Get TB result (stars and bonus)
                if guild_id in prev_dict_guild \
                   and "territoryBattleStatus" in prev_dict_guild[guild_id]:
                    tbs = prev_dict_guild[guild_id]["territoryBattleStatus"][0]
                    instanceId = tbs["instanceId"]
                    startTime = int(int(instanceId.split(':')[1][1:])/1000)
                    endTime = startTime + 6*24*3600 #adding 6 days
                    stars = 0
                    bonus = {}
                    for z in tbs["conflictZoneStatus"]:
                        z_id = z["zoneStatus"]["zoneId"]
                        z_name = dict_tb[z_id]["fullname"]
                        z_score = int(z["zoneStatus"]["score"])
                        z_steps = dict_tb[z_id]["scores"]
                        my_stars = 0
                        if z_score >= z_steps[0]:
                            my_stars+=1
                        if z_score >= z_steps[1]:
                            my_stars+=1
                        if z_score >= z_steps[2]:
                            my_stars+=1

                        golog.log("DBG", z_id)
                        if z_id.endswith("bonus"):
                            #bonus planet
                            bonus[z_name] = min(my_stars, 2)
                            golog.log("DBG", bonus)
                            if my_stars==3:
                                stars+=1
                        else:
                            stars+=my_stars
                        golog.log("DBG", stars)
                    txt_results = str(stars)+emojis.star
                    golog.log("DBG", txt_results)
                    for zb in bonus:
                        if bonus[zb]>0:
                            txt_results += " / "+zb+bonus[zb]*emojis.bluecircle
                            golog.log("DBG", txt_results)
                else:
                    # TB has ended, check latest results
                    endTime=0
                    latest_tbr = None
                    for tbr in dict_guild["territoryBattleResult"]:
                        tbr_endTime = int(int(tbr["endTime"])/1000)
                        if tbr_endTime > endTime:
                            endTime = tbr_endTime
                            latest_tbr = tbr

                    stars = int(latest_tbr["totalStars"])

                    bonus = {}
                    for s in latest_tbr["finalStat"]:
                        if not "playerStat" in s:
                            continue

                        mid = s["mapStatId"]
                        if mid.startswith("summary_zone") and mid.endswith("_bonus") \
                        or mid.startswith("power_zone") and mid.endswith("_bonus"):
                            z_id = '_'.join(mid.split('_')[2:])
                            if not z_id in bonus:
                                bonus[z_id] = {"score": 0}

                            z_score = sum([ int(ps["score"]) for ps in s["playerStat"]])
                            bonus[z_id]["score"] += z_score
                            golog.log("DBG", (z_id, z_score, bonus))


                    if endTime==0:
                        endTime = int(time.time())

                    txt_results = str(stars)+emojis.star
                    golog.log("DBG", txt_results)
                    for z_id in bonus:
                        if bonus[z_id]["score"]>0:
                            z_name = dict_tb[z_id]["fullname"]
                            z_steps = dict_tb[z_id]["scores"]
                            z_score = bonus[z_id]["score"]

                            my_stars = 0
                            if z_score >= z_steps[0]:
                                my_stars+=1
                            if z_score >= z_steps[1]:
                                my_stars+=1
                            if z_score >= z_steps[2]:
                                my_stars+=1

                            golog.log("DBG", z_id)
                            golog.log("DBG", (z_score, z_steps, my_stars))

                            z_crates = min(my_stars, 2)
                            bonus[z_id]["crates"] = z_crates
                            golog.log("DBG", bonus)

                            txt_results += " / "+z_name+z_crates*emojis.bluecircle
                            golog.log("DBG", txt_results)

                if err_code != 0:
                    golog.log("WAR", csv)
                    tb_summary = None
                else:
                    tb_summary=(csv, image, endTime, txt_results)

                await manage_events.create_event("tb_end", guild_id, latest_tb_id)


        return 2, "No TB on-going", {"tb_summary": tb_summary}

    ###########################################
    #
    # at that point, we have the TB data, either real or simulated
    # We may start doing estimations for the ongoing round
    #
    ###########################################

    # Persist non-empty mapstats under the current TB instance ID on every
    # active-TB update. This survives bot restarts and gives the closure path
    # the final snapshot even when its in-memory cache has been lost.
    if simulated_tb is None and prev_round is None and mapstats:
        mapstats_filename = "EVENTS/"+guild_id+"_"+battle_id+"_mapstats.json"
        tmp_filename = mapstats_filename + ".tmp"
        # The periodic updater may pass mapstats through dict_TBmapstats,
        # in which case mapstats_proto is None even though the items are
        # protobuf messages. Normalize either protobuf source at this JSON
        # persistence boundary; keep the live calculation payload unchanged.
        if mapstats_proto is not None:
            stats_to_persist = mapstats_proto
        elif mapstats and isinstance(mapstats[0], Message):
            stats_to_persist = mapstats
        else:
            stats_to_persist = None

        if stats_to_persist is not None:
            persisted_mapstats = [
                MessageToDict(stat, preserving_proto_field_name=False)
                for stat in stats_to_persist
            ]
        else:
            persisted_mapstats = mapstats
        with open(tmp_filename, 'w') as fjson:
            fjson.write(json_dumps(persisted_mapstats, indent=4))
        os.replace(tmp_filename, mapstats_filename)

    prev_dict_guild[guild_id] = dict_guild
    prev_mapstats[guild_id] = mapstats

    #################
    # Initialize phase data
    ###################
    dict_tb_players = {}
    dict_strike_zones = {}
    dict_covert_zones = {}
    dict_recon_zones = {}
    list_open_zones = []
    dict_zones = {}
    dict_phase = {"id": battle_id,
                  "round": tb_round,
                  "round_endTime": tb_round_endTime,
                  "type": tb_type,
                  "name": dict_tb[tb_type]["name"]}

    ######################
    # Get player data
    ######################
    query = "SELECT name, char_gp, ship_gp, playerId, guildMemberlevel, allyCode "\
            "FROM players WHERE guildName='"+guildName.replace("'", "''")+"'"
    golog.log("DBG", query)
    db_data = connect_mysql.get_table(query)

    for db_line in db_data:
        player_name = db_line[0]
        player_char_gp = db_line[1]
        player_ship_gp = db_line[2]
        player_id = db_line[3]
        player_role = db_line[4]
        player_ac = str(db_line[5])

        #test if player participates to TB - if has left during TB
        if not player_id in dict_members_by_id:
            #Player already left
            continue

        #test if player shall be ignored as requested in command
        if player_ac in ignored_allyCodes:
            continue

        #test if player participates to TB - if joined guild after start of TB
        guildJoinTime = int(dict_members_by_id[player_id]["guildJoinTime"]) * 1000
        if guildJoinTime > tb_startTime:
            #Player joined after start of TB
            continue

        dict_tb_players[player_name] = {}
        dict_tb_players[player_name]["id"] = player_id
        dict_tb_players[player_name]["char_gp"] = player_char_gp
        dict_tb_players[player_name]["ship_gp"] = player_ship_gp
        dict_tb_players[player_name]["mix_gp"] = player_char_gp + player_ship_gp
        dict_tb_players[player_name]["role"] = player_role

        dict_tb_players[player_name]["rounds"] = []
        round_empty_score = {}

        for phase in range(dict_tb[tb_type]["maxRound"]):
            dict_tb_players[player_name]["rounds"].append({})
            dict_tb_players[player_name]["rounds"][phase]["score"] = {"deployedShips": 0,
                                                                      "deployedChars": 0,
                                                                      "deployedMix": 0,
                                                                      "deployed": 0,
                                                                      "Platoons": 0,
                                                                      "strikes": 0}
            dict_tb_players[player_name]["rounds"][phase]["strikes"] = {} # "conflixtX_strikeY": "1/4"
            dict_tb_players[player_name]["rounds"][phase]["strike_attempts"] = 0
            dict_tb_players[player_name]["rounds"][phase]["strike_waves"] = 0
            dict_tb_players[player_name]["rounds"][phase]["coverts"] = {} # "conflixtX_covertY": True
            dict_tb_players[player_name]["rounds"][phase]["covert_attempts"] = 0

    ############
    # At that point we have the list of active players in dict_tb_players
    # Each player is initialized, ready for the next step of estimations
    ############

    dict_phase["TotalPlayers"] = len(dict_tb_players)

    #######################
    # Initialize the dict_zones dictionary
    # with score, completed stars, command msg and command
    #######################
    # Normalize only the TB zone fields consumed below. The full guild and
    # battle payload remains protobuf; this small adapter preserves the
    # existing scoring/platoon calculations and legacy simulation path.
    if selected_tb_proto is not None:
        def _tb_zone_status_to_dict(zone_status):
            result = {
                "zoneId": zone_status.zoneId,
                "zoneState": Rpc.ZoneState.Name(zone_status.zoneState)
                if zone_status.HasField("zoneState") else "ZONELOCKED",
                "score": zone_status.score
            }
            if zone_status.HasField("commandMessage"):
                result["commandMessage"] = zone_status.commandMessage
            if zone_status.HasField("commandState"):
                result["commandState"] = Rpc.TerritoryZoneCommandState.Name(
                    zone_status.commandState
                )
            return result

        tb_conflict_zones = [
            {"zoneStatus": _tb_zone_status_to_dict(zone.zoneStatus)}
            for zone in selected_tb_proto.conflictZoneStatus
            if zone.HasField("zoneStatus")
        ]
        tb_strike_zones = [
            {
                "zoneStatus": _tb_zone_status_to_dict(zone.zoneStatus),
                "playersParticipated": zone.playersParticipated
            }
            for zone in selected_tb_proto.strikeZoneStatus
            if zone.HasField("zoneStatus")
        ]
        tb_covert_zones = [
            {
                "zoneStatus": _tb_zone_status_to_dict(zone.zoneStatus),
                "playersParticipated": zone.playersParticipated
            }
            for zone in selected_tb_proto.covertZoneStatus
            if zone.HasField("zoneStatus")
        ]
        tb_recon_zones = []
        for zone in selected_tb_proto.reconZoneStatus:
            if not zone.HasField("zoneStatus"):
                continue
            recon_zone = {
                "zoneStatus": _tb_zone_status_to_dict(zone.zoneStatus),
                "platoon": []
            }
            for platoon in zone.platoon:
                recon_platoon = {"id": platoon.id, "squad": []}
                for squad in platoon.squad:
                    recon_squad = {"id": squad.id, "unit": []}
                    for unit in squad.unit:
                        recon_unit = {}
                        if unit.HasField("memberId"):
                            recon_unit["memberId"] = unit.memberId
                        recon_squad["unit"].append(recon_unit)
                    recon_platoon["squad"].append(recon_squad)
                recon_zone["platoon"].append(recon_platoon)
            tb_recon_zones.append(recon_zone)

        golog.log(
            "INFO",
            "TB_STATUS_TIMING stage=zones_ready conflict=%s strike=%s covert=%s recon=%s protobuf=True"
            % (
                len(tb_conflict_zones), len(tb_strike_zones),
                len(tb_covert_zones), len(tb_recon_zones)
            )
        )
    else:
        tb_conflict_zones = battleStatus["conflictZoneStatus"]
        tb_strike_zones = battleStatus["strikeZoneStatus"]
        tb_covert_zones = battleStatus["covertZoneStatus"]
        tb_recon_zones = battleStatus["reconZoneStatus"]

    completed_stars = 0 # stars on completed (closed) zones
    for zone in tb_conflict_zones:
        zone_stars = 0
        zone_name = zone["zoneStatus"]["zoneId"]
        zone_score = int(zone["zoneStatus"]["score"])
        if zone["zoneStatus"]["zoneState"] == "ZONEOPEN":
            list_open_zones.append(zone_name)
        elif zone["zoneStatus"]["zoneState"] == "ZONECOMPLETE":
            if zone_name.endswith("bonus"):
                # bonus zones have only 1 star, for the 3rd step
                if zone_score >= dict_tb[zone_name]["scores"][2]:
                    zone_stars += 1
            else:
                for star_score in dict_tb[zone_name]["scores"]:
                    if zone_score >= star_score:
                        zone_stars += 1
        else: #ZONELOCKED
            #zone not yet opened, no need to add it
            continue
        completed_stars += zone_stars

        if "commandMessage" in zone["zoneStatus"]:
            cmdMsg = zone["zoneStatus"]["commandMessage"]
        else:
            cmdMsg = ""

        if "commandState" in zone["zoneStatus"] \
           and zone["zoneStatus"]["commandState"]=="FOCUSED":
            cmdCmd = 2
        elif "commandState" in zone["zoneStatus"] \
           and zone["zoneStatus"]["commandState"]=="IGNORED":
            cmdCmd = 3
        else:
            cmdCmd = 1

        dict_zones[zone_name] = {"score": zone_score, "completed_stars": zone_stars,
                                 "cmdMsg": cmdMsg, "cmdCmd": cmdCmd,
                                 "remainingPlatoonScore": 0}

    # store the completed stars in the phase
    # (as opposed to the planned / estimated stars)
    dict_phase["prev_stars"] = completed_stars

    #sort the dict to display zones in the same order as the game
    if my_list_open_zones == None:
        # sort by position by removing the "b" for bonus
        # then add 0.5 for bonus zone
        list_open_zones = sorted(list_open_zones, key=lambda x:dict_tb[tb_type]["zonePositions"][dict_tb[x]["name"].split("-")[1].rstrip("b")] + 0.5*dict_tb[x]["name"].split("-")[1].endswith("b"))
    else:
        list_open_zones = my_list_open_zones

    if len(list_open_zones)==0:
        return 3, "No open territory", None

    total_players_guild = dict_phase["TotalPlayers"]

    #############################
    # Get the actuals for each strike zone
    #############################
    for zone in tb_strike_zones:
        strike_name = zone["zoneStatus"]["zoneId"]
        strike_shortname = strike_name.split("_")[-1]

        zone_name = strike_name[:-len(strike_shortname)-1]

        done_strikes = zone["playersParticipated"]
        score = int(zone["zoneStatus"]["score"])
        not_done_strikes = total_players_guild - done_strikes
        remaining_fight = not_done_strikes * dict_tb[zone_name]["strikes"][strike_shortname]["max_score"]
        if not strike_name in dict_strike_zones:
            dict_strike_zones[strike_name] = {}

        dict_strike_zones[strike_name]["participation"] = done_strikes
        dict_strike_zones[strike_name]["score"] = score
        dict_strike_zones[strike_name]["maxPossibleStrikes"] = not_done_strikes
        dict_strike_zones[strike_name]["maxPossibleScore"] = remaining_fight
        dict_strike_zones[strike_name]["estimatedStrikes"] = 0
        dict_strike_zones[strike_name]["estimatedScore"] = 0
        dict_strike_zones[strike_name]["eventStrikes"] = 0
        dict_strike_zones[strike_name]["eventStrikeScore"] = 0

    #############################
    # Get the actuals for each covert zone (special missions)
    #############################
    for zone in tb_covert_zones:
        if zone["zoneStatus"]["zoneState"] in ("ZONEOPEN", "ZONECOMPLETE"):
            covert_name = zone["zoneStatus"]["zoneId"]
            covert_shortname = covert_name.split("_")[-1]

            zone_name = covert_name[:-len(covert_shortname)-1]

            done_coverts = zone["playersParticipated"]
            if not covert_name in dict_covert_zones:
                dict_covert_zones[covert_name] = {}

            dict_covert_zones[covert_name]["participation"] = done_coverts

    #############################
    # Get the actuals for each platoon zone
    #############################
    for zone in battleStatus["reconZoneStatus"]:
        if zone["zoneStatus"]["zoneState"] in ("ZONEOPEN", "ZONECOMPLETE"):
            recon_name = zone["zoneStatus"]["zoneId"]
            recon_shortname = recon_name.split("_")[-1]

            if "commandMessage" in zone["zoneStatus"]:
                cmdMsg = zone["zoneStatus"]["commandMessage"]
            else:
                cmdMsg = ""

            if "commandState" in zone["zoneStatus"] \
               and zone["zoneStatus"]["commandState"]=="FOCUSED":
                cmdCmd = 2
            elif "commandState" in zone["zoneStatus"] \
               and zone["zoneStatus"]["commandState"]=="IGNORED":
                cmdCmd = 3
            else:
                cmdCmd = 1

            zone_name = recon_name[:-len(recon_shortname)-1]
            dict_zones[zone_name]["platoons"] = {"cmdMsg": cmdMsg,
                                                 "cmdCmd": cmdCmd,
                                                 "filling": {}}

            for platoon in zone["platoon"]:
                platoon_id = platoon["id"]
                platoon_pos = int(platoon_id[-1])
                if zone_name.startswith('tb3'):
                    platoon_pos = 7-platoon_pos
                platoon_filled = 0
                for squad in platoon["squad"]:
                    for unit in squad["unit"]:
                        if "memberId" in unit and unit["memberId"]!="":
                            platoon_filled += 1

                dict_zones[zone_name]["platoons"]["filling"][platoon_pos] = platoon_filled

    # Newly fetched TB events are processed from their typed protobuf
    # payloads. Older events loaded from the JSON event files remain on the
    # legacy dictionary path until the event history is fully protobuf-backed.
    proto_events_by_id = {}
    if event_protos is not None:
        for proto_group in event_protos.values():
            proto_events_by_id.update(proto_group)

    for event_id, event in dict_events.items():
        event_proto = proto_events_by_id.get(event_id)
        if event_proto is not None:
            event_time = int(event_proto.timestamp)
            playerName = event_proto.authorName
        else:
            event_time = int(event["timestamp"])
            playerName = event["authorName"]

        if playerName not in dict_tb_players:
            #should not happen unless new player and until API resynchronizes
            continue

        event_round = int(
            tb_round
            + (event_time-tb_round_startTime)
            / dict_tb[tb_type]["phaseDuration"]
        )

        event_zone_items = []
        if event_proto is not None:
            for data_proto in event_proto.data:
                if data_proto.activityType != "TERRITORY_CONFLICT_ACTIVITY":
                    continue
                if not data_proto.HasField("payload"):
                    continue

                activity_proto = Rpc.TerritoryBattleConflictActivityData()
                activity_proto.ParseFromString(data_proto.payload)
                if not activity_proto.HasField("zoneData"):
                    golog.log(
                        "ERR",
                        "TB protobuf event without zoneData: "+event_proto.id
                    )
                    continue

                zone_data = activity_proto.zoneData
                if not zone_data.HasField("activityLogMessage"):
                    continue
                activity_log = zone_data.activityLogMessage
                done_waves = (
                    activity_log.param[2].paramValue[0]
                    if len(activity_log.param) > 2
                    and len(activity_log.param[2].paramValue) > 0
                    else ""
                )
                total_waves = (
                    activity_log.param[3].paramValue[0]
                    if len(activity_log.param) > 3
                    and len(activity_log.param[3].paramValue) > 0
                    else ""
                )
                event_zone_items.append((
                    activity_log.key,
                    zone_data.zoneId,
                    zone_data.sourceZoneId,
                    zone_data.scoreDelta,
                    done_waves,
                    total_waves
                ))
        else:
            for event_data in event["data"]:
                if "zoneData" not in event_data["activity"]:
                    golog.log("ERR", "Event without zoneData: "+str(event))
                    continue
                zone_data = event_data["activity"]["zoneData"]
                activity_log = zone_data["activityLogMessage"]
                # Some TB activity messages omit wave parameters (for
                # example, deployment or partial activity records). Keep the
                # score/event processing, but leave the wave display empty.
                activity_params = activity_log.get("param", [])
                done_waves = (
                    activity_params[2].get("paramValue", [""])[0]
                    if len(activity_params) > 2
                    and activity_params[2].get("paramValue")
                    else ""
                )
                total_waves = (
                    activity_params[3].get("paramValue", [""])[0]
                    if len(activity_params) > 3
                    and activity_params[3].get("paramValue")
                    else ""
                )
                event_zone_items.append((
                    activity_log["key"],
                    zone_data["zoneId"],
                    zone_data.get("sourceZoneId", ""),
                    zone_data["scoreDelta"],
                    done_waves,
                    total_waves
                ))

        for event_key, zone_name, strike_name, score_value, done_waves, total_waves in event_zone_items:
            if "CONFLICT_CONTRIBUTION" in event_key:
                # Strike partially or completely succesful
                score = int(score_value)
                dict_tb_players[playerName]["rounds"][event_round-1]["score"]["strikes"] += score

                if event_round == tb_round:
                    # this dict is only valid for current round
                    # as it is used for estimations
                    dict_strike_zones[strike_name]["eventStrikes"] += 1
                    dict_strike_zones[strike_name]["eventStrikeScore"] += score

                if "bonus" in strike_name:
                    strike_shortname = "_".join(strike_name.split("_")[-3:])
                else:
                    strike_shortname = "_".join(strike_name.split("_")[-2:])

                dict_tb_players[playerName]["rounds"][event_round-1]["strikes"][strike_shortname] = done_waves+"/"+total_waves

            elif "RECON_CONTRIBUTION" in event_key:
                # Complete a platoon
                score = int(score_value)
                dict_tb_players[playerName]["rounds"][event_round-1]["score"]["Platoons"] += score

            elif "DEPLOY" in event_key:
                # Deployment (strike or platoon)
                score = int(score_value)
                if dict_tb[zone_name]["type"] == "ships":
                    dict_tb_players[playerName]["rounds"][event_round-1]["score"]["deployedShips"] += score
                    dict_tb_players[playerName]["rounds"][event_round-1]["score"]["deployedMix"] += score
                elif dict_tb[zone_name]["type"] == "chars":
                    dict_tb_players[playerName]["rounds"][event_round-1]["score"]["deployedChars"] += score
                    dict_tb_players[playerName]["rounds"][event_round-1]["score"]["deployedMix"] += score
                else:
                    dict_tb_players[playerName]["rounds"][event_round-1]["score"]["deployedMix"] += score

            elif "COVERT_COMPLETE" in event_key:
                # Special mission
                strike_shortname = "_".join(strike_name.split("_")[-2:])
                dict_tb_players[playerName]["rounds"][event_round-1]["coverts"][strike_shortname] = True

    mapstats_to_process = mapstats_proto if mapstats_proto is not None else mapstats
    mapstats_are_proto = bool(
        mapstats_to_process and isinstance(mapstats_to_process[0], Message)
    )

    for mapstat in mapstats_to_process:
        if mapstats_are_proto:
            mapstat_id = mapstat.mapStatId
            player_stats = mapstat.playerStat
        else:
            mapstat_id = mapstat["mapStatId"]
            player_stats = mapstat.get("playerStat", [])

        if mapstat_id.startswith("strike_attempt_round_"):
            mapstat_round = int(mapstat_id[-1])
            for playerstat in player_stats:
                member_id = playerstat.memberId if mapstats_are_proto else playerstat["memberId"]
                player_score = playerstat.score if mapstats_are_proto else playerstat["score"]
                playerName = dict_members_by_id[member_id]["playerName"]
                if not playerName in dict_tb_players:
                    continue

                attempts = int(player_score)
                dict_tb_players[playerName]["rounds"][mapstat_round-1]["strike_attempts"] = attempts

        elif mapstat_id.startswith("strike_encounter_round_"):
            mapstat_round = int(mapstat_id[-1])
            for playerstat in player_stats:
                member_id = playerstat.memberId if mapstats_are_proto else playerstat["memberId"]
                player_score = playerstat.score if mapstats_are_proto else playerstat["score"]
                playerName = dict_members_by_id[member_id]["playerName"]
                if not playerName in dict_tb_players:
                    continue

                waves = int(player_score)
                dict_tb_players[playerName]["rounds"][mapstat_round-1]["strike_waves"] = waves

        elif mapstat_id.startswith("covert_attempt_round_"):
            mapstat_round = int(mapstat_id[-1])
            for playerstat in player_stats:
                member_id = playerstat.memberId if mapstats_are_proto else playerstat["memberId"]
                player_score = playerstat.score if mapstats_are_proto else playerstat["score"]
                playerName = dict_members_by_id[member_id]["playerName"]
                if not playerName in dict_tb_players:
                    continue

                attempts = int(player_score)
                dict_tb_players[playerName]["rounds"][mapstat_round-1]["covert_attempts"] = attempts

        elif mapstat_id.startswith("power_round_"):
            mapstat_round = int(mapstat_id[-1])
            for playerstat in player_stats:
                member_id = playerstat.memberId if mapstats_are_proto else playerstat["memberId"]
                player_score = playerstat.score if mapstats_are_proto else playerstat["score"]
                if not member_id in dict_members_by_id:
                    #player has left the guild
                    continue
                playerName = dict_members_by_id[member_id]["playerName"]
                if not playerName in dict_tb_players:
                    #should not happen unless new player and until API resynchronizes
                    continue

                score = int(player_score)
                dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployed"] = score
                if dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployed"] != dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedMix"]:
                    golog.log("WAR", "Event deployment does not match total deployment for "+playerName)
                    golog.log("WAR", "("+str(dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedMix"])+" vs "+str(dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployed"])+")")

                    #Estimate ships / chars score from total score and current ship / char
                    not_deployed_ships = dict_tb_players[playerName]["ship_gp"] - dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedShips"]
                    not_deployed_chars = dict_tb_players[playerName]["char_gp"] - dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedChars"]
                    bonus_deployment = dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployed"] - dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedMix"]

                    if (not_deployed_ships + not_deployed_chars) == 0:
                        #if everything is deployed, no need for bonus
                        bonus_ships = 0
                        bonus_chars = 0
                    else:
                        bonus_ships = int(bonus_deployment * not_deployed_ships / (not_deployed_ships + not_deployed_chars))
                        bonus_chars = int(bonus_deployment * not_deployed_chars / (not_deployed_ships + not_deployed_chars))
                    dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedShips"] += bonus_ships
                    dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedChars"] += bonus_chars
                    dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployedMix"] = dict_tb_players[playerName]["rounds"][mapstat_round-1]["score"]["deployed"]

    dict_remaining_deploy = {"ships": {"all": 0, "officers": 0},
                             "chars": {"all": 0, "officers": 0},
                             "mix":   {"all": 0, "officers": 0}}
    if tb_ongoing:
        for playerName in dict_tb_players:
            playerData = dict_tb_players[playerName]

            # Get the remaining PG to deploy for this player
            player_remain_deploy_ships = playerData["ship_gp"] - playerData["rounds"][tb_round-1]["score"]["deployedShips"]
            player_remain_deploy_chars = playerData["char_gp"] - playerData["rounds"][tb_round-1]["score"]["deployedChars"]
            player_remain_deploy_mix   = playerData["mix_gp"]  - playerData["rounds"][tb_round-1]["score"]["deployedMix"]

            dict_remaining_deploy["ships"]["all"] += player_remain_deploy_ships
            dict_remaining_deploy["chars"]["all"] += player_remain_deploy_chars
            dict_remaining_deploy["mix"]["all"] += player_remain_deploy_mix

            if playerData["role"] > 2:
                #This member is an officier of the guild
                dict_remaining_deploy["ships"]["officers"] += player_remain_deploy_ships
                dict_remaining_deploy["chars"]["officers"] += player_remain_deploy_chars
                dict_remaining_deploy["mix"]["officers"] += player_remain_deploy_mix

    dict_phase["availableShipDeploy"] = dict_remaining_deploy["ships"]["all"]
    dict_phase["availableCharDeploy"] = dict_remaining_deploy["chars"]["all"]
    dict_phase["availableMixDeploy"] = dict_remaining_deploy["mix"]["all"]

    list_deployment_types = []
    for zone_name in list_open_zones:
        zone_deployment_type = dict_tb[zone_name]["type"]
        if not zone_deployment_type in list_deployment_types:
            list_deployment_types.append(zone_deployment_type)
            dict_phase["deployment_types"] = list_deployment_types

    #count remaining players
    lines_player = []

    #Loop on all TB players to assess the list of who has finished playing
    finished_players = {"ships": [], "chars": [], "mix": []}
    if tb_ongoing:
        for playerName in dict_tb_players:

            #depending on the TB, playing in ships/chars, or in mix,
            # detect if the player has finished playing, by checking if all is deployed
            # If the player has deployed < 99%, he is considered not finished
            # and count as +1 in the remaining players to fight
            # LIMITATION: a player who has done all fights but not deployed
            #             will count as not finished, and his fights will
            #             count as to be done. (eg: officers)

            if "ships" in list_deployment_types:
                if dict_tb_players[playerName]["ship_gp"] == 0:
                    ratio_deploy_ships = 1.0
                else:
                    ratio_deploy_ships = dict_tb_players[playerName]["rounds"][tb_round-1]["score"]["deployedShips"] / dict_tb_players[playerName]["ship_gp"]
                if ratio_deploy_ships >= 0.99:
                    finished_players["ships"].append(playerName)

            if "chars" in list_deployment_types:
                ratio_deploy_chars = dict_tb_players[playerName]["rounds"][tb_round-1]["score"]["deployedChars"] / dict_tb_players[playerName]["char_gp"]
                if ratio_deploy_chars >= 0.99:
                    finished_players["chars"].append(playerName)

            if "mix" in list_deployment_types:
                ratio_deploy_mix = dict_tb_players[playerName]["rounds"][tb_round-1]["score"]["deployedMix"] / dict_tb_players[playerName]["mix_gp"]
                if ratio_deploy_mix >= 0.99:
                    finished_players["mix"].append(playerName)

    # Loop by zone then by strike in the zone
    for zone in list_open_zones:
        # Get total strikes for the phase
        total_strikes = 0
        for z in list_open_zones:
            for s in dict_tb[z]["strikes"]:
                total_strikes+=1

        # Compute stats for the zone
        for strike in dict_tb[zone]["strikes"]:
            if zone.endswith("bonus"):
                strike_shortname = "conflict0"+zone[-7]+"_bonus_"+strike
            else:
                strike_shortname = "conflict0"+zone[-1]+"_"+strike
            strike_name = zone+"_"+strike

            # First loop to get the amount of tries in this fight
            tryCount = 0
            for playerName in dict_tb_players:
                if len(dict_tb_players[playerName]["rounds"][tb_round-1]["strikes"]) == total_strikes:
                    # the player has fought all possible fights
                    # This helps counting a fight with no wave when the player does them all
                    tryCount += 1
                else:
                    if strike_shortname in dict_tb_players[playerName]["rounds"][tb_round-1]["strikes"]:
                        tryCount += 1
                    else:
                        # if the player has finished, it is considered as a participation to the fight
                        # possibly of 0
                        if   dict_tb[zone]["type"]=="ships" and playerName in finished_players["ships"]:
                            tryCount += 1
                        elif dict_tb[zone]["type"]=="chars" and playerName in finished_players["chars"]:
                            tryCount += 1
                        elif dict_tb[zone]["type"]=="mix"   and playerName in finished_players["mix"]:
                            tryCount += 1

            #Previous idea: actual participation
            # not counting fights with 0 wave
            #strike_fights = dict_strike_zones[strike_name]["participation"]

            #Previous idea: not finished players
            # not good when player fight and do not deploy > overestimates the possible score
            #strike_fights = len(finished_players[dict_tb[zone]["type"]])

            #Current idea: all players who have fought OR who has finished
            # if the player has done all fights, then fights with 0 ar in the count
            strike_fights = tryCount

            strike_score = dict_strike_zones[strike_name]["eventStrikeScore"]
            if strike_fights > 0:
                strike_average_score = strike_score / strike_fights
            else:
                strike_average_score = 0

            # A try is when there strike is recorded for the player, or if the player has finished playing this phase
            #Loop on all TB players to get estimated score
            for playerName in dict_tb_players:
                #If the player has not fought for this strike, his potential score
                # is estimated by giving him the average done score from other players
                # which is (total score for the strike) / (players who participated on this strike + players who has finished and not participated)
                # If no player has tried this strike, then estimated score is 0
                # The estimated score is used only of the player has not finished playing
                if not strike_shortname in dict_tb_players[playerName]["rounds"][tb_round-1]["strikes"]:

                    if   dict_tb[zone]["type"]=="ships" and not playerName in finished_players["ships"]:
                        dict_strike_zones[strike_name]["estimatedStrikes"] += 1
                        dict_strike_zones[strike_name]["estimatedScore"] += strike_average_score

                    elif dict_tb[zone]["type"]=="chars" and not playerName in finished_players["chars"]:
                        dict_strike_zones[strike_name]["estimatedStrikes"] += 1
                        dict_strike_zones[strike_name]["estimatedScore"] += strike_average_score

                    elif dict_tb[zone]["type"]=="mix"   and not playerName in finished_players["mix"]:
                        dict_strike_zones[strike_name]["estimatedStrikes"] += 1
                        dict_strike_zones[strike_name]["estimatedScore"] += strike_average_score


    dict_phase["shipPlayers"] = len(dict_tb_players) - len(finished_players["ships"])
    dict_phase["charPlayers"] = len(dict_tb_players) - len(finished_players["chars"])
    dict_phase["mixPlayers"] = len(dict_tb_players) - len(finished_players["mix"])

    # Get platoon remaining scores
    if compute_estimated_platoons:
        #Get actual platoon
        err_code, err_txt, ret_data = await get_platoon_actual_strategy_from_dict(dict_guild)
        if err_code != 0:
            platoon_actual_strategy = {}
        else:
            platoon_actual_strategy = ret_data

        if not targets_platoons is None:
            dict_target_platoons = {}
            for target_platoon in targets_platoons.split("/"):
                if not ":" in target_platoon:
                    return 1, target_platoon + " --> chaque objectif de peloton doit être de la forme <zone>:<pelotons> (ex: MS:4)", None

                # get and check target zone name
                target_zone_shortname = target_platoon.split(":")[0]

                zone_found = False
                list_zone_names = []
                for zone_name in list_open_zones:
                    list_zone_names.append(dict_tb[zone_name]["name"])
                    if dict_tb[zone_name]["name"].endswith("-"+target_zone_shortname):
                        target_zone_name = dict_tb[zone_name]["name"]
                        zone_found = True
                        break

                if not zone_found:
                    return 1, target_platoon+" --> zone inconnue: " + target_zone_shortname + " " + str(list_zone_names), None

                target_amount = target_platoon.split(":")[1]
                if not target_amount.isnumeric():
                    return 1, target_platoon+" --> nombre incorrect "+target_amount, None

                dict_target_platoons[target_zone_name] = int(target_amount)


        # check for done platoons, unless they are hard given:
        for zone_name in list_open_zones:
            zone_shortname = dict_tb[zone_name]["name"]

            # Fill done platoons with allocations
            zone_done_count=0
            zone_target_count=0
            for platoon in platoon_actual_strategy:
                if platoon[:-2] == zone_shortname:
                    zone_done_count += (platoon_actual_strategy[platoon]["filled"]==15)

                    if targets_platoons==None:
                        zone_target_count += platoon_actual_strategy[platoon]["strategy"]
                    elif zone_shortname in dict_target_platoons:
                        zone_target_count += dict_target_platoons[zone_shortname]
                    else: #target_platoons is defined but zone not in it
                        #target considered 0
                        pass

            golog.log("INFO", "Platoon estimation: "+str((zone_name, zone_done_count, zone_target_count)))
            # Compute remaining platoons score
            remaining_score = 0
            if zone_target_count > zone_done_count:
                platoon_score = dict_tb[zone_name]["platoonScore"]
                remaining_score = (zone_target_count-zone_done_count) * platoon_score

            dict_zones[zone_name]["remainingPlatoonScore"] = remaining_score
            golog.log("INFO", dict_zones[zone_name]["remainingPlatoonScore"])

    #####################################################
    # Start filling the graph with scores
    # 1- actual score
    # 2- estimated fights
    #####################################################

    if compute_estimated_fights and fight_estimation_type==1 and targets_fights==None:
        # Get estimated strike count and score from past TBs
        query = "SELECT zone_id, ROUND(AVG(score),0), ROUND(AVG(c),0) FROM "\
                "( "\
                "SELECT tb_id, zone_id, round, sum(param0) AS score, count(param0) AS c FROM  "\
                "( "\
                "SELECT tbe.tb_id, zone_id, timestampdiff(DAY, start_date, timestamp)+1 as round, param0 FROM tb_events AS tbe "\
                "JOIN tb_history AS tbh ON tbh.id=tbe.tb_id "\
                "WHERE NOT isnull(param0) AND event_type='CONFLICT_CONTRIBUTION' "\
                "AND timestampdiff(DAY, start_date, current_timestamp)<60 "\
                "AND timestampdiff(DAY, start_date, current_timestamp)>7 "\
                "AND tbh.guild_id = '"+guild_id+"' "\
                "AND zone_id IN "+str(tuple(list_open_zones))+" "\
                ") T1 "\
                "GROUP BY tb_id, zone_id, round "\
                ") T2 "\
                "GROUP BY zone_id "
        golog.log("DBG", query)
        db_data = connect_mysql.get_table(query)
        if db_data==None:
            db_data=[]
        dict_zone_past = {}
        for line in db_data:
            zone_id = line[0]
            zone_past_score = int(line[1])
            zone_past_strikes = int(line[2])
            zone_type = dict_tb[zone_id]["type"]

            dict_zone_past[zone_id] = [zone_past_score, zone_past_strikes]

    elif targets_fights != None:
        #Get estimated score from the input of the command
        dict_zone_estimates = {}
        dict_zone_past = {}

        #Parse targets in % for fights
        for target_fight in targets_fights.split("/"):
            if not ":" in target_fight:
                return 1, target_fight + " --> chaque objectif de score de combat doit être de la forme <zone>:<%> (ex: MS:60%)", None

            # get and check target zone name
            target_zone_shortname = target_fight.split(":")[0]

            zone_found = False
            list_zone_names = []
            for zone_name in list_open_zones:
                list_zone_names.append(dict_tb[zone_name]["name"])
                if dict_tb[zone_name]["name"].endswith("-"+target_zone_shortname):
                    target_zone_name = dict_tb[zone_name]["name"]
                    zone_found = True
                    break

            if not zone_found:
                return 1, target_fight+" --> zone inconnue: " + target_zone_shortname + " " + str(list_zone_names), None

            target_zone_percent_txt = target_fight.split(":")[1]
            if not target_zone_percent_txt[-1]=='%':
                return 1, target_fight + " --> chaque objectif de score de combat doit être de la forme <zone>:<%> (ex: MS:60%)", None

            target_zone_percent_value_txt = target_zone_percent_txt[:-1]
            #print(target_zone_percent_value_txt)
            if not target_zone_percent_value_txt.isnumeric():
                return 1, target_fight + " --> chaque objectif de score de combat doit être de la forme <zone>:<%> (ex: MS:60%)", None

            target_zone_percent_value = float(target_zone_percent_value_txt)
            if target_zone_percent_value<0:
                target_zone_percent_value = 0.0
            if target_zone_percent_value>100:
                target_zone_percent_value = 100.0

            #Estimate zone score
            dict_zone_estimates[zone_name] = [0, 0] #score, count
            guild_players = len(dict_tb_players)
            for strike_id in dict_tb[zone_name]["strikes"]:
                strike = dict_tb[zone_name]["strikes"][strike_id]
                dict_zone_estimates[zone_name][0] += int(target_zone_percent_value/100*strike["max_score"]*guild_players)
                dict_zone_estimates[zone_name][1] += int(target_zone_percent_value/100*1*guild_players)

        #print(dict_zone_estimates)


    #compute zone stats apart for deployments
    for zone_name in list_open_zones:
        current_score = dict_zones[zone_name]["score"]

        #ALTERNATE solution to get score whe TB is over
        # not ready  as sometimes good, sometimes wrong
        #zone_summary = [ms for ms in mapstats if ms["mapStatId"]=="summary_zone_"+zone_name][0]
        #print(zone_summary)
        #if "playerStat" in zone_summary:
        #    l = zone_summary["playerStat"]
        #    #print(l)
        #    k = [int(x["score"]) for x in l]
        #    if "phase04_conflict01" in zone_name:
        #        print(k)
        #    current_score = sum(k)
        #else:
        #    current_score = 0
        #print(zone_name, current_score)


        estimated_strike_score = 0
        estimated_strike_fights = 0
        max_strike_score = 0
        cur_strike_score = 0
        cur_strike_fights = {}
        cur_covert_fights = {}
        for strike in dict_tb[zone_name]["strikes"]:
            strike_name = zone_name + "_" + strike
            estimated_strike_fights += dict_strike_zones[strike_name]["estimatedStrikes"]
            estimated_strike_score += dict_strike_zones[strike_name]["estimatedScore"]
            max_strike_score += dict_strike_zones[strike_name]["maxPossibleScore"]

            cur_strike_fights[strike] = dict_strike_zones[strike_name]["participation"]
            cur_strike_score += dict_strike_zones[strike_name]["eventStrikeScore"]

        for covert in dict_tb[zone_name]["coverts"]:
            covert_name = zone_name + "_" + covert
            cur_covert_fights[covert] = dict_covert_zones[covert_name]["participation"]

        dict_zones[zone_name]["strikeScore"] = cur_strike_score
        dict_zones[zone_name]["strikeFights"] = cur_strike_fights
        dict_zones[zone_name]["covertFights"] = cur_covert_fights

        if compute_estimated_fights:
            dict_zones[zone_name]["estimatedStrikeFights"] = estimated_strike_fights
            dict_zones[zone_name]["estimatedStrikeScore"] = int(estimated_strike_score)

            if fight_estimation_type == 1 and zone_name in dict_zone_past:
                #adapt fight estimations to past TBs, if the zone has been played
                sum_strike_fights = 0
                for s in cur_strike_fights:
                    sum_strike_fights += cur_strike_fights[s]

                zone_past_score = dict_zone_past[zone_name][0]
                zone_past_strikes = dict_zone_past[zone_name][1]
                zone_type = dict_tb[zone_name]["type"]
                total_players = len(dict_tb_players)
                finished_players_count = len(finished_players[zone_type])
                dict_zones[zone_name]["estimatedStrikeFights"] = round((zone_past_strikes*(total_players-finished_players_count)+estimated_strike_fights*finished_players_count)/total_players, 0)
                dict_zones[zone_name]["estimatedStrikeScore"] = round((zone_past_score*(total_players-finished_players_count)+int(estimated_strike_score)*finished_players_count)/total_players, 0)
                golog.log("INFO", "["+zone_name+"] finished_players_count="+str(finished_players_count))
                golog.log("INFO", "["+zone_name+"] zone_past_strikes="+str(zone_past_strikes))
                golog.log("INFO", "["+zone_name+"] estimated_strike_fights="+str(estimated_strike_fights))
                golog.log("INFO", "["+zone_name+"] dict_zones[zone_name]['estimatedStrikeFights']="+str(dict_zones[zone_name]["estimatedStrikeFights"]))
                golog.log("INFO", "["+zone_name+"] zone_past_score="+str(zone_past_score))
                golog.log("INFO", "["+zone_name+"] estimated_strike_score="+str(estimated_strike_score))
                golog.log("INFO", "["+zone_name+"] dict_zones[zone_name]['estimatedStrikeScore']="+str(dict_zones[zone_name]["estimatedStrikeScore"]))

            elif targets_fights != None:
                if zone_name in dict_zone_estimates:
                    dict_zones[zone_name]["estimatedStrikeFights"] = dict_zone_estimates[zone_name][1]
                    dict_zones[zone_name]["estimatedStrikeScore"] = dict_zone_estimates[zone_name][0]
                else:
                    dict_zones[zone_name]["estimatedStrikeFights"] = 0
                    dict_zones[zone_name]["estimatedStrikeScore"] = 0

        else:
            dict_zones[zone_name]["estimatedStrikeFights"] = 0
            dict_zones[zone_name]["estimatedStrikeScore"] = 0

        dict_zones[zone_name]["maxStrikeScore"] = max_strike_score
        dict_zones[zone_name]["deployment"] = 0

        star_for_score=0
        if zone_name.endswith("bonus"):
            # bonus zones have only 1 star, for the 3rd step
            if current_score >= dict_tb[zone_name]["scores"][2]:
                star_for_score += 1
        else:
            for star_score in dict_tb[zone_name]["scores"]:
                if current_score >= star_score:
                    star_for_score += 1

        dict_zones[zone_name]["stars"] = star_for_score

    # 3- fill with deployment points
    tb_type = dict_phase["type"]

    if list_target_zone_steps == "":
        #original warstats logic: closest star, then next closest star...
        #split the zones by type
        dict_zones_by_type = {"ships": [], "chars": [], "mix": []}
        for zone_name in list_open_zones:
            zone_type = dict_tb[zone_name]["type"]
            dict_zones_by_type[zone_type].append(zone_name)

        full_zones = 0
        for zone_type in ["ships", "chars", "mix"]:
            while (dict_remaining_deploy[zone_type]["all"] > 0) and (full_zones < len(dict_zones_by_type[zone_type])):
                #find closest star
                min_dist_star = -1
                min_zone_name = ""
                full_zones = 0
                for zone_name in dict_zones_by_type[zone_type]:
                    cur_score = dict_zones[zone_name]["score"]
                    cur_score += dict_zones[zone_name]["estimatedStrikeScore"]
                    if compute_estimated_platoons:
                        cur_score += dict_zones[zone_name]["remainingPlatoonScore"]
                    cur_score += dict_zones[zone_name]["deployment"]

                    if cur_score >= dict_tb[zone_name]["scores"][2]:
                        full_zones += 1
                        continue

                    for star_score in dict_tb[zone_name]["scores"]:
                        if cur_score < star_score:
                            dist_star = star_score - cur_score
                            if min_dist_star == -1 or dist_star < min_dist_star:
                                min_dist_star = dist_star
                                min_zone_name = zone_name
                            break

                #deploy in the found zone
                if min_zone_name != "":
                    deploy_value = min(min_dist_star, dict_remaining_deploy[zone_type]["all"])
                    dict_zones[min_zone_name]["deployment"] += deploy_value
                    dict_remaining_deploy[zone_type]["all"] -= deploy_value

    else:
        list_target_zone_steps = list_target_zone_steps.strip()

        already_computed_zones = []
        for target_zone_stars in list_target_zone_steps.split("/"):
            if not ":" in target_zone_stars:
                return 1, target_zone_stars + " --> chaque objectif de zone doit être de la forme <zone>:<étoiles> (ex: top:3)", None

            # get and check target zone name
            target_zone_shortname = target_zone_stars.split(":")[0]

            zone_found = False
            list_zone_names = []
            for zone_name in list_open_zones:
                list_zone_names.append(dict_tb[zone_name]["name"])
                if dict_tb[zone_name]["name"].endswith("-"+target_zone_shortname):
                    target_zone_name = dict_tb[zone_name]["name"]
                    zone_found = True
                    break

            if not zone_found:
                return 1, target_zone_stars+" --> zone inconnue: " + target_zone_shortname + " " + str(list_zone_names), None

            #get and check target zone stars
            target_stars_txt = target_zone_stars.split(":")[1]
            if not target_stars_txt.isnumeric():
                return 1, target_zone_stars+" --> le nombre d'étoiles doit être... un nombre", None
            target_stars = int(target_stars_txt)
            if target_stars <0 or target_stars > 3:
                return 1, target_zone_stars + " --> la cible d'étoiles doit être entre 0 et 3", None

            #Check if the zone is not used twice in the option
            if target_zone_name in already_computed_zones:
                return 1, target_zone_stars+" --> zone utilisée 2 fois : " + target_zone_name, None
            already_computed_zones.append(target_zone_name)


            current_score = dict_zones[zone_name]["score"]
            estimated_strike_score = dict_zones[zone_name]["estimatedStrikeScore"]
            if compute_estimated_platoons:
                estimated_platoon_score = dict_zones[zone_name]["remainingPlatoonScore"]
            else:
                estimated_platoon_score = 0
            score_with_estimations = current_score + estimated_strike_score + estimated_platoon_score

            #Targeting 0 stars is targeting score for 1 star, or almost
            if target_stars == 0:
                target_star_score = dict_tb[zone_name]["scores"][0] - 10
            else:
                target_star_score = dict_tb[zone_name]["scores"][target_stars-1]

            if dict_tb[zone_name]["type"] == "ships":
                deploy_consumption = max(0, min(dict_remaining_deploy["ships"]["all"], target_star_score - score_with_estimations))
                dict_remaining_deploy["ships"]["all"] -= deploy_consumption
            elif dict_tb[zone_name]["type"] == "chars":
                deploy_consumption = max(0, min(dict_remaining_deploy["chars"]["all"], target_star_score - score_with_estimations))
                dict_remaining_deploy["chars"]["all"] -= deploy_consumption
            else:
                deploy_consumption = max(0, min(dict_remaining_deploy["mix"]["all"], target_star_score - score_with_estimations))
                dict_remaining_deploy["mix"]["all"] -= deploy_consumption

            dict_zones[zone_name]["deployment"] = deploy_consumption

    dict_phase["remainingShipDeploy"] = dict_remaining_deploy["ships"]["all"]
    dict_phase["remainingCharDeploy"] = dict_remaining_deploy["chars"]["all"]
    dict_phase["remainingMixDeploy"] = dict_remaining_deploy["mix"]["all"]

    #Compute estimated stars per zone
    for zone_name in list_open_zones:
        estimated_score = dict_zones[zone_name]["score"]
        estimated_score += dict_zones[zone_name]["estimatedStrikeScore"]
        if compute_estimated_platoons:
            estimated_score += dict_zones[zone_name]["remainingPlatoonScore"]
        estimated_score += dict_zones[zone_name]["deployment"]

        star_for_score=0
        if zone_name.endswith("bonus"):
            # bonus zones have only 1 star, for the 3rd step
            if estimated_score >= dict_tb[zone_name]["scores"][2]:
                star_for_score += 1
        else:
            for star_score in dict_tb[zone_name]["scores"]:
                if estimated_score >= star_score:
                    star_for_score += 1
        dict_zones[zone_name]["estimatedStars"] = star_for_score

    #Update DB
    if simulated_tb==None and update_db:
        #website only updated from periodic computations, not from commands
        await update_mysql.update_tb_round(guild_id,
                                            dict_phase["id"],
                                            dict_phase["round"],
                                            dict_phase,
                                            dict_zones,
                                            dict_strike_zones,
                                            list_open_zones,
                                            dict_tb_players)

    return 0, "", {"phase": dict_phase,
                   "strike_zones": dict_strike_zones,
                   "players": dict_tb_players,
                   "open_zones": list_open_zones,
                   "zones": dict_zones,
                   "guild": dict_guild,
                   "mapstats": mapstats,
                   "events": dict_all_events},

##########################################"
# OUT: dict_territory_scores = {"tb3_mixed_phase03_conflit02": 24500000, ...}
# OUT: tb_active_round = 3
##########################################"
async def get_tb_guild_scores(guild_id, dict_phase, dict_strike_zones, list_open_zones, dict_zones):
    dict_tb = godata.get("tb_definition.json")

    active_round = dict_tb[dict_phase["type"]]["shortname"]+str(dict_phase["round"])

    dict_territory_scores = {}
    for zone in list_open_zones:
        zone_name_tab = dict_tb[zone]["name"].split("-")
        zone_name = zone_name_tab[0][:-1]
        zone_name += "-P"
        zone_name += zone_name_tab[0][-1]
        zone_name += "-"
        zone_name += zone_name_tab[1]
        zone_score = dict_zones[zone]["score"]
        dict_territory_scores[zone] = zone_score

    return dict_territory_scores, active_round

########################################
# get_tw_opponent_leader
# get an allyCode of the opponent TW guild
########################################
async def get_tw_opponent_leader(guild_id, allyCode=None):
    if allyCode == None:
        guild_result = await get_guild_data_from_id(
            guild_id, -1, category="TW_COMMAND", output_format="protobuf",
            return_proto=True
        )
    else:
        guild_result = await get_guild_data_from_id(
            guild_id, 1, allyCode, category="TW_COMMAND",
            output_format="protobuf", return_proto=True
        )

    if guild_result[0] != 0:
        return 1, guild_result[1], None
    _ec, _et, dict_guild, guild_proto = guild_result

    # Keep the legacy dictionary for the helper's persistence/API contract,
    # but use the typed status for all TW-specific decisions.
    tw_ongoing = False
    opp_guild_id = None
    if guild_proto is not None:
        for battle_status in guild_proto.territoryWarStatus:
            tw_ongoing = True
            if battle_status.HasField("awayGuild"):
                opp_guild_id = battle_status.awayGuild.profile.id
    else:
        for battle_status in dict_guild.get("territoryWarStatus", []):
            tw_ongoing = True
            if "awayGuild" in battle_status:
                opp_guild_id = battle_status["awayGuild"]["profile"]["id"]

    if not tw_ongoing:
        return 1, "Pas de GT en cours", None
    if opp_guild_id is None:
        return 1, "Adversaire de GT pas encore connu", None

    opponent_result = await get_extguild_data_from_id(
        opp_guild_id, False, category="CACHE_REFRESH",
        output_format="protobuf", return_proto=True
    )
    if opponent_result[0] != 0:
        return opponent_result[0], opponent_result[1], None
    _ec, _et, opponent_dict, opponent_proto = opponent_result

    leader_id = None
    if opponent_proto is not None:
        for member in opponent_proto.member:
            if member.memberLevel == 4:
                leader_id = member.playerId
                break
    else:
        for member in opponent_dict["member"]:
            if member["memberLevel"] == 4:
                leader_id = member["playerId"]
                break

    if leader_id is None:
        return 1, "Impossible de trouver le chef de la guilde adverse", None

    ec, et, player_proto = await get_extplayer_data(
        leader_id, output_format="protobuf"
    )
    if ec != 0:
        return ec, et, None

    return 0, "", str(player_proto.allyCode)

########################################
# get_tw_status
# get status of territories in attack and def
# {
#   "tw_id": None / "TERRITORY_WAR_EVENT_C:01681236000000",
#   "tw_round": tw_round,
#   "homeGuild": {"list_defenses": [{"zone_short_name": "T1",
#                                    "zone_id": "tw_jakku01_phase04_conflict03",
#                                    "player_name": "Karcot",
#                                    "player_id": <player id>,
#                                    "list_defId": ["GENERALSKYWALGER", "ARCTROOPER", ...],
#                                    "is_beaten": <is_beaten>,
#                                    "fights": <fights>, "
#                                    "team_gp": <team gp>, "
#                                    "squad_id": <squad_id>,
#                                    "datacron_id": <datacron_id>},
#                                   {"zone_short_name": "T1",
#                                    "playerName": "JeanLuc",
#                                    ...}
#                                  ]
#                 "list_territories": [["T1", <size>, <filled>, <victories>, <fails>, <commandMsg>, <status>], ...]
#                },
#   "awayGuild": {"list_defenses": ...,
#                 "list_territories": ...
#                },
#   "opp_guildName": name,
#   "opp_guildId": id
# }
########################################
async def get_tw_status(guild_id, force_update, with_attacks=False, allyCode=None,
                        manage_tw_end=False, dict_guild=None, dict_events=None,
                        guild_proto=None):
    global prev_dict_guild
    global prev_mapstats

    timing_start = time.perf_counter()
    golog.log("INFO", "TW_STATUS_TIMING stage=start")

    dict_tw=godata.dict_tw

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+guild_id \
            +", "+str(force_update) \
            +", "+str(with_attacks) \
            +", "+str(allyCode) \
            +", "+str(manage_tw_end) \
            +", "+str(dict_guild is None)+")" \
            +" from "+str(calling_func))

    if with_attacks or allyCode!=None:
        #events are gathered when necessary (with_attacks)
        # or just when command launched from connected user
        # (as this kind of user may benefit fr go.logs command)
        event_types="TW"
    else:
        event_types=""

    if with_attacks or dict_guild==None or dict_events is None:
        ec, et, ret_data = await get_guild_rpc_data(
            guild_id, event_types, force_update,
            allyCode=allyCode,
            dict_guild=dict_guild,
            dict_events=dict_events,
            guild_output_format="protobuf",
            return_guild_proto=True)
        if ec!=0:
            golog.log("ERR", et)
            return {"tw_id": None, "rpc": None}

        dict_guild = ret_data[0]
        dict_events = ret_data[2]
        if len(ret_data) > 3:
            guild_proto = ret_data[3]

    golog.log("INFO", "TW_STATUS_TIMING stage=guild_data_ready seconds=%.3f" % (time.perf_counter() - timing_start))
    # Prefer typed protobuf fields when the periodic refresh supplied them.
    guildId = (
        guild_proto.profile.id
        if guild_proto is not None
        else dict_guild["profile"]["id"]
    )

    tw_id=None
    tw_round=None
    cur_tw=None
    proto_tw_status=None
    if guild_proto is not None:
        for proto_status in guild_proto.territoryWarStatus:
            proto_tw_status = proto_status
            tw_id = proto_status.instanceId
            tw_round = proto_status.currentRound if proto_status.HasField("awayGuild") else -1
    elif "territoryWarStatus" in dict_guild:
        for battleStatus in dict_guild["territoryWarStatus"]:
            # The TW is ongoing during registration, defense, attack and analysis.
            tw_id = battleStatus["instanceId"]
            cur_tw = battleStatus
            tw_round = battleStatus["currentRound"] if "awayGuild" in battleStatus else -1

    golog.log("DBG", str(tw_id)+", "+str(tw_round))
    golog.log("INFO", "TW_STATUS_TIMING stage=tw_identified seconds=%.3f tw_id=%s round=%s" % (time.perf_counter() - timing_start, str(tw_id), str(tw_round)))
    if tw_id == None:
        return {"tw_id": None, "rpc": {"guild": dict_guild, "events": dict_events}}

    tw_summary = None
    if tw_round == 2 and manage_tw_end:
        # Check if previous TW has ended properly, with associated actions

        if not await manage_events.exists("tw_end", guild_id, tw_id):
            # the closure is not done yet
            golog.log("INFO", "Close TW "+tw_id+" for guild "+guild_id)

            #Save guild file
            if guild_id in prev_dict_guild:
                guild_filename = "EVENTS/"+guildId+"_"+tw_id+"_guild.json"
                fjson = open(guild_filename, 'w')
                fjson.write(json_dumps(prev_dict_guild[guild_id], indent=4))
                fjson.close()

            #Read TW events in case they were not gathered before
            if len(dict_events)==0:
                events_filename = "EVENTS/"+guildId+"_"+tw_id+"_events.json"
                dict_events = {"TERRITORY_WAR_EVENT": json_load(open(events_filename))}

            #TW end summary table
            err_code, tw_summary = await go.print_tw_summary(guild_id, allyCode=allyCode,
                                                             dict_guild=dict_guild,
                                                             dict_events=dict_events)

            await manage_events.create_event("tw_end", guild_id, tw_id)

    prev_dict_guild[guild_id] = dict_guild

    if tw_round >= 0:
        if proto_tw_status is not None:
            opp_profile = proto_tw_status.awayGuild.profile
            opp_guildName = opp_profile.name
            opp_guildId = opp_profile.id
        else:
            opp_guildName = cur_tw["awayGuild"]["profile"]["name"]
            opp_guildId = cur_tw["awayGuild"]["profile"]["id"]
    else:
        opp_guildName = "unknown"
        opp_guildId = 0

    list_defenses = {}
    list_territories = {}

    capa_start = time.perf_counter()
    capa_list = godata.get("unit_capa_list.json")
    golog.log("INFO", "TW_STATUS_TIMING stage=unit_capa_loaded seconds=%.3f total_seconds=%.3f" % (time.perf_counter() - capa_start, time.perf_counter() - timing_start))
    for guild in ["homeGuild", "awayGuild"]:
        guild_start = time.perf_counter()
        zone_count = 0
        squad_count = 0
        unit_count = 0
        list_defenses[guild] = []
        list_territories[guild] = []

        if proto_tw_status is not None:
            proto_guild = getattr(proto_tw_status, guild)
            if proto_guild is not None:
                for zone in proto_guild.conflictStatus:
                    zone_count += 1
                    zone_id = zone.zoneStatus.zoneId
                    zone_shortname = dict_tw[zone_id]
                    victories = 0
                    fails = 0
                    for squad in zone.warSquad:
                        squad_count += 1
                        list_chars = []
                        for cell in squad.squad.cell:
                            unit_count += 1
                            unit_id = cell.unitDefId.split(":")[0]
                            battle_stat = cell.unitBattleStat
                            unit_state = cell.unitState
                            my_unit = {"unitDefId": cell.unitDefId, "unitId": unit_id,
                                       "level": battle_stat.level, "gear": battle_stat.tier,
                                       "relic": battle_stat.unitRelicTier,
                                       "turnMeter": unit_state.turnPercent,
                                       "health": unit_state.healthPercent}
                            zeta_count = 0
                            omicron_count = 0
                            for skill in battle_stat.skill:
                                if unit_id not in capa_list or skill.id not in capa_list[unit_id]:
                                    continue
                                if capa_list[unit_id][skill.id]["zetaTier"] - 2 <= skill.tier:
                                    zeta_count += 1
                                if (capa_list[unit_id][skill.id]["omicronTier"] - 2 <= skill.tier
                                        and capa_list[unit_id][skill.id]["omicronMode"] == "TW"):
                                    omicron_count += 1
                            my_unit["zetaCount"] = zeta_count
                            my_unit["omicronCount"] = omicron_count
                            if battle_stat.purchaseAbilityId:
                                my_unit["purchaseAbilityId"] = list(battle_stat.purchaseAbilityId)
                            list_chars.append(my_unit)

                        is_beaten = squad.squadStatus == Rpc.SQUADDEFEATED
                        fights = squad.successfulDefends
                        datacron_id = squad.squad.datacron.id if squad.squad.HasField("datacron") else None
                        list_defenses[guild].append({
                            "zone_short_name": zone_shortname, "zone_id": zone_id,
                            "player_name": squad.playerName, "player_id": squad.playerId,
                            "list_defId": list_chars, "is_beaten": is_beaten,
                            "fights": fights, "team_gp": squad.power,
                            "squad_id": squad.squadId, "datacron_id": datacron_id
                        })
                        if is_beaten:
                            victories += 1
                            fails += fights - 1
                        else:
                            fails += fights

                    zone_status = zone.zoneStatus
                    zone_state = Rpc.ZoneState.Name(zone_status.zoneState) if zone_status.HasField("zoneState") else None
                    command_msg = zone_status.commandMessage if zone_status.HasField("commandMessage") else None
                    command_state = Rpc.TerritoryZoneCommandState.Name(zone_status.commandState) if zone_status.HasField("commandState") else None
                    list_territories[guild].append([
                        zone_shortname, zone.squadCapacity, zone.squadCount + victories,
                        victories, fails, command_msg, command_state, zone_state
                    ])
        elif guild in cur_tw:
            for zone in cur_tw[guild]["conflictStatus"]:
                zone_count += 1
                zone_id = zone["zoneStatus"]["zoneId"]
                zone_shortname = dict_tw[zone_id]
                victories = 0
                fails = 0
                if "warSquad" in zone:
                    for squad in zone["warSquad"]:
                        squad_count += 1
                        list_chars = []
                        for cell in squad["squad"]["cell"]:
                            unit_count += 1
                            unit_id = cell["unitDefId"].split(":")[0]
                            my_unit = {"unitDefId": cell["unitDefId"], "unitId": unit_id,
                                       "level": cell["unitBattleStat"]["level"],
                                       "gear": cell["unitBattleStat"]["tier"],
                                       "relic": cell["unitBattleStat"]["unitRelicTier"],
                                       "turnMeter": cell["unitState"]["turnPercent"],
                                       "health": cell["unitState"]["healthPercent"]}
                            zeta_count = 0
                            omicron_count = 0
                            if "skill" in cell["unitBattleStat"]:
                                for skill in cell["unitBattleStat"]["skill"]:
                                    if unit_id not in capa_list or skill["id"] not in capa_list[unit_id]:
                                        continue
                                    if capa_list[unit_id][skill["id"]]["zetaTier"] - 2 <= skill["tier"]:
                                        zeta_count += 1
                                    if (capa_list[unit_id][skill["id"]]["omicronTier"] - 2 <= skill["tier"]
                                            and capa_list[unit_id][skill["id"]]["omicronMode"] == "TW"):
                                        omicron_count += 1
                            my_unit["zetaCount"] = zeta_count
                            my_unit["omicronCount"] = omicron_count
                            if "purchaseAbilityId" in cell["unitBattleStat"]:
                                my_unit["purchaseAbilityId"] = cell["unitBattleStat"]["purchaseAbilityId"]
                            list_chars.append(my_unit)
                        is_beaten = squad["squadStatus"] == "SQUADDEFEATED"
                        fights = squad["successfulDefends"]
                        datacron_id = squad["squad"]["datacron"]["id"] if "datacron" in squad["squad"] else None
                        list_defenses[guild].append({
                            "zone_short_name": zone_shortname, "zone_id": zone_id,
                            "player_name": squad["playerName"], "player_id": squad["playerId"],
                            "list_defId": list_chars, "is_beaten": is_beaten,
                            "fights": fights, "team_gp": squad["power"],
                            "squad_id": squad["squadId"], "datacron_id": datacron_id
                        })
                        if is_beaten:
                            victories += 1
                            fails += fights - 1
                        else:
                            fails += fights
                zone_status = zone["zoneStatus"]
                list_territories[guild].append([
                    zone_shortname, zone["squadCapacity"], zone["squadCount"] + victories,
                    victories, fails, zone_status.get("commandMessage"),
                    zone_status.get("commandState"), zone_status.get("zoneState")
                ])
        golog.log("INFO", "TW_STATUS_TIMING stage=guild_processed guild=%s zones=%d squads=%d units=%d seconds=%.3f total_seconds=%.3f" % (guild, zone_count, squad_count, unit_count, time.perf_counter() - guild_start, time.perf_counter() - timing_start))

    #Detect who has attacked what
    list_attacks = []
    tw_event_count = 0
    tw_activity_count = 0
    if with_attacks:
        for event_group_id in dict_events:
            event_group = dict_events[event_group_id]
            for event_id in event_group:
                event = event_group[event_id]
                event_ts = int(event["timestamp"])
                if event_group_id.startswith("TERRITORY_WAR_EVENT"):
                    tw_event_count += 1
                    author_id = event["authorId"]
                    attacker_name = event["authorName"]
                    data=event["data"][0]
                    activity=data["activity"]
                    tw_activity_count += 1
                    if "DEPLOY" in activity["zoneData"]["activityLogMessage"]["key"]:
                        # deployment
                        pass
                    else:
                        if activity["zoneData"]["guildId"] == guildId:
                            if "warSquad" in activity:
                                squad_id = activity["warSquad"]["squadId"]
                                if activity["warSquad"]["squadStatus"] in ("SQUADLOCKED", "SQUADDEFEATED"):
                                    if "squad" in activity["warSquad"]:
                                        zone_id = activity["zoneData"]["zoneId"]
                                        zone_shortname = dict_tw[zone_id]
                                        defenser_name = activity["warSquad"]["playerName"]
                                        team_gp = activity["warSquad"]["power"]
                                        squad = activity["warSquad"]["squad"]
                                        list_chars = []
                                        for c in squad["cell"]:
                                            unit_id = c["unitDefId"].split(":")[0]
                                            my_unit = {"unitDefId": c["unitDefId"],
                                                       "unitId": unit_id,
                                                       "level": c["unitBattleStat"]["level"],
                                                       "gear": c["unitBattleStat"]["tier"],
                                                       "relic": c["unitBattleStat"]["unitRelicTier"],
                                                       "turnMeter": c["unitState"]["turnPercent"],
                                                       "health": c["unitState"]["healthPercent"]}
                                            if "skill" in c["unitBattleStat"]:
                                                my_unit["skill"] = c["unitBattleStat"]["skill"]
                                            if "purchaseAbilityId" in c["unitBattleStat"]:
                                                my_unit["purchaseAbilityId"] = c["unitBattleStat"]["purchaseAbilityId"]

                                            list_chars.append(my_unit)

                                        list_attacks.append({"zone": zone_shortname,
                                                             "attacker": attacker_name,
                                                             "defenser": defenser_name,
                                                             "list_chars": list_chars,
                                                             "gp": team_gp,
                                                             "squad_id": squad_id})
        golog.log(
            "INFO",
            "TW_ATTACK_EVENTS events=%d activities=%d attacks=%d attackers=%d"
            % (tw_event_count, tw_activity_count, len(list_attacks),
               len(set(attack["attacker"] for attack in list_attacks)))
        )

    golog.log("INFO", "TW_STATUS_TIMING stage=result_built seconds=%.3f" % (time.perf_counter() - timing_start))
    ret_dict =  {"tw_id": tw_id, \
                 "tw_round": tw_round, \
                 "homeGuild": {"list_defenses": list_defenses["homeGuild"], \
                               "list_territories": list_territories["homeGuild"]}, \
                 "awayGuild": {"list_defenses": list_defenses["awayGuild"], \
                               "list_territories": list_territories["awayGuild"], \
                               "list_attacks": list_attacks}, \
                 "opp_guildName": opp_guildName, \
                 "opp_guildId": opp_guildId, \
                 "tw_summary": tw_summary, \
                 "rpc": {"guild": dict_guild, "events": dict_events}}

    # Resolve datacron IDs in one batch. The SWGOH ID is opaque; levels and
    # set information are stored in the datacrons table.
    datacron_ids = sorted({
        team["datacron_id"]
        for guild_data in (ret_dict["homeGuild"], ret_dict["awayGuild"])
        for team in guild_data["list_defenses"]
        if team.get("datacron_id")
    })
    if datacron_ids:
        placeholders = ",".join(["%s"] * len(datacron_ids))
        datacron_rows = await connect_mysql.get_table_async(
            "SELECT id, setId, level_3, level_6, level_9 "
            "FROM datacrons WHERE id IN (" + placeholders + ")",
            tuple(datacron_ids)
        )
        datacrons_by_id = {
            row[0]: {
                "id": row[0], "setId": row[1],
                "level_3": row[2], "level_6": row[3], "level_9": row[4]
            }
            for row in (datacron_rows or [])
        }
        icon_rows = await connect_mysql.get_table_async(
            "SELECT targetRule, scopeIcon FROM datacron_icons"
        )
        datacron_icons = {
            str(row[0]).strip().lower(): str(row[1]).strip()
            for row in (icon_rows or []) if row[0] and row[1]
        }
        for guild_data in (ret_dict["homeGuild"], ret_dict["awayGuild"]):
            for team in guild_data["list_defenses"]:
                datacron = datacrons_by_id.get(team.get("datacron_id"))
                if not datacron:
                    continue

                # Prefer the highest populated level for which PHP's targetRule
                # -> scopeIcon dictionary actually contains an icon.
                selected_level = None
                selected_rule = None
                for level in (9, 6, 3):
                    value = str(datacron.get("level_" + str(level)) or "")
                    if ":" not in value:
                        continue
                    target_rule = value.split(":", 1)[1].strip().lower()
                    scope_icon = datacron_icons.get(target_rule)
                    if scope_icon:
                        datacron["scopeIcon"] = scope_icon
                        selected_level = level
                        selected_rule = target_rule
                        break

                golog.log(
                    "INFO",
                    "TW_DATACRON_ICON id=%s selected_level=%s target_rule=%s scope_icon=%s"
                    % (datacron.get("id"), selected_level, selected_rule,
                       datacron.get("scopeIcon"))
                )
                team["datacron"] = datacron

    golog.log("INFO", "TW_STATUS_TIMING stage=complete seconds=%.3f" % (time.perf_counter() - timing_start))
    return ret_dict

async def get_tw_active_players(guild_id, force_update, allyCode=None):
    guild_result = await get_guild_data_from_id(
        guild_id, force_update, allyCode=allyCode, category="TW_COMMAND",
        output_format="protobuf", return_proto=True
    )
    if guild_result[0] != 0:
        return 1, guild_result[1], None
    _ec, _et, dict_guild, guild_proto = guild_result

    # Keep the legacy guild snapshot in the returned rpc field, while reading
    # all TW/member fields from protobuf to avoid dict-based processing.
    if guild_proto is not None:
        if not guild_proto.territoryWarStatus:
            return 0, "", {
                "active": [], "inactive": [], "round": None,
                "roundEndTs": None, "rpc": {"guild": dict_guild}
            }

        dict_members = {
            member.playerId: member.playerName
            for member in guild_proto.member
        }
        list_active_players = []
        battle_status = guild_proto.territoryWarStatus[0]
        for member in battle_status.optedInMember:
            if member.memberId in dict_members:
                list_active_players.append(dict_members[member.memberId])

        list_inactive_players = [
            member.playerName for member in guild_proto.member
            if member.playerName not in list_active_players
        ]

        # Registration has no awayGuild yet; its start time is encoded in
        # instanceId. Other phases expose currentRound/currentRoundEndTime.
        if battle_status.HasField("awayGuild"):
            tw_round = battle_status.currentRound
            tw_round_end_ts = int(battle_status.currentRoundEndTime)
        else:
            tw_round = -1
            attack_start_ts = int(battle_status.instanceId.split(":")[1][1:])
            tw_round_end_ts = attack_start_ts - 24 * 3600 * 1000
    else:
        # JSON fallback for an RPC server that did not return protobuf.
        tw_status = dict_guild.get("territoryWarStatus", [])
        if not tw_status:
            return 0, "", {
                "active": [], "inactive": [], "round": None,
                "roundEndTs": None, "rpc": {"guild": dict_guild}
            }

        dict_members = {
            member["playerId"]: member["playerName"]
            for member in dict_guild.get("member", [])
        }
        battle_status = tw_status[0]
        list_active_players = [
            dict_members[member["memberId"]]
            for member in battle_status.get("optedInMember", [])
            if member["memberId"] in dict_members
        ]
        list_inactive_players = [
            member["playerName"] for member in dict_guild.get("member", [])
            if member["playerName"] not in list_active_players
        ]
        if "awayGuild" in battle_status:
            tw_round = battle_status["currentRound"]
            tw_round_end_ts = int(battle_status["currentRoundEndTime"])
        else:
            tw_round = -1
            attack_start_ts = int(battle_status["instanceId"].split(":")[1][1:])
            tw_round_end_ts = attack_start_ts - 24 * 3600 * 1000

    return 0, "", {
        "active": list_active_players,
        "inactive": list_inactive_players,
        "round": tw_round,
        "roundEndTs": tw_round_end_ts,
        "rpc": {"guild": dict_guild}
    }

async def deploy_tb(txt_allyCode, zone_id, requested_defIds):

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+txt_allyCode \
            +", "+zone_id \
            +", "+str(requested_defIds) \
            +" from "+str(calling_func))

    # transform list of defId (LOBOT) into unit id (dkh65_TR-CxrT5jk547)
    # The reduced ROSTER category contains the player identity and roster
    # needed here. Keep the protobuf transport and normalize its typed message
    # to the existing dictionary shape used by the deployment logic.
    err_code, err_txt, player_proto = await get_extplayer_data(
        txt_allyCode, category="ROSTER", output_format="protobuf"
    )
    if err_code != 0:
        golog.log("ERR", err_txt)
        return 1, "Erreur en récupérant les infos joueur de "+txt_allyCode
    dict_player = MessageToDict(player_proto)

    player_name = dict_player["name"]
    player_id = dict_player["playerId"]
    roster_units = dict_player["rosterUnit"]

    now_ms = int(time.time() * 1000)
    era_definitions = godata.get("era_definition.json") or []
    era_unit_base_ids = set()
    for era_definition in era_definitions:
        try:
            start_time_ms = int(era_definition["startTimeMs"])
            end_time_ms = int(era_definition["endTimeMs"])
        except (KeyError, TypeError, ValueError):
            continue
        if start_time_ms <= now_ms <= end_time_ms:
            era_unit_base_ids.update(era_definition.get("eraUnitId", []))
    golog.log(
        "INFO",
        "TB_DEPLOY_DEBUG stage=roster_loaded player=%s roster_count=%d requested_count=%d active_era_unit_count=%d active_era_unit_base_ids=%r requested_sample=%r"
        % (
            player_name,
            len(roster_units),
            len(requested_defIds),
            len(era_unit_base_ids),
            sorted(era_unit_base_ids),
            requested_defIds[:30],
        )
    )

    # Build the candidate list using the player's roster instance IDs.
    # DeployUnitsTarget.unitId and TerritoryPlayerUnitStatus.unitId both refer
    # to these same roster instance IDs (not the unit definition/base ID).
    requested_defId_set = set(requested_defIds)
    list_unit_ids = []
    roster_id_by_defId = {}
    era_units_skipped = []
    for unit in roster_units:
        full_defId = unit["definitionId"]
        defId = full_defId.split(":")[0]
        if defId in era_unit_base_ids:
            era_units_skipped.append(defId)
            continue
        if defId in requested_defId_set:
            unit_id = unit["id"]
            list_unit_ids.append(unit_id)
            roster_id_by_defId.setdefault(defId, []).append(unit_id)

    golog.log(
        "INFO",
        "TB_DEPLOY_DEBUG stage=era_units_filtered skipped_count=%d skipped_definition_ids=%r"
        % (len(era_units_skipped), sorted(set(era_units_skipped)))
    )

    golog.log(
        "INFO",
        "TB_DEPLOY_DEBUG stage=roster_matched requested_definitions=%d matched_count=%d "
        "duplicate_unit_ids=%d matched_unit_ids_sample=%r"
        % (
            len(requested_defId_set),
            len(list_unit_ids),
            len(list_unit_ids) - len(set(list_unit_ids)),
            list_unit_ids[:20],
        )
    )
    if len(list_unit_ids) == 0:
        return 1, "Plus rien à déployer"

    # Remove already deployed units
    err_code, err_txt, dict_guild = await get_guild_data_from_ac(
        txt_allyCode, False, category="TB_COMMAND")

    if err_code != 0:
        golog.log("ERR", err_txt)
        return 1, "Erreur en récupérant les infos guilde de "+txt_allyCode

    dict_zone_states = {}
    prev_score = 0
    for tb in dict_guild["territoryBattleStatus"]:
        if tb["selected"]:
            tb_id = tb["instanceId"]
            for zone in tb["conflictZoneStatus"]:
                zone_status = zone["zoneStatus"]
                if "commandState" in zone["zoneStatus"]:
                    dict_zone_states[zone_status["zoneId"]] = zone_status["commandState"]
                else:
                    dict_zone_states[zone_status["zoneId"]] = 'NOCOMMAND'
            deployed_unit_status = tb.get("playerStatus", {}).get("unitStatus", [])
            deployed_unit_ids = {
                unit["unitId"]
                for unit in deployed_unit_status
                if unit.get("unitId")
            }
            candidate_unit_ids = set(list_unit_ids)
            already_deployed_ids = candidate_unit_ids & deployed_unit_ids
            list_unit_ids = [
                unit_id for unit_id in list_unit_ids
                if unit_id not in deployed_unit_ids
            ]
            golog.log(
                "INFO",
                "TB_DEPLOY_DEBUG stage=already_deployed tb_id=%s status_count=%d "
                "candidate_count=%d removed_count=%d removed_sample=%r"
                % (
                    tb_id,
                    len(deployed_unit_status),
                    len(candidate_unit_ids),
                    len(already_deployed_ids),
                    sorted(already_deployed_ids)[:20],
                )
            )
            for mapstat in tb["currentStat"]:
                if mapstat["mapStatId"] == "summary":
                    for player_stat in mapstat["playerStat"]:
                        if player_stat["memberId"] == player_id:
                            prev_score = int(player_stat["score"])

        if zone_id in dict_zone_states:
            knownCommandState = dict_zone_states[zone_id]
        else:
            knownCommandState = None
            return 1, "zone_id "+zone_id+" is not part of opened zones "+str(dict_zone_states)

    if len(list_unit_ids) == 0:
        golog.log(
            "INFO",
            "TB_DEPLOY_DEBUG stage=final_list candidate_count=0; all matching roster units are already deployed"
        )
        return 1, "Plus rien à déployer"

    golog.log(
        "INFO",
        "TB_DEPLOY_DEBUG stage=final_list remaining_count=%d remaining_unit_ids_sample=%r"
        % (len(list_unit_ids), list_unit_ids[:30])
    )

    # RPC REQUEST for deployTB
    url = "http://localhost:8000/deployTB"
    params = {"allyCode": txt_allyCode,
              "tb_id": tb_id,
              "zone_id": zone_id,
              "cmd_state": knownCommandState,
              "unit_ids": list_unit_ids}
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "POST deployTB status="+str(resp.status))
                if resp.status==200:
                    #normale case
                    resp_json = await(resp.json())
                elif resp.status==201:
                    return 1, "ERR: rien à déployer"
                else:
                    return 1, "Erreur en déployant les unités en BT - code="+str(resp.status)

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"

    if resp_json!=None and "err_code" in resp_json:
        return 1, resp_json["err_txt"]

    return 0, "Déploiement OK de "+str(len(list_unit_ids))+" unités en " + zone_id

##################
# IN: teams = [{"zone_id": zone_id, "requested_defIds": , "datacron_id": }, ...]
async def deploy_tw(guild_id, txt_allyCode, teams, progress_callback=None,
                    preflight_complete_callback=None):
    """
    Deploy a batch  of teams by using a list
    of team dictionaries. Each batch item contains zone_id,
    requested_defIds, and optional datacron_id. Roster and guild/TW status
    are fetched once for the entire batch.
    """
    dict_unitsList = godata.get("unitsList_dict.json")
    timing_start = time.perf_counter()
    golog.log("INFO", "stage=preflight_start allyCode=%s teams=%d" % (txt_allyCode, len(teams)))

    # Player roster and guild/TW state are independent RPC reads. Fetch them
    # concurrently so preflight latency is bounded by the slower request.
    player_start = time.perf_counter()
    guild_start = player_start
    golog.log("INFO", "stage=player_data_start")
    golog.log("INFO", "stage=guild_data_start")

    player_result, guild_result = await asyncio.gather(
        get_extplayer_data(
            txt_allyCode, "ROSTER", output_format="protobuf"
        ),
        get_guild_data_from_ac(
            txt_allyCode, False, category="TW_COMMAND", persist=False,
            output_format="protobuf", return_proto=True, return_dict=False
        )
    )

    player_err_code, player_err_txt, player_proto = player_result
    golog.log("INFO", "stage=player_data_complete seconds=%.3f total_seconds=%.3f" % (time.perf_counter() - player_start, time.perf_counter() - timing_start))
    if player_err_code != 0:
        golog.log("ERR", player_err_txt)
        return (1, "Erreur en se connectant au compte " + txt_allyCode, 0, None)

    guild_err_code, guild_err_txt, _unused_guild_dict, guild_proto = guild_result
    golog.log("INFO", "stage=guild_data_complete seconds=%.3f total_seconds=%.3f" % (time.perf_counter() - guild_start, time.perf_counter() - timing_start))
    if guild_err_code != 0:
        golog.log("ERR", guild_err_txt)
        return (1, "Erreur en récupérant les infos guilde de " + txt_allyCode, 0, None)
    if guild_proto is None:
        golog.log("ERR", "TW_COMMAND guild RPC did not return a protobuf payload")
        return (1, "Erreur en récupérant les infos guilde de " + txt_allyCode, 0, None)

    # Keep both RPC payloads typed throughout the deployment preflight.
    player_name = player_proto.name

    roster_by_def_id = {}
    for unit in player_proto.rosterUnit:
        def_id = unit.definitionId.split(":")[0]
        roster_by_def_id[def_id] = unit

    if not guild_proto.territoryWarStatus:
        return (1, "Pas de GT en cours", 0, None)

    tw = guild_proto.territoryWarStatus[0]
    tw_id = tw.instanceId
    if not tw.HasField("playerStatus"):
        return (1, "ERR: " + player_name + " n'a pas rejoint la GT", 0, None)

    zone_command_states = {}
    if tw.HasField("homeGuild"):
        for zone in tw.homeGuild.conflictStatus:
            if not zone.HasField("zoneStatus"):
                continue
            zone_status = zone.zoneStatus
            if zone_status.HasField("commandState"):
                zone_command_states[zone_status.zoneId] = (
                    Rpc.TerritoryZoneCommandState.Name(zone_status.commandState)
                )

    used_unit_ids = {
        unit.unitId for unit in tw.playerStatus.unitStatus
        if unit.HasField("unitId")
    }
    prepared_teams = []
    batch_unit_ids = set()
    for index, team in enumerate(teams, start=1):
        if not isinstance(team, dict):
            return (1, "Équipe invalide à la position " + str(index), 0, None)
        team_zone_id = team.get("zone_id")
        team_def_ids = team.get("requested_defIds")
        team_datacron_id = team.get("datacron_id")
        if team_datacron_id not in (None, "") and (
                not isinstance(team_datacron_id, str) or len(team_datacron_id) != 22
                or not all(ch.isalnum() or ch in "_-" for ch in team_datacron_id)):
            return (1, "Datacron ID invalide pour l'équipe " + str(index), 0, None)
        if not isinstance(team_zone_id, str) or not team_zone_id:
            return (1, "Zone GT invalide pour l'équipe " + str(index), 0, None)
        if not isinstance(team_def_ids, list) or not team_def_ids:
            return (1, "Liste d'unités invalide pour l'équipe " + str(index), 0, None)

        list_unit_ids = []
        team_combatType = None
        for defId in team_def_ids:
            if defId not in roster_by_def_id or defId not in dict_unitsList:
                return (1, "ERR: unité inconnue ou absente du roster: " + str(defId), 0, None)
            roster_unit = roster_by_def_id[defId]
            unit_id = roster_unit.id
            if unit_id in used_unit_ids or unit_id in batch_unit_ids:
                return (1, "ERR: " + player_name + " a déjà déployé ou sélectionné " + defId, 0, None)
            list_unit_ids.append(defId + ":" + str(unit_id) + ":" +
                                 str(roster_unit.currentLevel) + ":" +
                                 str(roster_unit.currentTier))
            batch_unit_ids.add(unit_id)

            unit_combatType = dict_unitsList[defId]["combatType"]
            if team_combatType is None or team_combatType == unit_combatType:
                team_combatType = unit_combatType
            else:
                golog.log("ERR", "Mixing chars and ships")
                return (1, "ERR: ne pas mélanger persos et vaisseaux svp", 0, None)

        if team_combatType == 1 and len(list_unit_ids) != 5:
            return (1, "ERR: il faut exactement 5 persos", 0, None)
        if team_combatType == 2 and len(list_unit_ids) < 4:
            return (1, "ERR: il faut au moins 4 vaisseaux", 0, None)

        prepared_teams.append({
            "zone_id": team_zone_id,
            "list_unit_ids": list_unit_ids,
            "team_combatType": team_combatType,
            "datacron_id": team_datacron_id,
            "def_ids": team_def_ids,
        })

    # The current deployTW RPC accepts one team per request. All expensive
    # roster/guild reads are shared; only the actual deployment calls repeat.
    if preflight_complete_callback is not None:
        try:
            await preflight_complete_callback()
        except Exception as error:
            golog.log("WAR", "TW preflight progress callback failed: " + str(error))

    completed = 0
    for team in prepared_teams:
        team_zone_id = team["zone_id"]
        params = {
            "allyCode": txt_allyCode,
            "tw_id": tw_id,
            "zone_id": team_zone_id,
            "cmd_state": zone_command_states.get(team_zone_id),
            "list_units": team["list_unit_ids"],
            "fleet_mode": team["team_combatType"] == 2,
        }
        if team["datacron_id"] not in (None, ""):
            params["datacron_id"] = team["datacron_id"]

        try:
            async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
                async with session.post("http://localhost:8000/deployTW", data=json_dumps(params)) as resp:
                    golog.log("DBG", "POST deployTW status=" + str(resp.status))
                    if resp.status == 200:
                        resp_json = await resp.json()
                    else:
                        err_txt = "Erreur en posant une def de GT - code=" + str(resp.status)
                        return (1, err_txt, completed, latestTWstatus if completed else None)
        except asyncio.exceptions.TimeoutError:
            err_txt = "Timeout lors de la requete RPC, merci de ré-essayer"
            return (1, err_txt, completed, latestTWstatus if completed else None)
        except aiohttp.client_exceptions.ServerDisconnectedError:
            err_txt = "Erreur lors de la requete RPC, merci de ré-essayer"
            return (1, err_txt, completed, latestTWstatus if completed else None)
        except aiohttp.client_exceptions.ClientConnectorError:
            err_txt = "Erreur lors de la requete RPC, merci de ré-essayer"
            return (1, err_txt, completed, latestTWstatus if completed else None)

        if resp_json is not None and "err_code" in resp_json:
            err_txt = resp_json["err_txt"]
            return (1, err_txt, completed, latestTWstatus if completed else None)

        completed += 1
        latestTWstatus = resp_json

        golog.log("INFO", "Deployed TW team for allyCode " + txt_allyCode +
                  " in zone " + team_zone_id + " (" + str(len(team["list_unit_ids"])) + " units)")
        if progress_callback is not None:
            first_def_id = team["def_ids"][0]
            first_unit_name = dict_unitsList.get(first_def_id, {}).get("name", first_def_id)
            try:
                await progress_callback(completed, len(prepared_teams), first_unit_name)
            except Exception as error:
                # The browser may have disconnected after the game accepted
                # this team. Return the latest confirmed game status so the
                # caller can still persist it before ending the operation.
                golog.log("WAR", "TW deployment progress stream interrupted after "
                          + str(completed) + " team(s): " + str(error))
                return (1, "La connexion avec la page a été interrompue", completed, latestTWstatus)

    return (0,
            "Déploiement OK de " + str(completed) + " équipe(s) pour " + player_name,
            completed,
            latestTWstatus)

################################################
# IN: zone_id = tb3_mixed_phase03_conflict01
# IN: platoon_id = tb3-platoon-5
# IN: requested_defIds = ['HERASYNDULLA', 'MACEWINDU']
# OUT: err_code = 0 > no/partial/all units deployed
# OUT: err_code = 1 > error
# OUT: err_code = 2 > not the correct round
################################################
async def platoon_tb(
        txt_allyCode,
        zone_id,
        platoon_id,
        requested_defIds,
        preload=False,
        round=None,
        dict_player=None,
        disable_rpc_call=False):

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO",
            "START ("+txt_allyCode \
            +", "+zone_id \
            +", "+platoon_id \
            +", "+str(requested_defIds) \
            +", preload="+str(preload) \
            +", disable_rpc_call="+str(disable_rpc_call)+")" \
            +" from "+str(calling_func))

    # get player roster
    if dict_player is None:
        #ext player is enough to get unit IDs
        err_code, err_txt, dict_player = await get_extplayer_data(txt_allyCode)
        if err_code != 0:
            golog.log("ERR", err_txt)
            return 1, "Erreur en se connectant au compte "+txt_allyCode+": "+err_txt, None

    player_name = dict_player["name"]
    dict_roster = {} # this dict may be used with defId or unit ID as a key
    for unit in dict_player["rosterUnit"]:
        unit_id = unit["id"]
        full_defId = unit["definitionId"]
        defId = full_defId.split(":")[0]
        dict_roster[defId] = unit
        dict_roster[unit_id] = unit

    # get guild tb info, including player deployed units
    # use CACHE data to speed up the command, with the risk that another player deploys
    # the same unit at the same place
    err_code, err_txt, dict_guild = await get_guild_data_from_ac(
        txt_allyCode, False, category="TB_COMMAND"
    )
    if err_code != 0:
        golog.log("ERR", err_txt)
        return (100 if err_code == 100 else 1), "Erreur en récupérant les infos guilde de "+txt_allyCode+": "+err_txt, None

    if not "territoryBattleStatus" in dict_guild:
        return 2, "Pas de BT en cours", None

    for tb in dict_guild["territoryBattleStatus"]:
        if tb["selected"]:
            break
    tb_id = tb["instanceId"]

    if tb["currentRound"] == 0:
        return 2, "La BT n'est pas commencée", {"currentRound": 0}
    elif not round is None and round != tb["currentRound"]:
        return 2, "La BT n'est pas dans la bonne phase", {"currentRound": tb["currentRound"]}

    # 1/ identify all units that may be deployed in this platoon
    # look for the required unitDefId, in the right zone
    # then take first occurrence not taken,
    # and remember the squad id
    toDeploy_defIds = [] # this list is used to check if the unit
                         # is already deployed by the player
    alreadyDeployed_defIds = [] # units requested for deployment and already correctly deployed
    dict_defId_squad = {} #key=defId / value = squad_id
    platoon_deployed_count = 0
    for reconZone in tb["reconZoneStatus"]:
        if reconZone["zoneStatus"]["zoneId"] != zone_id:
            continue
        for platoon in reconZone["platoon"]:
            if platoon["id"] != platoon_id:
                continue
            for squad in platoon["squad"]:
                squad_id = squad["id"]
                for unit in squad["unit"]:
                    unit_defId = unit["unitIdentifier"].split(':')[0]
                    if unit["memberId"] != "":
                        # Count every occupied slot in the platoon, regardless of squad/player.
                        platoon_deployed_count += 1

                        # Mark unit as already deployed in this platoon
                        if unit_defId in requested_defIds:
                            alreadyDeployed_defIds.append(unit_defId)

                        continue
                    if unit_defId in requested_defIds and not unit_defId in toDeploy_defIds:
                        toDeploy_defIds.append(unit_defId)
                        dict_defId_squad[unit_defId] = squad_id

    golog.log("DBG", toDeploy_defIds)

    # 2/ then remove units already deployed by the player (platoon or else)
    playerUsed_defIds = [] # units requested for deployment but already deployed
    if "playerStatus" in tb:
        if "unitStatus" in tb["playerStatus"]:
            for unit in tb["playerStatus"]["unitStatus"]:
                unit_id = unit["unitId"]
                golog.log("DBG", unit_id)
                golog.log("DBG", unit_id in dict_roster)
                if unit_id in dict_roster:
                    unit_defId = dict_roster[unit_id]["definitionId"].split(':')[0]
                    golog.log("DBG", unit_defId)
                    if unit_defId in toDeploy_defIds:
                        playerUsed_defIds.append(unit_defId)
                        toDeploy_defIds.remove(unit_defId)

    golog.log("DBG", playerUsed_defIds)
    golog.log("DBG", toDeploy_defIds)

    # Preload mode reserves a maximum of 14 occupied unit slots for this
    # entire platoon, across all squads. Prioritize units in caller-provided order.
    if preload:
        available_slots = max(0, 14 - platoon_deployed_count)
        deployable_defIds = set(toDeploy_defIds)

        #Next line ensures the uits are selected by order of the input list
        # as it is the priority order (rare units first)
        toDeploy_defIds = [
            unit_defId for unit_defId in requested_defIds
            if unit_defId in deployable_defIds
        ][:available_slots]

    if len(toDeploy_defIds) == 0:
        golog.log("DBG", "len(toDeploy_defIds) == 0")
        return 0, "", {"noneedToDeploy_defIds": [],
                       "playerUsed_defIds": playerUsed_defIds,
                       "alreadyDeployed_defIds": alreadyDeployed_defIds,
                       "deployed_defIds": toDeploy_defIds}

    noneedToDeploy_defIds = []
    for unit_defId in requested_defIds:
        if (not unit_defId in toDeploy_defIds) \
            and (not unit_defId in playerUsed_defIds):

            noneedToDeploy_defIds.append(unit_defId)

    golog.log("DBG", toDeploy_defIds)

    list_id_squad = []
    for unit_defId in toDeploy_defIds:
        unit_id = dict_roster[unit_defId]["id"]
        squad_id = dict_defId_squad[unit_defId]
        list_id_squad.append([unit_id, squad_id])

    # RPC REQUEST for platoonsTB
    url = "http://localhost:8000/platoonsTB"
    params = {"allyCode": txt_allyCode,
              "tb_id": tb_id,
              "zone_id": zone_id,
              "platoon_id": platoon_id,
              "units": list_id_squad}
    req_data = json_dumps(params)
    golog.log("DBG", "POST "+url+" "+str(params))
    if not disable_rpc_call:
        try:
            async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
                async with session.post(url, data=req_data) as resp:
                    golog.log("DBG", "POST platoonsTB status="+str(resp.status))
                    if resp.status != 200:
                        golog.log("ERR", "TB platoon RPC returned HTTP "+str(resp.status))
                        return 502, "Deployment backend error", None
                    try:
                        resp_json = await resp.json()
                    except (ValueError, aiohttp.ContentTypeError):
                        golog.log("ERR", "TB platoon RPC returned an invalid response")
                        return 502, "Deployment backend error", None

        except asyncio.TimeoutError:
            golog.log("ERR", "TB platoon RPC request timed out")
            return 504, "Deployment backend timeout", None
        except aiohttp.ClientError as error:
            golog.log("ERR", "TB platoon RPC connection failed: "+str(error))
            return 502, "Deployment backend error", None

        if resp_json is not None and "err_code" in resp_json:
            golog.log("ERR", "TB platoon RPC reported a deployment error")
            return 502, "Deployment backend error", None

    return 0, "", {"noneedToDeploy_defIds": noneedToDeploy_defIds,
                   "playerUsed_defIds": playerUsed_defIds,
                   "alreadyDeployed_defIds": alreadyDeployed_defIds,
                   "deployed_defIds": toDeploy_defIds,
                   "rpc": {"dict_player": dict_player}
                   }

async def update_K1_players():
    url = "http://localhost:8000/gacleaderboard"
    params = {"ga_rank": "KYBER1"}
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "gacleaderboard status="+str(resp.status))
                if resp.status==200:
                    resp_json = await(resp.json())
                else:
                    return 1, "Cannot get gacleaderboard data from RPC", None

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    if resp_json!=None and "err_code" in resp_json:
        return 1, resp_json["err_txt"], None

    gacleaderboard_json = resp_json
    #Loop through plalers and add/update them
    for player in gacleaderboard_json["leaderboard"]["player"]:
        await go.load_player(player["id"], 1, False)

async def get_coliseum_guild_status(guild_id, force_update=0, allyCode=None):
    err_c, err_t, \
    bot_allyCode, \
    use_cache_data, \
    retryAuth = await get_connection_parameters(guild_id, force_update, allyCode)

    if err_c != 0:
        return err_c, err_t, None

    #Launch HTTP request
    url = "http://localhost:8000/guildcoliseum"
    params = {"allyCode": bot_allyCode,
              "use_cache_data": use_cache_data,
              "retryAuth": retryAuth}
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("DBG", "guildcoliseum status="+str(resp.status))
                if resp.status==200:
                    if use_cache_data:
                        cache_json = await(resp.json())
                        cache_ts = cache_json["timestamp"]
                        resp_json = cache_json["data"]
                    else:
                        resp_json = await(resp.json())
                elif resp.status==401:
                    return 401, "authentication failed", None
                else:
                    return 1, "Cannot get guildcoliseum data from RPC", None

    except asyncio.exceptions.TimeoutError as e:
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer", None

    if resp_json!=None and "err_code" in resp_json:
        return 1, resp_json["err_txt"], None

    guildcoliseum_json = resp_json

    return 0, "", guildcoliseum_json

####################################################
# IN: guild ID
# OUT: {"player name": [gnd attacks, gnd victories, ship attacks, ship victories, defense], ...}
####################################################
async def get_tw_participation(
        guild_id, force_update, allyCode=None, dict_guild=None):
    # The caller (go.twrappel) already fetched the TW_COMMAND guild snapshot.
    # Reuse it and retrieve only TW channel events. Calling get_guild_rpc_data
    # here would redundantly fetch guild data and also request TB mapstats and
    # Coliseum status, neither of which is needed for TW participation.
    if dict_guild is None:
        # Keep the helper backward-compatible for any future caller that does
        # not provide a guild snapshot.
        err_code, err_txt, rpc_data = await get_guild_rpc_data(
            guild_id, ["TW"], force_update, allyCode=allyCode,
            guild_output_format="protobuf", event_output_format="protobuf"
        )
        if err_code != 0:
            golog.log("ERR", err_txt)
            return err_code, err_txt, None
        dict_guild = rpc_data[0]
    else:
        # First protobuf transport pilot: migrate only go.twrappel's TW events.
        # Other event consumers keep the default JSON contract until migrated.
        err_code, err_txt, _ = await get_event_data(
            dict_guild, ["TW"], force_update, allyCode=allyCode,
            output_format="protobuf"
        )
        if err_code != 0:
            golog.log("ERR", err_txt)
            return err_code, err_txt, None

    # Use the latest TW registered for this guild, just like the TW history
    # page, and aggregate the persisted events by player/event/zone.
    query = (
        "SELECT players.name, tw_events.event_type, tw_events.zone_id, COUNT(*) "
        "FROM tw_events "
        "JOIN tw_history ON tw_history.id=tw_events.tw_id "
        "JOIN players ON players.playerId=tw_events.author_id "
        "WHERE tw_history.id=("
        "    SELECT id FROM tw_history "
        "    WHERE guild_id=%s "
        "    ORDER BY start_date DESC, id DESC LIMIT 1"
        ") "
        "AND players.guildId=%s "
        "AND tw_events.event_type IN ('DEPLOY', 'SQUADLOCKED', 'SQUADDEFEATED') "
        "GROUP BY players.allyCode, players.name, tw_events.event_type, tw_events.zone_id"
    )
    try:
        db_events = await connect_mysql.get_table_async(query, (guild_id, guild_id))
    except Exception as e:
        golog.log("ERR", "Unable to read TW events from database: " + str(e))
        return 1, "Erreur lors de la lecture des événements de GT en base", None

    dict_participation = {} # {"player name": [gnd attacks, gnd victories, ship attacks, ship victories, defense], ...}
    ship_zones = {
        "tw_jakku01_phase03_conflict01",
        "tw_jakku01_phase04_conflict01"
    }

    for player_name, event_type, zone_id, event_count in (db_events or []):
        if player_name not in dict_participation:
            dict_participation[player_name] = [0, 0, 0, 0, 0]

        is_ship_fight = zone_id in ship_zones
        event_count = int(event_count)

        if event_type == "DEPLOY":
            dict_participation[player_name][4] += event_count
        elif event_type == "SQUADLOCKED":
            if is_ship_fight:
                dict_participation[player_name][2] += event_count
            else:
                dict_participation[player_name][0] += event_count
        elif event_type == "SQUADDEFEATED":
            if is_ship_fight:
                dict_participation[player_name][3] += event_count
            else:
                dict_participation[player_name][1] += event_count

    return 0, "", dict_participation

########################################
# get_raid_status
# get status of current raid
# OUT: raid_id: None / "kraytdragon"
# OUT: expire_time: 169123456000
# OUT: list_inactive_players: ["Karcot", "MolEliza", ...]
# OUT: rpc: {"dict_guild": dict_guild}
########################################
async def get_raid_status(guild_id, target_percent, force_update, allyCode=None, ignored_allyCodes=[]):
    ec, et, dict_guild = await get_guild_data_from_id(
        guild_id, force_update, allyCode=allyCode, category="RAID_COMMAND"
    )
    if ec!=0:
        return None, None, [], 0, 0, None

    #Get dict to transform player ID into player object
    dict_members_by_id={}
    for member in dict_guild["member"]:
        dict_members_by_id[member["playerId"]] = member

    #Get raid data
    raid_id=None
    if "raidStatus" in dict_guild:
        for raidStatus in dict_guild["raidStatus"]:
            raid_id = raidStatus["raidId"]
            cur_raid = raidStatus

    if raid_id == None:
        return None, None, [], 0, 0, None

    #Build dict for members, by playerId
    dict_raid_members_by_id={}
    for member in raidStatus["raidMember"]:
        dict_raid_members_by_id[member["playerId"]] = member

    #Get raid estimates from WookieBot
    query = "SELECT playerId, players.allyCode, score FROM players\n"
    query+= "LEFT JOIN raid_estimates ON raid_estimates.allyCode = players.allyCode\n"
    query+= "AND raid_name='"+raid_id+"'"
    query+= "JOIN guilds ON guilds.id = players.guildId\n"
    query+= "WHERE guilds.id='"+guild_id+"'\n"
    golog.log("DBG", query)
    db_data = connect_mysql.get_table(query)
    if db_data==None:
        # running without estimates is still possible
        db_data = []

    #Enrich dict for members
    for line in db_data:
        player_id = line[0]
        player_ac = str(line[1])
        player_score = line[2]
        if player_id in dict_members_by_id:
            dict_members_by_id[player_id]["allyCode"] = player_ac
            if player_score != None:
                dict_members_by_id[player_id]["estimatedScore"] = player_score

    #Get generic progress about the raid
    expire_time = int(raidStatus["expireTime"])
    raid_join_time = int(raidStatus["joinPeriodEndTimeMs"])
    guild_score = int(raidStatus["guildRewardScore"])

    list_inactive_players = []
    if target_percent==0:
        potential_score = None
    else:
        potential_score = guild_score

    for member_id in dict_members_by_id:
        member = dict_members_by_id[member_id]
        if int(member["guildJoinTime"])*1000 >= (raid_join_time-48*3600*1000):
            #player joined after start of raid -48h
            golog.log("DBG", member["playerName"]+" is ignored as joined the guild too late for the raid")
            continue

        if member["allyCode"] in ignored_allyCodes:
            #player to ignore
            continue

        if member_id in dict_raid_members_by_id:
            score = int(dict_raid_members_by_id[member_id]["memberProgress"])
        else:
            #If the member if not in the raid status,
            # consider he has not played
            score = 0

        if "estimatedScore" in member:
            estimated_score = dict_members_by_id[member_id]["estimatedScore"]
            status_txt = str(int(score/100000)/10)+"/"+str(int(estimated_score/100000)/10)+"M"
        else:
            #no estimate, can only check that the player has done something
            estimated_score = 0
            status_txt = "Aucun combat"

        if score==0 and target_percent==0:
            #this is not enough
            list_inactive_players.append({"name": member["playerName"], "status": status_txt})
        elif score <= estimated_score*target_percent/100:
            #this is not enough
            list_inactive_players.append({"name": member["playerName"], "status": status_txt})
            potential_score += estimated_score*target_percent/100 - score

    return raid_id, expire_time, list_inactive_players, guild_score, potential_score, {"dict_guild": dict_guild}

async def update_unit_mods(unit_id, equipped_mods, unequipped_mods, txt_allyCode, session=None):
    url = "http://localhost:8000/updateMods"
    params = {"allyCode": txt_allyCode,
              "unit_id": unit_id, # this the unit ID('sjhf56FTFt'), not the definition ID ('ACKBAR')
              "equipped_mods": equipped_mods,
              "unequipped_mods": unequipped_mods}
    req_data = json_dumps(params)
    request_started = time.perf_counter()

    async def _send_update(client):
        async with client.post(url, data=req_data) as resp:
            elapsed = time.perf_counter() - request_started
            golog.log("DBG", "updateMods status="+str(resp.status))
            if resp.status == 200:
                try:
                    payload = await resp.json()
                except (ValueError, aiohttp.ContentTypeError) as e:
                    performance_monitor.record_duration("rpc.updateMods.invalid_response", elapsed, error=True)
                    golog.log("ERR", "UPDATE_MODS_INVALID_RESPONSE unit=%s error=%s" % (unit_id, repr(e)))
                    return 1, "ERR: réponse JSON invalide du serveur RPC"
                if not isinstance(payload, dict):
                    performance_monitor.record_duration("rpc.updateMods.invalid_response", elapsed, error=True)
                    golog.log("ERR", "UPDATE_MODS_INVALID_RESPONSE unit=%s payload_type=%s" % (unit_id, type(payload).__name__))
                    return 1, "ERR: réponse inattendue du serveur RPC"
                if "err_code" in payload:
                    err_code = payload.get("err_code")
                    err_txt = payload.get("err_txt", "Erreur de modification des mods")
                    inventory_full = (
                        str(err_code) == "9"
                        or err_txt == "STAT_MOD_ERROR_MOD_STORAGE_FULL_KEY"
                    )
                    performance_monitor.record_duration("rpc.updateMods.game_error", elapsed, error=True)
                    if inventory_full:
                        performance_monitor.record_duration("rpc.updateMods.inventory_full", elapsed, error=True)
                    golog.log(
                        "WAR",
                        "UPDATE_MODS_GAME_ERROR unit=%s code=%s inventory_full=%s added=%d removed=%d"
                        % (unit_id, err_code, inventory_full, len(equipped_mods), len(unequipped_mods))
                    )
                    return err_code, err_txt
                performance_monitor.record_duration("rpc.updateMods.game_success", elapsed)
                return 0, payload
            if resp.status == 201:
                performance_monitor.record_duration("rpc.updateMods.empty_operation", elapsed, error=True)
                return 1, "ERR: il faut au moins un mod à ajouter ou à supprimer"
            performance_monitor.record_duration("rpc.updateMods.http_error", elapsed, error=True)
            golog.log(
                "WAR",
                "UPDATE_MODS_HTTP_ERROR unit=%s status=%s added=%d removed=%d"
                % (unit_id, resp.status, len(equipped_mods), len(unequipped_mods))
            )
            return 1, "ERR during RPC updateMods - code "+str(resp.status)

    try:
        if session is None:
            async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as client:
                result, payload = await _send_update(client)
        else:
            result, payload = await _send_update(session)

    except asyncio.exceptions.TimeoutError:
        performance_monitor.record_duration(
            "rpc.updateMods.transport_error", time.perf_counter() - request_started, error=True
        )
        return 1, "Timeout lors de la requete RPC, merci de ré-essayer"
    except (aiohttp.client_exceptions.ServerDisconnectedError,
            aiohttp.client_exceptions.ClientConnectorError,
            aiohttp.client_exceptions.ClientError) as e:
        performance_monitor.record_duration(
            "rpc.updateMods.transport_error", time.perf_counter() - request_started, error=True
        )
        golog.log("WAR", "UPDATE_MODS_TRANSPORT_ERROR unit=%s error=%s" % (unit_id, type(e).__name__))
        return 1, "Erreur lors de la requete RPC, merci de ré-essayer"

    if result != 0:
        return result, payload
    return 0, ""

async def reveal_stat_mods(list_mods, txt_allyCode):
    return await generic_rpc_call(
                    "revealMods",
                    {"allyCode": txt_allyCode,
                    "list_mods": list_mods})

async def upgrade_level_mods(list_mods, target_level, txt_allyCode):
    return await generic_rpc_call(
                    "levelMods",
                    {"allyCode": txt_allyCode,
                    "list_mods": list_mods,
                    "mod_level": target_level})

async def get_metadata():
    return await generic_rpc_call(
                    "metadata",
                    {},
                    return_data=True)

async def get_shard(allyCode_txt, shard_type):
    return await generic_rpc_call(
                    "shardleaderboard",
                    {"allyCode": txt_allyCode, "shard_type": shard_type},
                    return_data=True)

async def set_zoneOrder(
        guild_id,
        map_id,
        zone_id,
        zone_msg,
        zone_cmd,
        zone_instance,
        allyCode=None,
        session=None):

    if allyCode == None:
        dict_bot_accounts = await get_dict_bot_accounts()

        if not guild_id in dict_bot_accounts:
            return 1, "Ce serveur discord n'a pas de warbot"

        islocked = (dict_bot_accounts[guild_id]['locked_since']!=None)
        if islocked:
            err_msg = "the connected account is being used... cannot launch request"
            golog.log("WAR", err_msg)
            return 1, err_msg

        bot_allyCode = dict_bot_accounts[guild_id]["allyCode"]
    else:
        bot_allyCode = allyCode

    golog.log("DBG", "connected account for "+guild_id+" is "+bot_allyCode)

    params = {"allyCode": bot_allyCode,
              "map_id": map_id,
              "zone_id": zone_id,
              "zone_msg": zone_msg,
              "zone_cmd": zone_cmd}

    if zone_instance is not None:
        params["zone_instance"] = zone_instance

    return await generic_rpc_call("zoneOrder", params)

async def bronzium_open(txt_allyCode):
    return await generic_rpc_call("bronzium", {"allyCode": txt_allyCode})

async def sell_mods(list_mods, txt_allyCode):
    return await generic_rpc_call("sellMods", {"allyCode": txt_allyCode, "list_mods": list_mods})

async def promote_mod(mod_id, txt_allyCode, mod_session=None):
    params = {"allyCode": txt_allyCode, "mod_id": mod_id}
    if not mod_session is None:
        params["mod_session"] = mod_session
    return await generic_rpc_call("promoteMod", params)

async def upgrade_tier_mod(mod_id, txt_allyCode, mod_session=None):
    params = {"allyCode": txt_allyCode, "mod_id": mod_id}
    if not mod_session is None:
        params["mod_session"] = mod_session
    return await generic_rpc_call("tierMod", params)

######################################
# Get guild connected accounts
async def get_guild_connected_accounts(guild_id):
    query = "SELECT allyCode FROM players "
    query+= "WHERE guildId='"+guild_id+"'"
    golog.log("DBG", query)
    db_data = await connect_mysql.get_column_async(query)
    if db_data==None:
        list_allyCodes = []
    else:
        list_allyCodes = [str(ac) for ac in db_data]

    params = {"list_allyCodes": list_allyCodes}
    return await generic_rpc_call("auth_check", params, return_data=True)

##################################
# specific error messages in case of error codes
# from the RPC server
rpc_call_errcodes = {
        "sellMods": {
            201: "ERR: il faut au moins un mod à vendre"
            },
        "levelMods": {
            201: "ERR: il faut au moins un mod à monter"
            },
        "revealMods": {
            201: "ERR: il faut au moins un mod à révéler"
            },
        }

#####################################
# Generic RPC call, preventing to copy/paste
# the code every tome there is a new RPC path
async def generic_rpc_call(
        rpc_path,
        params,
        return_data=False):

    golog.log("INFO", "START ("+rpc_path+", "+str(params)+", return_data="+str(return_data)+")")

    url = "http://localhost:8000/"+rpc_path
    req_data = json_dumps(params)
    try:
        async with aiohttp.ClientSession(trace_configs=[_rpc_trace_config]) as session:
            async with session.post(url, data=req_data) as resp:
                golog.log("INFO", rpc_path+" status="+str(resp.status))
                if resp.status==200:
                    resp_json = await(resp.json())

                elif rpc_path in rpc_call_errcodes and resp.status in rpc_call_errcodes[rpc_path]:
                    return (1, rpc_call_errcodes[rpc_path][resp.status]) + ((None,) if return_data else ())
                else:
                    try:
                        error_json = await resp.json(content_type=None)
                    except (ValueError, aiohttp.ContentTypeError):
                        error_json = {}
                    error_txt = error_json.get("err_txt") if isinstance(error_json, dict) else None
                    if not error_txt:
                        if resp.status == 504:
                            error_txt = "Délai dépassé lors de la communication avec le serveur SWGOH (timeout)."
                        elif resp.status == 502:
                            error_txt = "Erreur de communication avec le serveur SWGOH (passerelle)."
                        else:
                            error_txt = "Erreur HTTP " + str(resp.status) + " du serveur RPC."
                    result = (1, error_txt + " Merci de ré-essayer.")
                    return result + ((None,) if return_data else ())

    except asyncio.exceptions.TimeoutError as e:
        return (1, "Timeout lors de la requete RPC, merci de ré-essayer") + ((None,) if return_data else ())

    except aiohttp.client_exceptions.ServerDisconnectedError as e:
        return (1, "Erreur lors de la requete RPC, merci de ré-essayer") + ((None,) if return_data else ())

    except aiohttp.client_exceptions.ClientConnectorError as e:
        return (1, "Erreur lors de la requete RPC, merci de ré-essayer") + ((None,) if return_data else ())

    if resp_json!=None and "err_code" in resp_json:
        return (resp_json["err_code"], resp_json["err_txt"]) + ((None,) if return_data else ())

    if return_data:
        return 0, "", resp_json
    else:
        return 0, ""

