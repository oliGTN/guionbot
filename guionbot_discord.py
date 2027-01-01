# -*- coding: utf-8 -*-
# Source --> https://realpython.com/how-to-make-a-discord-bot-python/
# CERTIFICATE_VERIFY_FAILED --> https://github.com/Rapptz/discord.py/issues/4159

# Standard library
import asyncio
import datetime
import hashlib
import difflib
import locale
import logging
import os
import re
import sys
import time
import traceback
import urllib
import service_monitor
import monitoring_alerts
import zipfile

from io import BytesIO
from json import dumps as json_dumps, load as json_load, loads as json_loads

# Third-party libraries
import aiohttp
import discord
import requests

from discord import Activity, ActivityType, DMChannel, File, Intents, Message, MessageReference, User
from discord import app_commands
from discord import errors as discorderrors
from discord.ext import commands, tasks
from pytz import timezone
from texttable import Texttable

# GuionBot modules
import bot_command_ownership
import bot_commands
import config
import connect_gsheets
import connect_mysql
import connect_rpc
import data
import emojis
import get_mysql
import go
import golog
import goutils
import manage_events
import manage_mods
import player_cache
import performance_monitor
import portraits
import register
import shard_mysql
import statq
import update_mysql

# GuionBot helpers
from cmd_q import (
    add_command_to_queue,
    display_command_queue,
    islocked_bot,
    lock_bot,
    remove_command_from_queue,
    unlock_bot,
)
from discord_interactions import (
    finish_cancelable_progress,
    start_cancelable_progress,
)
from semaphores import acquire_sem, list_semaphores, release_sem
from swgoh_mod_optimizer_fast import optimize_mods_from_profile, profile_from_my_progress

# Generic configuration
TOKEN = config.DISCORD_BOT_TOKEN
ADMIN_GUILD = discord.Object(id=config.ADMIN_SERVER_ID)
guild_timezone=timezone(config.GUILD_TIMEZONE)
bot_uptime=datetime.datetime.now(guild_timezone)
MAX_MSG_SIZE = 1900 #keep some margin for extra formating characters
bot_test_mode = False
bot_background_tasks = True
bot_on_message = True
bot_admin_only_mode = False

## Shared runtime state

#Global variables that may change during execution
latestLocalizationBundleVersion = ""
latestGamedataVersion = ""

##############################################################
# Class: MyClient
# Description: the bot client, enabling basic bot and slash commands
##############################################################
class MyCommandTree(app_commands.CommandTree):
    async def _call(self, interaction: discord.Interaction):
        started = time.perf_counter()
        failed = False
        command = getattr(interaction, "command", None)
        try:
            return await super()._call(interaction)
        except Exception:
            failed = True
            raise
        finally:
            command_name = getattr(command, "qualified_name", None) or getattr(command, "name", None) or "unknown"
            performance_monitor.record_duration(
                "discord.slash." + command_name.replace(" ", ".")[:60],
                time.perf_counter() - started,
                error=failed,
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # test-admin is an exclusive admin-only instance: never execute
        # application commands (including autocomplete) from other users.
        user_id = str(interaction.user.id)
        is_admin = user_id in config.GO_ADMIN_IDS.split()
        if bot_admin_only_mode and not is_admin:
            command_name = getattr(interaction, "command", None)
            command_name = getattr(command_name, "qualified_name", None) or interaction.data.get("name", "unknown")
            golog.log(
                "INFO",
                "TEST MODE - ignored application interaction "
                + str(command_name)
                + " from user "
                + user_id
                + " (pid "
                + str(os.getpid())
                + ")"
            )
            return False

        # Both production and development receive the same application command.
        # Only the instance holding the admin user's active lease may execute it.
        if is_admin:
            return await bot_command_ownership.should_process_command(
                interaction.user.id
            )
        return True


class MyClient(commands.Bot):
    def __init__(self, *, command_prefix: list, intents: discord.Intents):
        super().__init__(
            command_prefix=command_prefix,
            intents=intents,
            tree_cls=MyCommandTree
        )

#create bot
intents = Intents.all()
intents.members = True
intents.presences = True
intents.message_content = True
bot = MyClient(command_prefix=['go.', 'Go.', 'GO.'], intents=intents)


class DiscordDiagnosticFilter(logging.Filter):
    """Keep Discord gateway logs focused on connection and heartbeat diagnostics."""

    _interesting = re.compile(
        r"gateway|websocket|heartbeat|resume|reconnect|disconnect|closed|closing|"
        r"shard|connection|identify|invalid session|session",
        re.IGNORECASE,
    )

    def filter(self, record):
        if record.levelno >= logging.WARNING:
            return True

        message = record.getMessage()

        # discord.py logs every dispatched Gateway payload at DEBUG when
        # discord.gateway is enabled. These high-volume event dumps (typing,
        # presence updates, message events, etc.) are not connection diagnostics.
        if "WebSocket Event:" in message:
            return False

        return bool(self._interesting.search(message))


def configure_discord_diagnostics():
    """Route useful discord.py connection diagnostics to the service journal."""
    formatter = logging.Formatter(
        "%(asctime)s:%(levelname)s:%(name)s: %(message)s",
        datefmt="%Y/%m/%d %H:%M:%S",
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    handler.addFilter(DiscordDiagnosticFilter())

    for logger_name, level in (
        ("discord.gateway", logging.DEBUG),
        ("discord.client", logging.INFO),
    ):
        logger = logging.getLogger(logger_name)
        logger.setLevel(level)
        logger.propagate = False
        logger.addHandler(handler)


configure_discord_diagnostics()


class AdminCommandOwnedElsewhere(commands.CheckFailure):
    """This admin user's commands are currently owned by another bot instance."""


async def command_ownership_check(ctx):
    user_id = str(ctx.author.id)
    is_admin = user_id in config.GO_ADMIN_IDS.split()
    if bot_admin_only_mode and not is_admin:
        golog.log(
            "INFO",
            "TEST MODE - ignored prefix command "
            + (ctx.command.qualified_name if ctx.command else "unknown")
            + " from user "
            + user_id
            + " (pid "
            + str(os.getpid())
            + ")"
        )
        raise commands.CheckFailure("Test-admin instance only accepts administrator commands")

    if not is_admin:
        return True

    if not await bot_command_ownership.should_process_command(ctx.author.id):
        raise AdminCommandOwnedElsewhere()

    return True


# Global prefix-command check: covers commands invoked normally and via reactions.
bot.add_check(command_ownership_check)

# Performance monitoring for prefix commands: measures command execution, including errors.
async def _performance_command_before(ctx):
    ctx._performance_command_started = time.perf_counter()

async def _performance_command_after(ctx):
    started = getattr(ctx, "_performance_command_started", None)
    if started is not None:
        performance_monitor.record_duration(
            "discord.command." + (ctx.command.qualified_name if ctx.command else "unknown"),
            time.perf_counter() - started,
        )
        ctx._performance_command_started = None

bot.before_invoke(_performance_command_before)
bot.after_invoke(_performance_command_after)


list_tw_opponent_msgIDs: list[tuple[User, list[tuple[Message, list[int]]]]] = []

dict_platoons_previously_done = {} #Empy set
# Latest event state discovered by a successful fresh EVENT_SYNC refresh.
dict_guild_event_state = {}

##############################################################
#                                                            #
#                  FONCTIONS                                 #
#                                                            #
##############################################################

##############################################################
# Function: bot_loop_60secs
# Parameters: none
# Purpose: cette fonction est exécutée toutes les 60 secondes
# Output: none
##############################################################
async def check_locked_bots_60secs(bot):
    golog.log("INFO", "START loop")
    t_start = time.time()

    ########################
    # look for inactive bots
    # this is done before RPC update because RPC updates takes more than 
    # one minute and then the mod(now, period) is never 0
    try:
        query = "SELECT guild_bots.guild_id, allyCode, locked_since, lock_when_played, "\
                "timestampdiff(HOUR, locked_since, CURRENT_TIMESTAMP) AS delta_hours "\
                "FROM guild_bots "\
                "LEFT JOIN events ON events.type='bot_locked_reminder' "\
                "AND events.guild_id=guild_bots.guild_id "\
                "AND events.event_id=CONCAT('ELAPSED:', timestampdiff(HOUR, locked_since, CURRENT_TIMESTAMP)) "\
                "WHERE NOT isnull(locked_since) AND isnull(event_id) "\
                "AND NOT isnull(allyCode) "\
                "AND timestampdiff(HOUR, locked_since, CURRENT_TIMESTAMP)>0 "

        golog.log("INFO", query)
        db_data = await connect_mysql.get_table_async(query)
        golog.log("INFO", "Required bot_locked_reminder db_data: "+str(db_data))
        if not db_data==None:
            for guild_bot in db_data:
                guild_id = guild_bot[0]
                allyCode = guild_bot[1]
                locked_since = guild_bot[2]
                lock_when_played = guild_bot[3]
                delta_hours = guild_bot[4]
                if lock_when_played:
                    #player account, do not re-activate it, just warn
                    await send_alert_to_bot_owner(guild_id, locked_since=locked_since)

                    #and log the reminder event
                    query = "INSERT INTO events(type, guild_id, event_id) "\
                            "VALUES('bot_locked_reminder', '"+guild_id+"','ELAPSED:"+str(delta_hours)+"') "
                    golog.log("DBG", query)
                    await connect_mysql.simple_execute_async(query)

                else:
                    #bot account, re-activate it
                    query = "UPDATE guild_bots SET locked_since=null "\
                            "WHERE allyCode="+str(allyCode)
                    golog.log("DBG", query)
                    await connect_mysql.simple_execute_async(query)

    except Exception as e:
        golog.log(
            "ERR",
            "".join(traceback.format_exception(
                type(e), e, e.__traceback__
            ))
        )
        if not bot_test_mode:
            await monitoring_alerts.notify("loop:check_locked_bots_60secs", "Background task failure: check_locked_bots_60secs", repr(e), severity="warning", threshold=3)

    t_end = time.time()
    golog.log("INFO", "END loop ("+str(int(t_end-t_start))+" secs)")

#Create semaphores at module level
MAX_CONCURRENT_RPC = 5

async def update_rpc_60secs(bot):
    golog.log("INFO", "START loop")
    t_start = time.time()

    rpc_semaphore_60secs = asyncio.Semaphore(MAX_CONCURRENT_RPC)

    # Keep task-state rows in sync with guild_bots when a guild is newly
    # configured after the one-time schema migration.
    await connect_mysql.simple_execute_async(
        "INSERT IGNORE INTO guild_task_schedule "
        "(guild_id, task_name, last_success_at, next_run_at) "
        "SELECT guild_id, 'rpc_refresh', "
        "NOW(), DATE_ADD(FROM_UNIXTIME(ROUND(UNIX_TIMESTAMP(NOW()) / 60 / period, 0) * 60 * period), INTERVAL period MINUTE) "
        "FROM guild_bots"
    )
    await connect_mysql.simple_execute_async(
        "INSERT IGNORE INTO guild_task_schedule (guild_id, task_name, next_run_at) "
        "SELECT guild_id, task_name, NOW() FROM guild_bots "
        "CROSS JOIN ("
        "SELECT 'tb_status' AS task_name UNION ALL SELECT 'tb_alerts' "
        "UNION ALL SELECT 'tb_platoons' UNION ALL SELECT 'tw_status' "
        "UNION ALL SELECT 'guild_logs'"
        ") task_names"
    )

    #######################################################################
    # UPDATE RPC data
    #
    # Update when the time since last update is greater than the period 
    # and the time is rounded.
    # (15 min bots are updated only at :00, :15, :30...)
    #
    # THe JOIN players ensures that the bot account is still in the right guild
    query = "SELECT guild_bots.guild_id "\
            "FROM guild_bots "\
            "JOIN players ON guild_bots.allyCode=players.allyCode AND guild_bots.guild_id=players.guildId "\
            "JOIN guild_task_schedule task ON task.guild_id=guild_bots.guild_id "\
            "AND task.task_name='rpc_refresh' "\
            "WHERE timestampdiff(MINUTE, task.last_success_at, CURRENT_TIMESTAMP)>=(guild_bots.period-1) "\
            "AND isnull(guild_bots.locked_since) "\
            "AND mod(minute(CURRENT_TIMESTAMP), guild_bots.period)=0 "\
            "AND NOT isnull(guild_bots.allyCode) "
    golog.log("DBG", query)
    db_query_started = time.perf_counter()
    db_data = await connect_mysql.get_column_async(query)
    golog.log(
        "INFO",
        f"RPC_UPDATE_TIMING stage=select_due_guilds "
        f"seconds={time.perf_counter() - db_query_started:.3f} "
        f"guild_count={len(db_data) if db_data else 0}"
    )
    golog.log("DBG", "db_data: "+str(db_data))

    async def process_rpc_update(guild_id, guild_bots):
        semaphore_wait_started = time.perf_counter()
        try:
            async with rpc_semaphore_60secs:
                semaphore_wait = time.perf_counter() - semaphore_wait_started
                update_started = time.perf_counter()
                try:
                    ec, et = await update_rpc_data(
                        guild_id,
                        guild_bots=guild_bots
                    )
                finally:
                    update_duration = time.perf_counter() - update_started
                    golog.log(
                        "INFO",
                        f"RPC_UPDATE_TIMING guild={guild_id} "
                        f"stage=update_rpc_data seconds={update_duration:.3f} "
                        f"semaphore_wait={semaphore_wait:.3f}",
                        identifier=guild_id
                    )

            if ec == 401:
                await connect_rpc.lock_bot_account(guild_id)
                await send_alert_to_bot_owner(guild_id)

            elif ec != 0 and not bot_test_mode:
                await monitoring_alerts.notify("rpc-update:"+str(guild_id), "Repeated RPC update errors", "["+guild_id+"] "+str(et), severity="warning", threshold=3)

            return guild_id, ec, et

        except Exception as error:
            error_detail = traceback.format_exc()
            golog.log(
                "ERR",
                f"[{guild_id}] {error_detail}"
            )
            # Exceptions must follow the same alert path as returned RPC
            # errors. Reuse the per-guild key so both failure types are
            # deduplicated and escalated together after three occurrences.
            if not bot_test_mode:
                try:
                    await monitoring_alerts.notify(
                        "rpc-update:" + str(guild_id),
                        "Repeated RPC update errors",
                        "[" + str(guild_id) + "] "
                        + repr(error) + "\n"
                        + error_detail[-1200:],
                        severity="warning",
                        threshold=3
                    )
                except Exception:
                    golog.log(
                        "ERR",
                        f"[{guild_id}] Failed to send RPC update exception alert: "
                        + traceback.format_exc()
                    )
            return guild_id, -1, "exception"

    if db_data:
        guild_bots = await connect_rpc.get_dict_bot_accounts()
        results = await asyncio.gather(
            *(process_rpc_update(guild_id, guild_bots) for guild_id in db_data)
        )

        # Persist RPC refresh status in the common per-guild task table.
        # guild_bots.period remains the single interval configuration.
        for guild_id, ec, et in results:
            if ec == 0:
                query = (
                    "UPDATE guild_task_schedule task "
                    "JOIN guild_bots bot ON bot.guild_id=task.guild_id "
                    "SET task.last_run_at=CURRENT_TIMESTAMP, "
                    "task.last_success_at=FROM_UNIXTIME("
                    "ROUND(UNIX_TIMESTAMP(NOW()) / 60 / bot.period, 0) * 60 * bot.period"
                    "), "
                    "task.next_run_at=DATE_ADD(FROM_UNIXTIME("
                    "ROUND(UNIX_TIMESTAMP(NOW()) / 60 / bot.period, 0) * 60 * bot.period"
                    "), INTERVAL bot.period MINUTE), "
                    "task.task_state='active', task.last_error=NULL "
                    "WHERE task.guild_id='"+guild_id+"' "
                    "AND task.task_name='rpc_refresh'"
                )
            else:
                safe_error = str(et or "RPC refresh failed").replace("'", "''")[:2000]
                query = (
                    "UPDATE guild_task_schedule "
                    "SET last_run_at=CURRENT_TIMESTAMP, "
                    "task_state='error', last_error='"+safe_error+"' "
                    "WHERE guild_id='"+guild_id+"' "
                    "AND task_name='rpc_refresh'"
                )
            golog.log("DBG", query)
            await connect_mysql.simple_execute_async(query)
    #fin code chatGPT

    t_end = time.time()
    golog.log("INFO", "END loop ("+str(int(t_end-t_start))+" secs)")

##############################################################
# Per-guild task status helpers
##############################################################
async def record_guild_task_status(guild_id, task_name, state="active", error=None):
    """Persist task execution state using guild_bots.period as its cadence."""
    safe_error = str(error)[:2000] if error else None
    query = (
        "UPDATE guild_task_schedule task "
        "JOIN guild_bots bot ON bot.guild_id=task.guild_id "
        "SET task.last_run_at=CURRENT_TIMESTAMP, "
        "task.last_success_at=IF(%s='error', task.last_success_at, CURRENT_TIMESTAMP), "
        "task.next_run_at=IF(%s='active', DATE_ADD(FROM_UNIXTIME("
        "ROUND(UNIX_TIMESTAMP(NOW()) / 60 / bot.period, 0) * 60 * bot.period"
        "), INTERVAL bot.period MINUTE), NULL), "
        "task.task_state=%s, task.last_error=%s "
        "WHERE task.guild_id=%s AND task.task_name=%s"
    )
    await connect_mysql.simple_execute_async(
        query, (state, state, state, safe_error, guild_id, task_name)
    )


async def update_tb_platoon_monitoring(guild_id, force_update=-1, suppress_alerts=False):
    global dict_platoons_previously_done
    try:
        if not guild_id in dict_platoons_previously_done:
            dict_platoons_previously_done[guild_id] = {}

        err_code, err_txt, ret_data = await connect_rpc.get_actual_tb_platoons(guild_id, force_update)

        if err_code != 0:
            golog.log("DBG", "["+guild_id+"] "+str(err_txt))
            dict_platoons_previously_done[guild_id] = {}
            return err_code, err_txt
        else:
            tb_id = ret_data["tb_id"]
            tbs_round = ret_data["round"]
            dict_platoons_done = ret_data["platoons"]

            await update_mysql.update_tb_platoons(guild_id, tb_id, tbs_round, dict_platoons_done)

            # A completed platoon is unexpected when its strategy requested
            # pre-filling only. Missing strategy rows are treated as Full,
            # matching the TB strategy fallback used elsewhere in GuionBot.
            query = (
                "SELECT z.zone_name, s.recon1_full, s.recon2_full, "
                "s.recon3_full, s.recon4_full, s.recon5_full, s.recon6_full "
                "FROM tb_zones AS z "
                "JOIN tb_history AS h ON h.id=z.tb_id "
                "JOIN tb_strategy AS s ON s.tb_id=z.tb_id "
                "AND s.zone_id=z.zone_id AND s.round=z.round "
                "WHERE h.tb_id=%s AND h.guild_id=%s AND z.round=%s"
            )
            strategy_rows = await connect_mysql.get_table_async(
                query, (tb_id, guild_id, tbs_round)
            )
            platoons_requested_prefill = set()
            for strategy_row in strategy_rows or []:
                zone_name = strategy_row[0]
                zone_platoons_prefill = []
                for platoon_index, full_strategy in enumerate(strategy_row[1:], 1):
                    # NULL/missing strategy values use the established Full
                    # fallback. Handle both numeric 0 and string "0" as
                    # Prefill; bool("0") would incorrectly evaluate to True.
                    if full_strategy is None:
                        is_full = True
                    elif isinstance(full_strategy, str):
                        normalized_strategy = full_strategy.strip().lower()
                        if normalized_strategy in ("0", "false", "no", "prefill"):
                            is_full = False
                        elif normalized_strategy in ("1", "true", "yes", "full"):
                            is_full = True
                        else:
                            is_full = True
                            golog.log(
                                "WARN",
                                "[" + guild_id + "] Unknown platoon strategy value "
                                + repr(full_strategy) + " for "
                                + str(zone_name) + "-" + str(platoon_index)
                                + "; defaulting to Full"
                            )
                    else:
                        is_full = bool(full_strategy)

                    if not is_full:
                        platoon_name = str(zone_name) + "-" + str(platoon_index)
                        platoons_requested_prefill.add(platoon_name)
                        zone_platoons_prefill.append(platoon_name)

                if str(zone_name) == "ROTE4-DS":
                    golog.log(
                        "INFO",
                        "[" + guild_id + "] TB prefill strategy diagnostic: "
                        + "zone=" + str(zone_name)
                        + " raw_values=" + repr(strategy_row[1:])
                        + " value_types=" + repr(tuple(type(value).__name__ for value in strategy_row[1:]))
                        + " prefill_platoons=" + repr(zone_platoons_prefill)
                    )

            golog.log(
                "INFO",
                "[" + guild_id + "] TB prefill strategy loaded: rows="
                + str(len(strategy_rows or []))
                + " prefill_platoons=" + repr(sorted(platoons_requested_prefill))
            )

            golog.log("DBG", "["+guild_id+"] Current state of platoon filling: "+str(dict_platoons_done))
            golog.log("INFO", "["+guild_id+"] End of parsing for actual platoons for TB: round " + tbs_round)
            new_allocation_detected = False
            dict_msg_platoons = {}
            for territory_platoon in dict_platoons_done:
                current_progress = compute_platoon_progress(dict_platoons_done[territory_platoon])
                #golog.log("DBG", "["+guild_id+"] Progress of platoon "+territory_platoon+": "+str(current_progress))
                if not territory_platoon in dict_platoons_previously_done[guild_id]:
                    #If the territory was not already detected, then all allocation within that territory are new
                    for character in dict_platoons_done[territory_platoon]:
                        for player in dict_platoons_done[territory_platoon][character]:
                            if player != '':
                                #golog.log("INFO", "["+guild_id+"] New platoon allocation: " + territory_platoon + ":" + character + " by " + player)
                                new_allocation_detected = True

                    if current_progress == 1:
                        territory = territory_platoon[:-1]
                        territory_full_count = compute_territory_progress(dict_platoons_done, territory)
                        territory_display = territory.split("-")[1]
                        if not territory_display in dict_msg_platoons:
                            dict_msg_platoons[territory_display] = [0, []]
                        dict_msg_platoons[territory_display][0] = territory_full_count
                        dict_msg_platoons[territory_display][1].append(territory_platoon)

                else:
                    for character in dict_platoons_done[territory_platoon]:
                        if not character in dict_platoons_previously_done[guild_id][territory_platoon]:
                            for player in dict_platoons_done[territory_platoon][character]:
                                if player != '':
                                    #golog.log("INFO", "["+guild_id+"] New platoon allocation: " + territory_platoon + ":" + character + " by " + player)
                                    new_allocation_detected = True
                        else:
                            for player in dict_platoons_done[territory_platoon][character]:
                                if not player in dict_platoons_previously_done[guild_id][territory_platoon][character]:
                                    if player != '':
                                        #golog.log("INFO", "["+guild_id+"] New platoon allocation: " + territory_platoon + ":" + character + " by " + player)
                                        new_allocation_detected = True

                    previous_progress = compute_platoon_progress(dict_platoons_previously_done[guild_id][territory_platoon])
                    if current_progress == 1 and previous_progress < 1:
                        territory = territory_platoon[:-1]
                        territory_full_count = compute_territory_progress(dict_platoons_done, territory)
                        territory_display = territory.split("-")[1]
                        if not territory_display in dict_msg_platoons:
                            dict_msg_platoons[territory_display] = [0, []]
                        dict_msg_platoons[territory_display][0] = territory_full_count
                        dict_msg_platoons[territory_display][1].append(territory_platoon)

            #if not new_allocation_detected:
                #golog.log("INFO", "["+guild_id+"] No new platoon allocation")
        
            for territory_display in dict_msg_platoons:
                territory_full_count = dict_msg_platoons[territory_display][0]
                list_platoons = dict_msg_platoons[territory_display][1]

                if territory_full_count == 6:
                    msg = '\N{WHITE HEAVY CHECK MARK}'
                else:
                    msg = ''
                if len(list_platoons) <= 1:
                    msg += "Nouveau peloton "
                    msg += list_platoons[0]
                    msg += " qui atteint 100% ("
                else:
                    msg += "Nouveaux pelotons "
                    for territory_platoon in list_platoons:
                        msg += territory_platoon + " + "
                    msg = msg[:-3]
                    msg += " qui atteignent 100% ("
                msg += territory_display+": "+str(territory_full_count)+"/6)"
                unexpected_prefill_completions = [
                    platoon for platoon in list_platoons
                    if platoon in platoons_requested_prefill
                ]
                golog.log(
                    "INFO",
                    "[" + guild_id + "] TB prefill completion matching: "
                    + "completed=" + repr(list_platoons)
                    + " matched=" + repr(unexpected_prefill_completions)
                )
                if unexpected_prefill_completions:
                    msg += (
                        " ⚠️ **Attention : pré-remplissage demandé par la stratégie, "
                        "mais peloton(s) complété(s) : "
                        + ", ".join(unexpected_prefill_completions)
                        + ".**"
                    )
                if not suppress_alerts:
                    golog.log("INFO", "["+guild_id+"]"+msg)
                    await send_alert_to_echocommanders(guild_id, msg)

            dict_platoons_previously_done[guild_id] = dict_platoons_done.copy()

        return 0, ""
    except Exception as e:
        golog.log("ERR", "["+guild_id+"]"+traceback.format_exc())
        if not bot_test_mode:
            await monitoring_alerts.notify(
                "task:tb_platoons", "Background task failure: TB platoon monitoring",
                "["+guild_id+"] "+repr(e), severity="warning", threshold=3
            )
        return -1, str(e)


##############################################################
# Function: bot_loop_60minutes
# Parameters: none
# Purpose: high level monitoring, every 6 hours
# Output: none
##############################################################
async def bot_loop_60minutes(bot):
    global latestLocalizationBundleVersion
    global latestGamedataVersion

    golog.log("INFO", "START loop")
    t_start = time.time()

    try:
        #REFRESH and CLEAN CACHE DATA FROM SWGOH API
        err_code, err_txt = go.manage_disk_usage()

        if err_code > 0:
            await monitoring_alerts.notify("disk-management", "Disk management error", str(err_txt), severity="critical")

    except Exception as e:
        # on_command_error runs after the command callback has unwound, so
        # format_exc() often returns "NoneType: None" here. Use the exception
        # passed by discord.py to retain the actual command traceback.
        error_traceback = "".join(traceback.format_exception(
            type(e), e, e.__traceback__
        ))
        golog.log("ERR", error_traceback)
        if not bot_test_mode:
            await monitoring_alerts.notify("loop:bot_loop_60minutes", "Background task failure: bot_loop_60minutes", "["+guild_id+"] "+repr(e), severity="warning", threshold=3)

    # Check metadata. This RPC has no allyCode parameter.
    ec, et, metadata = await connect_rpc.get_metadata()
    if ec != 0 or not isinstance(metadata, dict):
        golog.log("ERR", f"Unable to retrieve RPC metadata: {et}")
        t_end = time.time()
        golog.log("INFO", "END loop ("+str(int(t_end-t_start))+" secs)")
        return

    LocalizationBundleVersion = metadata["latestLocalizationBundleVersion"]
    golog.log("INFO", "LocalizationBundleVersion="+LocalizationBundleVersion)
    if LocalizationBundleVersion != latestLocalizationBundleVersion \
        and latestLocalizationBundleVersion != "":

        if not bot_test_mode:
            await monitoring_alerts.notify(
                "swgoh-localization-version",
                "New LocalizationBundle detected",
                "New LocalizationBundle version: " + LocalizationBundleVersion,
                severity="info"
            )
    latestLocalizationBundleVersion = LocalizationBundleVersion

    GamedataVersion = metadata["latestGamedataVersion"]
    golog.log("INFO", "GamedataVersion="+GamedataVersion)
    if GamedataVersion != latestGamedataVersion \
        and latestGamedataVersion != "":

        if not bot_test_mode:
            await monitoring_alerts.notify(
                "swgoh-gamedata-version",
                "New GameData version detected",
                "New GameData version: " + GamedataVersion,
                severity="info"
            )
    latestGamedataVersion = GamedataVersion
    
    t_end = time.time()
    golog.log("INFO", "END loop ("+str(int(t_end-t_start))+" secs)")


################################################
# IN: platoon_content = {'Greef Karga': ['Dark Cds'], 'Yoda Ermite': ['Dark Cds', 'Toto234'], ...}
# OUT: % of progress
################################################
def compute_platoon_progress(platoon_content):
    all_allocations = [item for sublist in platoon_content.values() for item in sublist]
    real_allocations = [x for x in all_allocations if x != '']
    return len(real_allocations) / len(all_allocations)

################################################
# IN: dict_platoons = {"ROTE1-LS-1": {'Greef Karga': ['Dark Cds'],...}, "ROTE1-DS-1": ...}
# IN: territory = "ROTE1-LS-"
# OUT: [0 - 6]
################################################
def compute_territory_progress(dict_platoons, territory):
    count = 0
    for i_platoon in range(1,7):
        platoon = territory + str(i_platoon)
        platoon_progress = compute_platoon_progress(dict_platoons[platoon])
        if platoon_progress == 1:
            count += 1
    return count

##############################################################
# Function: send_alert_to_bot_owner
# Parameters: guild_id - le id of the guild associated to the warbot
# Purpose: send a message to the owner of the bot account
#          to warn him that the warbot has stopped
# Output: None
##############################################################
async def send_alert_to_bot_owner(guild_id, locked_since=None):
    ec, et, bot_infos = await get_mysql.get_warbot_info_from_guild(guild_id)
    if ec != 0:
        return

    discord_id = bot_infos["discord_id"]
    guild_name = bot_infos["guild_name"]
    if discord_id == None:
        return

    member = bot.get_user(int(discord_id))
    channel = await member.create_dm()

    if locked_since==None:
        message = "Le warbot de "+guild_name+" a été arrêté car tu as joué. Tape `go.bot.enable` pour le relancer"
    else:
        time_txt = locked_since.strftime("%H:%M")
        message = "Le warbot de "+guild_name+" a été arrêté à "+time_txt+" (CET). Tape `go.bot.enable` pour le relancer"
    golog.log("INFO", message)
    await channel.send(message)

##############################################################
# Function: monitoring_alerts
# Parameters: message (string), message to be sent
# Purpose: send a message to bot admins. Only once, then the admin has to
#          stop/start the bot for a new message to be allowed
# Output: None
##############################################################
##############################################################
# Function: send_alert_to_echocommanders
# Parameters: message (string), message to be sent
# Purpose: send a message to Echobot admins.
# Output: None
##############################################################
async def send_alert_to_echocommanders(guild_id, message):
    golog.log("DBG", "guild_id="+guild_id+", message="+message)
    if bot_test_mode:
        pass  # Do not send test-mode EchoStation notifications to the production monitoring channel
    else:
        ec, et, warbot_infos = await get_mysql.get_warbot_info_from_guild(guild_id)
        if ec != 0:
            await ctx.send('ERR: commande non utilisable Pour cette guilde')
            return

        golog.log("INFO", warbot_infos)
        tbChanOut_id = warbot_infos["tbChanOut_id"]
        tbRoleOut_id = int(warbot_infos.get("tbRoleOut_id") or 0)
        guild_name = warbot_infos["guild_name"]
        server_id = warbot_infos["server_id"]

        if tbChanOut_id != 0:
            tb_channel = bot.get_channel(tbChanOut_id)
            try:
                await tb_channel.send("["+guild_name+"]"+ message)
            except discorderrors.Forbidden as e:
                golog.log("WAR", "["+guild_name+"] Cannot send message to "+str(tbChanOut_id))

        if tbRoleOut_id:
            server = bot.get_guild(int(server_id)) if server_id else None
            if server is None:
                golog.log("WAR", "server "+str(server_id)+" not found > cannot send alert to echocommanders")
            else:
                role = server.get_role(tbRoleOut_id)
                if role is None:
                    golog.log("WAR", "TB output role "+str(tbRoleOut_id)+" not found on server "+str(server_id))
                else:
                    for member in role.members:
                        channel = await member.create_dm()
                        try:
                            await channel.send("["+guild_name+"]"+ message)
                        except discorderrors.Forbidden:
                            golog.log("WAR", "["+guild_name+"] Cannot send DM to "+member.name)

class TBAlertView(discord.ui.View):
    """Persistent controls attached to each TB deployment alert DM."""

    def __init__(self, alert_id, threshold_m, alert_version):
        super().__init__(timeout=None)
        close_button = discord.ui.Button(
            label="Gérer les zones",
            style=discord.ButtonStyle.secondary,
            custom_id="tbalert:close:" + str(alert_id) + ":" + str(alert_version)
        )
        close_button.callback = self.open_zone_manager
        reset_button = discord.ui.Button(
            label="Nouvelle alerte à " + str(max(1, (int(threshold_m) + 1) // 2)) + "M",
            style=discord.ButtonStyle.primary,
            custom_id="tbalert:reset:" + str(alert_id) + ":" + str(alert_version)
        )
        reset_button.callback = self.reset_alert
        self.add_item(close_button)
        self.add_item(reset_button)
        self.alert_id = int(alert_id)
        self.alert_version = int(alert_version)

    async def open_zone_manager(self, interaction: discord.Interaction):
        # Acknowledge before any database access; Discord's deadline is three seconds.
        await interaction.response.defer(
            ephemeral=interaction.guild is not None,
            thinking=True
        )
        row = await connect_mysql.get_line_async(
            "SELECT guild_id, tb_id, tb_round, alert_sent, alert_version "
            "FROM tb_alert_state WHERE id=%s "
            "AND EXISTS (SELECT 1 FROM tb_alert_recipients "
            "WHERE alert_id=%s AND user_id=%s)",
            (self.alert_id, self.alert_id, int(interaction.user.id))
        )
        if row is None or not row[3] or int(row[4]) != self.alert_version:
            await interaction.edit_original_response(
                content="Cette alerte n'est plus active.", view=None
            )
            return

        guild_id, tb_id, tb_round, _, _ = row
        zone_rows = await connect_mysql.get_table_async(
            "SELECT z.zone_id, z.zone_name, z.cmdCmd, z.cmdMsg "
            "FROM tb_history AS h "
            "JOIN tb_zones AS z ON z.tb_id=h.id "
            "WHERE h.guild_id=%s AND h.tb_id=%s "
            "AND h.current_round=%s AND z.round=h.current_round "
            "AND z.score < z.score_step3 "
            "ORDER BY z.zone_name",
            (guild_id, tb_id, tb_round)
        )
        if not zone_rows:
            await interaction.edit_original_response(
                content="Toutes les zones de cette phase TB sont déjà complètes.",
                view=None
            )
            return

        zones = [
            {
                "zone_id": str(zone[0]),
                "zone_name": str(zone[1] or zone[0]),
                "cmdCmd": int(zone[2] or 1),
                "cmdMsg": str(zone[3] or ""),
            }
            for zone in zone_rows
        ]
        view = TBZoneChoiceView(
            guild_id, tb_id, tb_round, int(interaction.user.id), zones,
            ephemeral=interaction.guild is not None
        )
        await interaction.edit_original_response(
            content=(
                "Choisissez les commandes à appliquer. Les zones sans sélection "
                "conserveront leur commande actuelle."
            ),
            view=view
        )

    async def reset_alert(self, interaction: discord.Interaction):
        # Acknowledge before database updates and recipient notifications.
        await interaction.response.defer(
            ephemeral=interaction.guild is not None,
            thinking=True
        )
        row = await connect_mysql.get_line_async(
            "SELECT guild_id, tb_id, tb_round, zone_id, threshold_m, alert_sent, alert_version "
            "FROM tb_alert_state WHERE id=%s "
            "AND EXISTS (SELECT 1 FROM tb_alert_recipients "
            "WHERE alert_id=%s AND user_id=%s)",
            (self.alert_id, self.alert_id, int(interaction.user.id))
        )
        if row is None or not row[5] or int(row[6]) != self.alert_version:
            await interaction.edit_original_response(
                content="Cette alerte a déjà été réinitialisée.", view=None
            )
            return

        guild_id, tb_id, tb_round, zone_id, threshold_m, _, _ = row
        new_threshold = max(1, (int(threshold_m) + 1) // 2)
        changed = await connect_mysql.simple_execute_async(
            "UPDATE tb_alert_state SET threshold_m=%s, alert_sent=0, "
            "alert_version=alert_version+1, updated_at=CURRENT_TIMESTAMP "
            "WHERE id=%s AND alert_sent=1 AND alert_version=%s",
            (new_threshold, self.alert_id, self.alert_version)
        )
        if changed != 1:
            await interaction.edit_original_response(
                content="Cette alerte vient d'être réinitialisée par quelqu'un d'autre.",
                view=None
            )
            return

        recipients = await connect_mysql.get_column_async(
            "SELECT user_id FROM tb_alert_recipients WHERE alert_id=%s",
            (self.alert_id,)
        )
        resetter = getattr(interaction.user, "display_name", interaction.user.name)
        notification = (
            "[" + str(guild_id) + "] " + resetter
            + " a réinitialisé l'alerte TB pour " + str(zone_id)
            + ". La prochaine alerte sera déclenchée à " + str(new_threshold) + "M."
        )
        for user_id in recipients or []:
            if int(user_id) == int(interaction.user.id):
                continue
            try:
                recipient = bot.get_user(int(user_id)) or await bot.fetch_user(int(user_id))
                await recipient.send(notification)
            except Exception as error:
                golog.log("WAR", f"[{guild_id}] Cannot notify TB alert recipient {user_id}: {error}")

        await connect_mysql.simple_execute_async(
            "DELETE FROM tb_alert_recipients WHERE alert_id=%s",
            (self.alert_id,)
        )
        await interaction.edit_original_response(
            content=(
                "Alerte réinitialisée. Elle sera renvoyée lorsque le reste à déployer "
                + "atteindra " + str(new_threshold) + "M."
            ),
            view=None
        )



def _tb_zone_command_label(command):
    command = int(command or 1)
    if command == 2:
        return "Open (Focus)"
    if command == 3:
        return "Closed (Forbidden)"
    return "No command"


async def _apply_tb_zone_orders(guild_id, tb_id, orders):
    """Apply TB zone commands directly through the RPC client and persist them."""
    accounts = await connect_rpc.get_dict_bot_accounts()
    guild_id = str(guild_id)

    if guild_id not in accounts:
        return {"err_code": 400, "err_txt": "no warbot"}

    account = accounts[guild_id]
    if account["locked_since"] is not None:
        return {"err_code": 400, "err_txt": "warbot in use"}

    ally_code = account["allyCode"]
    tb_type = str(tb_id).split(":")[0]

    for order in orders:
        zone_id = str(order["zone_id"])
        zone_msg = str(order.get("zone_msg") or "")
        zone_cmd = int(order["zone_cmd"])

        if zone_cmd not in (2, 3):
            return {"err_code": 400, "err_txt": "invalid zone command"}

        ec, et = await connect_rpc.set_zoneOrder(
            guild_id,
            str(tb_id),
            zone_id,
            zone_msg,
            zone_cmd,
            None,
            allyCode=ally_code
        )
        if ec != 0:
            return {"err_code": ec, "err_txt": et}

        if "recon" in zone_id:
            tb_zone_id = zone_id[:-8]
            db_cmd_msg = "recon_cmdMsg"
            db_cmd_cmd = "recon_cmdCmd"
        else:
            tb_zone_id = zone_id
            db_cmd_msg = "cmdMsg"
            db_cmd_cmd = "cmdCmd"

        # Column names are selected from fixed internal values; all data is bound.
        await connect_mysql.simple_execute_async(
            "UPDATE tb_zones "
            "JOIN tb_history ON tb_history.id=tb_zones.tb_id "
            "SET " + db_cmd_msg + "=%s, " + db_cmd_cmd + "=%s "
            "WHERE tb_history.tb_id=%s AND tb_history.guild_id=%s "
            "AND tb_zones.round=tb_history.current_round "
            "AND tb_zones.zone_id=%s",
            (zone_msg, zone_cmd, str(tb_id), guild_id, tb_zone_id)
        )

        order_id = await connect_mysql.get_value_async(
            "SELECT id FROM tb_orders "
            "WHERE guild_id=%s AND tb_type=%s AND zone_id=%s",
            (guild_id, tb_type, zone_id)
        )
        if order_id is None:
            await connect_mysql.simple_execute_async(
                "INSERT IGNORE INTO tb_orders(guild_id, tb_type, zone_id) "
                "VALUES(%s, %s, %s)",
                (guild_id, tb_type, zone_id)
            )
            order_id = await connect_mysql.get_value_async(
                "SELECT id FROM tb_orders "
                "WHERE guild_id=%s AND tb_type=%s AND zone_id=%s",
                (guild_id, tb_type, zone_id)
            )

        if order_id is not None:
            await connect_mysql.simple_execute_async(
                "UPDATE tb_orders SET cmdMsg=%s, cmdCmd=%s WHERE id=%s",
                (zone_msg, zone_cmd, order_id)
            )

        golog.log("INFO", "[TB zone commands] RPC and DB updated for " + zone_id)

    return {"err_code": 0, "err_txt": ""}


class TBZoneChoiceView(discord.ui.View):
    """Choose Focus or Forbidden for incomplete zones; unselected zones stay unchanged."""

    def __init__(self, guild_id, tb_id, tb_round, user_id, zones, ephemeral=False):
        super().__init__(timeout=300)
        self.ephemeral = bool(ephemeral)
        self.guild_id = str(guild_id)
        self.tb_id = str(tb_id)
        self.tb_round = int(tb_round)
        self.user_id = int(user_id)
        self.zones = zones

        options = []
        for index, zone in enumerate(zones):
            current = _tb_zone_command_label(zone["cmdCmd"])
            options.extend((
                discord.SelectOption(
                    label=(zone["zone_name"] + " — Focus")[:100],
                    value=str(index) + "|open",
                    description=("Current: " + current + " · Set command to Focus")[:100],
                ),
                discord.SelectOption(
                    label=(zone["zone_name"] + " — Forbidden")[:100],
                    value=str(index) + "|closed",
                    description=("Current: " + current + " · Set command to Forbidden")[:100],
                ),
            ))

        self.state_select = discord.ui.Select(
            placeholder="Choose Focus or Forbidden for zones",
            min_values=0,
            max_values=len(zones),
            options=options
        )
        self.state_select.callback = self.selection_changed
        self.add_item(self.state_select)

        apply_button = discord.ui.Button(
            label="Apply changes",
            style=discord.ButtonStyle.success
        )
        apply_button.callback = self.apply_changes
        self.add_item(apply_button)

    async def selection_changed(self, interaction: discord.Interaction):
        """Acknowledge dropdown changes without doing any database or RPC work."""
        if int(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                "Cette sélection appartient à un autre utilisateur.", ephemeral=True
            )
            return
        await interaction.response.defer()

    async def apply_changes(self, interaction: discord.Interaction):
        if int(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                "Cette sélection appartient à un autre utilisateur.", ephemeral=True
            )
            return

        # Defer immediately; RPC and database operations can exceed three seconds.
        # Preserve the visibility of the zone-manager message.
        await interaction.response.defer(
            ephemeral=self.ephemeral,
            thinking=True
        )

        choices_by_zone = {}
        selected_indexes = set()
        try:
            for selected in self.state_select.values:
                index_text, choice = selected.split("|", 1)
                index = int(index_text)
                if index in selected_indexes or index < 0 or index >= len(self.zones):
                    raise ValueError("duplicate or invalid zone selection")
                if choice not in ("open", "closed"):
                    raise ValueError("invalid zone command")
                selected_indexes.add(index)
                choices_by_zone[index] = choice
        except (ValueError, TypeError):
            await interaction.edit_original_response(
                content="Sélection invalide. Une seule commande peut être choisie par zone.",
                view=None
            )
            return

        orders = []
        for index, zone in enumerate(self.zones):
            choice = choices_by_zone.get(index)
            if choice is None:
                continue
            command = 2 if choice == "open" else 3
            if command == int(zone["cmdCmd"] or 1):
                continue
            orders.append({
                "zone_id": zone["zone_id"],
                "zone_name": zone["zone_name"],
                "zone_msg": zone["cmdMsg"],
                "zone_cmd": str(command)
            })

        if not orders:
            await interaction.edit_original_response(
                content="Aucune modification nécessaire : les zones conservent leur état actuel.",
                view=None
            )
            return

        try:
            result = await _apply_tb_zone_orders(
                self.guild_id,
                self.tb_id,
                orders
            )
        except Exception as error:
            golog.log(
                "ERR",
                "[TB zone commands] " + traceback.format_exc()
            )
            await interaction.edit_original_response(
                content="Erreur lors de la mise à jour des zones : " + str(error)[:500],
                view=None
            )
            return

        if result.get("err_code") != 0:
            await interaction.edit_original_response(
                content=("Erreur pendant l’application des changements : " + str(result.get("err_txt", "erreur inconnue")) + ". Certaines zones précédentes ont peut-être déjà été modifiées ; vérifiez leur état."),
                view=None
            )
            return

        changed_zones = []
        for order in orders:
            if int(order["zone_cmd"]) == 3:
                new_command = "est maintenant fermée"
            elif int(order["zone_cmd"]) == 2:
                new_command = "est maintenant en focus"
            else:
                new_command = "a reçu une nouvelle commande"
            changed_zones.append(
                str(order["zone_name"]) + " " + new_command
            )
        await interaction.edit_original_response(
            content="Mise à jour effectuée pour : " + " ; ".join(changed_zones),
            view=None
        )


async def restore_tb_alert_views():
    """Re-register persistent component callbacks after a bot restart."""
    try:
        rows = await connect_mysql.get_table_async(
            "SELECT state.id, state.threshold_m, state.alert_version, recipient.message_id "
            "FROM tb_alert_state AS state "
            "JOIN tb_alert_recipients AS recipient ON recipient.alert_id=state.id "
            "WHERE state.alert_sent=1 AND recipient.message_id IS NOT NULL"
        )
    except Exception:
        golog.log("WAR", "TB alert tables are not available yet; persistent views were not restored")
        return
    for alert_id, threshold_m, alert_version, message_id in rows or []:
        try:
            bot.add_view(TBAlertView(alert_id, threshold_m, alert_version), message_id=int(message_id))
        except Exception:
            golog.log("WAR", "Unable to restore TB alert view for message " + str(message_id))


def _format_tb_gp(value):
    return ("%.1f" % (float(value) / 1000000)).rstrip("0").rstrip(".")


def _tb_alert_zone_sort_key(zone):
    """Order regular DS/MS/LS zones first, followed by their bonus variants."""
    zone_code = str(zone.get("zone_name", "")).rsplit("-", 1)[-1].upper()
    order = {
        "DS": 0, "DSB": 1,
        "MS": 2, "MSB": 3,
        "LS": 4, "LSB": 5,
    }
    return (order.get(zone_code, 6), str(zone.get("zone_name", "")).casefold())


async def process_tb_alerts_for_guild(guild_id, alert_data):
    """Evaluate per-zone thresholds and DM the configured TB output role."""
    if not alert_data or not alert_data.get("zones"):
        return

    ec, et, infos = await get_mysql.get_warbot_info_from_guild(guild_id)
    if ec != 0:
        golog.log("WAR", f"[{guild_id}] Cannot resolve TB alert recipients: {et}")
        return

    role_id = int(infos.get("tbRoleOut_id") or 0)
    server = bot.get_guild(int(infos["server_id"])) if infos.get("server_id") else None
    role = server.get_role(role_id) if server and role_id else None
    if role is None:
        golog.log("WAR", f"[{guild_id}] TB output role ID '{role_id}' not found")
        return

    await connect_mysql.simple_execute_async(
        "INSERT IGNORE INTO tb_alert_config (guild_id, default_threshold_m) VALUES (%s, 30)",
        (guild_id,)
    )
    default_threshold = await connect_mysql.get_value_async(
        "SELECT default_threshold_m FROM tb_alert_config WHERE guild_id=%s",
        (guild_id,)
    )
    default_threshold = int(default_threshold if default_threshold is not None else 30)

    website_tb_id = await connect_mysql.get_value_async(
        "SELECT id FROM tb_history WHERE guild_id=%s AND tb_id=%s",
        (guild_id, alert_data["tb_id"])
    )
    forbidden_zone_ids = set()
    if website_tb_id is not None:
        forbidden_zone_ids = set(await connect_mysql.get_column_async(
            "SELECT zone_id FROM tb_zones "
            "WHERE tb_id=%s AND round=%s AND cmdCmd=3",
            (website_tb_id, alert_data["round"])
        ) or [])

    deployment = alert_data.get("deployment") or {}
    remaining_total = int(deployment.get("remaining_total", 0))
    officers_remaining = int(deployment.get("officers_remaining_total", 0))
    players_count = int(deployment.get("players_count", 0))
    officers_count = int(deployment.get("officers_count", 0))
    deployment_txt = (
        "\nDéploiement restant (toutes zones) : "
        + _format_tb_gp(remaining_total) + "M · " + str(players_count) + " joueurs"
        + "\n(Officiers : " + _format_tb_gp(officers_remaining)
        + "M · " + str(officers_count) + " joueurs)"
    )

    for zone in alert_data["zones"]:
        await connect_mysql.simple_execute_async(
            "INSERT IGNORE INTO tb_alert_state "
            "(guild_id, tb_id, tb_round, zone_id, threshold_m) "
            "VALUES (%s, %s, %s, %s, %s)",
            (guild_id, alert_data["tb_id"], alert_data["round"],
             zone["zone_id"], default_threshold)
        )
        state = await connect_mysql.get_line_async(
            "SELECT id, threshold_m, alert_sent, alert_version FROM tb_alert_state "
            "WHERE guild_id=%s AND tb_id=%s AND tb_round=%s AND zone_id=%s",
            (guild_id, alert_data["tb_id"], alert_data["round"], zone["zone_id"])
        )
        if state is None:
            continue
        alert_id, threshold_m, alert_sent, alert_version = state
        if int(zone["remaining"]) > int(threshold_m) * 1000000:
            continue

        other_zones = sorted(
            (other_zone for other_zone in alert_data["zones"]
             if other_zone["zone_id"] != zone["zone_id"]),
            key=_tb_alert_zone_sort_key
        )
        other_zones_txt = ""
        if other_zones:
            other_zones_txt = "\n\nAutres zones:"
            for other_zone in other_zones:
                other_zones_txt += (
                    "\n- " + (
                        emojis.prohibited + " " if other_zone["zone_id"] in forbidden_zone_ids else ""
                    ) + "**" + str(other_zone["zone_name"]) + "**"
                    + " Phase " + str(alert_data["round"])
                    + " · Stratégie : **" + str(other_zone["strategy"]) + "**"
                    + " " + _format_tb_gp(other_zone["current_score"]) + " / "
                    + _format_tb_gp(other_zone["target_score"]) + "M (reste "
                    + _format_tb_gp(other_zone["remaining"]) + "M)"
                )

        tb_url = (
            "https://guionbot.fr/tb.php?id="
            + str(website_tb_id)
            + "&round=" + str(alert_data["round"])
        ) if website_tb_id is not None else None
        content = (
            "**Alerte déploiement TB – "
            + (emojis.prohibited + " " if zone["zone_id"] in forbidden_zone_ids else "")
            + str(zone["zone_name"]) + "**"
            + "\nPhase " + str(alert_data["round"])
            + " · Stratégie : **" + str(zone["strategy"]) + "**"
            + "\n" + _format_tb_gp(zone["current_score"]) + " / "
            + _format_tb_gp(zone["target_score"]) + "M (reste "
            + _format_tb_gp(zone["remaining"]) + "M)"
            + other_zones_txt
            + deployment_txt
            + ("\n\nVoir sur le site: " + tb_url if tb_url else "")
        )

        if bot_test_mode:
            golog.log("INFO", f"[{guild_id}] TEST TB alert: {content}")
            continue

        # Keep a durable recipient snapshot for this alert. A NULL message_id
        # means the recipient is pending (or their previous DM attempt failed).
        eligible_members = {
            int(member.id): member
            for member in role.members
            if not member.bot
        }
        if not eligible_members:
            golog.log(
                "WAR",
                f"[{guild_id}] TB alert {alert_id} remains pending: "
                "no non-bot members found in the configured role"
            )
            continue

        recipient_rows = await connect_mysql.get_table_async(
            "SELECT user_id, message_id FROM tb_alert_recipients WHERE alert_id=%s",
            (alert_id,)
        )
        # A recipient is delivered only when Discord returned a message ID
        # and that ID was persisted. Rows with NULL message_id remain retryable.
        delivered_users = {
            int(row[0]) for row in (recipient_rows or [])
            if row[0] is not None and row[1] is not None
        }

        # Older versions marked an alert sent after the first successful DM.
        # Reconcile such partially delivered alerts against the current role
        # membership so missing or previously failed recipients are retried.
        missing_users = set(eligible_members) - delivered_users
        if alert_sent and missing_users:
            await connect_mysql.simple_execute_async(
                "UPDATE tb_alert_state SET alert_sent=0 WHERE id=%s",
                (alert_id,)
            )
            alert_sent = 0
            golog.log(
                "WAR",
                f"[{guild_id}] Recovering partially delivered TB alert "
                f"{alert_id}: {len(missing_users)} role member(s) had no delivery record"
            )

        if alert_sent and not missing_users:
            continue

        # Create pending rows before sending, so a failed recipient remains
        # identifiable and can be retried on the next alert-processing pass.
        for user_id in missing_users:
            await connect_mysql.simple_execute_async(
                "INSERT IGNORE INTO tb_alert_recipients "
                "(alert_id, user_id, message_id) VALUES (%s, %s, NULL)",
                (alert_id, user_id)
            )

        pending_rows = await connect_mysql.get_column_async(
            "SELECT user_id FROM tb_alert_recipients "
            "WHERE alert_id=%s AND message_id IS NULL",
            (alert_id,)
        )
        delivered_count = 0
        failed_count = 0
        for user_id in pending_rows or []:
            member = eligible_members.get(int(user_id))
            if member is None:
                # The member may have left the role/server since the snapshot.
                # Remove the obsolete pending row so it cannot block completion.
                await connect_mysql.simple_execute_async(
                    "DELETE FROM tb_alert_recipients "
                    "WHERE alert_id=%s AND user_id=%s AND message_id IS NULL",
                    (alert_id, int(user_id))
                )
                continue
            try:
                channel = await member.create_dm()
                message = await channel.send(
                    content, view=TBAlertView(alert_id, threshold_m, alert_version)
                )
            except Exception as error:
                failed_count += 1
                golog.log(
                    "WAR",
                    f"[{guild_id}] TB alert DM failed: alert_id={alert_id} "
                    f"user_id={member.id}: {error}"
                )
                continue

            try:
                await connect_mysql.simple_execute_async(
                    "UPDATE tb_alert_recipients SET message_id=%s "
                    "WHERE alert_id=%s AND user_id=%s AND message_id IS NULL",
                    (int(message.id), alert_id, int(member.id))
                )
            except Exception as error:
                failed_count += 1
                golog.log(
                    "ERR",
                    f"[{guild_id}] TB alert DM was accepted by Discord but its "
                    f"delivery record could not be saved: alert_id={alert_id} "
                    f"user_id={member.id} message_id={message.id}: {error}"
                )
                continue

            delivered_count += 1
            golog.log(
                "INFO",
                f"[{guild_id}] TB alert DM delivered: alert_id={alert_id} "
                f"user_id={member.id} message_id={message.id}"
            )

        pending_count = await connect_mysql.get_value_async(
            "SELECT COUNT(*) FROM tb_alert_recipients "
            "WHERE alert_id=%s AND message_id IS NULL",
            (alert_id,)
        )
        pending_count = int(pending_count or 0)
        if pending_count == 0:
            await connect_mysql.simple_execute_async(
                "UPDATE tb_alert_state SET alert_sent=1, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                (alert_id,)
            )
            if delivered_count:
                golog.log(
                    "INFO",
                    f"[{guild_id}] TB deployment alert delivery complete for "
                    f"{zone['zone_id']} at threshold {threshold_m}M "
                    f"(new DMs={delivered_count})"
                )
        else:
            golog.log(
                "WAR",
                f"[{guild_id}] TB deployment alert {alert_id} remains pending "
                f"for {zone['zone_id']}: pending={pending_count}, "
                f"new_deliveries={delivered_count}, failed_attempts={failed_count}"
            )


def format_platoon_allocations(allocations):
    """Convert legacy platoon -> unit -> players lists to the common structure."""
    formatted = {}
    for platoon_name, units in allocations.items():
        formatted[platoon_name] = {}
        for unit_name, players in units.items():
            formatted[platoon_name][unit_name] = {
                "priority": 1,
                "players": list(dict.fromkeys(players))
            }
    return formatted


##############################################################
# Function: read_wb_allocation
# Parameters: tbs_round (string) > nom de phase en TB, sous la forme "GDS2"
# Purpose: lit le channel #batailles de territoire pour retouver
#          l'affectation des pelotons par WookieBot
# Output: {platoon: {unit: {"priority": int, "players": [player, ...]}}}
##############################################################
async def read_wb_allocation(tbChannel_id, tbs_round):
    dict_tb = data.get("tb_definition.json")
    dict_units = data.get("unitsList_dict.json")
    ENG_US = data.get("ENG_US.json")

    FRE_char_names = []
    ENG_char_names = {}
    for unit_id in dict_units:
        unit = dict_units[unit_id]
        FRE_char_names.append(unit["name"])
        ENG_char_names[ENG_US[unit["nameKey"]]] = unit["name"]

    # Lecture des affectation ECHOBOT
    tb_channel = bot.get_channel(tbChannel_id)
    dict_platoons_allocation = {}  #key=platoon_name, value={key=perso, value=[player...]}

    # Read history of messages
    try:
        async for message in tb_channel.history(limit=500):
            if message.author.id == config.WOOKIEBOT_DISCORD_ID:
                for attachment in message.attachments:
                    golog.log("DBG", "Reading attachment...")
                    if not attachment.filename.endswith(".csv"):
                        continue
                    tb_shortname = attachment.filename.split("_")[0]
                    if tb_shortname=="rote":
                        tb_name = "ROTE"
                    else:
                        tb_name = tb_shortname

                    file_content = await attachment.read()
                    file_txt = file_content.decode('utf-8')

        ### do things

    except discorderrors.Forbidden as e:
        golog.log("WAR", "Cannot read history of messages in "+str(tbChannel_id))
        return 1, "Impossible de lire <#"+str(tbChannel_id)+"> (#"+tb_channel.name+")", None

    return 0, "", (format_platoon_allocations(dict_platoons_allocation), int(tbs_round[-1]))


def is_rotecodex_author(message):
    rotecodex_discord_id = getattr(config, "ROTECODEX_DISCORD_ID", None)
    if rotecodex_discord_id is None:
        golog.log("WAR", "ROTECODEX_DISCORD_ID is not defined")
        return False
    try:
        golog.log("DBG", (message.author.id, int(rotecodex_discord_id)))
        return message.author.id == int(rotecodex_discord_id)
    except (TypeError, ValueError):
        return False


async def process_rotecodex_message(message):
    """
    Read every valid ROTECODEX JSON attachment in one Discord message.
    Attachments for the same guild and phase are combined and imported as
    one replacement, so one attachment cannot erase another from the message.
    Returns (valid_attachment_found, errors).
    """
    plans_by_guild_phase = {}
    errors = []

    for attachment in message.attachments:
        filename_match = re.fullmatch(
            r"rote_phase([1-6])_([A-Za-z0-9_-]+)\.json",
            attachment.filename or "",
            re.IGNORECASE
        )
        if filename_match is None:
            continue

        try:
            file_content = await attachment.read()
            plan_data = json_loads(file_content.decode("utf-8-sig"))
        except Exception as error:
            golog.log(
                "ERR",
                "Unable to read ROTECODEX attachment '" + attachment.filename
                + "': " + str(error)
            )
            continue

        if (
            not isinstance(plan_data, dict)
            or type(plan_data.get("phase")) is not int
            or plan_data.get("phase") != int(filename_match.group(1))
            or plan_data.get("plan_id") != filename_match.group(2)
            or not isinstance(plan_data.get("guild"), str)
            or not plan_data.get("guild").strip()
            or not isinstance(plan_data.get("planets"), dict)
            or not plan_data.get("planets")
        ):
            golog.log(
                "ERR",
                "Invalid ROTECODEX JSON attachment '" + attachment.filename + "'"
            )
            continue

        group_key = (plan_data["guild"], plan_data["phase"])
        if group_key not in plans_by_guild_phase:
            plans_by_guild_phase[group_key] = {
                "plan_data": {
                    "plan_id": plan_data["plan_id"],
                    "phase": plan_data["phase"],
                    "guild": plan_data["guild"],
                    "planets": {}
                },
                "filename": attachment.filename,
                "attachment_count": 0
            }

        plans_by_guild_phase[group_key]["attachment_count"] += 1
        combined_planets = plans_by_guild_phase[group_key]["plan_data"]["planets"]
        for planet_name, planet_data in plan_data["planets"].items():
            if not isinstance(planet_data, dict):
                errors.append(attachment.filename + ": invalid planet entry")
                continue

            if planet_name not in combined_planets:
                combined_planets[planet_name] = {
                    "zone_id": planet_data.get("zone_id"),
                    "planet_strategy": planet_data.get("planet_strategy"),
                    "platoon_strategies": dict(planet_data.get("platoon_strategies") or {}),
                    "platoons": {}
                }
            elif combined_planets[planet_name].get("zone_id") != planet_data.get("zone_id"):
                errors.append(
                    attachment.filename + ": conflicting zone_id for " + str(planet_name)
                )
                continue
            else:
                # Keep strategy data when the same planet is spread across
                # multiple attachments. Reject conflicting explicit values.
                existing_planet = combined_planets[planet_name]
                incoming_strategy = planet_data.get("planet_strategy")
                if incoming_strategy is not None:
                    if (
                        existing_planet.get("planet_strategy") is not None
                        and existing_planet["planet_strategy"] != incoming_strategy
                    ):
                        errors.append(
                            attachment.filename + ": conflicting planet_strategy for "
                            + str(planet_name)
                        )
                        continue
                    existing_planet["planet_strategy"] = incoming_strategy

                incoming_strategies = planet_data.get("platoon_strategies")
                if isinstance(incoming_strategies, dict):
                    for number, strategy in incoming_strategies.items():
                        number = str(number)
                        current_strategy = existing_planet["platoon_strategies"].get(number)
                        if current_strategy is not None and current_strategy != strategy:
                            errors.append(
                                attachment.filename + ": conflicting strategy for "
                                + str(planet_name) + " platoon " + number
                            )
                            continue
                        existing_planet["platoon_strategies"][number] = strategy

            platoons = planet_data.get("platoons")
            if not isinstance(platoons, dict):
                errors.append(
                    attachment.filename + ": missing platoons for " + str(planet_name)
                )
                continue

            combined_platoons = combined_planets[planet_name]["platoons"]
            for platoon_number, assignments in platoons.items():
                if not isinstance(assignments, list):
                    errors.append(
                        attachment.filename + ": invalid assignments for "
                        + str(planet_name) + " platoon " + str(platoon_number)
                    )
                    continue
                combined_platoons.setdefault(str(platoon_number), []).extend(assignments)

    valid_attachment_found = bool(plans_by_guild_phase)

    for group in plans_by_guild_phase.values():
        plan_data = group["plan_data"]
        filename = group["filename"]
        try:
            err_code, err_txt, imported_count = (
                await update_mysql.import_rotecodex_tb_platoons(
                    plan_data,
                    filename
                )
            )
            if err_code != 0:
                errors.append(filename + ": " + err_txt)
                golog.log(
                    "ERR",
                    "ROTECODEX import failed for '" + filename
                    + "': " + err_txt
                )
            else:
                golog.log(
                    "INFO",
                    "Imported " + str(imported_count)
                    + " platoon assignments from "
                    + str(group["attachment_count"])
                    + " combined plan attachment(s), starting with '"
                    + filename + "'"
                )
        except Exception:
            errors.append(filename + ": database/import exception")
            golog.log("ERR", traceback.format_exc())

    return valid_attachment_found, errors


async def read_rotecodex_allocations(tb_channel_id):
    golog.log("INFO", "START "+str(tb_channel_id))

    """
    Search the configured TB channel from newest to oldest. Process all valid
    JSON attachments from the first matching ROTECODEX message, then stop.
    """
    tb_channel = bot.get_channel(tb_channel_id)
    if tb_channel is None:
        golog.log("ERR", "Cannot find TB reading channel " + str(tb_channel_id))
        return False, 1, "Impossible de trouver le salon de lecture du BT"

    try:
        async for message in tb_channel.history(limit=500):
            if not is_rotecodex_author(message):
                continue

            valid_attachment_found, errors = await process_rotecodex_message(message)
            if not valid_attachment_found:
                golog.log("WAR", "No valid attachment")
                continue

            if errors:
                return True, 1, "; ".join(errors)
            return True, 0, ""

    except discorderrors.Forbidden:
        golog.log("WAR", "Cannot read history of messages in " + str(tb_channel_id))
        return False, 1, "Impossible de lire <#" + str(tb_channel_id) + ">"

    return False, 0, ""


##############################################################
# Function: read_eb_allocation
# Parameters: tbs_name (string) > nom de TB, sous la forme "GDS" ou "ROTE"
# Purpose: lit le channel #batailles de territoire pour retouver
#          l'affectation des pelotons par Echobot
# Output: {platoon: {unit: {"priority": int, "players": [player, ...]}}}
##############################################################
async def read_eb_allocation(tbChannel_id, echostation_id, tbs_name):
    dict_tb = data.get("tb_definition.json")
    dict_units = data.get("unitsList_dict.json")
    ENG_US = data.get("ENG_US.json")

    FRE_char_names = []
    ENG_char_names = {}
    for unit_id in dict_units:
        unit = dict_units[unit_id]
        FRE_char_names.append(unit["name"])
        ENG_char_names[ENG_US[unit["nameKey"]]] = unit["name"]

    # Lecture des affectation ECHOBOT
    tb_channel = bot.get_channel(tbChannel_id)
    dict_platoons_allocation = {}  #key=platoon_name, value={key=perso, value=[player...]}
    eb_phases = []
    eb_missions_full = []
    eb_missions_tmp = []
    
    current_tb_phase = {} # key = DS/MS/LS or top/mid/bot, value = number [1,6] of the phase
    detect_previous_BT = False

    sort_by_location = False
    sort_by_unit = False
    sort_by_player = False
    
    # Read history of messages
    try:
        async for message in tb_channel.history(limit=500):
            if message.author.name == "EchoStation" or message.author.id == echostation_id:
                if message.content.startswith('```fix'):
                    #EB message by territory
                    golog.log("DBG", "EB message by territory: "+message.content)

                    sort_by_location = True

                    ret_re = re.search('```fix\n(.*) \((.*)\):.*', message.content)
                    territory_name = ret_re.group(1) #Kashyyk, Zeffo, Hangar...
                    territory_position = ret_re.group(2) #top, mid, bonus...

                    if not territory_name in dict_tb["zone_names"]:
                        return 1, "Impossible de lire <#"+str(tbChannel_id)+"> (#"+tb_channel.name+"), territoire '"+territory_name+"' inconnu", None
                      
                    territory_name_position = dict_tb["zone_names"][territory_name]
                    territory_phase = territory_name_position.split("-")[0][-1]
                    territory_pos = territory_name_position.split("-")[1] #LS, DS, MS, top, mid, bot (+ optional 'b')

                    if territory_pos in current_tb_phase and current_tb_phase[territory_pos]<territory_phase:
                        detect_previous_BT = True
                        return 1
                    current_tb_phase[territory_pos] = territory_phase

                    for embed in message.embeds:
                        dict_embed = embed.to_dict()
                        if 'fields' in dict_embed:
                            platoon_num = dict_embed["description"].split(" ")[2][0]

                            platoon_name = territory_name_position + "-" + platoon_num
                            for dict_player in dict_embed['fields']:
                                player_name = dict_player['name']
                                for character in dict_player['value'].split('\n'):
                                    if "HELP!" in character:
                                        char_name = character[9:-1]
                                    else:
                                        char_name = character[1:-1]
                                    if char_name[0:4]=='*` *':
                                        char_name=char_name[4:]
                                    if "* `" in char_name:
                                        char_name=char_name[:char_name.index("* `")]
                                    if not platoon_name in dict_platoons_allocation:
                                        dict_platoons_allocation[
                                            platoon_name] = {}

                                    #the name may be in English
                                    if char_name in FRE_char_names:
                                        pass
                                    elif char_name in ENG_char_names:
                                        char_name = ENG_char_names[char_name]
                                    else:
                                        golog.log("WAR", "Unknwon character in EB allocation: "+char_name)

                                    if not char_name in dict_platoons_allocation[
                                            platoon_name]:
                                        dict_platoons_allocation[platoon_name][
                                            char_name] = []
                                    dict_platoons_allocation[platoon_name][
                                        char_name].append(player_name)
                    
                elif message.content.startswith('Common units:'):
                    #EB message by unit / Common units
                    golog.log("DBG", "EB message by unit: "+message.content)

                    for embed in message.embeds:
                        dict_embed = embed.to_dict()
                        if 'fields' in dict_embed:
                            # on garde le nom de la BT mais on met X comme numéro de phase
                            # le numéro de phase sera affecté plus tard

                            for dict_char in dict_embed['fields']:
                                char_name = re.search(':.*: (.*)', dict_char['name']).group(1)

                                for line in dict_char['value'].split('\n'):
                                    if line.startswith("**"):
                                        # mid - O3
                                        platoon_pos = line.split(" ")[0][2:] #top, mid, bonus
                                        platoon_num = line.split(" ")[2][1]  #1, 2, 6
                                        platoon_name = tbs_name + "X-" + platoon_pos + "-" + platoon_num
                                    else:
                                        ret_re = re.search("^(:.*: )?(`\*` )?([^:\[]*)(:crown:|:cop:)?( `\[[GR][0-9]*\]`)?$", line)
                                        player_name = ret_re.group(3).strip()
                                        
                                        if not platoon_name in dict_platoons_allocation:
                                            dict_platoons_allocation[platoon_name] = {}

                                        #the name may be in English
                                        if char_name in FRE_char_names:
                                            pass
                                        elif char_name in ENG_char_names:
                                            char_name = ENG_char_names[char_name]
                                        else:
                                            war_txt = "["+str(tbChannel_id)+"] Unknown character in EB allocation: "+char_name
                                            golog.log("WAR", war_txt)
                                            if not bot_test_mode:
                                                await monitoring_alerts.notify("echostation-unknown-character:"+str(tbChannel_id)+":"+str(char_name), "Unknown character in EchoStation allocation", "Channel ID: "+str(tbChannel_id)+"\nCharacter: "+str(char_name), severity="warning")

                                        if not char_name in dict_platoons_allocation[
                                                platoon_name]:
                                            dict_platoons_allocation[platoon_name][
                                                char_name] = []
                                        dict_platoons_allocation[platoon_name][
                                            char_name].append(player_name)

                elif message.content.startswith('Rare Units:'):
                    #EB message by unit / Rare units
                    golog.log("DBG", "EB message by unit: "+message.content)

                    for embed in message.embeds:
                        dict_embed = embed.to_dict()
                        if 'fields' in dict_embed:
                            # on garde le nom de la BT mais on met X comme numéro de phase
                            # le numéro de phase sera affecté plus tard
                            char_name = dict_embed['author']['name']
                            
                            for dict_platoon in dict_embed['fields']:
                                ret_re = re.search('(.*) - .*', dict_platoon['name'])
                                if ret_re != None:
                                    territory_position = ret_re.group(1) #top, mid, bonus
                                    platoon_name = tbs_name + "X-" + territory_position + \
                                                    "-" + dict_platoon['name'][-1]
                                        
                                    for line in dict_platoon['value'].split('\n'):
                                        ret_re = re.search("^(:.*: )?(`\*` )?([^:\[]*)(:crown:|:cop:)?( `\[[GR][0-9]*\]`)?$", line)
                                        player_name = ret_re.group(3).strip()
                                            
                                        if char_name[0:4]=='*` *':
                                            char_name=char_name[4:]
                                        if not platoon_name in dict_platoons_allocation:
                                            dict_platoons_allocation[
                                                platoon_name] = {}

                                        #the name may be in English
                                        if char_name in FRE_char_names:
                                            pass
                                        elif char_name in ENG_char_names:
                                            char_name = ENG_char_names[char_name]
                                        else:
                                            golog.log("WAR", "Unknwon character in EB allocation: "+char_name)

                                        if not char_name in dict_platoons_allocation[
                                                platoon_name]:
                                            dict_platoons_allocation[platoon_name][
                                                char_name] = []
                                        dict_platoons_allocation[platoon_name][
                                            char_name].append(player_name)

                elif message.content.startswith(":information_source: **Overview**"):
                    #Overview of the EB posts. Gives the territory names
                    # this name helps allocating the phase
                    # In case of single-territory, helps recovering its position
                    message_lines = message.content.split("\n")

                    first_line = message_lines[0]
                    # this line is under format
                    ## "Overview - P5 (4/M4/4)"
                    eb_phase = first_line.split('(')[0].strip()[-1]

                    golog.log("INFO", "EB Overview line: "+message_lines[0])

                    if not sort_by_location:
                        #if EB is sorted by location, the names of territories is already defined
                        tname_tpos_dict = {}
                        for line in message_lines:
                            if ":globe_with_meridians:" in line:
                                ret_re = re.search(":.*: \*\*(.*) \((.*)\)\*\*", line)
                                if ret_re != None:
                                    territory_name = ret_re.group(1)
                                    territory_position = ret_re.group(2) #top, bottom, mid
                                    
                                    if territory_position in tname_tpos_dict:
                                        #ERROR
                                        return 1, "Impossible de lire <#"+str(tbChannel_id)+"> (#"+tb_channel.name+") car il y a deux zones nommées '"+territory_position+"'. Essayez de trier les allocations par *Location*", None

                                    tname_tpos_dict[territory_position] = territory_name

                        # Now that we have ensured no ambiguity in zone short names
                        # then rename platoons
                        for territory_position in tname_tpos_dict:
                            territory_name = tname_tpos_dict[territory_position]
                            ret_code = await replace_territory_name_in_platoons(territory_name, territory_position, dict_platoons_allocation, current_tb_phase)
                            if ret_code == 1:
                                #detect previous BT
                                break
                            elif ret_code == 2:
                                #error in platoon parsing
                                return 1, "Impossible de lire <#"+str(tbChannel_id)+"> (#"+tb_channel.name+"), territoire '"+territory_name+"' inconnu", None

                    # Assumption of a single Echostation allocation per phase
                    # no need to detect platoons from previous phases
                    break

                elif message.content.startswith("**:information_source: No assignments:**"):
                    #not relevant for allocations, ignore
                    continue
                elif message.content == ".":
                    #placeholder, ignore
                    continue
                #elif message.content.startswith("<@") or message.content.startswith("Filled in another phase"):
                else: #try to manage any message as EchoBot allocation may be sent without the "include @mentions" option
                    #EB message by player
                    golog.log("DBG", "EB message by player: "+message.content)

                    for embed in message.embeds:
                        dict_embed = embed.to_dict()
                        if 'description' in dict_embed:
                            if dict_embed['description'].startswith(":exclamation: Our guild needs more"):
                                #no need to read this
                                continue
                        if 'fields' in dict_embed:
                            #on garde le nom de la BT mais on met X comme numéro de phase
                            #le numéro de phase sera affecté plus tard
                            player_name = re.search('\*\*(.*)\*\*',
                                    dict_embed['description']).group(1)

                            for dict_platoon in dict_embed['fields']:
                                platoon_pos = dict_platoon['name'].split(" ")[0]
                                platoon_num = dict_platoon['name'][-1]
                                platoon_name = tbs_name + "X-" + platoon_pos + "-" + platoon_num

                                for character in dict_platoon['value'].split('\n'):
                                    if "HELP!" in character:
                                        char_name = character[9:-1]
                                    else:
                                        char_name = character[1:-1]
                                    if char_name[0:4]=='*` *':
                                        char_name=char_name[4:]
                                    if not platoon_name in dict_platoons_allocation:
                                        dict_platoons_allocation[
                                            platoon_name] = {}

                                    #the name may be in English
                                    if char_name in FRE_char_names:
                                        pass
                                    elif char_name in ENG_char_names:
                                        char_name = ENG_char_names[char_name]
                                    else:
                                        golog.log("WAR", "Unknwon character in EB allocation: "+char_name)

                                    if not char_name in dict_platoons_allocation[platoon_name]:
                                        dict_platoons_allocation[platoon_name][char_name] = []
                                    dict_platoons_allocation[platoon_name][char_name].append(player_name)

    except discorderrors.Forbidden as e:
        golog.log("WAR", "Cannot read history of messages in "+str(tbChannel_id))
        return 1, "Impossible de lire <#"+str(tbChannel_id)+"> (#"+tb_channel.name+")", None

    if len(current_tb_phase) == 0:
        return 4, "Aucune affectation détectée dans <#"+str(tbChannel_id)+"> (#"+tb_channel.name+")", None

    #cleanup btX platoons
    tmp_d = dict_platoons_allocation.copy()
    for platoon in dict_platoons_allocation:
        if platoon.split("-")[0][-1] == "X":
            del tmp_d[platoon]
    dict_platoons_allocation = tmp_d

    return 0, "", (format_platoon_allocations(dict_platoons_allocation), eb_phase)

async def allocate_platoons_from_eb_DM(message):
    #Load DATA
    dict_tb = data.get("tb_definition.json")
    dict_units = data.get("unitsList_dict.json")
    ENG_US = data.get("ENG_US.json")

    FRE_char_names = []
    ENG_char_names = {}
    for unit_id in dict_units:
        unit = dict_units[unit_id]
        FRE_char_names.append(unit["name"])
        ENG_char_names[ENG_US[unit["nameKey"]]] = unit["name"]

    snapshot = message.message_snapshots[0]

    #detect author and associated allyCode
    player_name = ''
    for embed in snapshot.embeds:
        dict_embed = embed.to_dict()
        if "description" in dict_embed:
            player_name = dict_embed["description"][2:-2]
            break

    msg_author_id = message.author.id
    query = "SELECT player_discord.allyCode FROM player_discord "\
            "JOIN players ON players.allyCode=player_discord.allyCode "\
            "WHERE discord_id="+str(msg_author_id)+" " \
            "AND name='"+player_name+"'"
    golog.log("DBG", query)
    db_data = await connect_mysql.get_column_async(query)
    if db_data==None or len(db_data)!=1:
        golog.log("WAR", "Impossible to identify one single player for ID "+str(msg_author_id)+" and playerName "+player_name)
        await message.channel.send("Utilisateur <@"+str(msg_author_id)+"> inconnu pour le joueur "+player_name)
        return

    txt_allyCode = str(db_data[0])

    await message.channel.send("Lecture des pelotons à poser...")

    dict_allocations = {}
    territory_name_position = ''
    for embed in snapshot.embeds:
        dict_embed = embed.to_dict()
        #print(dict_embed)
        if 'fields' in dict_embed:
            for field in dict_embed["fields"]:
                if field["value"].startswith('```fix\n'):
                    #Zone name
                    ret_re = re.search('```fix\n(.*) \((.*)\)\n```', field["value"])
                    territory_name = ret_re.group(1) #Kashyyk, Zeffo, Hangar...
                    if not territory_name in dict_tb["zone_names"]:
                        golog.log("WAR", "Impossible to read EB forwadred DM due to unknown zone '"+territory_name+"'")
                        await message.channel.send("Zone inconnue "+territory_name)
                        return

                    territory_name_position = dict_tb["zone_names"][territory_name]
                    #print(field["value"], territory_name_position)

                elif field["value"].startswith(':arrow_right:'):
                    #character name(s)

                    #first get the platoon position
                    platoon_position = field["name"][-1]

                    #Then read the characters
                    for value_line in field["value"].split('\n'):
                        ret_re = re.search(':arrow_right: \*(.*)\*', value_line)
                        char_name = ret_re.group(1)
                        #print(value_line, char_name)

                        #the name may be in English
                        if char_name in FRE_char_names:
                            pass
                        elif char_name in ENG_char_names:
                            char_name = ENG_char_names[char_name]
                        else:
                            golog.log("WAR", "Unknwon character in EB allocation: "+char_name)
                            await message.channel.send("Unité inconnue "+char_name)
                            char_name = ''
                        if territory_name_position!='' and char_name!='':
                            platoon_name = territory_name_position+"-"+platoon_position
                            if not platoon_name in dict_allocations:
                                dict_allocations[platoon_name] = []
                            dict_allocations[platoon_name].append(char_name)

    allocation_txt = ""
    for platoon_name in dict_allocations:
        ec, et, ret_data = await go.deploy_platoons_tb(
                                        txt_allyCode, 
                                        platoon_name, 
                                        dict_allocations[platoon_name])
        if ec == 0:
            deployed_names = ret_data[0]
            undeployed_names = ret_data[1]

            if len(deployed_names)==0:
                if len(undeployed_names)>0:
                    line_txt = "**"+player_name+"** n'a pas pu poser "+str(undeployed_names)+" en " + platoon_name + " >> il faut trouver un autre joueur !"
                else:
                    line_txt = "**"+player_name+"** n'a plus rien à poser en " + platoon_name
            else:
                line_txt = emojis.rightpointingindex+"**"+player_name+"** a posé "+str(deployed_names)+" en " + platoon_name
                if len(undeployed_names)>0:
                    line_txt += ", mais n'a pas pu poser "+str(undeployed_names) + " >> il faut trouver un autre joueur !"

            allocation_txt += line_txt+"\n"
        else:
            allocation_txt += et+'\n'

    await message.channel.send(allocation_txt)

async def register_players_from_wb_guildstatus(message):
    snapshot = message.message_snapshots[0]

    #detect author and associated allyCode
    player_name = ''
    for embed in snapshot.embeds:
        dict_embed = embed.to_dict()
        print(dict_embed.keys())
        if "description" in dict_embed:
            player_name = dict_embed["description"][2:-2]
            break

###############
#OUT: 0 = OK / 1 = detect_previous_BT / 2 = unknown name
async def replace_territory_name_in_platoons(territory_name, territory_position, dict_platoons_allocation, current_tb_phase):
    dict_tb = data.get("tb_definition.json")

    if not territory_name in dict_tb["zone_names"]:
        return 2

    territory_name_position = dict_tb["zone_names"][territory_name]
    tbs_name = territory_name_position.split("-")[0][:-1]
    territory_phase = territory_name_position.split("-")[0][-1]
    territory_pos = territory_name_position.split("-")[1] #LS, DS, MS, top, mid, bot (+ optional 'b')

    if territory_pos in current_tb_phase and current_tb_phase[territory_pos]<territory_phase:
        detect_previous_BT = True
        return 1
    current_tb_phase[territory_pos] = territory_phase

    #Check if this mission/territory has been allocated in previous message
    existing_platoons = [i for i in dict_platoons_allocation.keys()
                         if i.startswith(territory_name_position)]

    if True: #len(existing_platoons) == 0:                    
        #TODO risk of regression here. Check kept for provision
        #necessary to remove the check when same zone has different allocations among several days
        # with the right name for the territory, modify dictionary
        keys_to_rename=[]                         
        for platoon_name in dict_platoons_allocation:
            if platoon_name.startswith(tbs_name + "X-"+territory_position):
                keys_to_rename.append(platoon_name)
            if platoon_name.startswith(tbs_name + "X-PLATOON") \
            or platoon_name.startswith(tbs_name + "X-OPERATION"):
                keys_to_rename.append(platoon_name)
        for key in keys_to_rename:
            new_key = territory_name_position+key[-2:]
            if new_key in dict_platoons_allocation:
                #Case of a platoon allocated twice
                # - either part day1 and part day 2
                # - or day2 replaces day1
                #Anyway the logic is to add, in the day2 allocations (key),
                # all allocations from day1 (new_key) that are not in conflict
                # (day2 has priority)

                for charname in dict_platoons_allocation[new_key]:
                    if charname in dict_platoons_allocation[key]:
                        added_players = [i for i in dict_platoons_allocation[new_key][charname] if i != 'Filled in another phase']
                        players = dict_platoons_allocation[key][charname]
                        for player in added_players:
                            if "Filled in another phase" in players:
                                players.remove("Filled in another phase")
                                players.append(player)
                            else:
                                #platoon already full, previous player is ignored
                                pass
                        dict_platoons_allocation[key][charname] = players
                    else:
                        #should not happen, but just in case...
                        dict_platoons_allocation[key][charname] = dict_platoons_allocation[new_key][charname]

            # Now that the key is well defined, rename it
            dict_platoons_allocation[new_key] = \
                    dict_platoons_allocation[key]
            del dict_platoons_allocation[key]
                    
    return 0

#####################
# IN - guild_id: the game guild ID
# IN - tbChannel_id: the discord channel where to get Echobot allocations
# OUT - full_txt
#####################
async def get_platoons(guild_id, tbs_round, tbChannel_id, echostation_id):
    golog.log("INFO", "START "+str((guild_id, tbs_round, tbChannel_id, echostation_id)))

    # ROTECODEX plans are JSON attachments. Read the newest matching message
    # and process all its valid attachments before stopping the history scan.
    rote_found, rote_ec, rote_et = await read_rotecodex_allocations(tbChannel_id)
    if rote_found:
        return rote_ec, rote_et
    elif rote_ec != 0:
        return rote_ec, rote_et

    tbs_name = tbs_round[:-1] #ROTE, GDS...
    ec, et, ret = await read_eb_allocation(tbChannel_id, echostation_id, tbs_name)
    if ec != 0:
        return ec, et

    dict_platoons_allocation, eb_phase = ret
    ec, et = await go.store_eb_allocations(guild_id, tbs_name, eb_phase, dict_platoons_allocation)
    return ec, et

#####################
# IN - guild_id: the game guild ID
# IN - txt_allyCode: the allyCode of the player to deploy / None if no deployment
# IN - display_mentions: True if player names are replaced by @discord_name
# OUT - full_txt
#####################
async def check_and_deploy_platoons(guild_id, tbChannel_id, echostation_id, 
                                    deploy_allyCode, player_name, display_mentions, 
                                    filter_zones=[],
                                    connected_allyCode=None,
                                    free_platoons=False,
                                    targets_free_platoons=None):
    dict_tb = data.get("tb_definition.json")

    #Read actual platoons in game
    err_code, err_txt, ret_data = await connect_rpc.get_actual_tb_platoons(guild_id, 0, allyCode=connected_allyCode)
    if err_code != 0:
        return err_code, err_txt
    tbs_round = ret_data["round"]
    dict_platoons_done = ret_data["platoons"]
    list_open_territories = ret_data["open_territories"]

    golog.log("DBG", "Current state of platoon filling: "+str(dict_platoons_done))
    for platoon in dict_platoons_done:
        golog.log("DBG", "dict_platoons_done["+platoon+"]="+str(dict_platoons_done[platoon]))

    #Recuperation de la liste des joueurs
    dict_players_by_IG = (await get_mysql.load_config_players(guild_id=guild_id))[0]

    if tbs_round == '':
        return 1, "Aucune BT en cours"
    
    golog.log("INFO", 'Lecture terminée du statut BT : round ' + tbs_round)
    tb_name = tbs_round[:-1]
    tb_id = dict_tb[tb_name]["id"]

    # Read platoon allocations
    if (tbChannel_id != 0 or tb_name == "ROTE") and not free_platoons:
        # For ROTE, prefer the ROTECODEX plan imported into
        # platoon_config/platoon_allocations. Keep EchoBot as fallback.
        ret_rote = None
        if tb_name == "ROTE":
            ec_rote, et_rote, ret_rote = await get_mysql.get_tb_platoon_allocations(
                guild_id, tbs_round
            )
            if ec_rote != 0:
                return ec_rote, et_rote

        if ret_rote is not None:
            dict_platoons_allocation = ret_rote
            golog.log(
                "INFO",
                "Using ROTECODEX allocations stored in platoon_allocations for " + tbs_round
            )
        elif tbChannel_id != 0:
            ec, et, ret = await read_eb_allocation(tbChannel_id, echostation_id, tb_name)
            if ec != 0:
                return ec, et
            dict_platoons_allocation = ret[0]
        else:
            dict_platoons_allocation = {}

        for platoon in dict_platoons_allocation:
            golog.log("DBG", "dict_platoons_allocation["+platoon+"]="+str(dict_platoons_allocation[platoon]))
    
    else:
        dict_platoons_allocation = {}

        if free_platoons and targets_free_platoons==None:
            list_zone_names = [x["zone_name"].split("-")[1] for x in list_open_territories]
            targets_free_platoons = "/".join(list_zone_names)

    
    #Comparaison des dictionnaires
    #Recherche des persos non-affectés
    list_platoon_names = sorted(dict_platoons_done.keys())
    phase_names_already_displayed = []
    list_missing_platoons, list_err = go.get_missing_platoons(
                                            dict_platoons_done, 
                                            dict_platoons_allocation,
                                            list_open_territories,
                                            targets_free_platoons=targets_free_platoons)

    # Suppress allocations for platoons at 14/15 when their configured strategy
    # is PRELOAD (reconX_full=False). PRELOAD allocations are intentionally
    # left for the last player to complete.
    dict_preload_platoons = {}
    query = """
        SELECT s.zone_id,
               COALESCE(s.recon1_full, 1),
               COALESCE(s.recon2_full, 1),
               COALESCE(s.recon3_full, 1),
               COALESCE(s.recon4_full, 1),
               COALESCE(s.recon5_full, 1),
               COALESCE(s.recon6_full, 1)
        FROM tb_strategy AS s
        INNER JOIN tb_history AS h
                ON h.id = s.tb_id
               AND h.current_round = s.round
        WHERE h.guild_id = %s
          AND h.stars_final IS NULL
    """
    db_data = await connect_mysql.get_table_async(query, (guild_id,))
    if db_data:
        for row in db_data:
            zone_definition = dict_tb.get(row[0])
            if not isinstance(zone_definition, dict) or not zone_definition.get("name"):
                continue
            zone_name = zone_definition["name"]
            for platoon_position in range(1, 7):
                if not bool(row[platoon_position]):
                    dict_preload_platoons[(zone_name, platoon_position)] = True

    list_missing_platoons = [
        allocation for allocation in list_missing_platoons
        if not (
            dict_preload_platoons.get(
                (allocation["platoon"][:-2],
                 int(allocation["platoon"].rsplit("-", 1)[1])), False
            )
            and sum(
                len(players) - players.count("")
                for players in dict_platoons_done[allocation["platoon"]].values()
            ) >= 14
        )
    ]

    # Apply the same suppression to the explanatory "not assigned by bot" errors.
    list_err = [
        err for err in list_err
        if not (
            dict_preload_platoons.get(
                (err.split(": ", 1)[0][:-2],
                 int(err.split(": ", 1)[0].rsplit("-", 1)[1])), False
            )
            and sum(
                len(players) - players.count("")
                for players in dict_platoons_done[
                    err.split(": ", 1)[0]
                ].values()
            ) >= 14
        )
    ]

    #Affichage des deltas ET auto pose par le bot
    full_txt = ''
    cur_phase = 0

    #Affichage du statut de chaque peloton avant de mettre la liste des joueurs
    list_terr_status = []
    for terr in list_open_territories:
        terr_txt = "__"+terr["zone_name"]+"__: "
        count_15 = 0
        for i_platoon in range(1,7):
            platoon_name = terr["zone_name"]+"-"+str(i_platoon)
            count_done = 0
            for unit in dict_platoons_done[platoon_name]:
                needed_units = len(dict_platoons_done[platoon_name][unit])
                missing_units = dict_platoons_done[platoon_name][unit].count('')
                count_done += (needed_units - missing_units)
            terr_txt += str(count_done)+" "
            if count_done==15:
                count_15+=1

        #overall status of the platoon zone
        if count_15 == 6:
            terr_txt = emojis.check + terr_txt
        elif "cmdState" in terr and terr["cmdState"] == "IGNORED":
            terr_txt = emojis.prohibited + terr_txt
        else:
            terr_txt = emojis.rightpointingindex + terr_txt

        if "cmdMsg" in terr:
            terr_txt += "("+terr["cmdMsg"]+")"
        list_terr_status.append([terr["zone_name"], terr_txt])

    #sort by zone position
    list_terr_status = sorted(list_terr_status, key=lambda x:dict_tb[tb_id]["zonePositions"][x[0].split("-")[1].rstrip("b")] + 0.5*x[0].split("-")[1].endswith("b"))
    for terr_status in list_terr_status:
        full_txt += terr_status[1]+"\n"
    full_txt += "---\n"

    list_info_txt = []
    list_bot_txt = []
    required_bot_deployments = {} #key=platoon_name / value=[perso1, perso2...]
    displayed_player_lines = 0
    for missing_platoon in sorted(list_missing_platoons, key=lambda x: (x["platoon"][:4], 
                                                                        str(x["player_name"]), 
                                                                        x["platoon"])):
        allocated_player = missing_platoon["player_name"]
        platoon_name = missing_platoon["platoon"]
        perso = missing_platoon["character_name"]

        # Manage if the notification is sent or not
        # NOT SENT if the platoon zone is locked
        # NOT SENT if the user has defined filter zones and the platoon is not in the filter
        platoon_locked = missing_platoon["locked"]
        if filter_zones != []:
            platoon_allowed = False
            for f in filter_zones:
                if f in platoon_name:
                    platoon_allowed = True

            if not platoon_allowed:
                platoon_locked = True

        # In case the command is meant to display to all
        # AND the platoon is locked or filtered, do not display it
        # which means to ignore it
        if display_mentions and platoon_locked:
            continue

        #write the displayed text
        if (allocated_player in dict_players_by_IG) and display_mentions:
            line_txt = '**' + \
                  dict_players_by_IG[allocated_player][1] + \
                  '** n\'a pas posé ' + perso + \
                  ' en ' + platoon_name
        elif allocated_player == None:
            # No player allocated
            # probablement pas alloué par le bot, donc normal de ne pas avoir de joueur
            # Rien à afficher
            continue
        else:
            #joueur non-enregistré ou mentions non autorisées,
            # on l'affiche quand même
            line_txt = '**' + allocated_player + \
                  '** n\'a pas posé ' + perso + \
                  ' en ' + platoon_name

            if platoon_locked:
                line_txt = "~~" + line_txt + "~~ ("+platoon_name+" est verrouillé)"

        #Pose auto du bot
        bot_line = False
        if deploy_allyCode!=None and not platoon_locked:
            if allocated_player == player_name:
                if not platoon_name in required_bot_deployments:
                    required_bot_deployments[platoon_name] = []
                required_bot_deployments[platoon_name].append(perso)
                bot_line = True

        phase_num = int(platoon_name.split('-')[0][-1])
        if cur_phase != phase_num:
            cur_phase = phase_num
            #full_txt += '\n---- **Phase ' + str(cur_phase) + '**\n'

        position = platoon_name.split('-')[1]
        if position == "bottom":
            position = "bot"

        too_late = False
        for open_terr in list_open_territories:
            if open_terr["zone_name"].endswith(position):
                if cur_phase < open_terr["phase"]:
                    too_late = True

        if too_late:
            if free_platoons:
                continue

            line_txt += ' -- *et c\'est trop tard*\n'
        else:
            line_txt += '\n'

        if not bot_line:
            full_txt += line_txt
            displayed_player_lines += 1

    # Read recon platoon strategies from tb_strategy for the active TB round.
    # A missing strategy row or NULL value means FULL (no preload).
    dict_reconx_strategy_full = {}
    if deploy_allyCode is not None and required_bot_deployments:
        query = """
            SELECT s.zone_id,
                   COALESCE(s.recon1_full, 1),
                   COALESCE(s.recon2_full, 1),
                   COALESCE(s.recon3_full, 1),
                   COALESCE(s.recon4_full, 1),
                   COALESCE(s.recon5_full, 1),
                   COALESCE(s.recon6_full, 1)
            FROM tb_strategy AS s
            INNER JOIN tb_history AS h
                    ON h.id = s.tb_id
                   AND h.current_round = s.round
            WHERE h.guild_id = %s
              AND h.stars_final IS NULL
        """
        db_data = await connect_mysql.get_table_async(query, (guild_id,))
        if db_data:
            for row in db_data:
                zone_definition = dict_tb.get(row[0])
                if not isinstance(zone_definition, dict) or not zone_definition.get("name"):
                    continue
                zone_name = zone_definition["name"]
                for platoon_position in range(1, 7):
                    dict_reconx_strategy_full[
                        (zone_name, platoon_position)
                    ] = row[platoon_position]

    # Deploy the bot required units
    # They are grouped by platoon to be more efficient
    for platoon_name in required_bot_deployments:
        zone_name = platoon_name[:-2]
        platoon_position = int(platoon_name.rsplit("-", 1)[1])
        strategy_full = dict_reconx_strategy_full.get(
            (zone_name, platoon_position), 1
        )
        preload = not bool(strategy_full)
        ec, et, ret_data = await go.deploy_platoons_tb(
                                        deploy_allyCode,
                                        platoon_name,
                                        required_bot_deployments[platoon_name],
                                        preload=preload)
        if ec == 0:
            deployed_names = ret_data[0]
            undeployed_names = ret_data[1]

            if len(deployed_names)==0:
                line_txt = "**"+player_name+"** n'a pas pu poser "+str(undeployed_names)+" en " + platoon_name + " >> il faut trouver un autre joueur !"
            else:
                line_txt = emojis.rightpointingindex+"**"+player_name+"** a posé "+str(deployed_names)+" en " + platoon_name
                if len(undeployed_names)>0:
                    line_txt += ", mais n'a pas pu poser "+str(undeployed_names) + " >> il faut trouver un autre joueur !"

            full_txt += line_txt+"\n"
        else:
            return ec, et

    if display_mentions and displayed_player_lines == 0:
        return 0, ""

    if len(list_missing_platoons)>0 or len(list_err)>0:
        for err in sorted(set(list_err)):
            full_txt += err + '\n'
    elif tbChannel_id==0:
        full_txt+='WAR: warbot non configuré pour vérifier les allocations EchoBot\n'
    else:
        full_txt += "Aucune erreur de peloton\n"

    return 0, full_txt

##############################################################
# Function: update_tw_status
# Parameters: guild_id (string)
# Purpose: crée ou met à jour le statut de GT
##############################################################
async def update_tw_status(
        guild_id,
        backup_channel_id=None,
        allyCode=None,
        update_discord_logs=False,
        dict_guild=None,
        dict_events=None,
        guild_proto=None):

    tw_update_start = time.perf_counter()
    tw_stage_start = tw_update_start
    golog.log("INFO", (guild_id, backup_channel_id, allyCode))
    if allyCode==None:
        #using the warbot
        #ec, et, ret_tw_alerts = await go.get_tw_alerts(guild_id, -1)
        ret_tw_status = await connect_rpc.get_tw_status(
            guild_id, -1, manage_tw_end=True,
            dict_guild=dict_guild, dict_events=dict_events,
            guild_proto=guild_proto)
    else:
        #using player connection
        #ec, et, ret_tw_alerts = await go.get_tw_alerts(guild_id, 1, allyCode=allyCode)
        ret_tw_status = await connect_rpc.get_tw_status(guild_id, 1, allyCode=allyCode, 
                                                        manage_tw_end=True)

    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=get_tw_status seconds=%.3f" %
              (time.perf_counter() - tw_stage_start), identifier=guild_id)
    tw_stage_start = time.perf_counter()

    #Get the output channel
    query = "SELECT twChanOut_id "\
            "FROM guild_bot_infos "\
            "WHERE guild_id='"+guild_id+"'"
    golog.log('DBG', query)
    channel_id = await connect_mysql.get_value_async(query)
    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=channel_lookup seconds=%.3f" %
              (time.perf_counter() - tw_stage_start), identifier=guild_id)
    tw_stage_start = time.perf_counter()

    if channel_id == 0:
        if backup_channel_id==None:
            return 1, "ERR: pas de channel GT configuré pour la guilde "+guild_id, None
        channel_id = backup_channel_id
        
    tw_bot_channel = bot.get_channel(channel_id)
    golog.log("INFO", "TW channel: "+str(channel_id), identifier=guild_id)

    # TW basic info
    tw_id = ret_tw_status["tw_id"]
    if tw_id == None:
        #TW is over
        return 0, "", None

    tw_round = ret_tw_status["tw_round"]
    if tw_round == -1:
        return 1, "GT non démarrée, phase d'inscription", None

    #TW end summary table
    if "tw_summary" in ret_tw_status and ret_tw_status["tw_summary"]!=None:
        # Display TW results
        tw_summary = ret_tw_status["tw_summary"]
        for stxt in goutils.split_txt(tw_summary, MAX_MSG_SIZE):
            await tw_bot_channel.send('```\n' + stxt + '```')

        # Automatically post best-team report in the same channel as the TW summary.
        await send_tw_best_report(tw_bot_channel, ret_tw_status)

    #intialize parameters
    awayGuild = ret_tw_status["awayGuild"]
    list_opponent_squads = awayGuild["list_defenses"]
    list_opp_territories = awayGuild["list_territories"]
    homeGuild = ret_tw_status["homeGuild"]
    list_def_squads = homeGuild["list_defenses"]
    list_def_territories = homeGuild["list_territories"]

    #Launch TW alert function
    ec, et, ret_tw_alerts = await go.get_tw_alerts(guild_id,
                                                   tw_id,
                                                   list_opponent_squads,
                                                   list_opp_territories,
                                                   list_def_squads,
                                                   list_def_territories)

    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=get_tw_alerts seconds=%.3f" %
              (time.perf_counter() - tw_stage_start), identifier=guild_id)
    tw_stage_start = time.perf_counter()
    golog.log("DBG", "["+guild_id+"] get_tw_alerts err_code="+str(ec))
    if ec != 0:
        return ec, et, None

    [dict_messages, tw_ts] = ret_tw_alerts["alerts"]

    # TW ongoing
    dict_guild = ret_tw_status['rpc']['guild']
    dict_events = ret_tw_status['rpc']['events']
    tw = dict_guild["territoryWarStatus"][0]
    opp_guild_id = tw["awayGuild"]["profile"]["id"]
    opp_guild_name = tw["awayGuild"]["profile"]["name"]
    score = sum([int(x['zoneStatus']['score']) \
                 for x in tw['homeGuild']['conflictStatus']])
    opp_score = sum([int(x['zoneStatus']['score']) \
                     for x in tw['awayGuild']['conflictStatus']])
    currentRound = tw["currentRound"]

    # Check event for TW start, and load opponent guild
    swgohgg_opp_url = None
    tw_event_exists = await manage_events.exists("tw_start", guild_id, tw_id)
    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=event_exists seconds=%.3f exists=%s" %
              (time.perf_counter() - tw_stage_start, tw_event_exists), identifier=guild_id)
    tw_stage_start = time.perf_counter()
    if not tw_event_exists:
        golog.log("INFO", "["+guild_id+"] loading opponent TW guild...")

        #Fire and forget guild loading in the background
        asyncio.create_task(go.load_guild_from_id(opp_guild_id, True, True))

        #Display swgoh.gg link to opponent guild
        swgohgg_opp_url = "https://swgoh.gg/g/"+opp_guild_id

        #Delete potential previous tw_messages
        query = "DELETE FROM tw_messages WHERE guild_id='"+guild_id+"' "
        query+= "AND timestampdiff(HOUR, FROM_UNIXTIME(tw_ts/1000), CURRENT_TIMESTAMP)>24"
        golog.log("DBG", query)
        await connect_mysql.simple_execute_async(query)

        await manage_events.create_event("tw_start", guild_id, tw_id)
        golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=tw_start_setup seconds=%.3f" %
                  (time.perf_counter() - tw_stage_start), identifier=guild_id)
        tw_stage_start = time.perf_counter()

    # update DB
    await update_mysql.update_tw(guild_id, tw_id, opp_guild_id,
                                  opp_guild_name, score, opp_score,
                                  currentRound,
                                  homeGuild, awayGuild)
    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=update_tw_db seconds=%.3f" %
              (time.perf_counter() - tw_stage_start), identifier=guild_id)
    tw_stage_start = time.perf_counter()

    if update_discord_logs:
        #update events in discord channel
        # this function does not require RPC call as the required data
        # is provided in arguments
        #This is optional as bot users get this update from the update_rpc_data
        # in the update_rpc_60secs loop
        ec, et, ret_data = await connect_rpc.get_guildLog_messages(
                guild_id, 
                True, False, None, 
                dict_guild=dict_guild, 
                dict_events=dict_events)

        golog.log("INFO", (ec, et), identifier=guild_id)
        if ec!=0:
            golog.log("ERR", et)
            return ec, et, None
        else:
            log_data = {"CHAT": ret_data["CHAT"],
                        "TW": ret_data["TW"],
                        "TB": ret_data["TB"]}
            ec, et = await send_discord_logs(log_data, guild_id)
            golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=optional_discord_logs seconds=%.3f" %
                      (time.perf_counter() - tw_stage_start), identifier=guild_id)
            tw_stage_start = time.perf_counter()
            if ec!=0:
                golog.log("WAR", et)

    # Display Link to opponent guild
    if swgohgg_opp_url != None:
        if tw_bot_channel==None:
            print("Guilde adverse : "+swgohgg_opp_url)
        else:
            await tw_bot_channel.send("Guilde adverse : "+swgohgg_opp_url)

    #sort dict_messages
    # defense then lost territories then attack
    d_placements = {key:dict_messages[key] for key in [k for k in dict_messages.keys() if k.startswith("Placement:")]}
    d_home = {key:dict_messages[key] for key in [k for k in dict_messages.keys() if k.startswith("Home:")]}
    d_attack = {key:dict_messages[key] for key in [k for k in dict_messages.keys() if not ":" in k]}
    dict_messages = {**d_placements, **d_home, **d_attack}

    # Load message IDs and content-check metadata in one query.
    query = (
        "SELECT zone, msg_id, msg_content_hash, "
        "(msg_last_checked_at >= NOW() - INTERVAL 1 DAY) AS recently_checked "
        "FROM tw_messages WHERE guild_id=%s"
    )
    golog.log("DBG", query % (guild_id,))
    db_data = await connect_mysql.get_table_async(query, (guild_id,))
    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=existing_messages_query seconds=%.3f" %
              (time.perf_counter() - tw_stage_start), identifier=guild_id)
    tw_stage_start = time.perf_counter()

    existing_messages = {}
    existing_message_hashes = {}
    recently_checked = {}
    if db_data:
        for row in db_data:
            territory, msg_id, content_hash, was_checked_recently = row
            existing_messages[territory] = msg_id
            existing_message_hashes[territory] = content_hash
            recently_checked[territory] = bool(was_checked_recently)

    # Home messages are intentionally static. For editable messages, a recent
    # matching hash lets us skip Discord entirely. Reconcile unchanged messages
    # at least once per day so externally deleted messages are eventually found.
    editable_existing = [
        territory for territory in dict_messages
        if territory in existing_messages
        and (territory.startswith("Placement:") or ":" not in territory)
    ]
    expected_hashes = {
        territory: hashlib.sha256(dict_messages[territory].encode("utf-8")).hexdigest()
        for territory in editable_existing
    }
    messages_to_check = [
        territory for territory in editable_existing
        if existing_message_hashes.get(territory) != expected_hashes[territory]
        or not recently_checked.get(territory, False)
    ]
    skipped_recent = len(editable_existing) - len(messages_to_check)

    # Measure each Discord operation separately. This distinguishes API latency
    # (including Discord rate-limit waits) from local TW processing.
    discord_op_timings = {"fetch": [], "edit": [], "send": []}

    def record_discord_operation(operation, territory, started):
        elapsed = time.perf_counter() - started
        discord_op_timings[operation].append((territory, elapsed))
        if elapsed >= 1.0:
            golog.log(
                "INFO",
                "TW_DISCORD_OPERATION operation=%s territory=%s seconds=%.3f" %
                (operation, territory, elapsed),
                identifier=guild_id
            )

    # Fetch only messages whose desired content changed or whose daily
    # reconciliation check is due. Keep successful fetches concurrent.
    fetched_messages = {}
    missing_messages = set()
    if tw_bot_channel is not None and messages_to_check:
        async def fetch_tw_message(territory):
            old_msg_id = existing_messages[territory]
            started = time.perf_counter()
            try:
                message = await tw_bot_channel.fetch_message(old_msg_id)
                record_discord_operation("fetch", territory, started)
                return territory, message, None
            except discord.errors.NotFound:
                record_discord_operation("fetch", territory, started)
                golog.log("WAR", "TW message missing; it will be recreated: id="+str(old_msg_id))
                return territory, None, None
            except Exception as error:
                record_discord_operation("fetch", territory, started)
                return territory, None, error

        fetched = await asyncio.gather(
            *(fetch_tw_message(territory) for territory in messages_to_check)
        )
        for territory, message, error in fetched:
            if error is not None:
                raise error
            if message is None:
                missing_messages.add(territory)
            else:
                fetched_messages[territory] = message

    message_state_updates = []
    for territory in dict_messages:
        msg_txt = dict_messages[territory]
        golog.log("DBG", "["+guild_id+"] TW alert: "+msg_txt)

        if territory not in existing_messages:
            # First time this zone has a message.
            golog.log("INFO", "first time this zone has this message")
            if not bot_test_mode:
                if tw_bot_channel is None:
                    print(msg_txt)
                else:
                    send_started = time.perf_counter()
                    try:
                        new_msg = await tw_bot_channel.send(msg_txt)
                    finally:
                        record_discord_operation("send", territory, send_started)
                    query = (
                        "INSERT INTO tw_messages "
                        "(guild_id, tw_ts, zone, msg_id, msg_content_hash, msg_last_checked_at) "
                        "VALUES (%s, %s, %s, %s, %s, NOW())"
                    )
                    params = (
                        guild_id, int(tw_ts), territory, new_msg.id,
                        hashlib.sha256(msg_txt.encode("utf-8")).hexdigest()
                    )
                    golog.log("DBG", query)
                    await connect_mysql.simple_execute_async(query, params)

        elif territory.startswith("Placement:") or ":" not in territory:
            # A matching hash checked within the last day needs no Discord call.
            if territory not in messages_to_check:
                continue

            if tw_bot_channel is None:
                old_msg = None
                old_msg_txt = ""
            elif territory in missing_messages:
                old_msg = None
                old_msg_txt = None
            else:
                old_msg = fetched_messages[territory]
                old_msg_txt = old_msg.content

            if old_msg_txt is None:
                # The stored Discord message was deleted. Recreate it and
                # replace the stored ID only after Discord confirms the send.
                if not bot_test_mode:
                    send_started = time.perf_counter()
                    try:
                        new_msg = await tw_bot_channel.send(msg_txt)
                    finally:
                        record_discord_operation("send", territory, send_started)
                    message_state_updates.append((
                        new_msg.id, int(tw_ts),
                        hashlib.sha256(msg_txt.encode("utf-8")).hexdigest(),
                        guild_id, territory
                    ))
            elif old_msg_txt != msg_txt:
                if not bot_test_mode:
                    if old_msg is None:
                        print(msg_txt)
                    else:
                        edit_started = time.perf_counter()
                        try:
                            await old_msg.edit(content=msg_txt)
                        finally:
                            record_discord_operation("edit", territory, edit_started)
                    if old_msg is not None:
                        message_state_updates.append((
                            existing_messages[territory], int(tw_ts),
                            hashlib.sha256(msg_txt.encode("utf-8")).hexdigest(),
                            guild_id, territory
                        ))
            elif old_msg is not None:
                # A successful fetch confirmed that the persisted hash matches
                # Discord's actual content; refresh the reconciliation timestamp.
                message_state_updates.append((
                    existing_messages[territory], int(tw_ts),
                    hashlib.sha256(msg_txt.encode("utf-8")).hexdigest(),
                    guild_id, territory
                ))

    if message_state_updates:
        query = (
            "UPDATE tw_messages SET msg_id=%s, tw_ts=%s, "
            "msg_content_hash=%s, msg_last_checked_at=NOW() "
            "WHERE guild_id=%s AND zone=%s"
        )
        await connect_mysql.executemany_async(query, message_state_updates)

    golog.log(
        "INFO",
        "TW_MESSAGE_HASH_CACHE skipped_recent=%d checked=%d missing=%d" %
        (skipped_recent, len(messages_to_check), len(missing_messages)),
        identifier=guild_id
    )

    for operation, timings in discord_op_timings.items():
        total = sum(elapsed for _, elapsed in timings)
        maximum = max(timings, key=lambda item: item[1]) if timings else (None, 0.0)
        golog.log(
            "INFO",
            "TW_DISCORD_OPERATION_SUMMARY operation=%s count=%d total_seconds=%.3f "
            "max_seconds=%.3f max_territory=%s" %
            (operation, len(timings), total, maximum[1], maximum[0]),
            identifier=guild_id
        )

    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=discord_message_updates seconds=%.3f message_count=%d" %
              (time.perf_counter() - tw_stage_start, len(dict_messages)), identifier=guild_id)
    tw_stage_start = time.perf_counter()

    if tw_bot_channel==None:
        tw_bot_channel_id = None
    else:
        tw_bot_channel_id = tw_bot_channel.id

    golog.log("INFO", "TW_UPDATE_STATUS_TIMING stage=complete seconds=%.3f total_seconds=%.3f" %
              (time.perf_counter() - tw_stage_start,
               time.perf_counter() - tw_update_start), identifier=guild_id)
    return 0, "", tw_bot_channel_id

async def send_tb_summary(guild_name, tb_summary, channel_id):
    golog.log("INFO", "["+guild_name+"] tb_summary="+str(tb_summary)[:100]+" on channel "+str(channel_id))
    if channel_id!=0:
        tb_end_channel = bot.get_channel(channel_id)

        (csv, image, endTime, txt_results) = tb_summary
        date_txt = datetime.datetime.fromtimestamp(endTime).strftime("%d/%m")
        msg_txt = "# BT de "+guild_name+" terminée le "+date_txt
        msg_txt += "\n"+txt_results

        #prepare csv file
        export_path="/tmp/tbsummary"+guild_name+".csv"
        export_file = open(export_path, "w")
        export_file.write(csv)
        export_file.close()

        with BytesIO() as image_binary:
            image.save(image_binary, 'PNG')
            image_binary.seek(0)
            await tb_end_channel.send(content = msg_txt,
                files=[File(fp=image_binary, filename='image.png'),
                       File(export_path)])

##############################################################
# Function: update_rpc_data
# Parameters: guild_id (string)
# Purpose: crée ou met à jour le statut de GT
##############################################################
async def update_rpc_data(guild_id, allyCode=None, guild_bots=None):
    golog.log("START", (guild_id, allyCode))

    #Get guild infos from warbot or player
    if guild_bots==None:
        guild_bots = await connect_rpc.get_dict_bot_accounts()
    if allyCode==None:
        # this is a guild with warbot
        guildName = guild_bots[guild_id]["guildName"]
        tb_channel_end = guild_bots[guild_id]["tb_channel_end"]
        fight_estimation_type = guild_bots[guild_id]["tbFightEstimationType"]
    else:
        # no warbot, get infos from guild linked to player
        query = "SELECT guildName, tbChanEnd_id, tbFightEstimationType "\
                "FROM guild_bot_infos " \
                "JOIN players on players.guildId = guild_bot_infos.guild_id " \
                "WHERE allyCode = "+str(allyCode)
        golog.log("DBG", query)
        db_data = await connect_mysql.get_line_async(query)
        if db_data == None:
            guildName = ""
            tb_channel_end = 0
            fight_estimation_type = 0
        else:
            guildName = db_data[0]
            tb_channel_end = db_data[1]
            fight_estimation_type = db_data[2]

    #This RPC call gets everything once, so that next calls in the 
    # following lines are able to use cache data
    stage_started = time.perf_counter()
    ec, et, ret_data = await connect_rpc.get_guild_rpc_data(
            guild_id,
            ["TW", "TB", "CHAT"],
            1,
            allyCode=allyCode,
            guild_bots=guild_bots,
            guild_category="PERIODIC_REFRESH",
            event_output_format="protobuf",
            guild_output_format="protobuf",
            return_guild_proto=True)
    golog.log(
        "INFO",
        f"RPC_UPDATE_TIMING guild={guild_id} stage=get_guild_rpc_data "
        f"seconds={time.perf_counter() - stage_started:.3f} result={ec}",
        identifier=guild_id
    )

    if ec!=0:
        golog.log("ERR", et)
        return ec, et

    dict_guild = ret_data[0]
    dict_events = ret_data[2]
    guild_proto = ret_data[3]

    # Use typed protobuf status objects for the periodic event-state decision.
    # The dictionary snapshot remains temporarily available to legacy TB/TW
    # processors until those consumers are migrated in subsequent steps.
    if guild_proto is not None:
        selected_tb = next(
            (status for status in guild_proto.territoryBattleStatus
             if status.selected),
            None)
        selected_tb_id = selected_tb.instanceId if selected_tb else None
        tw_active = len(guild_proto.territoryWarStatus) > 0
    else:
        selected_tb = next((
            status for status in dict_guild.get("territoryBattleStatus", [])
            if status.get("selected", False)), None)
        selected_tb_id = selected_tb.get("instanceId") if selected_tb else None
        tw_active = bool(dict_guild.get("territoryWarStatus", []))
    previous_event_state = dict_guild_event_state.get(guild_id, {}) if allyCode is None else {}
    is_initial_guild_refresh = allyCode is None and not bool(previous_event_state)
    if allyCode is None:
        dict_guild_event_state[guild_id] = {
            "tb_active": selected_tb is not None,
            "tb_id": selected_tb_id,
            "tw_active": tw_active,
            "last_refresh": time.time(),
        }

    if allyCode is None:
        # Process TW immediately from the same fresh EVENT_SYNC response.
        # This avoids waiting for the old five-minute loop and avoids another guild RPC.
        try:
            tw_started = time.perf_counter()
            tw_ec, tw_et, _ = await update_tw_status(
                guild_id, dict_guild=dict_guild, dict_events=dict_events,
                guild_proto=guild_proto)
            golog.log(
                "INFO",
                f"RPC_UPDATE_TIMING guild={guild_id} stage=update_tw_status "
                f"seconds={time.perf_counter() - tw_started:.3f} result={tw_ec}",
                identifier=guild_id)
            if tw_ec != 0:
                golog.log("WAR", f"[{guild_id}] Immediate TW processing: {tw_et}")
            await record_guild_task_status(
                guild_id, "tw_status",
                state=("error" if tw_ec != 0 else
                       "active" if dict_guild_event_state[guild_id]["tw_active"] else "inactive"),
                error=tw_et if tw_ec != 0 else None
            )
        except Exception as tw_error:
            await record_guild_task_status(
                guild_id, "tw_status", state="error", error=repr(tw_error))
            golog.log("ERR", f"[{guild_id}] Immediate TW processing failed: {traceback.format_exc()}")

    #Update DB and website during TB
    stage_started = time.perf_counter()
    ec, et, tb_data = await connect_rpc.get_tb_status(
                                guild_id, "", -1,
                                fight_estimation_type=fight_estimation_type,
                                compute_estimated_platoons=True,
                                allyCode=allyCode,
                                dict_guild=dict_guild,
                                dict_TBmapstats=ret_data[1],
                                dict_all_events=dict_events,
                                update_db=True)
    golog.log(
        "INFO",
        f"RPC_UPDATE_TIMING guild={guild_id} stage=get_tb_status "
        f"seconds={time.perf_counter() - stage_started:.3f} result={ec}",
        identifier=guild_id
    )
    if allyCode is None:
        await record_guild_task_status(
            guild_id, "tb_status",
            state=("active" if selected_tb is not None and ec == 0 else
                   "error" if selected_tb is not None else "inactive"),
            error=et if selected_tb is not None and ec != 0 else None
        )

    if ec != 0:
        # No TB ongoing - close TB
        if tb_data!=None and "tb_summary" in tb_data and tb_data["tb_summary"]!=None:
            # Display TB summary
            await send_tb_summary(guildName, tb_data["tb_summary"], tb_channel_end)
    elif allyCode is None and selected_tb is not None:
        # The refresh already contains the complete TB status/mapstats/events.
        # Produce alerts immediately from this result instead of waiting for
        # the periodic monitoring pass or issuing another guild RPC.
        try:
            alert_started = time.perf_counter()
            alert_ec, alert_et, alert_data = await go.get_tb_alerts(
                guild_id, -1,
                dict_guild=dict_guild,
                dict_TBmapstats=ret_data[1],
                dict_all_events=dict_events,
                tb_data=tb_data)
            golog.log(
                "INFO",
                f"RPC_UPDATE_TIMING guild={guild_id} stage=get_tb_alerts "
                f"seconds={time.perf_counter() - alert_started:.3f} result={alert_ec}",
                identifier=guild_id)

            if alert_ec == 0:
                await process_tb_alerts_for_guild(guild_id, alert_data)
            await record_guild_task_status(
                guild_id, "tb_alerts",
                state="active" if alert_ec == 0 else "error",
                error=alert_et if alert_ec != 0 else None
            )
        except Exception as alert_error:
            await record_guild_task_status(
                guild_id, "tb_alerts", state="error", error=repr(alert_error))
            golog.log("ERR", f"[{guild_id}] Immediate TB alert processing failed: {traceback.format_exc()}")

        # Monitor platoons on the guild's configured period.
        is_new_tb = previous_event_state.get("tb_id") != dict_guild_event_state[guild_id]["tb_id"]
        platoon_started = time.perf_counter()
        platoon_ec, platoon_et = await update_tb_platoon_monitoring(
            guild_id, force_update=1 if is_new_tb else -1,
            suppress_alerts=is_initial_guild_refresh
        )
        await record_guild_task_status(
            guild_id, "tb_platoons",
            state="active" if platoon_ec == 0 else "error",
            error=platoon_et if platoon_ec != 0 else None
        )
        golog.log(
            "INFO",
            f"RPC_UPDATE_TIMING guild={guild_id} stage=tb_platoons "
            f"seconds={time.perf_counter() - platoon_started:.3f} result={platoon_ec}",
            identifier=guild_id
        )

    if allyCode is None and selected_tb is None:
        await record_guild_task_status(guild_id, "tb_alerts", state="inactive")
        await record_guild_task_status(guild_id, "tb_platoons", state="inactive")
    elif allyCode is None and ec != 0:
        await record_guild_task_status(guild_id, "tb_alerts", state="error", error=et)
        await record_guild_task_status(guild_id, "tb_platoons", state="error", error=et)

    
    #Update log channels
    stage_started = time.perf_counter()
    ec, et, ret_data = await connect_rpc.get_guildLog_messages(
                            guild_id,
                            True,
                            1,
                            allyCode=allyCode,
                            dict_guild=dict_guild,
                            dict_events=dict_events)
    golog.log(
        "INFO",
        f"RPC_UPDATE_TIMING guild={guild_id} stage=get_guildLog_messages "
        f"seconds={time.perf_counter() - stage_started:.3f} result={ec}",
        identifier=guild_id
    )

    golog.log("INFO", (ec, et), identifier=guild_id)
    if ec!=0:
        if allyCode is None:
            await record_guild_task_status(guild_id, "guild_logs", state="error", error=et)
        golog.log("ERR", et)
        return ec, et
    else:
        log_data = {"CHAT": ret_data["CHAT"],
                    "TW": ret_data["TW"],
                    "TB": ret_data["TB"]}
        stage_started = time.perf_counter()
        ec, et = await send_discord_logs(log_data, guild_id)
        golog.log(
            "INFO",
            f"RPC_UPDATE_TIMING guild={guild_id} stage=send_discord_logs "
            f"seconds={time.perf_counter() - stage_started:.3f} result={ec}",
            identifier=guild_id
        )
        if allyCode is None:
            await record_guild_task_status(
                guild_id, "guild_logs",
                state="error" if ec != 0 else "active",
                error=et if ec != 0 else None
            )
        if ec!=0:
            #failure to send logs is not critical
            return 0, et

    return 0, ""

###################
#IN: log_data = {"CHAT": [chatChan_id, list_chat_events],
#                "TW":   [twlogChan_id, list_tw_logs],
#                "TB":   [tblogChan_id, list_tb_logs]
#               }
async def send_discord_logs(log_data, guild_id):
    for logType in ["CHAT", "TW", "TB"]:
        channel_id = log_data[logType][0]
        list_logs = sorted(log_data[logType][1], key=lambda x:x[0])
        golog.log("INFO", 
                  (
                      logType, 
                      channel_id, 
                      len(list_logs)
                  ),
                  identifier=guild_id
                 )
        if channel_id != 0:
            try:
                output_channel = (bot.get_channel(channel_id) \
                                 or await bot.fetch_channel(channel_id))
            except Exception as e:
                output_channel = None

            if output_channel!=None:
                output_txt = ""
                golog.log("INFO", "list_logs="+str(list_logs), identifier=guild_id)
                for line in list_logs:
                    ts = line[0]
                    txt = line[1]
                    ts_txt = datetime.datetime.fromtimestamp(int(ts/1000)).strftime("%H:%M")
                    output_txt+=ts_txt+" - "+txt+"\n"
                if output_txt != "":
                    output_txt = output_txt[:-1]
                    for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                        await output_channel.send(txt)
                        golog.log(
                            "INFO", 
                            "send '"+txt+"' to channel "+str(channel_id),
                            identifier=guild_id)
            else:
                war_msg="Error while getting channel for id "+str(channel_id)
                golog.log("WAR", war_msg)
                return 1, war_msg
    return 0, ""

##############################################################
# Function: get_channel_from_channelname
# Parameters: channel_name (string) > nom de channel sous la forme <#1234567890>
# Purpose: récupère un objet channel pour écrire dans le channel spécifié
# Output: nominal > output_channel (objet channel), ""
#         si erreur > None, "message d'erreur" (string)
##############################################################
async def get_channel_from_channelname(ctx, channel_name):
    try:
        if channel_name.startswith("<#"):
            id_output_channel_txt = channel_name[2:-1]
        else: # https://discord/com/channels/
            id_output_channel_txt = channel_name.split('/')[-1]
        id_output_channel = int(id_output_channel_txt)
    except Exception as e:
        golog.log("ERR", e)
        return None, channel_name + ' n\'est pas un channel valide'

    output_channel = bot.get_channel(id_output_channel)
    if output_channel == None:
        return None, 'Channel ' + channel_name + '(id=' \
                    + str(id_output_channel) + ') introuvable'

    if not output_channel.permissions_for(output_channel.guild.me).send_messages:
        output_channel = ctx.message.channel
        return None, 'Il manque les droits d\'écriture dans ' \
                    + channel_name
            
    return output_channel, ''

##############################################################
# Function: manage_me
# Parameters: allyCode_txt (string) > code allié
# Purpose: affecte le code allié de l'auteur si "me"
# Output: code allié (string)
##############################################################
async def manage_me(ctx, alias, allow_tw):
    table_alias = alias.split('/')

    ret_allyCode = []

    #Get identity of command user
    dict_players_by_ID = (await get_mysql.load_config_players())[1]
    if ctx!=None and ctx.author.id in dict_players_by_ID:
        if not "main" in dict_players_by_ID[ctx.author.id]:
            err_msg = "Le compte discord <@"+ctx.author.id+"> est mal enregistré - pas de compte main"
            pass  # User-account and connection events are not monitoring-channel alerts
            return "ERR: problème d'enregistrement du compte, contactez le support"
        cmd_allyCode_txt = str(dict_players_by_ID[ctx.author.id]["main"][0])
        cmd_guild_id = str(dict_players_by_ID[ctx.author.id]["main"][2])
    else:
        cmd_allyCode_txt = None
        cmd_guild_id = None

    # Loop on given aliases
    for alias in table_alias:
        #Special case of 'me' as allyCode
        if alias == 'me':
            if cmd_allyCode_txt != None:
                ret_allyCode_txt = cmd_allyCode_txt
            else:
                ret_allyCode_txt = "ERR: \"me\" (<@"+str(ctx.author.id)+">) n'est pas enregistré dans le bot. Utiliser la comande `go.register <code allié>`"

        elif alias.upper() == "-TW":
            if not allow_tw:
                return "ERR: l'option -TW n'est pas utilisable avec cette commande"

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                return "ERR: commande non autorisée depuis un DM avec l'option -TW"

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send('ERR: '+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            #Launch the actuel search
            ec, et, allyCode = await connect_rpc.get_tw_opponent_leader(guild_id, allyCode=connected_allyCode)
            if ec != 0:
                return "ERR: "+et

            ret_allyCode_txt = allyCode

        elif alias.startswith('<@'):
            # discord @mention
            if alias.startswith('<@!'):
                discord_id = int(alias[3:-1])
            else: # '<@ without the !
                discord_id = int(alias[2:-1])
            golog.log("INFO", "command launched with discord @mention "+alias)
            if discord_id in dict_players_by_ID:
                ret_allyCode_txt = str(dict_players_by_ID[discord_id]["main"][0])
            else:
                ret_allyCode_txt = 'ERR: '+alias+' ne fait pas partie des joueurs enregistrés'

        elif re.match("[0-9]{3}-[0-9]{3}-[0-9]{3}", alias) != None:
            # 123-456-789 >> allyCode
            ret_allyCode_txt = alias.replace("-", "")

        elif alias.isnumeric():
            # number >> allyCode
            ret_allyCode_txt = alias

        else:
            if cmd_guild_id != None:
                # Look for the name among user's guild player names
                query = "SELECT name, allyCode FROM players "\
                        "WHERE NOT isnull(name) "\
                        "AND guildId='"+cmd_guild_id+"' "
                golog.log("DBG", query)
                guild_db_results = await connect_mysql.get_table_async(query)

                list_names = [x[0] for x in guild_db_results]
                closest_guild_names_db=difflib.get_close_matches(alias, list_names, 1)
                if len(closest_guild_names_db) == 0:
                    closest_guild_name_db = ""
                    closest_guild_name_db_score = 0
                else:
                    closest_guild_name_db = closest_guild_names_db[0]
                    closest_guild_name_db_score = difflib.SequenceMatcher(None, alias, closest_guild_name_db).ratio()
                    for r in guild_db_results:
                        if r[0] == closest_guild_name_db:
                            closest_guild_name_db_ac = str(r[1])
            else:
                closest_guild_name_db = ""
                closest_guild_name_db_score = 0

            # Look for the name among all player names
            # (including current guild. If there is a better match
            # elsewhere it will still be a better match. If there is an
            # equal match, we'll manage it later)
            query = "SELECT name, allyCode FROM players "\
                    "WHERE NOT isnull(name) "
            golog.log("DBG", query)
            all_db_results = await connect_mysql.get_table_async(query)

            list_names = [x[0] for x in all_db_results]
            closest_names_db=difflib.get_close_matches(alias, list_names, 1)
            if len(closest_names_db) == 0:
                closest_name_db = ""
                closest_name_db_score = 0
            else:
                closest_name_db = closest_names_db[0]
                closest_name_db_score = difflib.SequenceMatcher(None, alias, closest_name_db).ratio()
                for r in all_db_results:
                    if r[0] == closest_name_db:
                        closest_name_db_ac = str(r[1])

            #check among discord names
            if ctx != None and ctx.guild != None and (closest_name_db != alias):
                #Remove text in [] and in ()
                guild_members_clean = [[x.id, re.sub(r'\([^)]*\)', '',
                                        re.sub(r'\[[^)]*\]', '',x.display_name)).strip()]
                                        for x in ctx.guild.members]
                list_discord_names = [x[1] for x in guild_members_clean]
                closest_names_discord=difflib.get_close_matches(alias, list_discord_names, 1)
                if len(closest_names_discord) == 0:
                    closest_name_discord = ""
                    closest_name_discord_score = 0
                else:
                    closest_name_discord = closest_names_discord[0]
                    closest_name_discord_score = difflib.SequenceMatcher(None, alias, closest_name_discord).ratio()
            else:
                closest_name_discord = ""
                closest_name_discord_score = 0

            #Compare results and select the winner
            if closest_guild_name_db_score == 0 \
               and closest_name_db_score == 0 \
               and closest_name_discord_score == 0:

                golog.log("WAR", alias +" not found in DB and in discord")
                ret_allyCode_txt = "ERR: le joueur "+alias+" n'a pas été trouvé"

            elif closest_guild_name_db_score >= closest_name_db_score \
                 and closest_guild_name_db_score >= closest_name_discord_score:

                golog.log("INFO", alias +" looks like the DB guild name "+closest_guild_name_db)
                ret_allyCode_txt = closest_guild_name_db_ac

            elif closest_name_db_score >= closest_name_discord_score:

                golog.log("INFO", alias +" looks like the DB name "+closest_name_db)
                ret_allyCode_txt = closest_name_db_ac

            else:
                golog.log("INFO", alias + " looks like the discord name "+closest_name_discord)

                discord_id = [x[0] for x in guild_members_clean if x[1] == closest_name_discord][0]
                if discord_id in dict_players_by_ID:
                    ret_allyCode_txt = str(dict_players_by_ID[discord_id]["main"][0])
                else:
                    golog.log("ERR", alias + " ne fait pas partie des joueurs enregistrés")
                    ret_allyCode_txt = 'ERR: '+alias+' ne fait pas partie des joueurs enregistrés'

        ret_allyCode.append(ret_allyCode_txt)
    
    if len(ret_allyCode)==1:
        return ret_allyCode[0]
    else:
        return ret_allyCode

##############################################################
# Function: read_gsheets
# IN: gfile_name
# OUT: err_code (0 = OK), err_txt
##############################################################
async def read_gsheets(guild_id):
    try:
        err_code = 0
        err_txt = ""

        ec, et, d = await connect_gsheets.load_config_units(True)
        if ec != 0:
            err_txt += "ERR: erreur en mettant à jour les UNITS - "+et+"\n"
            err_code = 1

        d = await connect_gsheets.load_config_categories(True)
        if d == None:
            err_txt += "ERR: erreur en mettant à jour les CATEGORIES\n"
            err_code = 1

        ec, l, d = await connect_gsheets.load_config_teams(None, True)
        if ec != 0:
            err_txt += "ERR: erreur en mettant à jour les TEAMS GV\n"
            err_code = 1

        ec, l, d = await connect_gsheets.load_config_teams(guild_id, True)
        if ec == 2:
            err_txt += "ERR: pas de fichier de config pour ce serveur\n"
            err_code = 1
        elif ec == 3:
            err_txt += "ERR: pas d'onglet 'teams' dans le fichier de config\n"
            err_code = 1
        elif ec == 1:
            err_txt += "ERR: erreur en mettant à jour les TEAMS\n"
            err_code = 1

        err_code, [dt, m] = await connect_gsheets.get_tb_triggers(guild_id, True)
        if err_code != 0:
            err_txt += "ERR: erreur en mettant à jour les objectifs de BT\n"
            err_code = 1

        l = await connect_gsheets.load_tw_counters(guild_id, True)
        if l == None:
            err_txt += "ERR: erreur en mettant à jour les contres GT\n"
            err_code = 1

        ec, et = await connect_gsheets.load_config_statq()
        if ec != 0:
            err_txt += "ERR: erreur en mettant à jour les persos statq\n"
            err_code = 1

        return err_code, err_txt
    except Exception as e:
        golog.log("ERR", traceback.format_exc())

        return 1, "error while loading gsheet data"

##############################################################
#                                                            #
#                  EVENEMENTS                                #
#                                                            #
##############################################################

##############################################################
# Event: on_ready
# Parameters: none
# Purpose: se lance quand le bot est connecté
#          La première action consiste à recherger les infos de la guilde principale
#          afin d'assurer un refresh permanent du CACHE des membres de la guilde
# Output: none
##############################################################
@bot.event
async def on_ready():
    service_monitor.update(discord_connected=True, discord_connected_at=time.time())
    await bot.change_presence(
        activity=Activity(
            type=ActivityType.listening,
            name="go.help"
        )
    )

    await send_discord_connection_info()
    await restore_tb_alert_views()

    golog.log("INFO", "on_ready() completed")

async def send_discord_connection_info():
    """Send a standalone informational event for each successful Discord connection."""
    try:
        async with bot.http_session.get("https://v4.ident.me") as response:
            response.raise_for_status()
            ip = (await response.text()).strip() or "unknown"
    except Exception:
        ip = "unknown"
        golog.log("ERR", "Unable to retrieve public IP address: " + traceback.format_exc())

    msg = bot.user.name + " has connected to Discord from ip " + ip
    golog.log("INFO", msg)

    if not bot_test_mode:
        await monitoring_alerts.notify(
            "discord-connection:" + str(time.time_ns()),
            "Discord connection",
            msg,
            severity="info"
        )

@bot.event
async def on_connect():
    shard_id = getattr(bot, "shard_id", None)
    golog.log("INFO", "Discord gateway connected (shard_id=" + str(shard_id) + ")")

@bot.event
async def on_resumed():
    service_monitor.update(discord_connected=True, discord_connected_at=time.time())
    shard_id = getattr(bot, "shard_id", None)
    golog.log("INFO", "Discord gateway session resumed (shard_id=" + str(shard_id) + ")")

@bot.event
async def on_disconnect():
    service_monitor.update(discord_connected=False, discord_disconnected_at=time.time())
    shard_id = getattr(bot, "shard_id", None)
    msg = "Bot has disconnected from Discord (shard_id=" + str(shard_id) + ")"
    golog.log("INFO", msg)


##############################################################
# Event: on_reaction_add
# Parameters: reaction (object containing different other ones)
#             user (user taging with the emoji)
# Purpose: se lance quand une réaction est ajoutée à un message
# Output: none
##############################################################
@bot.event
async def on_raw_reaction_add(payload):
    if not bot_on_message:
        return

    message = await bot.get_channel(payload.channel_id).fetch_message(payload.message_id)
    emoji = payload.emoji.name
    reaction = discord.utils.get(message.reactions, emoji=emoji)
    user = payload.member
    
    await manage_reaction_add(user, message, reaction, emoji)

async def manage_reaction_add(user, message, reaction, emoji):
    try:

        #prevent reacting to bot's reactions
        if user == bot.user:
            return

        if isinstance(message.channel, DMChannel):
            guild_name = "DM"
            channel_name = "DM"
        else:
            guild_name = message.channel.guild.name
            channel_name = guild_name+"/"+message.channel.name

        author = message.author.display_name
        golog.log("DBG", "guild_name: "+guild_name)
        golog.log("DBG", "message: "+str(message.content))
        golog.log("DBG", "author of the message: "+str(author))
        if len(emoji)==1:
            golog.log("DBG", "emoji: "+str(emoji)+" (unicode: "+hex(ord(emoji))+")")
        else:
            golog.log("DBG", "emoji: "+str(emoji))
        golog.log("DBG", "user of the reaction: "+str(user))

        # Manage cycle arrows to re-launch a command
        if emoji == emojis.cyclearrows:
            # re-launch the command if it is a gobot command, originally launched by the author of the reaction
            lower_msg = message.content.lower().strip()
            #print(lower_msg)
            #print(lower_msg.startswith("go.") , message.author==user)
            if lower_msg.startswith("go.") and message.author==user:
                #remove user reaction, add temporary hourglass from bot
                await message.remove_reaction(emojis.cyclearrows, user)
                await message.add_reaction(emojis.hourglass)

                command_name = lower_msg.split(" ")[0].split(".")[1]
                golog.log("INFO", "Command "+message.content+" re-launched by "+user.display_name+" in "+channel_name)

                try:
                    await bot.process_commands(message)
                except Exception as e:
                    golog.log("ERR", traceback.format_exc())
                    if not bot_test_mode:
                        await monitoring_alerts.notify("discord-reaction-handler", "Discord reaction handler exception", repr(e), severity="warning", threshold=3)

                #remove hourglass, add the cyclearrow reaction from bot (so it may be reclickable)
                await message.remove_reaction(emojis.hourglass, bot.user)
                await message.add_reaction(emojis.cyclearrows)

        #Manage reactions to PGS messages
        for [rgt_user, list_msg_sizes] in list_tw_opponent_msgIDs:
            list_msg = [x[0] for x in list_msg_sizes]
            if message in list_msg:
                if emoji in emojis.letters and rgt_user == user:
                    img1_url = list_msg[0].attachments[0].url
                    img1_size = list_msg_sizes[0][1][0]

                    img2_position = list_msg.index(message)
                    img2_url = message.attachments[0].url
                    img2_sizes = list_msg_sizes[img2_position][1]

                    letter_position = emojis.letters.index(emoji)
                    if img1_url == img2_url:
                        letter_position += 1

                    for msg in list_msg:
                        await msg.delete()
                    list_tw_opponent_msgIDs.remove([rgt_user, list_msg_sizes])

                    image = portraits.get_result_image_from_images(img1_url, img1_size,
                                                                   img2_url, img2_sizes,
                                                                   letter_position)
                    with BytesIO() as image_binary:
                        image.save(image_binary, 'PNG')
                        image_binary.seek(0)
                        new_msg = await message.channel.send(content = "<@"+str(user.id)+"> Tu peux partager et commenter ton résultat",
                               file=File(fp=image_binary, filename='image.png'))

    except Exception as e:
        golog.log("ERR", traceback.format_exc())

##############################################################
# Event: on_message
# Parameters: message (discord object)
# Purpose: basic checks before running command
# Output: none
##############################################################
@bot.event
async def on_message(message):
    try:
        is_owner = (str(message.author.id) in config.GO_ADMIN_IDS.split(' '))
        if bot_admin_only_mode and not is_owner:
            # Do not let the test-admin instance process ordinary users'
            # messages or prefix commands.
            return

        if isinstance(message.channel, DMChannel):
            channel_name = "DM"
        else:
            channel_name = message.guild.name+"/"+message.channel.name

        golog.log("DBG", "New message by "+
                         message.author.display_name + 
                         " in "+channel_name)

        ### basic command management
        lower_msg = message.content.lower().strip()
        if lower_msg.startswith("go."):
            command_name = lower_msg.split(" ")[0].split(".")[1]
            golog.log("INFO", "Command "+message.content+" launched by "+message.author.display_name+" in "+channel_name)

            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await message.channel.send(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
            else:
                await bot.process_commands(message)

        ### after these are reaction to other messages than commands
        if not bot_on_message:
            return

        # Import ROTECODEX plan attachments as soon as they arrive.
        if is_rotecodex_author(message):
            golog.log("INFO", "New message by "+
                              message.author.display_name + 
                              " in "+channel_name)
            await process_rotecodex_message(message)

        ### forwarded messages to the bot in a DM
        if isinstance(message.channel, DMChannel):
            if message.reference!=None \
                and type(message.reference==MessageReference) \
                and message.message_snapshots!=None \
                and len(message.message_snapshots)==1:

                #This is a forwarded message, by DM, to the bot
                snapshot = message.message_snapshots[0]
                #print(snapshot.embeds)
                if snapshot.embeds!=None and len(snapshot.embeds)>0:
                    author_url = ''
                    for embed in snapshot.embeds:
                        dict_embed = embed.to_dict()
                        if "author" in dict_embed \
                            and "url" in dict_embed["author"]:

                            author_url = dict_embed["author"]["url"]

                        if "title" in dict_embed and dict_embed["title"].startswith("Guild registration status for "):
                            register_count = 0
                            for line in dict_embed["description"].split("\n"):
                                ret_re = re.search('(.*) \(([1-9]{9})\): <@!?(\d*)>.*', line)
                                if ret_re == None:
                                    continue
                                
                                player_name = ret_re.group(1)
                                allyCode_txt = ret_re.group(2)
                                discord_id_txt = ret_re.group(3)
                                ec, et = await register.register_player(
                                                    allyCode_txt,
                                                    discord_id_txt,
                                                    message.author.id)
                                if ec != 0:
                                    await message.channel.send("ERR:  et")
                                else:
                                    player_name = et
                                    await message.channel.send("Enregistrement de "+player_name+" réussi > lié au compte <@"+discord_id_txt+">")
                                    register_count +=1
                            await message.channel.send("Enregistrement réussi de "+str(register_count)+" joueurs")

                    if author_url.startswith('https://echobase.app'):
                        #This is a forward from Echostation
                        # Read then apply platoon allocations

                        await allocate_platoons_from_eb_DM(message)

                        return

        #Read messages from Juke's bot
        if message.author.id == config.JBOT_DISCORD_ID:
            golog.log("INFO", "New message by "+
                              message.author.display_name + 
                              " in "+channel_name)
            player_name = None
            for embed in message.embeds:
                dict_embed = embed.to_dict()

                if 'title' in dict_embed:
                    embed = dict_embed['title']
                    if embed.endswith("'s unit status"):
                        pos_name = embed.index("'s unit status")
                        player_name = embed[:pos_name]

                if player_name!=None and 'description' in dict_embed:
                    embed = dict_embed['description']
                    for line in embed.split('\n'):
                        if "%` for " in line:
                            unlocked = line.startswith(":white_check_mark:")
                            if line.endswith(":star:"):
                                line = line[:-8]
                            line_tab = line.split("`")
                            progress_txt = line_tab[1]
                            progress = int(progress_txt[:-1])
                            pos_name = line.index("%` for ") + 7
                            character_name = line[pos_name:]

                            update_mysql.update_gv_history("", player_name, character_name, False,
                                                            progress, unlocked, "j.bot")

        #Read messages from WookieBoot
        if message.author.id == config.WOOKIEBOT_DISCORD_ID:
            golog.log("INFO", "New message by "+
                              message.author.display_name + 
                              " in "+channel_name)
            await store_wookiebot_raid_estimates(message)

        #Read messages from Echobot
        if message.author.id == config.EB_DISCORD_ID:
            golog.log("INFO", "New message by "+
                              message.author.display_name + 
                              " in "+channel_name)
            for embed in message.embeds:
                dict_embed = embed.to_dict()
                if "author" in dict_embed:
                    embed_author = dict_embed["author"]
                    if "name" in embed_author:
                        author_name = embed_author["name"]
                        if author_name.startswith("Use one of the buttons below"):
                            #This is the EB message after a list of messages for EB allocation
                            # Time to lauch the reading of allocations
                            golog.log("INFO", "Read platoons from Echobot "+str(message.id))
                            tbChanRead_id = message.channel.id
                            query = "SELECT guild_id, echostation_id FROM guild_bot_infos " \
                                    "WHERE tbChanRead_id="+str(tbChanRead_id)
                            golog.log("DBG", query)
                            db_data = await connect_mysql.get_line_async(query)

                            if db_data==None:
                                #No need to read EchoBot message if the guild is
                                # not registered as using a warbot
                                return

                            guild_id = db_data[0]
                            echostation_id = db_data[1]
                            if guild_id != None:
                                    # Get guild information
                                    ec, et, dict_guild = await connect_rpc.get_guild_data_from_id(guild_id, 1)
                                    if ec != 0:
                                        golog.log('ERR', et)
                                    else:
                                        #Get TB info
                                        if not "territoryBattleStatus" in dict_guild:
                                            golog.log('WAR', "pas de BT en cours")
                                        else:
                                            tb_defId = dict_guild["territoryBattleStatus"][0]["definitionId"]
                                            dict_tb = data.get("tb_definition.json")
                                            tb_name = dict_tb[tb_defId]["shortname"]
                                            tb_currentRound = dict_guild["territoryBattleStatus"][0]["currentRound"]
                                            tb_currentRoundEndTime = int(dict_guild["territoryBattleStatus"][0]["currentRoundEndTime"])/1000
                                            if (tb_currentRoundEndTime - time.time()) < dict_tb[tb_defId]["phaseDuration"]/2000:
                                                # The allocation is sent close to the end of the round > for next round
                                                eb_phase = tb_currentRound+1
                                            else:
                                                eb_phase = tb_currentRound
                                            golog.log("INFO", (tb_currentRound, tb_currentRoundEndTime, time.time(), eb_phase))
                                            tbs_round=tb_name+str(eb_phase)
                                            ec, ret_txt = await get_platoons(guild_id, tbs_round, tbChanRead_id, echostation_id)
                        else:
                            golog.log("WAR", "unexpected name "+author_name)
                    else:
                        golog.log("WAR", "no name in embed_author "+str(embed_author))
                else:
                    golog.log("WAR", "no author in dict_embed "+str(dict_embed))

    except discord.errors.NotFound as e:
        # original message deleted, no need to try answering or reacting
        pass
    except Exception as e:
        golog.log("ERR", traceback.format_exc())
        if not bot_test_mode:
            await monitoring_alerts.notify("discord-on-message", "Discord message handler exception", repr(e), severity="warning", threshold=3)

##############################################################
@bot.event
async def on_message_edit(before, after):
    if not bot_on_message:
        return

    try:
        if isinstance(before.channel, DMChannel):
            channel_name = "DM"
        else:
            channel_name = before.guild.name+"/"+before.channel.name

        golog.log("INFO", "Message edited by "+before.author.display_name + " in "+channel_name+"\n" +\
                             "BEFORE:\n" + before.content + "\n" +\
                             "AFTER:\n" + after.content)

        #Read messages from WookieBoot
        if after.author.id == config.WOOKIEBOT_DISCORD_ID:
            golog.log("DBG", "Detecting WookieBot message edit...")
            await store_wookiebot_raid_estimates(after)

        #Read messages from Echobot
        # NOT IN PROD (with the if False), because reliability not confirmed
        if False and after.author.id == config.EB_DISCORD_ID:
            for embed in after.embeds:
                dict_embed = embed.to_dict()
                if 'description' in dict_embed:
                    description=dict_embed['description']
                    dict_ac_did = None
                    for line in description.split('\n'):
                        ret_re = re.search(".*`(\\d{9})`.*<@(\\d*)>.*", line)
                        if ret_re != None:
                            allyCode_txt = ret_re.group(1)
                            allyCode = int(allyCode_txt)
                            discord_id_txt = ret_re.group(2)
                            discord_id = int(discord_id_txt)
                            golog.log("INFO", "register "+allyCode_txt+" to "+discord_id_txt)

                            #Get guild list of ac/id from the first ac in the list
                            if dict_ac_did == None:
                                query = "SELECT players.allyCode, discord_id FROM player_discord " \
                                        "JOIN players ON players.allyCode=player_discord.allyCode " \
                                        "WHERE guildName = (SELECT guildName FROM players WHERE allyCode="+allyCode_txt+") "
                                golog.log("INFO", query)
                                db_data = await connect_mysql.get_table_async(query)

                                dict_ac_did = {}
                                for line in db_data:
                                    dict_ac_did[line[0]] = line[1]

                            #Test if already registered
                            already_registered = False
                            if allyCode in dict_ac_did:
                                if dict_ac_did[allyCode] == discord_id:
                                    already_registered = True

                            if not already_registered:
                                #Actual registration if not only registered

                                #Setup all potential previous accounts as alt
                                query = "UPDATE player_discord SET main=0 WHERE discord_id='"+discord_id_txt+"'"
                                golog.log("INFO", query)
                                #await connect_mysql.simple_execute_async(query)

                                #Add discord id in DB
                                query = "INSERT INTO player_discord (allyCode, discord_id)\n"
                                query+= "VALUES("+allyCode_txt+", "+discord_id_txt+") \n"
                                query+= "ON DUPLICATE KEY UPDATE discord_id="+discord_id_txt+",main=1"
                                golog.log("DBG", query)
                                #await connect_mysql.simple_execute_async(query)

                                golog.log("INFO", "Registering "+allyCode_txt+" for <@"+discord_id_txt+">")

    except Exception as e:
        golog.log("ERR", traceback.format_exc())

@bot.event
async def on_message_delete(message):
    if not bot_on_message:
        return

    #Unable to detect who is deleting a message
    if isinstance(message.channel, DMChannel):
        channel_name = "DM"
    else:
        channel_name = message.guild.name+"/"+message.channel.name

    golog.log("INFO", "Message deleted in "+channel_name+"\n" +\
                         "BEFORE:\n" + message.content)

# This function is called in on_message and on_message_edit
async def store_wookiebot_raid_estimates(message):
    # WookieBot identifies the command in the embed it sends back. Interaction
    # metadata no longer exposes the application-command name in discord.py.
    if len(message.embeds) != 1:
        return

    embed_title = message.embeds[0].title or ""

    if embed_title.startswith("Estimated Scores for "):
        # "raid guild" response
        for attachment in message.attachments:
            golog.log("DBG", "Reading attachment...")
            filename = attachment.filename
            if not filename.endswith(".csv"):
                continue

            raid_shortname = filename.split("_")[0]
            if filename == "droid-destruction-guild.csv":
                raid_name = "droiddestruction"
            elif raid_shortname == "krayt":
                raid_name = "kraytdragon"
            elif raid_shortname == "endor":
                raid_name = "speederbike"
            else:
                raid_name = raid_shortname

            golog.log("INFO", "Storing raid estimates from WookieBot for raid " + raid_name)
            file_content = await attachment.read()
            file_txt = file_content.decode("utf-8")
            ec, et = go.update_raid_estimates_from_wookiebot(raid_name, file_txt)
            if ec != 0:
                golog.log("ERR", et)

    else:
        # "guild ready gl" response: the title identifies the event and the
        # attached CSV follows <identifier>-ready-<timestamp>.csv.
        readiness_match = re.match(r"^.+ Readiness for .+$", embed_title)
        if readiness_match is None:
            return

        for attachment in message.attachments:
            golog.log("DBG", "Reading attachment...")
            filename_match = re.match(
                r"^(.+)-ready-(.+)\.csv$", attachment.filename
            )
            if filename_match is None:
                continue

            gl_shortname = filename_match.group(1)
            gl_name = "GLHONDO" if gl_shortname == "HONDO" else gl_shortname

            golog.log("INFO", "Storing GV progress from WookieBot for GL " + gl_name)
            file_content = await attachment.read()
            file_txt = file_content.decode("utf-8")
            ec, et = await go.update_gl_progress_from_wookiebot(gl_name, file_txt)
            if ec != 0:
                golog.log("ERR", et)

##############################################################
# Event: on_error_command
# Parameters: error (error raised by the command)
#             ctx (context of the command)
# Purpose: inform that a command is unknown
# Output: error message to the user
##############################################################
@bot.event
async def on_command_error(ctx, error):
    started = getattr(ctx, "_performance_command_started", None)
    if started is not None:
        performance_monitor.record_duration(
            "discord.command." + (ctx.command.qualified_name if ctx.command else "unknown"),
            time.perf_counter() - started, error=True,
        )
        ctx._performance_command_started = None
    if isinstance(error, AdminCommandOwnedElsewhere):
        # Another bot instance owns this admin user's commands. Stay silent:
        # do not react or send a message; the owning instance handles the event.
        return

    await ctx.message.add_reaction(emojis.thumb)
    if isinstance(error, commands.CommandNotFound):
        await ctx.send("ERR: commande inconnue")
        await ctx.message.add_reaction(emojis.redcross)
    elif isinstance(error, commands.errors.MissingRequiredArgument):
        cmd_name = ctx.command.name
        await ctx.send("ERR: argument manquant. Consultez l'aide avec go.help "+cmd_name)
        await ctx.message.add_reaction(emojis.redcross)
    elif isinstance(error, commands.errors.UnexpectedQuoteError) \
      or isinstance(error, commands.errors.InvalidEndOfQuotedStringError):
        cmd_name = ctx.command.name
        await ctx.send("ERR: erreur de guillemets. Les guillemets vont pas paires et doivent être précédés ou suivis d'un espace.")
        await ctx.message.add_reaction(emojis.redcross)
    elif isinstance(error, commands.CheckFailure):
        if not bot_test_mode:
            await ctx.send("ERR: commande interdite")
            await ctx.message.add_reaction(emojis.redcross)
    else:
        await ctx.send("ERR: erreur inconnue")
        await ctx.message.add_reaction(emojis.redcross)
        golog.log("ERR", traceback.format_exc())

        # monitoring webhook
        await monitoring_alerts.notify("discord-command-error", "Unhandled command exception", str(error), severity="warning", threshold=3)
        raise error

@bot.event
async def on_member_update(before, after):
    if before.avatar != after.avatar:
        golog.log("INFO", "Avatar change  for "+after.display_name)
    if before.display_name != after.display_name:
        golog.log("INFO", "Nickname change \""+before.display_name + "\" to \""+after.display_name+"\"")

@bot.event
async def on_user_update(before, after):
    if before.avatar != after.avatar:
        golog.log("INFO", "Avatar change  for "+after.display_name)
    if before.display_name != after.display_name:
        golog.log("INFO", "Nickname change \""+before.display_name + "\" to \""+after.display_name+"\"")

##############################################################
#                                                            #
#       COMMANDES REGOUPEES PAR CATEGORIE (COG)              #
#                                                            #
##############################################################

##############################################################
# Function: <role>_allowed
# Parameters: ctx (objet Contexte)
# Purpose: check is the user linked to ctx has the right role
#          in test mode, only the admins are allowed to launch commands
# Output: True/False
##############################################################
## Command checks

def admin_command(ctx):
    return str(ctx.author.id) in config.GO_ADMIN_IDS.split(' ')

def member_command(ctx):
    is_owner = (str(ctx.author.id) in config.GO_ADMIN_IDS.split(' '))
    return (not bot_test_mode) or is_owner

async def officer_command(ctx):
    is_officer = False
    is_server_admin = False

    if ctx.guild != None:
        # Can be an officer only if in a discord server, not in a DM
        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        list_did = None
        if ec==0:
            guild_id = bot_infos["guild_id"]

            query = "SELECT player_discord.discord_id " \
                    "FROM player_discord " \
                    "JOIN players ON player_discord.allyCode = players.allyCode " \
                    "WHERE guildId='"+guild_id+"' " \
                    "AND player_discord.discord_id<>'' AND guildMemberLevel>=3 "
            golog.log("DBG", query)
            db_data = await connect_mysql.get_column_async(query)
            if db_data == None:
                list_did = []
            else:
                list_did = db_data

            if ctx.author.id in list_did:
                is_officer = True
        else:
            golog.log("DBG", et)


        # Can have the rights if server admin
        is_server_admin = ctx.author.guild_permissions.administrator

    is_owner = (str(ctx.author.id) in config.GO_ADMIN_IDS.split(' '))
    allow_officer = ((is_officer or is_server_admin) and (not bot_test_mode)) or is_owner

    golog.log("INFO", [ctx.author.name, ctx.author.id, is_owner, is_officer, is_server_admin, allow_officer])
    return allow_officer

##############################################################
# Description: contains all background tasks
##############################################################
## Loop Cogs

class Loop60secsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        golog.log("INFO", "Start check_locked_bots_60secs")
        self._check_locked_bots_60secs.start()
        golog.log("INFO", "Start update_rpc_60secs")
        self._update_rpc_60secs.start()

    @tasks.loop(seconds=60)
    async def _check_locked_bots_60secs(self):
        # Each iteration gets a distinct run_id. Context propagates through
        # awaited calls into nested helpers that use golog.log().
        with golog.operation_context("check_locked_bots_60secs"):
            golog.log("INFO", "Loop check_locked_bots_60secs")
            try:
                await check_locked_bots_60secs(self.bot)
            except Exception:
                # Log the traceback before the context is reset, so it can be
                # correlated with the rest of this iteration's log messages.
                golog.log("ERR", traceback.format_exc())
                raise

    @_check_locked_bots_60secs.before_loop
    async def before_checked_locked_bots_60secs(self):
        with golog.operation_context("check_locked_bots_60secs.before_loop"):
            golog.log("INFO", "Waiting for Discord ready: check_locked_bots_60secs")
            await self.bot.wait_until_ready()
            golog.log("INFO", "Discord ready: check_locked_bots_60secs")

    @_check_locked_bots_60secs.error
    async def check_locked_bots_60secs_error(self, error):
        with golog.operation_context("check_locked_bots_60secs.error"):
            golog.log(
                "ERR",
                f"check_locked_bots_60secs stopped: {type(error).__name__}: {error}"
            )
            golog.log("ERR", traceback.format_exc())

    @tasks.loop(seconds=60)
    async def _update_rpc_60secs(self):
        # Separate operation name and run_id from the locked-bot loop.
        with golog.operation_context("update_rpc_60secs"):
            golog.log("INFO", "Loop update_rpc_60secs")
            try:
                await update_rpc_60secs(self.bot)
            except Exception:
                golog.log("ERR", traceback.format_exc())
                raise

    @_update_rpc_60secs.before_loop
    async def before_update_rpcts_60secs(self):
        with golog.operation_context("update_rpc_60secs.before_loop"):
            golog.log("INFO", "Waiting for Discord ready: update_rpc_60secs")
            await self.bot.wait_until_ready()
            golog.log("INFO", "Discord ready: update_rpc_60secs")

    @_update_rpc_60secs.error
    async def update_rpc_60secs_error(self, error):
        with golog.operation_context("update_rpc_60secs.error"):
            golog.log(
                "ERR",
                f"update_rpc_60secs stopped: {type(error).__name__}: {error}"
            )
            golog.log("ERR", traceback.format_exc())

class Loop60minutes(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.loop_60minutes.start()

    @tasks.loop(minutes=60)
    async def loop_60minutes(self):
        with golog.operation_context("loop_60minutes"):
            try:
                golog.log("INFO", "Loop loop_60minutes")
                await bot_loop_60minutes(self.bot)
            except Exception:
                golog.log("ERR", traceback.format_exc())
                raise

    @loop_60minutes.before_loop
    async def before_loop_60minutes(self):
        with golog.operation_context("loop_60minutes.before_loop"):
            golog.log("INFO", "Waiting for Discord ready: loop_60minutes")
            await self.bot.wait_until_ready()
            golog.log("INFO", "Discord ready: loop_60minutes")

    @loop_60minutes.error
    async def loop_60minutes_error(self, error):
        with golog.operation_context("loop_60minutes.error"):
            golog.log(
                "ERR",
                f"loop_60minutes stopped: {type(error).__name__}: {error}"
            )
            golog.log("ERR", traceback.format_exc())

##############################################################
# Class: AdminCog
# Description: contains all admin commands
##############################################################
## Command Cogs

class AdminCog(commands.Cog, name="Commandes pour les admins"):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name='performance', help='Affiche les métriques de performance du bot')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.performance")
    async def performance(self, ctx):
        snapshot = performance_monitor.get_snapshot()
        metrics = snapshot.get("metrics", {})
        gauges = snapshot.get("gauges", {})
        lag = snapshot.get("event_loop_lag_ms", {})

        output = ["**Performance GuionBot (métriques en mémoire depuis le démarrage)**"]
        if gauges:
            output.append("\n**Ressources / état**")
            for name in sorted(gauges):
                output.append(f"- {name}: {gauges[name]}")
        output.append(
            f"- Event loop lag: P95 {lag.get('p95_ms', 0)} ms, "
            f"max {lag.get('max_ms', 0)} ms (échantillons: {lag.get('count', 0)})"
        )

        if metrics:
            output.append("\n**Durées (triées par P95 décroissant)**")
            ordered = sorted(
                metrics.items(),
                key=lambda item: item[1].get("p95_seconds", 0),
                reverse=True
            )
            for name, values in ordered[:25]:
                output.append(
                    f"- **{name}**: P50 {values['p50_seconds']}s / "
                    f"P95 {values['p95_seconds']}s / P99 {values['p99_seconds']}s, "
                    f"max {values['max_seconds']}s; n={values['count']}, "
                    f"errors={values['errors']}"
                )
            if len(ordered) > 25:
                output.append(f"\n({len(ordered) - 25} autres métriques masquées)")
        else:
            output.append("\nAucune durée mesurée pour le moment.")

        output.append(
            "\nLes compteurs et percentiles sont cumulés depuis le démarrage; "
            "les percentiles utilisent les échantillons récents."
        )
        for txt in goutils.split_txt("\n".join(output), MAX_MSG_SIZE):
            await ctx.send(txt)

    ##############################################################
    # Command: cmd
    # Parameters: ctx (objet Contexte), arg (string)
    # Purpose: exécute la commande donnée entre guillemets et renvoie le résultat
    #          ex: go.cmd "ls -ltr CACHE" (bot déployé sous Linux)
    #          ex: go.cmd "dir CACHE" (bot déployé sous Windows)
    # ATTENTION : cette commande peut potentiellement écraser des fichiers
    #            ou perturber fortement le fonctionnement du bot!
    #            (c'est pour ça qu'elle est réservée aux développeurs)
    # Display: output de la ligne de commande, comme dans une console
    ##############################################################
    @commands.command(name='cmd', help='Shell sur le serveur')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.cmd")
    async def cmd(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        arg = " ".join(args)
        stream = os.popen(arg)
        output = stream.read()
        golog.log("INFO", 'CMD: ' + arg)
        golog.log("INFO", 'output: ' + output)
        for txt in goutils.split_txt(output, MAX_MSG_SIZE):
            await ctx.send('`' + txt + '`')
        await ctx.message.add_reaction(emojis.check)
        
    ##############################################################
    # Command: info
    # Parameters: ctx (objet Contexte)
    # Purpose: affiche un statut si le bot est ON, avec taille du CACHE
    # Display: statut si le bot est ON, avec taille du CACHE
    ##############################################################
    @commands.command(name='info', help='Statut du bot')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.info")
    async def info(self, ctx):
        await ctx.message.add_reaction(emojis.thumb)

        # get the DB information
        query = "SELECT guilds.name AS Guilde, \
                 count(*) as Joueurs, \
                 guilds.lastUpdated as MàJ, \
                 NOT(isnull(guild_bots.period)) as Warbot \
                 FROM guilds \
                 JOIN players ON players.guildId = guilds.id \
                 LEFT JOIN guild_bots ON guild_bots.guild_id = guilds.id \
                 WHERE update_period_hours>0 \
                 GROUP BY guilds.id \
                 ORDER BY guilds.lastUpdated DESC"
        golog.log("DBG", query)
        output_players = await connect_mysql.text_query_async(query)
        total_guilds = await connect_mysql.get_value_async("SELECT count(*) from guilds")
        total_players = await connect_mysql.get_value_async("SELECT count(*) from players")

        await ctx.send("**GuiOn bot is UP** since "+str(bot_uptime)+" (GMT)")
        await ctx.send("Guilde suivies :")
        output_txt=""
        for row in output_players:
            output_txt += str(row)+"\n"
        for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
            await ctx.send("``` " + txt[1:] + "```")
        await ctx.send("et au total "+str(total_guilds)+" guildes et "+str(total_players)+" joueur connus")

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: sql
    # Parameters: ctx (objet Contexte), arg (string)
    # Purpose: exécute la reqête donnée entre guillemets et renvoie le résultat
    #          ex: go.sql "SELECT * FROM members"
    # ATTENTION : cette commande peut potentiellement modifier la DB
    #            ou perturber fortement le fonctionnement du bot!
    #            (c'est pour ça qu'elle est réservée aux développeurs)
    # Display: output de la requête, s'il y en a un
    ##############################################################
    @commands.command(name='sql', help='Requête SQL dans la database')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.sql")
    async def sql(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        arg = " ".join(args)
        output = await connect_mysql.text_query_async(arg)
        golog.log('INFO', 'SQL: ' + arg)
        if len(output) >0:
            output_txt=''
            for row in output:
                output_txt+=str(row)+'\n'
            golog.log('INFO', output_txt)
            for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                await ctx.send('`' + txt + '`')
        else:
            await ctx.send('*Aucun résultat*')
        
        await ctx.message.add_reaction(emojis.check)
        
    ##############################################################
    # Command: fsg
    # Parameters: allyCode
    # Purpose: get latest info from API
    ##############################################################
    @commands.command(name='fsg',
                 brief="Force la synchro API d'une Guilde",
                 help="Force la synchro API d'une Guilde\n\n"\
                      "Exemple: go.fsg 123456789")
    @commands.check(admin_command)
    @golog.with_operation_context("admin.fsg")
    async def fsg(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            if len(args)!=1:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help fsg")

            allyCode = await manage_me(ctx, args[0], False)
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            err_code, err_txt, dguild = await go.load_guild(allyCode, True, True,
                                                  force_update=True)

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: fsj
    # Parameters: allyCode
    #             "clearcache" (or any other text)
    # Purpose: get latest info from API, and also clear cache XML if reaquired
    # Display: INFO if new data if different from the previous
    ##############################################################
    @commands.command(name='fsj',
                 brief="Force la synchro API d'un Joueur",
                 help="Force la synchro API d'un Joueur\n\n"\
                      "Exemple: go.fsj 123456789\n"\
                      "Exemple: go.fsj 123456789 Alex 123123123\n"\
                      "Exemple: go.fsj me clearcache")
    @commands.check(admin_command)
    @golog.with_operation_context("admin.fsj")
    async def fsj(self, ctx, *options):
        await ctx.message.add_reaction(emojis.thumb)

        options = list(options)
        clear_cache = False
        if "clearcache" in options:
            clear_cache = True
            options.remove("clearcache")

        for ac in options:
            allyCode = await manage_me(ctx, ac, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            query = "SELECT CURRENT_TIMESTAMP"
            golog.log("DBG", query)
            timestamp_before = await connect_mysql.get_value_async(query)
            e, t, player_before = await go.load_player( allyCode, -1, True)
            if e!=0:
                await ctx.send(t)
                await ctx.message.add_reaction(emojis.redcross)
                return

            player_id = player_before["playerId"]
            if clear_cache:
                player_cache.delete_player_cache(player_id)

            e, t, player_now = await go.load_player(allyCode, 1, False)
            if e!=0:
                await ctx.send(t)
                await ctx.message.add_reaction(emojis.redcross)
                return

            delta_player = await goutils.delta_dict_player(player_before, player_now)

            query = "SELECT * FROM roster_evolutions\n"
            query+= "WHERE allyCode="+allyCode+"\n"
            query+= "AND timestamp >= '"+str(timestamp_before)+"'\n"
            query+= "ORDER BY timestamp DESC"
            golog.log("DBG", query)

            output = await connect_mysql.text_query_async(query)
            if len(output) >0:
                output_txt=''
                for row in output:
                    output_txt+=str(row)+'\n'
                golog.log('INFO', output_txt)
                for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                    await ctx.send('`' + txt + '`')
            else:
                await ctx.send(allyCode + ' : *Aucune mise à jour*')
        
        await ctx.message.add_reaction(emojis.check)


    ##############################################################
    # Command: lockbot
    # Parameters: None
    # Purpose: locks the bot, prevents user to use commands
    # Display: None
    #############################################################
    @commands.command(name='lockbot', help='Verrouille le bot')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.lockbot")
    async def lockbot(self, ctx):
        await ctx.message.add_reaction(emojis.thumb)

        lock_bot()

        c, txt = display_command_queue()
        if c==0:
            await ctx.send("No command running")
        else:
            await ctx.send("running commands:\n"+txt)

        await ctx.message.add_reaction(emojis.check)

    @commands.command(name='unlockbot', help='Verrouille le bot')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.unlockbot")
    async def unlockbot(self, ctx):
        await ctx.message.add_reaction(emojis.thumb)

        unlock_bot()

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: servers
    # Parameters: Aucun
    # Purpose: affiche les serveurs discord qui utilisent le bot
    # Display: liste Nom / ID
    #############################################################
    @commands.command(name='servers', help='Liste des serveurs discord du bot')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.servers")
    async def servers(self, ctx):
        await ctx.message.add_reaction(emojis.thumb)
        output_txt = ""
        for g in bot.guilds:
            for m in g.members:
                if m.guild_permissions.administrator and not m.bot:
                    query = "SELECT allyCode FROM player_discord WHERE discord_id="+str(m.id)
                    db_data = await connect_mysql.get_column_async(query)
                    output_txt += g.name+ " ("+str(g.id)+"), "+m.name+" ("+str(m.id)+"), "+str(m.guild_permissions.administrator)+", "+str(db_data)+"\n"

        for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
            await ctx.send(txt)
        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: test
    # Parameters: ça dépend...
    # Purpose: commande de test lors du dev. Doit être mise en commentaires
    #          avant déploiement en service
    # Display: ça dépend
    #############################################################
    @commands.command(name='test', help='Réservé aux admins')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.test")
    async def test(self, ctx, *args):
        for g in bot.guilds:
            print(g.name, g.owner)

    @commands.command(name='reactioncheck', help='Liste ceux qui ont raégit à un message')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.reactioncheck")
    async def reactioncheck(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode = args[0]
        allyCode = await manage_me(ctx, allyCode, False)

        tab_msg = args[1].split('/')
        msg_id = int(tab_msg[-1])
        channel_id = int(tab_msg[-2])
        try:
            channel = bot.get_channel(channel_id)
            msg = await channel.fetch_message(msg_id)
            guild = channel.guild
        except discord.errors.NotFound as e:
            golog.log("ERR", "msg not found id="+str(msg_id))
            raise(e)
            await ctx.message.add_reaction(emojis.redcross)
            return
        except Exception as e:
            golog.log("ERR", str(sys.exc_info()[0]))
            golog.log("ERR", e)
            golog.log("ERR", traceback.format_exc())
            await ctx.message.add_reaction(emojis.redcross)
            return

        list_reactive_user_id = []
        for reaction in msg.reactions:
            async for user in reaction.users():
                list_reactive_user_id.append(user.id)
                guild_member = guild.get_member(user.id)
                if guild_member==None:
                    golog.log("INFO", f'{user} (NOT IN THE SERVER) has reacted with {reaction.emoji}')

        query = "SELECT name, discord_id FROM players "\
               +"JOIN player_discord ON players.allyCode=player_discord.allyCode "\
               +"WHERE guildName = ("\
               +"    SELECT guildName FROM players WHERE allyCode="+allyCode \
               +")"\
               +"ORDER BY name"

        golog.log("DBG", query)
        db_data = await connect_mysql.get_table_async(query)

        ret_txt = ""
        for line in db_data:
            if line[1]==None:
                line_txt = "No discord ID for "+line[0]
                golog.log("INFO", line_txt)
                ret_txt += line_txt + '\n'
            elif not line[1] in list_reactive_user_id:
                line_txt = line[0]+" has not reacted to the message"
                golog.log("INFO", line_txt)
                ret_txt += line_txt + '\n'

        #display the result in discord
        for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
            await ctx.send(txt)

        await ctx.message.add_reaction(emojis.check)

    @commands.check(admin_command)
    @commands.command(name='laeb',
                 brief="Lit les allocations EchoBot ou ROTECODEX",
                 help="Lit les allocations de BT dans le salon dédié (EchoBot ou pièces jointes ROTECODEX)\n\n"\
                      "Exemple : go.laeb")
    @golog.with_operation_context("admin.laeb")
    async def laeb(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            ###########################
            # get platoon allocations
            ##########
            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send('ERR: '+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            tbChannel_id = bot_infos["tbChanRead_id"]
            echostation_id = bot_infos["echostation_id"]
            if tbChannel_id==0:
                await ctx.send('ERR: warbot mal configuré (tbChannel_id=0)')
                await ctx.message.add_reaction(emojis.redcross)
                return

            ec, et, dict_guild = await connect_rpc.get_guild_data_from_id(guild_id, 1)
            if ec != 0:
                await ctx.send('ERR: '+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            if not "territoryBattleStatus" in dict_guild:
                await ctx.send('ERR: pas de BT en cours')
                await ctx.message.add_reaction(emojis.redcross)
                return

            tb_defId = dict_guild["territoryBattleStatus"][0]["definitionId"]
            dict_tb = data.get("tb_definition.json")
            tb_name = dict_tb[tb_defId]["shortname"]
            tb_currentRound = dict_guild["territoryBattleStatus"][0]["currentRound"]
            tb_currentRoundEndTime = int(dict_guild["territoryBattleStatus"][0]["currentRoundEndTime"])/1000
            if (tb_currentRoundEndTime - time.time()) < dict_tb[tb_defId]["phaseDuration"]/2000:
                # The allocation is sent close to the end of the round > for next round
                eb_phase = tb_currentRound+1
            else:
                eb_phase = tb_currentRound
            golog.log("INFO", (tb_currentRound, tb_currentRoundEndTime, time.time(), eb_phase))
            tbs_round=tb_name+str(eb_phase)

            ec, ret_txt = await get_platoons(guild_id, tbs_round, tbChannel_id, echostation_id)
            if ec != 0:
                await ctx.send('ERR: '+ret_txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())

    @commands.check(admin_command)
    @commands.command(name='sync', brief="Synchronise les commands slash")
    @golog.with_operation_context("admin.sync")
    async def sync(self, ctx, *arg):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            if len(arg)>0 and arg[0]=="clear":
                clear_commands=True
            else:
                clear_commands=False
            print(clear_commands)

            print("BEFORE - global")
            for g in bot.tree.get_commands():
                if type(g)==app_commands.commands.Command:
                    print(g.name)
                else:
                    for c in g.commands:
                        print(g.name, c.name)

            for guild in bot.guilds:
                print("#####"+guild.name)
                for g in bot.tree.get_commands(guild=guild):
                    if type(g)==app_commands.commands.Command:
                        print(g.name)
                    else:
                        for c in g.commands:
                            print(g.name, c.name)
                bot.tree.clear_commands(guild=guild)
                print("# cleared")
                for g in bot.tree.get_commands(guild=guild):
                    if type(g)==app_commands.commands.Command:
                        print(g.name)
                    else:
                        for c in g.commands:
                            print(g.name, c.name)
                if clear_commands == False:
                    bot.tree.copy_global_to(guild=guild)
                await bot.tree.sync(guild=guild)
                for g in bot.tree.get_commands(guild=guild):
                    if type(g)==app_commands.commands.Command:
                        print(g.name)
                    else:
                        for c in g.commands:
                            print(g.name, c.name)
                print("# synced")

            #bot.tree.clear_commands(guild=None)
            #await bot.tree.sync()
            await ctx.send('End')

            print("AFTER - global")
            for g in bot.tree.get_commands():
                if type(g)==app_commands.commands.Command:
                    print(g.name)
                else:
                    for c in g.commands:
                        print(g.name, c.name)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())

    ##############################################################
    # Command: releasesem
    # Parameters: semaphore ID (string)
    # Purpose: release locked semaphore in case of error
    # Display: None
    #############################################################
    @commands.command(name='releasesem', help='Deverrouile un sémaphore')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.releasesem")
    async def releasesem(self, ctx, id: str):
        await ctx.message.add_reaction(emojis.thumb)

        await release_sem(id)

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: listsem
    # Parameters: None
    # Purpose: release locked semaphore in case of error
    # Display: None
    #############################################################
    @commands.command(name='listsem', help='Liste les sémaphores actifs')
    @commands.check(admin_command)
    @golog.with_operation_context("admin.listsem")
    async def listsem(self, ctx, id: str):
        await ctx.message.add_reaction(emojis.thumb)

        list_sem = await list_semaphores()
        output_txt = '\n'.join(list_sem)
        await ctx.send(output_txt)

        await ctx.message.add_reaction(emojis.check)

##############################################################
# Class: TwCog - for Google accounts
# Description: contains all slash commands for TW
##############################################################
class TwCog(commands.GroupCog, name="gt"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    @app_commands.command(name="statut")
    @golog.with_operation_context("gt.statut")
    async def tw_status(self, interaction: discord.Interaction):
        try:
            # Add command to queue, check if bot is locked, check queue size
            ret_add, resp_msg = await add_command_to_queue(interaction)
            if ret_add != 0:
                remove_command_from_queue(interaction)
                return

            #get player config from DB
            ec, et, player_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            guild_id = player_infos["guild_id"]
            allyCode = player_infos["allyCode"]
            golog.log("INFO", "START "+allyCode+"@"+guild_id)

            # Remove update_rpc_data as the next update_tw_status (with allyCode) 
            # refreshes the data
            #err_code, err_txt = await update_rpc_data(guild_id, allyCode=allyCode)
            #if err_code != 0:
            #    txt = emojis.redcross+" ERR: "+err_txt
            #    await interaction.edit_original_response(content=txt)
            #    remove_command_from_queue(interaction)
            #    return

            err_code, err_txt, statusChan = await update_tw_status(
                    guild_id, 
                    backup_channel_id=interaction.channel.id, 
                    allyCode=allyCode,
                    update_discord_logs=True)

            if err_code != 0:
                txt = emojis.redcross+" ERR: "+err_txt
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            if statusChan==None:
                txt = emojis.check+" statut GT mis à jour"
            else:
                txt = emojis.check+" statut GT mis à jour dans <#"+str(statusChan)+">"

            await interaction.edit_original_response(content=txt)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

        remove_command_from_queue(interaction)
        return

    @app_commands.command(name="stats")
    @golog.with_operation_context("gt.stats")
    async def tw_stats(self, interaction: discord.Interaction):
        try:
            # Check if not is locked
            is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
                return

            # acknowledge command reception
            await interaction.response.defer(thinking=True)

            #get player config from DB
            ec, et, player_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                return

            guild_id = player_infos["guild_id"]
            allyCode = player_infos["allyCode"]
            golog.log("INFO", "START "+allyCode+"@"+guild_id)

            # Run the TW summary
            err_code, ret_txt = await go.print_tw_summary(guild_id, allyCode=allyCode)
            if err_code != 0:
                txt = emojis.redcross+" ERR: "+ret_txt
                await interaction.edit_original_response(content=txt)
                return

            # Print the results
            for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
                await interaction.channel.send('`'+txt+'`')

            #Main status for the command
            txt = emojis.check+" stats GT OK"
            await interaction.edit_original_response(content=txt)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

    @app_commands.command(name="défense")
    @app_commands.rename(units="unités")
    @golog.with_operation_context("gt.défense")
    async def tw_defense(self, interaction: discord.Interaction,
                         zone: str,
                         units: str):

        # Check if not is locked
        is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
        if islocked_bot() and not is_owner:
            golog.log("WAR", "bot is locked")
            await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
            return

        # acknowledge command reception
        await interaction.response.defer(thinking=True)

        #get player config from DB
        ec, et, player_infos = await get_mysql.get_google_player_info(interaction.channel.id)
        if ec!=0:
            txt = emojis.redcross+" ERR: "+et
            await interaction.edit_original_response(content=txt)
            return

        guild_id = player_infos["guild_id"]
        txt_allyCode = str(player_infos["allyCode"])
        golog.log("INFO", "START "+txt_allyCode+"@"+guild_id)

        # split units by <space>, preserving quoted strings
        characters = [p.strip('"') for p in re.split("( |\\\".*?\\\"|'.*?')", units) if p.strip()]

        # Launch the actual command
        ec, et = await go.deploy_def_tw(guild_id, txt_allyCode, zone, characters)
        if ec == 0:
            txt = emojis.check+" "+et
            await interaction.edit_original_response(content=txt)
        else:
            await interaction.edit_original_response(content=emojis.redcross+" "+et)

    # Function used to get dynamic list of TW opponents
    @golog.with_operation_context("gt.list_tw_opponents")
    async def list_tw_opponents(self, interaction: discord.Interaction, current: str):
        try:
            user_id = interaction.user.id

            query = "SELECT guildId FROM players " \
                    "JOIN player_discord ON player_discord.allyCode=players.allyCode " \
                    "WHERE discord_id="+str(user_id)+" " \
                    "AND main=1"
            golog.log("DBG", query)
            db_data = await connect_mysql.get_value_async(query)
            if db_data==None:
                return []

            guild_id = db_data
            golog.log("INFO", "START "+guild_id)

            dict_tw_counters = await connect_gsheets.load_tw_counters(guild_id, False)
            list_tw_opponents = list(dict_tw_counters.keys())
            filtered_opponents = [app_commands.Choice(name=value, value=value) 
                                  for value in list_tw_opponents if current.lower() in value.lower()]
            filtered_opponents.sort(key=lambda x:x.name)
            if len(filtered_opponents)>25:
                filtered_opponents = filtered_opponents[:25]
            return filtered_opponents

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

    @app_commands.command(name="contres")
    @app_commands.rename(opponent="adversaire")
    @app_commands.autocomplete(opponent=list_tw_opponents)
    @golog.with_operation_context("gt.contres")
    async def tw_counters(self, interaction: discord.Interaction,
                         opponent: str):

        try:
            # Check if not is locked
            is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
                return

            # acknowledge command reception
            await interaction.response.defer(thinking=True)

            # Launch the actual command
            user_id = interaction.user.id

            query = "SELECT guildId FROM players " \
                    "JOIN player_discord ON player_discord.allyCode=players.allyCode " \
                    "WHERE discord_id="+str(user_id)+" " \
                    "AND main=1"
            golog.log("DBG", query)
            db_data = await connect_mysql.get_value_async(query)
            if db_data==None:
                return []

            guild_id = db_data
            golog.log("INFO", "START "+guild_id)

            dict_tw_counters = await connect_gsheets.load_tw_counters(guild_id, False)

            if len(dict_tw_counters[opponent]) > 0:
                embedList = []
                for e in dict_tw_counters[opponent]:
                    if e["Statut"].lower().startswith("top prio"):
                        embed_color = 0xb10202 #red
                    elif e["Statut"].lower().startswith("lux"):
                        embed_color = 0x00ff19 #green
                    elif e["Statut"].lower().startswith("expériment"):
                        embed_color = 0x0a53a8 #blue
                    elif e["Statut"].lower().startswith("clean"):
                        embed_color = 0xff8000 #orange
                    else:
                        embed_color = 0x7e7e7e #gray
                    print(e["Statut"].lower(), embed_color)

                    embed = discord.Embed(title=e["Contre"]+" vs "+opponent, color=embed_color)
                    for key in e.keys():
                        if not key == "Contre":
                            if not e[key].strip() == "":
                                embed.add_field(name=key, value=e[key])

                    embedList.append(embed)

                await interaction.edit_original_response(content="Contres GT vs "+opponent, embeds=embedList)
            else:
                await interaction.edit_original_response(content=emojis.redcross+" aucun contre connu")

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

##############################################################
# Class: TbCog - for Google accounts
# Description: contains all slash commands for Tb
##############################################################
class TbCog(commands.GroupCog, name="bt"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    @app_commands.command(name="pose-pelotons")
    @golog.with_operation_context("tb.deploy_platoons")
    async def deploy_platoons(self, interaction: discord.Interaction):
        try:
            # Add command to queue, check if bot is locked, check queue size
            ret_add, resp_msg = await add_command_to_queue(interaction)
            if ret_add != 0:
                remove_command_from_queue(interaction)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            guild_id = bot_infos["guild_id"]
            tbChannel_id = bot_infos["tbChanRead_id"]
            echostation_id = bot_infos["echostation_id"]
            if tbChannel_id==0:
                txt = emojis.redcross+" ERR: warbot mal configuré (tbChannel_id=0)"
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            allyCode = bot_infos["allyCode"]
            player_name = bot_infos["player_name"]
            golog.log("INFO", "START "+allyCode+"@"+guild_id)

            ec, ret_txt = await check_and_deploy_platoons(guild_id, tbChannel_id, echostation_id, allyCode, player_name, False)
            if ec != 0:
                txt = emojis.redcross+" ERR: "+ret_txt
                await interaction.edit_original_response(content=txt)
            else:
                #filter deployment lines
                lines = []
                for l in ret_txt.split("\n"):
                    if l.startswith(emojis.rightpointingindex+"**"+player_name+"**"):
                        #chaton75 a posé [xxx] and ROTE2-LS-1
                        lines.append(l)
                    elif l.startswith("~~**"+player_name+"**"):
                        #chaton75 n'a pas posé xxx en ROTE2-LS-1 (verrouillé)
                        lines.append(l)
                    elif l.startswith("**"+player_name+"** n'a pas pu poser"):
                        #chaton75 n'a pas pu poser xxx >> il faut trouver un autre joueur !
                        lines.append(l)
                txt = "\n".join(lines)

                if txt=='':
                    txt = emojis.check+" rien à déployer"
                else:
                    txt = emojis.check+" déploiements effectués :\n"+txt
                await interaction.edit_original_response(content=txt)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

        remove_command_from_queue(interaction)
        return


    @app_commands.command(name="rare-toons")
    @golog.with_operation_context("tb.rare_toons")
    async def rare_toons(self, interaction: discord.Interaction,
                         guilde: str="me",
                         liste_zones: str="",
                         joueur: str=""):
        try:
            # Check if not is locked
            is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
                return

            # run command
            if liste_zones=='':
                list_zones=[]
            else:
                list_zones = liste_zones.split(" ")
            if joueur=="":
                filter_player=None
            else:
                filter_player=joueur
            await bot_commands.tb_rare_toons(interaction, guilde, list_zones, filter_player)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

    # Function used to get BT open zones, not forbidden
    @golog.with_operation_context("tb.list_allowed_tb_open_zones")
    async def list_allowed_tb_open_zones(self, interaction: discord.Interaction, current: str):
        try:
            user_id = interaction.channel.id

            query = "SELECT SUBSTRING_INDEX(zone_name, '-', -1), cmdCmd FROM tb_zones "\
                    "JOIN tb_history ON tb_history.id = tb_zones.tb_id AND tb_history.current_round=tb_zones.round "\
                    "JOIN players ON players.guildId=tb_history.guild_id "\
                    "JOIN user_bot_infos ON user_bot_infos.allyCode=players.allyCode " \
                    "WHERE channel_id="+str(user_id)+" "\
                    "AND CURRENT_TIMESTAMP < timestampadd(DAY, 6, start_date) "\
                    "AND score < score_step3 "\
                    "ORDER BY lower(name)"
            golog.log("DBG", query)
            db_data = await connect_mysql.get_table_async(query)
            if db_data==None:
                return []
            else:
                open_zones = []
                for value, cmdCmd in db_data:
                    if current.lower() in value.lower():
                        if cmdCmd==3:
                            zone_name = emojis.prohibited+value
                        else:
                            zone_name = value
                        open_zones.append(app_commands.Choice(name=zone_name, value=value))

                return open_zones

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

    @app_commands.command(name="déploie")
    @app_commands.rename(list_alias_txt="liste-persos")
    @app_commands.autocomplete(zone=list_allowed_tb_open_zones)
    @golog.with_operation_context("tb.deploy_tb")
    async def deploy_tb(self, interaction: discord.Interaction,
                        zone: str="",
                        list_alias_txt: str=""):
        try:
            # Check if not is locked
            is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
                return

            # run command
            await bot_commands.deploy_tb(interaction, zone, list_alias_txt)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")
            remove_command_from_queue(interaction)

CODEX_REMOD_API_BASE = "https://remod.swgoh-codex.com/api"


def load_codex_remod_secret():
    """Read the same Codex API secret used by html/codexcon.php."""
    secret_file = "/etc/remod-secret.txt"
    if os.path.isfile(secret_file) and os.access(secret_file, os.R_OK):
        with open(secret_file, "r", encoding="utf-8") as f:
            secret = f.read().strip()
            if secret:
                return secret

    php_secret_file = "/home/pi/GuionBot/SERVER_SECRETS/codex_secret.php"
    if os.path.isfile(php_secret_file) and os.access(php_secret_file, os.R_OK):
        with open(php_secret_file, "r", encoding="utf-8") as f:
            php_content = f.read()
        match = re.search(
            r"\$REMOD_API_SECRET\s*=\s*(['\"])(.*?)\1\s*;",
            php_content,
            re.DOTALL
        )
        if match:
            return match.group(2).replace("\\'", "'").replace('\\"', '"').strip()
    return None


async def run_codex_remod(dict_export, cancel_event, progress_callback):
    """Submit a restoreMyProgress export, report remote progress and return ZIP members."""
    secret = load_codex_remod_secret()
    if not secret:
        return 1, "Le secret de l'API Codex Remod est introuvable (codex_secret.php ou /etc/remod-secret.txt).", None

    headers = {"Authorization": "Bearer " + secret, "Accept": "application/json"}
    timeout = aiohttp.ClientTimeout(total=180, connect=10)
    job_id = None

    async with aiohttp.ClientSession(timeout=timeout) as session:
        form = aiohttp.FormData()
        form.add_field(
            "file",
            json_dumps(dict_export, ensure_ascii=False).encode("utf-8"),
            filename="restoreMyProgress.json",
            content_type="application/json"
        )
        form.add_field("lang", "fr")
        form.add_field("min_level", "all")
        form.add_field("free_unselected", "false")
        form.add_field("protect_level", "none")
        form.add_field("cible", "moyenne")
        form.add_field("poids_k1", "0.5")
        form.add_field("time_limit", "8")
        form.add_field("max_heroes", "0")
        form.add_field("suppr_vitesse_max", "10")
        form.add_field("sans_bot", "false")

        try:
            async with session.post(
                CODEX_REMOD_API_BASE + "/jobs",
                data=form,
                headers=headers
            ) as response:
                body = await response.json(content_type=None)
                if response.status < 200 or response.status >= 300:
                    detail = body.get("detail", body.get("error", "HTTP " + str(response.status))) if isinstance(body, dict) else "HTTP " + str(response.status)
                    return 1, "Codex Remod : " + str(detail), None
                job_id = body.get("id") if isinstance(body, dict) else None
                if not isinstance(job_id, str) or not re.fullmatch(r"[a-fA-F0-9-]{16,80}", job_id):
                    return 1, "Codex Remod a retourné un identifiant de tâche invalide.", None
        except Exception as error:
            golog.log("ERR", "Codex Remod submit failed: " + traceback.format_exc())
            return 1, "Impossible d'envoyer les données au serveur Codex Remod : " + str(error), None

        cancel_sent = False
        while True:
            if cancel_event.is_set() and not cancel_sent:
                try:
                    async with session.post(
                        CODEX_REMOD_API_BASE + "/jobs/" + job_id + "/cancel",
                        headers=headers
                    ) as response:
                        cancel_body = await response.json(content_type=None)
                        if response.status not in (200, 202, 409):
                            detail = cancel_body.get("detail", "HTTP " + str(response.status)) if isinstance(cancel_body, dict) else "HTTP " + str(response.status)
                            return 1, "Impossible d'annuler le calcul Codex Remod : " + str(detail), None
                    cancel_sent = True
                except Exception as error:
                    golog.log("ERR", "Codex Remod cancellation failed: " + traceback.format_exc())
                    return 1, "Erreur lors de l'annulation du calcul Codex Remod : " + str(error), None

            try:
                async with session.get(
                    CODEX_REMOD_API_BASE + "/jobs/" + job_id,
                    headers=headers
                ) as response:
                    state = await response.json(content_type=None)
                    if response.status < 200 or response.status >= 300:
                        detail = state.get("detail", "HTTP " + str(response.status)) if isinstance(state, dict) else "HTTP " + str(response.status)
                        return 1, "Impossible de suivre le calcul Codex Remod : " + str(detail), None
            except Exception as error:
                golog.log("ERR", "Codex Remod status request failed: " + traceback.format_exc())
                return 1, "Erreur lors du suivi du calcul Codex Remod : " + str(error), None

            if not isinstance(state, dict):
                return 1, "Réponse de statut invalide du serveur Codex Remod.", None

            status = state.get("status", "unknown")
            progress = state.get("progress") or {}
            if isinstance(progress, dict):
                done = progress.get("done", 0)
                total = progress.get("total", 0)
                pct = progress.get("pct", 0)
                await progress_callback(status, done, total, pct, state.get("queue_position"))

            if status == "done":
                break
            if status == "cancelled":
                return 2, "Calcul Codex Remod annulé.", None
            if status == "error":
                detail = state.get("error") or "Le serveur Codex Remod a signalé une erreur."
                diagnostic = state.get("log") or state.get("logs") or state.get("error_detail")
                if diagnostic:
                    golog.log("ERR", "Codex Remod error details: " + str(diagnostic)[:12000])
                return 1, str(detail), None

            await asyncio.sleep(4)

        try:
            async with session.get(
                CODEX_REMOD_API_BASE + "/jobs/" + job_id + "/zip",
                headers={**headers, "Accept": "application/zip, application/octet-stream"}
            ) as response:
                archive_bytes = await response.read()
                if response.status < 200 or response.status >= 300 or len(archive_bytes) < 4 or archive_bytes[:2] != b"PK":
                    return 1, "Impossible de télécharger l'archive de résultats Codex Remod.", None

            with zipfile.ZipFile(BytesIO(archive_bytes), "r") as archive:
                members = {
                    os.path.basename(name).lower(): archive.read(name)
                    for name in archive.namelist()
                    if not name.endswith("/")
                }
            progress_json = members.get("progress_out.json")
            comparison_html = members.get("comparaison_toutes_stats.html")
            delete_json = members.get("mods_a_supprimer.json")
            delete_csv = members.get("mods_a_supprimer.csv")
            if progress_json is None or comparison_html is None:
                missing = []
                if progress_json is None:
                    missing.append("progress_out.json")
                if comparison_html is None:
                    missing.append("comparaison_toutes_stats.html")
                return 1, "L'archive Codex Remod ne contient pas : " + ", ".join(missing), None

            try:
                json_loads(progress_json.decode("utf-8-sig"))
            except Exception:
                return 1, "Le fichier progress_out.json fourni par Codex Remod est invalide.", None

            mods_to_delete = []
            if delete_json is not None:
                try:
                    delete_data = json_loads(delete_json.decode("utf-8-sig"))
                    if isinstance(delete_data, dict):
                        delete_data = delete_data.get("mods", delete_data.get("mods_a_supprimer", []))
                    if isinstance(delete_data, list):
                        for item in delete_data:
                            mod_id = (
                                item.get("id", item.get("mod_id", item.get("mod_uid", item.get("modId"))))
                                if isinstance(item, dict) else item
                            )
                            if isinstance(mod_id, str) and mod_id.strip():
                                mods_to_delete.append(mod_id.strip())
                except Exception:
                    golog.log("ERR", "Invalid mods_a_supprimer.json in Codex Remod ZIP")
            elif delete_csv is not None:
                # Current website results use CSV; the mod ID is the second column
                # unless a recognised ID header is present (same rule as codexremod_results.js).
                try:
                    import csv
                    import io
                    rows = list(csv.reader(io.StringIO(delete_csv.decode("utf-8-sig"))))
                    if rows:
                        headers = [str(value).strip().lower().replace(" ", "_") for value in rows[0]]
                        id_index = next((i for i, value in enumerate(headers)
                                         if value in ("id_mod", "mod_id", "mod_uid", "id", "identifiant")), 1)
                        for row in rows[1:]:
                            if len(row) > id_index and row[id_index].strip():
                                mods_to_delete.append(row[id_index].strip())
                except Exception:
                    golog.log("ERR", "Invalid mods_a_supprimer.csv in Codex Remod ZIP")

            # Keep order while removing duplicates and reject malformed IDs.
            mods_to_delete = list(dict.fromkeys(
                mod_id for mod_id in mods_to_delete
                if re.fullmatch(r"[A-Za-z0-9_-]{6,100}", mod_id)
            ))

            return 0, "", {
                "progress_out": progress_json.decode("utf-8-sig"),
                "comparison_html": comparison_html,
                "mods_to_delete": mods_to_delete,
            }
        except Exception as error:
            golog.log("ERR", "Codex Remod ZIP processing failed: " + traceback.format_exc())
            return 1, "Erreur lors du traitement de l'archive Codex Remod : " + str(error), None
        finally:
            # Match the website workflow: remove the remote job after retrieving its result.
            try:
                async with session.delete(
                    CODEX_REMOD_API_BASE + "/jobs/" + job_id,
                    headers=headers
                ):
                    pass
            except Exception:
                golog.log("WAR", "Unable to delete completed Codex Remod job " + str(job_id))


class CodexRemodView(discord.ui.View):
    def __init__(self, ally_code, progress_json=None, comparison_html=None, initialdata=None,
                 player_proto=None, mods_to_delete=None, needed_inventory=None, cancel_event=None, owner_id=None, running=False, needs_sell=False):
        super().__init__(timeout=1800)
        self.ally_code = str(ally_code)
        self.progress_json = progress_json
        self.comparison_html = comparison_html
        self.initialdata = initialdata
        self.player_proto = player_proto
        self.mods_to_delete = list(mods_to_delete or [])
        self.needed_inventory = needed_inventory
        self.cancel_event = cancel_event
        self.owner_id = owner_id
        self.running = running
        if running:
            button = discord.ui.Button(label="Annuler", style=discord.ButtonStyle.danger)
            button.callback = self.cancel
            self.add_item(button)
        elif needs_sell:
            sell_button = discord.ui.Button(
                label="Vendre les " + str(len(self.mods_to_delete)) + " mods requis",
                style=discord.ButtonStyle.danger
            )
            sell_button.callback = self.sell_required_mods
            self.add_item(sell_button)
            cancel_button = discord.ui.Button(label="Annuler", style=discord.ButtonStyle.secondary)
            cancel_button.callback = self.dismiss
            self.add_item(cancel_button)
        else:
            apply_button = discord.ui.Button(label="Appliquer les mods en jeu", style=discord.ButtonStyle.success)
            apply_button.callback = self.apply
            self.add_item(apply_button)
            show_button = discord.ui.Button(label="Visualiser les suggestions", style=discord.ButtonStyle.primary)
            show_button.callback = self.visualize
            self.add_item(show_button)
            cancel_button = discord.ui.Button(label="Annuler", style=discord.ButtonStyle.secondary)
            cancel_button.callback = self.dismiss
            self.add_item(cancel_button)

    async def _check_owner(self, interaction):
        if self.owner_id is not None and interaction.user.id != self.owner_id:
            await interaction.response.send_message("Cette action appartient à l'utilisateur qui a lancé la commande.", ephemeral=interaction.guild is not None)
            return False
        return True

    async def cancel(self, interaction):
        if not await self._check_owner(interaction):
            return
        if self.cancel_event is not None:
            self.cancel_event.set()
        await interaction.response.edit_message(
            content="⏳ Annulation du calcul Codex Remod demandée…",
            view=self
        )

    async def dismiss(self, interaction):
        if not await self._check_owner(interaction):
            return
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Commande annulée. Aucune modification n'a été appliquée.", view=self)

    async def visualize(self, interaction):
        if not await self._check_owner(interaction):
            return
        html_file = discord.File(
            BytesIO(self.comparison_html),
            filename="comparaison_toutes_stats.html"
        )
        await interaction.response.send_message(
            "Voici le rapport HTML. Télécharge-le puis ouvre-le dans ton navigateur pour visualiser les suggestions.",
            file=html_file,
            ephemeral=interaction.guild is not None
        )

    async def sell_required_mods(self, interaction):
        if not await self._check_owner(interaction):
            return
        if not self.mods_to_delete:
            await interaction.response.send_message("La liste des mods à vendre est vide.", ephemeral=interaction.guild is not None)
            return

        ret_add, resp_msg = await add_command_to_queue(interaction)
        if ret_add != 0:
            remove_command_from_queue(interaction)
            await interaction.edit_original_response(content=resp_msg or "Impossible d'ajouter la vente à la file.")
            return

        acquired = False
        try:
            if await acquire_sem(self.ally_code, waiting=False) == 1:
                await interaction.edit_original_response(content=emojis.redcross + " Ce joueur a déjà une commande bot en cours.", view=None)
                return
            acquired = True

            await interaction.edit_original_response(
                content="⏳ Vente des " + str(len(self.mods_to_delete)) + " mods recommandés par Codex Remod…",
                view=None
            )
            ec, et = await manage_mods.sell_mods(
                self.mods_to_delete,
                self.ally_code,
                interaction=None
            )
            if ec != 0:
                await interaction.edit_original_response(
                    content=emojis.redcross + " La vente des mods a échoué : " + str(et),
                    view=None
                )
                return

            # Inventory has changed: do not reuse the pre-sale initialdata snapshot.
            next_view = CodexRemodView(
                self.ally_code,
                progress_json=self.progress_json,
                comparison_html=self.comparison_html,
                initialdata=None,
                player_proto=None,
                mods_to_delete=self.mods_to_delete,
                owner_id=self.owner_id
            )
            await interaction.edit_original_response(
                content=emojis.check + " " + str(len(self.mods_to_delete))
                + " mods vendus avec succès. Tu peux maintenant relancer le déplacement des mods en jeu.",
                view=next_view
            )
        except Exception:
            golog.log("ERR", "Codex remod sell callback failed: " + traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross + " Erreur pendant la vente des mods.", view=None)
        finally:
            if acquired:
                await release_sem(self.ally_code)
            remove_command_from_queue(interaction)


    async def apply(self, interaction):
        if not await self._check_owner(interaction):
            return
        ret_add, resp_msg = await add_command_to_queue(interaction)
        if ret_add != 0:
            remove_command_from_queue(interaction)
            await interaction.edit_original_response(content=resp_msg or "Impossible d'ajouter la commande à la file.")
            return

        acquired = False
        try:
            if await acquire_sem(self.ally_code, waiting=False) == 1:
                await interaction.edit_original_response(content=emojis.redcross + " Ce joueur a déjà une commande bot en cours.")
                return
            acquired = True

            # Simulate first, reusing the initialdata fetched during the export.
            # This makes the inventory/credit checks without changing any mods in game.
            await interaction.edit_original_response(
                content=emojis.hourglass + " Simulation des déplacements de mods…",
                view=None
            )
            sim_ec, sim_et, sim_data = await manage_mods.apply_modoptimizer_allocations(
                self.progress_json,
                self.ally_code,
                True,
                interaction=None,
                initialdata=self.initialdata,
                dict_player=self.player_proto
            )
            if not isinstance(sim_data, dict):
                sim_data = {}

            def format_details(data):
                details = data.get("cost", "")
                for key, reason in (
                    ("missing", "car ce mod n'existe plus"),
                    ("forbidden", "car ce mod est de niveau or pour un perso de gear inférieur à 12")
                ):
                    for unit, mod_ids in (data.get(key) or {}).items():
                        count = len(mod_ids)
                        details += "\n" + emojis.warning + " " + str(count) + (" mod" if count == 1 else " mods") + " ne peut" + ("" if count == 1 else " pas") + " être posé" + ("" if count == 1 else "s") + " sur " + unit + " " + reason
                return details

            sim_details = format_details(sim_data)
            if sim_data.get("inventory_full"):
                inventory_shortfall = max(0, int(sim_data.get("inventory_shortfall", 0) or 0))
                mods_to_sell = self.mods_to_delete[:inventory_shortfall]
                if inventory_shortfall > 0 and len(mods_to_sell) >= inventory_shortfall:
                    sell_view = CodexRemodView(
                        self.ally_code,
                        progress_json=self.progress_json,
                        comparison_html=self.comparison_html,
                        initialdata=self.initialdata,
                        player_proto=self.player_proto,
                        mods_to_delete=mods_to_sell,
                        needed_inventory=inventory_shortfall,
                        owner_id=self.owner_id,
                        needs_sell=True
                    )
                    await interaction.edit_original_response(
                        content=emojis.redcross + " Simulation échouée : il faut libérer "
                        + str(inventory_shortfall) + " places dans l'inventaire. "
                        + str(len(mods_to_sell)) + " mods de la liste Codex sont proposés à la vente."
                        + ("\n" + sim_details if sim_details else "")
                        + "\n\nConfirme leur vente pour relancer la simulation puis l'application.",
                        view=sell_view
                    )
                else:
                    await interaction.edit_original_response(
                        content=emojis.redcross + " Simulation échouée : il faut libérer "
                        + str(inventory_shortfall) + " places, mais la liste Codex ne contient pas assez de mods valides. Aucune vente n'a été effectuée."
                        + ("\n" + sim_details if sim_details else ""),
                        view=None
                    )
                return

            if sim_ec != 0:
                await interaction.edit_original_response(
                    content=emojis.redcross + " Simulation échouée : " + str(sim_et)
                    + ("\n" + sim_details if sim_details else ""),
                    view=None
                )
                return

            # The simulation passed: now perform the actual game changes.
            await interaction.edit_original_response(
                content=emojis.hourglass + " Simulation réussie. Application des mods en jeu…",
                view=None
            )
            ec, et, ret_data = await manage_mods.apply_modoptimizer_allocations(
                self.progress_json,
                self.ally_code,
                False,
                interaction=interaction,
                initialdata=self.initialdata,
                update_acknowledgement=False,
                dict_player=self.player_proto
            )
            if not isinstance(ret_data, dict):
                ret_data = {}
            details = format_details(ret_data)
            result = (emojis.check if ec == 0 else emojis.redcross) + " " + (details if ec == 0 else str(et) + ("\n" + details if details else ""))
            if len(result) > 1800:
                result = result[:1790] + "…"

            # Keep a fallback in case the inventory changes between simulation and apply.
            if "inventaire plein" in str(et).casefold():
                inventory_shortfall = max(0, int(ret_data.get("inventory_shortfall", 0) or 0))
                mods_to_sell = self.mods_to_delete[:inventory_shortfall]
                if inventory_shortfall > 0 and len(mods_to_sell) >= inventory_shortfall:
                    sell_view = CodexRemodView(
                        self.ally_code,
                        progress_json=self.progress_json,
                        comparison_html=self.comparison_html,
                        initialdata=self.initialdata,
                        player_proto=self.player_proto,
                        mods_to_delete=mods_to_sell,
                        needed_inventory=inventory_shortfall,
                        owner_id=self.owner_id,
                        needs_sell=True
                    )
                    await finish_cancelable_progress(
                        interaction,
                        result + "\n\nL'inventaire est devenu plein pendant l'application. Il faut libérer "
                        + str(inventory_shortfall) + " places. Confirme la vente des mods proposés pour relancer.",
                        view=sell_view
                    )
                    return

            for child in self.children:
                child.disabled = True
            if not await finish_cancelable_progress(interaction, result, view=None):
                await interaction.edit_original_response(content=result, view=None)
        except Exception:
            golog.log("ERR", "Codex remod apply callback failed: " + traceback.format_exc())
            error_message = emojis.redcross + " Erreur pendant l'application des mods."
            if not await finish_cancelable_progress(interaction, error_message, view=None):
                await interaction.edit_original_response(content=error_message, view=None)
        finally:
            if acquired:
                await release_sem(self.ally_code)
            remove_command_from_queue(interaction)


##############################################################
# Class: ModsCog - for Google accounts
# Description: contains all slash commands for mods
##############################################################
class ModsCog(commands.GroupCog, name="mods"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    @app_commands.command(name="modoptimizer")
    @golog.with_operation_context("mods.modoptimizer")
    async def modoptimizer(self, interaction: discord.Interaction,
                           fichier: discord.Attachment,
                           simulation: bool=False):
        try:
            # Add command to queue, check if bot is locked, check queue size
            ret_add, resp_msg = await add_command_to_queue(interaction)
            if ret_add != 0:
                remove_command_from_queue(interaction)
                return

            channel_id = interaction.channel_id

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            txt_allyCode = str(bot_infos["allyCode"])

            golog.log("INFO", "START mods.modoptimizer("+txt_allyCode+", fichier="+fichier.filename+", simu="+str(simulation)+")")

            #Check that this player is not already in progress by the bot
            ret = await acquire_sem(txt_allyCode, waiting=False)
            if ret == 1:
                txt = emojis.redcross+" ERR: ce joueur a déjà une commande bot en cours"
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            try:
                #Run the function
                player_path = "PLAYERDATA/"+txt_allyCode
                if not os.path.isdir(player_path):
                    os.mkdir(player_path)
                file_savename = player_path+"/modoptimizer_input.json"
                await fichier.save(file_savename)
                file_content = await fichier.read()
                try:
                    json_content = file_content.decode('utf-8')
                except :
                    await interaction.edit_original_response(content=emojis.redcross+" ERR impossible de lire le contenu du fichier "+fichier.url)
                    remove_command_from_queue(interaction)
                    return

                ec, et, ret_data = await manage_mods.apply_modoptimizer_allocations(
                                            json_content, 
                                            txt_allyCode, 
                                            simulation, 
                                            interaction=interaction)



                # Prepare warning info, to be displayed if error or success
                cost_and_missing = ""
                if "cost" in ret_data:
                    cost_and_missing += ret_data["cost"]
                if "missing" in ret_data and len(ret_data["missing"])>0:
                    for unit in ret_data["missing"]:
                        value=len(ret_data["missing"][unit])
                        if value==1:
                            cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mod ne peut pas être posé sur "+unit+" car ce mod n'existe plus"
                        else:
                            cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mods ne peuvent pas être posés sur "+unit+" car ils n'existent plus"
                if "forbidden" in ret_data and len(ret_data["forbidden"])>0:
                    for unit in ret_data["forbidden"]:
                        value=len(ret_data["forbidden"][unit])
                        if value==1:
                            cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mod ne peut pas être posé sur "+unit+" car ce mod est de niveau or pour un perso de gear inférieur à 12"
                        else:
                            cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mods ne peuvent pas être posés sur "+unit+" car ces mods sont de niveau or pour un perso de gear inférieur à 12"

                if ec == 0:
                    # The cost gets a SUCCESS sign
                    txt = emojis.check+" "+ cost_and_missing
                    if simulation:
                        txt = "[SIMULATION]"+txt
                    if len(txt)>1000:
                        txt=txt[:1000]+"..."
                    if not await finish_cancelable_progress(interaction, txt):
                        try:
                            await interaction.edit_original_response(content=txt)
                        except discord.errors.HTTPException:
                            output_channel = bot.get_channel(channel_id)
                            await output_channel.send(content=txt)
                else:
                    err_icon = emojis.warning if ec == 2 and not simulation else emojis.redcross
                    err_txt = err_icon+" "+et

                    # error happening in the middle of a simulation does not display cost
                    # simulation going to its end but failing displays cost
                    if not simulation or ec==2:
                        if len(cost_and_missing) > 0:
                            err_txt += "\n "+cost_and_missing
                        if len(err_txt)>1000:
                            err_txt=err_txt[:1000]+"..."

                    if not await finish_cancelable_progress(interaction, err_txt):
                        if not interaction.is_expired():
                            await interaction.edit_original_response(content=err_txt)
                        else:
                            # Interaction expired, send a message in the channel
                            output_channel = bot.get_channel(channel_id)
                            await output_channel.send(content=err_txt)

            finally:
                await release_sem(txt_allyCode)

        except Exception as e:
            performance_error = True
            golog.log("ERR", traceback.format_exc())
            error_message = emojis.redcross + " erreur inconnue"
            if simulation or not await finish_cancelable_progress(interaction, error_message):
                await interaction.edit_original_response(content=error_message)

        remove_command_from_queue(interaction)
        return

    @app_commands.command(name="enregistre-conf")
    @app_commands.rename(conf_name="nom-conf")
    @app_commands.rename(list_alias_txt="liste-persos")
    @golog.with_operation_context("mods.enregistre-conf")
    async def save_conf(self, interaction: discord.Interaction,
                           conf_name: str,
                           list_alias_txt: str):
        try:
            # Add command to queue, check if bot is locked, check queue size
            ret_add, resp_msg = await add_command_to_queue(interaction)
            if ret_add != 0:
                remove_command_from_queue(interaction)
                return

            channel_id = interaction.channel_id

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            txt_allyCode = str(bot_infos["allyCode"])
            conf_name = conf_name.strip()

            golog.log("INFO", "mods.save_conf("+txt_allyCode+", conf_name="+conf_name+", persos="+list_alias_txt+")")

            #transform list_alias parameter into list
            list_alias = list_alias_txt.split(" ")
            while "" in list_alias:
                list_alias.remove("")

            #Check if conf already exists
            query = "SELECT name FROM mod_config_list " \
                    "JOIN user_bot_infos ON user_bot_infos.allyCode=mod_config_list.allyCode " \
                    "WHERE channel_id="+str(channel_id)+" "\
                    "AND lower(name)='"+conf_name.lower()+"'"
            golog.log("INFO", query)
            db_data = await connect_mysql.get_column_async(query)
            if len(db_data) > 0:
                golog.log("INFO", "user confirmation requested")
                user_choice = await bot_commands.confirmationPrompt(interaction, "Voulez-vous écrasez la conf "+conf_name+" ?")
                if user_choice == False:
                    golog.log("INFO", "user has cancelled")
                    await interaction.edit_original_response(content=emojis.redcross+" enregistrement annulé")
                    remove_command_from_queue(interaction)
                    return

                golog.log("INFO", "user has confirmed")

            #Run the function
            ec, et = await manage_mods.create_mod_config(conf_name, txt_allyCode, list_alias)

            golog.log("INFO", "create_mod_config: "+str((ec, et)))
            if ec == 0:
                await interaction.edit_original_response(content=emojis.check+" "+et)
            else:
                await interaction.edit_original_response(content=emojis.redcross+" "+et)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

        remove_command_from_queue(interaction)
        return

    # Function used to get dynamic parameters in applique-conf and delete-conf
    @golog.with_operation_context("mods.list_player_configurations")
    async def list_player_configurations(self, interaction: discord.Interaction, current: str):
        try:
            user_id = interaction.channel.id

            query = "SELECT name FROM mod_config_list " \
                    "JOIN user_bot_infos ON user_bot_infos.allyCode=mod_config_list.allyCode " \
                    "WHERE channel_id="+str(user_id)+" "\
                    "ORDER BY lower(name)"
            golog.log("DBG", query)
            db_data = await connect_mysql.get_column_async(query)
            if db_data==None:
                return []
            else:
                filtered_confs = [app_commands.Choice(name=value, value=value) 
                                  for value in db_data if current.lower() in value.lower()]
                return filtered_confs

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

    @app_commands.command(name="applique-conf")
    @app_commands.rename(conf_name="nom-conf")
    @app_commands.autocomplete(conf_name=list_player_configurations)
    @golog.with_operation_context("mods.applique-conf")
    async def apply_conf(self, interaction: discord.Interaction,
                         conf_name: str,
                         simulation: bool=False):
        performance_started = time.perf_counter()
        performance_error = False
        sem_acquired = False
        try:
            # Add command to queue, check if bot is locked, check queue size
            ret_add, resp_msg = await add_command_to_queue(interaction)
            if ret_add != 0:
                remove_command_from_queue(interaction)
                return

            channel_id = interaction.channel_id

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            txt_allyCode = str(bot_infos["allyCode"])

            golog.log("INFO", "mods.apply_conf("+txt_allyCode+", conf_name="+conf_name+", simu="+str(simulation)+")")

            #Check that this player is not already in progress by the bot
            ret = await acquire_sem(txt_allyCode, waiting=False)
            if ret == 1:
                txt = emojis.redcross+" ERR: ce joueur a déjà une commande bot en cours"
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return
            sem_acquired = True

            # Keep the original interaction response for the complete simulation,
            # including the preflight of a real application. Do not create the
            # persistent channel progress message here: apply_mod_allocations()
            # creates it only after its preflight has succeeded and real RPC
            # execution is about to begin.
            progress = None
            await interaction.edit_original_response(
                content=emojis.hourglass + " Récupération de la configuration..."
            )

            #Run the function
            apply_started = time.perf_counter()
            golog.log("INFO", "MOD_APPLY_CONFIG_START interaction=%s progress_message=%s"
                      % (
                          interaction.id,
                          getattr(progress[2], "id", None) if progress is not None else None
                      ))
            ec, et, ret_data = await manage_mods.apply_config_allocations(
                                        conf_name,
                                        txt_allyCode,
                                        simulation,
                                        interaction=interaction,
                                        progress=progress)
            golog.log("INFO", "MOD_APPLY_CONFIG_RETURN interaction=%s code=%s seconds=%.3f"
                      % (interaction.id, ec, time.perf_counter() - apply_started))

            # Prepare warning info, to be displayed if error or sucess
            cost_and_missing = ""
            if "cost" in ret_data:
                cost_and_missing += ret_data["cost"]
            if "missing" in ret_data and len(ret_data["missing"])>0:
                for unit in ret_data["missing"]:
                    value=len(ret_data["missing"][unit])
                    if value==1:
                        cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mod ne peut pas être posé sur "+unit+" car ce mod n'existe plus"
                    else:
                        cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mods ne peuvent pas être posés sur "+unit+" car ils n'existent plus"
            if "forbidden" in ret_data and len(ret_data["forbidden"])>0:
                for unit in ret_data["forbidden"]:
                    value=len(ret_data["forbidden"][unit])
                    if value==1:
                        cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mod ne peut pas être posé sur "+unit+" car ce mod est de niveau or pour un perso de gear inférieur à 12"
                    else:
                        cost_and_missing += "\n"+emojis.warning+" "+str(value)+" mods ne peuvent pas être posés sur "+unit+" car ces mods sont de niveau or pour un perso de gear inférieur à 12"

            if ec == 0:
                # The cost gets a SUCCESS sign
                txt = emojis.check+" "+ cost_and_missing
                if simulation:
                    txt = "[SIMULATION]"+txt
                if len(txt)>1000:
                    txt=txt[:1000]+"..."
                if simulation:
                    # Short simulations own the original deferred interaction response.
                    await interaction.edit_original_response(content=txt)
                else:
                    # Real applications own the persistent channel progress message.
                    golog.log("INFO", "MOD_APPLY_CONFIG_FINISH_START interaction=%s" % interaction.id)
                    finished = await finish_cancelable_progress(interaction, txt)
                    golog.log("INFO", "MOD_APPLY_CONFIG_FINISH_RESULT interaction=%s finished=%s"
                              % (interaction.id, finished))
                    if not finished:
                        await interaction.edit_original_response(content=txt)
            else:
                err_icon = emojis.warning if ec == 2 else emojis.redcross
                err_txt = err_icon+" "+et

                # error happening in the middle of a simulation does not display cost
                # simulation going to its end but failing displays cost
                if not simulation or ec==2:
                    if len(cost_and_missing) > 0:
                        err_txt += "\n "+cost_and_missing
                    if len(err_txt)>1000:
                        err_txt=err_txt[:1000]+"..."
                if simulation:
                    await interaction.edit_original_response(content=err_txt)
                elif not await finish_cancelable_progress(interaction, err_txt):
                    await interaction.edit_original_response(content=err_txt)

        except Exception as e:
            performance_error = True
            golog.log("ERR", traceback.format_exc())
            error_message = emojis.redcross + " erreur inconnue"
            if simulation or not await finish_cancelable_progress(interaction, error_message):
                await interaction.edit_original_response(content=error_message)
        finally:
            performance_monitor.record_duration(
                "discord.command.mods.applique-conf",
                time.perf_counter() - performance_started,
                error=performance_error,
            )
            if sem_acquired:
                await release_sem(txt_allyCode)

        remove_command_from_queue(interaction)
        return

    @app_commands.command(name="supprime-conf")
    @app_commands.rename(conf_name="nom-conf")
    @app_commands.autocomplete(conf_name=list_player_configurations)
    @golog.with_operation_context("mods.supprime-conf")
    async def delete_conf(self, interaction: discord.Interaction,
                         conf_name: str):
        try:
            # Check if not is locked
            is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
                return

            # Ackowledge command reception
            await interaction.response.defer(thinking=True)

            channel_id = interaction.channel_id

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                return

            txt_allyCode = str(bot_infos["allyCode"])

            golog.log("INFO", "mods.delete_conf("+txt_allyCode+", conf_name="+conf_name+")")

            #Run the function
            query = "SELECT id FROM mod_config_list WHERE allyCode="+txt_allyCode+" AND name='"+conf_name+"'"
            golog.log("DBG", query)
            db_data = await connect_mysql.get_value_async(query)
            if db_data==None:
                await interaction.edit_original_response(content=emojis.redcross+" configuration inconnue")
                return
            config_id = db_data

            query = "DELETE FROM mod_config_content WHERE config_id="+str(config_id)
            golog.log("DBG", query)
            db_data = connect_mysql.simple_execute(query)

            query = "DELETE FROM mod_config_list WHERE id="+str(config_id)
            golog.log("DBG", query)
            db_data = connect_mysql.simple_execute(query)

            await interaction.edit_original_response(content=emojis.check+" configuration effacée")

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

    @app_commands.command(name="exporte-liste")
    @golog.with_operation_context("mods.exporte-liste")
    async def export_modoptimizer(self, interaction: discord.Interaction):
        try:
            # Add command to queue, check if bot is locked, check queue size
            ret_add, resp_msg = await add_command_to_queue(interaction)
            if ret_add != 0:
                remove_command_from_queue(interaction)
                return

            channel_id = interaction.channel_id

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            txt_allyCode = str(bot_infos["allyCode"])

            golog.log("INFO", "mods.export_modoptimizer("+txt_allyCode+")")

            #Check that this player is not already in progress by the bot
            ret = await acquire_sem(txt_allyCode, waiting=False)
            if ret == 1:
                txt = emojis.redcross+" ERR: ce joueur a déjà une commande bot en cours"
                await interaction.edit_original_response(content=txt)
                remove_command_from_queue(interaction)
                return

            #Check if there is a file from a previous
            # /mods modoptimizer session
            prev_modopti_content = None
            player_path = "PLAYERDATA/"+txt_allyCode
            file_path = player_path+"/modoptimizer_input.json"
            if os.path.isfile(file_path):
                prev_modopti_content = json_load(open(file_path))

            #Run the function
            ec, et, dict_export = await manage_mods.get_modopti_export(
                    txt_allyCode,
                    prev_modopti_content=prev_modopti_content)

            await release_sem(txt_allyCode)


            if ec != 0:
                await interaction.edit_original_response(content=emojis.redcross+" "+et)
            else:
                export_path="/tmp/modoptiRestoreMyProgress_"+txt_allyCode+".json"
                export_zip_path="/tmp/modoptiRestoreMyProgress_"+txt_allyCode+".zip"
                export_txt = json_dumps(dict_export, separators=(",", ":"))
                with open(export_path, "w", encoding="utf-8") as export_file:
                    export_file.write(export_txt)

                json_size = os.path.getsize(export_path)
                with zipfile.ZipFile(
                    export_zip_path,
                    "w",
                    compression=zipfile.ZIP_DEFLATED,
                    compresslevel=9
                ) as export_zip:
                    export_zip.write(export_path, arcname=os.path.basename(export_path))

                file_size = os.path.getsize(export_zip_path)
                file_size_mb = file_size / (1024 * 1024)
                json_size_mb = json_size / (1024 * 1024)
                golog.log(
                    "INFO",
                    f"Mod Optimizer export size: JSON={json_size_mb:.2f} MB, "
                    f"ZIP={file_size_mb:.2f} MB ({file_size} bytes)"
                )

                # Discord's upload limit depends on the server's configuration.
                upload_limit = getattr(interaction.guild, "filesize_limit", None)
                if upload_limit is not None and file_size > upload_limit:
                    limit_mb = upload_limit / (1024 * 1024)
                    await interaction.edit_original_response(
                        content=(
                            emojis.redcross
                            + f" fichier ZIP trop volumineux ({file_size_mb:.2f} MB). "
                            + f"Limite Discord : {limit_mb:.2f} MB."
                        )
                    )
                    remove_command_from_queue(interaction)
                    return

                try:
                    await interaction.edit_original_response(
                        content=emojis.check+" fichier prêt (ZIP)",
                        attachments=[discord.File(export_zip_path)]
                    )
                except discord.HTTPException as upload_error:
                    if upload_error.status == 413:
                        golog.log(
                            "WAR",
                            f"Discord rejected Mod Optimizer ZIP export "
                            f"({file_size_mb:.2f} MB, allyCode={txt_allyCode})"
                        )
                        await interaction.edit_original_response(
                            content=(
                                emojis.redcross
                                + " Discord a refusé le fichier ZIP car il dépasse "
                                + "la taille maximale autorisée."
                            )
                        )
                    else:
                        raise

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")

        remove_command_from_queue(interaction)
        return

    @app_commands.command(name="codex-remod")
    @golog.with_operation_context("mods.codex-remod")
    async def codex_remod(self, interaction: discord.Interaction):
        ret_add, resp_msg = await add_command_to_queue(interaction)
        if ret_add != 0:
            remove_command_from_queue(interaction)
            return

        ally_code = None
        acquired = False
        cancel_event = asyncio.Event()
        try:
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec != 0:
                await interaction.edit_original_response(content=emojis.redcross + " ERR: " + et)
                return

            ally_code = str(bot_infos["allyCode"])
            golog.log("INFO", "START mods.codex-remod(" + ally_code + ")")
            if await acquire_sem(ally_code, waiting=False) == 1:
                await interaction.edit_original_response(content=emojis.redcross + " ERR: ce joueur a déjà une commande bot en cours")
                return
            acquired = True

            cancel_event, cancel_view, progress_message = await start_cancelable_progress(
                interaction,
                "⏳ Préparation de l'export des mods pour Codex Remod…",
                acknowledgement="✅ Préparation du Codex Remod lancée. Suivi de l'opération dans le message ci-dessous."
            )
            previous_export = None
            player_path = "PLAYERDATA/" + ally_code
            previous_path = player_path + "/modoptimizer_input.json"
            if os.path.isfile(previous_path):
                with open(previous_path, "r", encoding="utf-8") as f:
                    previous_export = json_load(f)

            ec, et, dict_export, initialdata, player_proto = await manage_mods.get_modopti_export(
                ally_code,
                prev_modopti_content=previous_export,
                return_initialdata=True
            )
            if ec != 0:
                await finish_cancelable_progress(
                    interaction, emojis.redcross + " " + et
                )
                return
            if cancel_event.is_set():
                await finish_cancelable_progress(
                    interaction, emojis.warning + " Opération annulée par l'utilisateur."
                )
                return

            last_progress_counts = {"done": None, "total": None}

            async def report_progress(status, done, total, pct, queue_position):
                if status == "queued":
                    position = " (position " + str(queue_position) + ")" if queue_position else ""
                    message = "⏳ Codex Remod en attente d'un créneau" + position + "…"
                else:
                    if done is not None:
                        last_progress_counts["done"] = done
                    if total is not None:
                        last_progress_counts["total"] = total
                    display_done = done if done is not None else last_progress_counts["done"]
                    display_total = total if total is not None else last_progress_counts["total"]
                    if display_done is None:
                        display_done = "—"
                    if display_total is None:
                        display_total = "—"
                    try:
                        percent = max(0, min(100, float(pct)))
                    except (TypeError, ValueError):
                        percent = 0
                    message = "⏳ Codex Remod en cours : " + str(display_done) + " / " + str(display_total) + " personnages (" + str(round(percent)) + "%)"
                try:
                    await progress_message.edit(
                        content=message,
                        view=CodexRemodView(
                            ally_code,
                            cancel_event=cancel_event,
                            owner_id=interaction.user.id,
                            running=True
                        )
                    )
                except discord.errors.HTTPException:
                    golog.log("WAR", "Unable to update Codex Remod progress message for " + ally_code)

            await progress_message.edit(
                content="⏳ Export prêt. Envoi au serveur Codex Remod…",
                view=CodexRemodView(
                    ally_code,
                    cancel_event=cancel_event,
                    owner_id=interaction.user.id,
                    running=True
                )
            )
            ec, et, result_files = await run_codex_remod(dict_export, cancel_event, report_progress)
            if ec == 2:
                await finish_cancelable_progress(
                    interaction, emojis.warning + " " + et
                )
                return
            if ec != 0:
                await finish_cancelable_progress(
                    interaction, emojis.redcross + " " + et
                )
                return

            final_view = CodexRemodView(
                ally_code,
                progress_json=result_files["progress_out"],
                comparison_html=result_files["comparison_html"],
                initialdata=initialdata,
                player_proto=player_proto,
                mods_to_delete=result_files.get("mods_to_delete", []),
                owner_id=interaction.user.id
            )
            await finish_cancelable_progress(
                interaction,
                emojis.check + " Remod terminé avec succès. Que souhaites-tu faire ?",
                view=final_view
            )
        except Exception:
            golog.log("ERR", traceback.format_exc())
            try:
                if not await finish_cancelable_progress(
                        interaction,
                        emojis.redcross + " erreur inconnue pendant le Codex Remod"):
                    await interaction.edit_original_response(
                        content=emojis.redcross + " erreur inconnue pendant le Codex Remod",
                        view=None
                    )
            except Exception:
                pass
        finally:
            if acquired and ally_code is not None:
                await release_sem(ally_code)
            remove_command_from_queue(interaction)

    @app_commands.command(name="level-up")
    @app_commands.rename(only_speed_sec="avec-secondaire-vitesse")
    @app_commands.rename(with_inventory="avec-inventaire")
    @app_commands.rename(target_level="niveau")
    @app_commands.choices(target_level=[
        app_commands.Choice(name="12", value=12),
        app_commands.Choice(name="15", value=15)])
    @golog.with_operation_context("mods.level-up")
    async def upgrade_mod_level_up(self, interaction: discord.Interaction,
                                      target_level: int,
                                      simulation: bool=False,
                                      only_speed_sec: bool=False,
                                      with_inventory: bool=False):
        try:
            # run command
            await bot_commands.upgrade_mod_level(
                        interaction,
                        target_level,
                        simulation,
                        only_speed_sec,
                        with_inventory)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")
            remove_command_from_queue(interaction)


    @app_commands.command(name="slice-up")
    @app_commands.rename(list_alias_txt="liste-persos")
    @app_commands.choices(target=[
        app_commands.Choice(name="5D", value="5D"),
        app_commands.Choice(name="5C", value="5C"),
        app_commands.Choice(name="5B", value="5B"),
        app_commands.Choice(name="5A", value="5A"),
        app_commands.Choice(name="6E", value="6E"),
        app_commands.Choice(name="6D", value="6D"),
        app_commands.Choice(name="6C", value="6C"),
        app_commands.Choice(name="6B", value="6B"),
        app_commands.Choice(name="6A", value="6A")])
    @golog.with_operation_context("mods.slice-up")
    async def upgrade_mod_slice_up(self, interaction: discord.Interaction,
                                   target: str,
                                   list_alias_txt: str=None,
                                   simulation: bool=False):
        try:
            await bot_commands.upgrade_mod_slice_up(
                        interaction,
                        target,
                        list_alias_txt,
                        simulation)
        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")
            remove_command_from_queue(interaction)

    @app_commands.command(name="pose-inventaire")
    @golog.with_operation_context("mods.pose-inventaire")
    async def allocate_random_mods(self, interaction: discord.Interaction):
        try:
            # run command
            await bot_commands.allocate_random_mods(interaction)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")
            remove_command_from_queue(interaction)

    @app_commands.command(name="vend-codex")
    @golog.with_operation_context("mods.vend-codex")
    async def sell_codex_mods(self, interaction: discord.Interaction,
                           fichier: discord.Attachment,
                           max_mods: int=0,
                           only_unequipped: bool=False):
        try:
            # run command
            await bot_commands.sell_codex_mods(
                    interaction, 
                    fichier, 
                    max_mods=max_mods,
                    only_unequipped=only_unequipped)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")
            remove_command_from_queue(interaction)

##############################################################
# Class: BronziumCog - for Google accounts
# Description: one command to open bronzium packs
##############################################################
class BronziumCog(commands.GroupCog, name="bronzium"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    @app_commands.command(name="ouvrir")
    @app_commands.rename(quantity="quantité")
    @golog.with_operation_context("bronzium.bronzium_open")
    async def bronzium_open(self, interaction: discord.Interaction, quantity: int):
        try:
            # run command
            await bot_commands.bronzium_open(interaction, quantity)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await interaction.edit_original_response(content=emojis.redcross+" erreur inconnue")
            remove_command_from_queue(interaction)

##############################################################
# Class: AuthCog - for connected accounts
# Description: contains all slash commands for authentication
##############################################################
class AuthCog(commands.GroupCog, name="connect"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    async def _get_channel_visible_ally_codes(self, interaction: discord.Interaction,
                                               current: str = ""):
        """Return allyCodes linked to Discord members who can view this channel."""
        if interaction.guild is None or interaction.channel is None:
            return []

        visible_discord_ids = []
        for member in interaction.guild.members:
            try:
                if interaction.channel.permissions_for(member).view_channel:
                    visible_discord_ids.append(str(member.id))
            except Exception:
                continue

        if not visible_discord_ids:
            return []

        placeholders = ", ".join(["%s"] * len(visible_discord_ids))
        query = (
            "SELECT DISTINCT pd.allyCode, p.name "
            "FROM player_discord pd "
            "JOIN players p ON p.allyCode=pd.allyCode "
            "WHERE pd.discord_id IN (" + placeholders + ") "
            "ORDER BY p.name"
        )
        rows = await connect_mysql.get_table_async(query, tuple(visible_discord_ids))
        if not rows:
            return []

        current = (current or "").strip().lower()
        choices = []
        for ally_code, player_name in rows:
            ally_code = str(ally_code)
            player_name = str(player_name or ally_code)
            if current and current not in ally_code.lower() and current not in player_name.lower():
                continue
            choices.append((ally_code, player_name))
        return choices

    async def allycode_autocomplete(self, interaction: discord.Interaction,
                                    current: str):
        if str(interaction.user.id) not in config.GO_ADMIN_IDS.split():
            return []
        try:
            rows = await self._get_channel_visible_ally_codes(interaction, current)
            return [
                app_commands.Choice(name=(ally_code + " (" + player_name + ")")[:100],
                                    value=ally_code)
                for ally_code, player_name in rows[:25]
            ]
        except Exception:
            golog.log("ERR", traceback.format_exc())
            return []

    @app_commands.command(name="ea", description="Connecte un compte EA à un code allié")
    @app_commands.describe(allycode="Code allié du joueur", email="Adresse e-mail du compte EA")
    @app_commands.autocomplete(allycode=allycode_autocomplete)
    @golog.with_operation_context("auth.ea_connect")
    async def ea_connect(self, interaction: discord.Interaction,
                         allycode: str, email: str):
        try:
            if str(interaction.user.id) not in config.GO_ADMIN_IDS.split():
                await interaction.response.send_message(
                    emojis.prohibited + " Commande réservée aux administrateurs du bot.",
                    ephemeral=interaction.guild is not None
                )
                return

            await interaction.response.defer(thinking=True, ephemeral=interaction.guild is not None)

            allycode = str(allycode).strip()
            email = email.strip()
            if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+", email):
                await interaction.edit_original_response(
                    content=emojis.redcross + " ERR: adresse e-mail invalide."
                )
                return

            eligible_allycodes = {
                code for code, _name
                in await self._get_channel_visible_ally_codes(interaction)
            }
            if allycode not in eligible_allycodes:
                await interaction.edit_original_response(
                    content=emojis.redcross + " ERR: ce code allié n'est pas associé à un utilisateur pouvant voir ce salon."
                )
                return

            ec, ret_txt = await connect_rpc.auth_ea_connect(allycode, email)
            if ec != 0:
                await interaction.edit_original_response(
                    content=emojis.redcross + " ERR: " + ret_txt
                )
                return

            ec, ret_txt = await connect_rpc.auth_reload()
            if ec != 0:
                await interaction.edit_original_response(
                    content=emojis.redcross + " ERR lors du rechargement de l'authentification: " + ret_txt
                )
                return

            query = (
                "INSERT INTO user_bot_infos(allyCode, channel_id) "
                "VALUES(%s, %s) "
                "ON DUPLICATE KEY UPDATE channel_id=VALUES(channel_id)"
            )
            await connect_mysql.simple_execute_async(
                query, (allycode, str(interaction.channel_id))
            )

            await interaction.edit_original_response(
                content="Compte EA connecté avec succès pour le code allié " + allycode + "."
            )

        except Exception:
            golog.log("ERR", traceback.format_exc())
            if interaction.response.is_done():
                await interaction.edit_original_response(
                    content=emojis.redcross + " erreur inconnue"
                )
            else:
                await interaction.response.send_message(
                    emojis.redcross + " erreur inconnue", ephemeral=interaction.guild is not None
                )

    @app_commands.command(name="envoie-otc")
    @golog.with_operation_context("auth.send_otc")
    async def send_otc(self, interaction: discord.Interaction,
                       code: str):
        try:
            # Check if not is locked
            is_owner = (str(interaction.user.id) in config.GO_ADMIN_IDS.split(' '))
            if islocked_bot() and not is_owner:
                golog.log("WAR", "bot is locked")
                await interaction.response.send_message(emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
                return

            # acknowledge command reception
            await interaction.response.defer(thinking=True)

            #check option
            code=code.strip()
            if not code.isnumeric() or not len(code) in [5,6]:
                txt = emojis.redcross+" ERR: le code '"+code+"' doit être un nombre à 5 ou 6 chiffres"
                await interaction.edit_original_response(content=txt)
                return


            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_google_player_info(interaction.channel.id)
            if ec!=0:
                txt = emojis.redcross+" ERR: "+et
                await interaction.edit_original_response(content=txt)
                return

            txt_allyCode = str(bot_infos["allyCode"])
            player_name = bot_infos["player_name"]

            ec, ret_txt = await connect_rpc.send_ea_otc(txt_allyCode, code)
            if ec != 0:
                txt = emojis.redcross+" ERR: "+ret_txt
                await interaction.edit_original_response(content=txt)
            else:
                await interaction.edit_original_response(content="Code accepté, vous pouvez utiliser le bot")

        except Exception as e:
            golog.log("ERR", traceback.format_exc())

##############################################################
# Class: ServerCog
# Description: contains all commands linked to the server and its warbot
##############################################################
class ServerCog(commands.Cog, name="Commandes liées au serveur discord et à son warbot"):
    def __init__(self, bot):
        self.bot = bot

    ##############################################################
    # Command: logs
    # Parameters: "grep" text
    # Purpose: list guild events over the latest 48h, and filter with a text
    # Display: list of events with time
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='logs', brief="Affiche les logs de guilds",
                                   help ="Affiche les logs de guilde\n" \
                                         "Exemple: go.logs\n" \
                                         "Exemple: go.logs Chaton72\n" \
                                         "Exemple: go.logs a perdu\n" \
                                         "Exemple: go.logs -graph      # avec un graphique")
    @golog.with_operation_context("server.logs")
    async def logs(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            case_sensitive = False
            display_graph = False
            args = list(args)
            loop_args = list(args)
            for arg in loop_args:
                if arg == "-graph":
                    display_graph = True
                    args.remove(arg)

            text_grep = " ".join(args)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send('ERR: '+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # Fetch guild and event data through the native protobuf RPC
            # transport. get_guildLog_messages currently retains its legacy
            # dictionary adapter for rendering the historical log messages.
            golog.log(
                "INFO",
                "GO_LOGS_RPC_START guild=%s allyCode=%s guild_format=protobuf event_format=protobuf"
                % (guild_id, connected_allyCode),
                identifier=guild_id
            )
            ec, et, ret_data = await connect_rpc.get_guildLog_messages(
                guild_id,
                False,
                1,
                allyCode=connected_allyCode,
                guild_output_format="protobuf",
                event_output_format="protobuf",
                text_filter=text_grep
            )
            if ec == 0 and ret_data is not None:
                golog.log(
                    "INFO",
                    "GO_LOGS_RESULT chat=%s tw=%s tb=%s"
                    % (
                        len(ret_data["CHAT"][1]),
                        len(ret_data["TW"][1]),
                        len(ret_data["TB"][1])
                    ),
                    identifier=guild_id
                )
            else:
                golog.log(
                    "WAR",
                    "GO_LOGS_RPC_ERROR code=%s error=%s" % (ec, et),
                    identifier=guild_id
                )
            if ec != 0:
                await ctx.send(et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            list_chat_events = ret_data["CHAT"][1]
            list_tw_events = ret_data["TW"][1]
            list_tb_events = ret_data["TB"][1]

            list_logs = list_chat_events + list_tw_events + list_tb_events

            #Sort by time
            list_logs = sorted(list_logs)

            if case_sensitive:
                list_logs = [x for x in list_logs if text_grep in x[1]]
            else:
                list_logs = [x for x in list_logs if text_grep.lower() in x[1].lower()]

            #Keep max 100 latest
            list_logs = list_logs[-100:]

            #display
            output_txt = ""
            for line in list_logs:
                ts = line[0]
                txt = line[1]
                ts_txt = datetime.datetime.fromtimestamp(int(ts/1000)).strftime("%d/%m %H:%M")
                output_txt+=ts_txt+" - "+txt+"\n"

            if output_txt != "":
                for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                    await ctx.send(txt)

                #optional graph
                if display_graph:
                    list_log_timestamps = [int(x[0]/1000) for x in list_logs]
                    image = go.get_distribution_graph(list_log_timestamps, None, 30, None, None,
                                                      "Evénements", "Date", "Nombre", "", "", 
                                                      ts_to_date=True)
                    with BytesIO() as image_binary:
                        image.save(image_binary, 'PNG')
                        image_binary.seek(0)
                        await ctx.send(content = "",
                            file=File(fp=image_binary, filename='image.png'))

            else:
                #no relevant log found
                await ctx.send("*aucun log trouvé*")

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: vdp
    # Parameters: [optionnel] nom du channel où écrire les résultats (sous forme "#nom_du_channel")
    # Purpose: Vérification du déploiements de Pelotons
    # Display: Une ligne par erreur détectée "JoueurX n'a pas posé persoY en pelotonZ"
    #          avec un groupement par phase puis un tri par joueur
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='vdp',
                 brief="Vérification des pelotons en BT",
                 help="Vérification de Déploiement des Pelotons en BT\n\n"\
                      "Exemple : go.vdp > liste les déploiements dans le salon courant\n"\
                      "Exemple : go.vdp #batailles-des-territoires > liste les déploiements dans le salon spécifié\n"\
                      "Exemple : go.vdp deploybot\n" \
                      "Exemple : go.vdp -free=DS:1,2,4/MS:3,5/LS")
    @golog.with_operation_context("server.vdp")
    async def vdp(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Gestion des paramètres : "deploybot" ou le nom d'un salon
            display_mentions=False
            output_channel = ctx.message.channel
            deploy_bot=False
            free_platoons=False

            # Read command options
            output_channel = ctx.message.channel
            display_mentions=False
            targets_platoons = None
            args=list(args)
            loop_args = list(args)
            for arg in loop_args:
                if arg == "deploybot":
                    deploy_bot=True
                    args.remove(arg)
                if arg.startswith("-free"):
                    free_platoons = True
                    if "=" in arg:
                        targets_platoons = arg.split('=')[1]
                    args.remove(arg)
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    got_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    if got_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                    else:
                        output_channel = got_channel
                        display_mentions=True
                    args.remove(arg)
            
            list_zones = args

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send(et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]
            tbChannel_id = bot_infos["tbChanRead_id"]
            echostation_id = bot_infos["echostation_id"]

            if deploy_bot:
                deploy_allyCode = bot_infos["allyCode"]
                player_name = bot_infos["player_name"]
            else:
                deploy_allyCode = None
                player_name = None

            ec, ret_txt = await check_and_deploy_platoons(guild_id, tbChannel_id, echostation_id, 
                                                          deploy_allyCode, player_name, display_mentions, 
                                                          filter_zones=list_zones,
                                                          connected_allyCode=connected_allyCode,
                                                          free_platoons=free_platoons,
                                                          targets_free_platoons=targets_platoons)
            if ec != 0:
                await ctx.send('ERR: '+ret_txt)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
                    await output_channel.send(txt)

                await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)
        
    #######################################
    @commands.command(name='bot.enable',
            brief="Active le compte warbot",
            help="Active le compte bot pour permettre de suivre la guilde")
    @golog.with_operation_context("server.botenable")
    async def botenable(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            query = "SELECT guildId FROM player_discord "\
                    "JOIN guild_bots ON guild_bots.allyCode=player_discord.allyCode "\
                    "JOIN players ON players.allyCode=player_discord.allyCode "\
                    "WHERE discord_id="+str(ctx.author.id)
            golog.log("DBG", query)
            db_data = await connect_mysql.get_column_async(query)
            if db_data == None:
                await ctx.send('ERR: vous ne contrôlez pas de warbot')
                await ctx.message.add_reaction(emojis.redcross)
                return

            if len(db_data)>1:
                await ctx.send("ERR: vous contrôlez plus d'un warbot")
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = db_data[0]

            ec, et, bot_infos = await get_mysql.get_warbot_info_from_guild(guild_id)

        else:
            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        guild_name = bot_infos["guild_name"]

        # Launch the actual command
        ec, et = await connect_rpc.unlock_bot_account(guild_id)
        if ec != 0:
            await ctx.send(et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        await ctx.send("Bot de la guilde "+guild_name+" activé > suivi de guilde OK")
        await ctx.message.add_reaction(emojis.check)

    @commands.command(name='bot.disable',
            brief="Désactive le compte warbot",
            help="Désactive le compte bot pour permettre de le jouer")
    @golog.with_operation_context("server.botdisable")
    async def botdisable(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        guild_name = bot_infos["guild_name"]

        # Launch the actual command
        ec, et = await connect_rpc.lock_bot_account(guild_id)
        if ec != 0:
            await ctx.send(et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        await ctx.send("Bot de la guilde "+guild_name+" désactivé > prêt à jouer")
        await ctx.message.add_reaction(emojis.check)

    @commands.command(name='bot.jointw',
            brief="Inscrit le bot à la GT",
            help="Inscrit le bot à la GT en cours")
    @golog.with_operation_context("server.botjointw")
    async def botjointw(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]

        # Launch the actual command
        ec, et = await connect_rpc.join_tw(guild_id)
        if ec != 0:
            await ctx.send(et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        await ctx.send(et)
        await ctx.message.add_reaction(emojis.check)

    @commands.command(name='bot.deftw',
                      brief="Défense GT pour le warbot",
                      help="Pose des teams en défense GT pour le warbot")
    @golog.with_operation_context("server.botdeftw")
    async def botdeftw(self, ctx, zone, *characters):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        txt_allyCode = str(bot_infos["allyCode"])

        # Launch the actual command
        ec, et = await go.deploy_def_tw(guild_id, txt_allyCode, zone, characters)
        if ec != 0:
            await ctx.send(et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        await ctx.send(et)
        await ctx.message.add_reaction(emojis.check)

    @commands.command(name='bot.lastdeftw',
                      brief="Précédente défense GT pour le warbot",
                      help="Affiche les défenses de la dernière fois, pour aider à poser des teams en défense GT pour le warbot")
    @golog.with_operation_context("server.lastbotdeftw")
    async def lastbotdeftw(self, ctx):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send('ERR: '+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            txt_allyCode = str(bot_infos["allyCode"])

            # Launch the actual command
            ec, et = await go.get_previous_tw_defense(txt_allyCode, guild_id, "go.bot.deftw {0} {1} {2}")
            if ec != 0:
                await ctx.send(et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            txt_lines = et.split('\n')
            for txt_line in txt_lines:
                if txt_line.strip() != "":
                    await ctx.send(txt_line)
            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    #######################################################
    # Deploy the toon(s) represented by caracters in the zone in TB
    # IN: zone (DS, LS, DS or top, mid, bot)
    # IN: list_alias_txt ("ugnaught JTR" or "tag:s:all" or "all" or "tag:darkside")
    #######################################################
    @commands.command(name='bot.deploytb',
            brief="Déploie le warbot en BT",
            help="Déploie des persos en BT")
    @golog.with_operation_context("server.botdeploytb")
    async def botdeploytb(self, ctx, zone, *list_alias_txt):
        try:
            # Match the slash command contract: one space-separated alias string.
            await bot_commands.deploy_tb(ctx, zone, " ".join(list_alias_txt))

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    @commands.check(officer_command)
    @commands.command(name='tbrappel',
            brief="Tag les joueurs qui n'ont pas tout déployé en BT",
            help="go.tbrappel > tag les joueurs qui n'ont pas tout déployé")
    @golog.with_operation_context("server.tbrappel")
    async def tbrappel(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            display_mentions=False
            output_channel = ctx.message.channel

            #Sortie sur un autre channel si donné en paramètre
            args = list(args)
            output_channel = ctx.message.channel
            display_mentions=False
            tag_officers=True
            ignored_allyCodes=[]
            for arg in args:
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    display_mentions=True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        display_mentions=False

                elif arg == "-off":
                    tag_officers=False

                elif arg.startswith('-i'):
                    player_alias_txt = arg.split('=')[1]
                    ret_data = await manage_me(ctx, player_alias_txt, False)

                    if ret_data[0:3] == 'ERR':
                        await ctx.send(ret_data)
                        await ctx.message.add_reaction(emojis.redcross)
                        return

                    if type(ret_data)==str:
                        ignored_allyCodes = [ret_data]
                    else:
                        ignored_allyCodes = ret_data

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # Launch the actual command
            err_code, ret_txt, ret_data = await connect_rpc.tag_tb_undeployed_players(
                                                     guild_id, 0, 
                                                     ignored_allyCodes=ignored_allyCodes,
                                                     allyCode=connected_allyCode)
            if err_code == 0:
                lines = ret_data["lines_player"]
                endTime = ret_data["round_endTime"]
                dict_players_by_IG = (await get_mysql.load_config_players(guild_id=guild_id))[0]
                expire_time_txt = datetime.datetime.fromtimestamp(int(endTime/1000)).strftime("le %A %d %B à %H:%M ("+config.GUILD_TIMEZONE+")")
                output_txt="Joueurs n'ayant pas tout déployé en BT - fin du round "+expire_time_txt+" : \n"
                if len(lines)>0:
                    for [p, txt] in sorted(lines, key=lambda x: x[0].lower()):
                        if display_mentions and (p in dict_players_by_IG):
                            if not tag_officers and dict_players_by_IG[p][2]:
                                p_name= "**" + p + "**"
                            else:
                                p_name = dict_players_by_IG[p][1]
                        else:
                            p_name= "**" + p + "**"
                        output_txt += p_name+": "+txt+"\n"

                    # Total
                    output_txt += "\n__Total__ : "+ret_data["total"]

                else:
                    output_txt += "Aucun"

                for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                    await output_channel.send(txt)

                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_txt)
                await ctx.message.add_reaction(emojis.redcross)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    #######################################################
    # twrappel: creates a reminder for players not enough active in TW
    # IN (optional): channel ID to post the reminder, with discord tags
    #######################################################
    @commands.check(officer_command)
    @commands.command(name='twrappel',
            brief="Tag les joueurs selon leur participation en GT",
            help="go.twrappel     > [phase d'inscription] tag les joueurs qui ne ont pas inscrits\n" \
                 "go.twrappel 3 2 > [phase de def] tag les joueurs qui ont posé moins de 3 escouades au sol ou moins de 2 en vaisseaux\n" \
                 "go.twrappel 3 2 > [phase d'attaque] tag les joueurs qui ont fait moins de 3 attaques au sol ou moins de 2 en vaisseaux\n" \
                 "go.twrappel <options> #salon > envoie lebresultat dans #salon")
    @golog.with_operation_context("server.twrappel")
    async def twrappel(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #Sortie sur un autre channel si donné en paramètre
            output_channel = ctx.message.channel
            display_mentions=False
            args = list(args)
            loop_args = list(args)
            for arg in loop_args:
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    display_mentions=True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        display_mentions=False
                    args.remove(arg)

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]
            fulldef_detection = bot_infos["twFulldefDetection"]

            # Launch the actual command
            err_code, err_txt, ret_data = await go.get_tw_insufficient_attacks(guild_id, args, allyCode=connected_allyCode, fulldef_detection=fulldef_detection)
            if err_code == 0:
                dict_players_by_IG = (await get_mysql.load_config_players(guild_id=guild_id))[0]

                tw_round = ret_data["tw_round"]
                tw_roundEndTs = ret_data["tw_roundEndTs"]
                round_time_txt = datetime.datetime.fromtimestamp(int(tw_roundEndTs/1000)).strftime("le %A %d %B à %H:%M ("+config.GUILD_TIMEZONE+")")

                guild_name = ret_data["rpc"]["dict_guild"]["profile"]["name"]
                output_txt="La guilde **"+guild_name+"** a besoin de vous pour la **GT** svp :\n"

                if "dict_insufficient_teams" in ret_data:
                    d_attacks = ret_data["dict_insufficient_teams"]
                    if tw_round == 0:
                        output_txt += "phase de défense - fin "+round_time_txt+"\n"
                    else: # tw_round == 1
                        output_txt += "phase d'attaque - fin "+round_time_txt+"\n"
                    for [p, values] in sorted(d_attacks.items(), key=lambda x: (x[1][2], x[0])):
                        char_attacks = values[0]
                        ship_attacks = values[1]
                        fulldef = values[2]

                        if (p in dict_players_by_IG) and fulldef!=1 and display_mentions:
                            p_name = dict_players_by_IG[p][1]
                        else:
                            #No tag for full defs
                            p_name= "**" + p + "**"

                        if char_attacks==None and ship_attacks==None:
                            #Nothing to report
                            continue
                        elif char_attacks!=None and ship_attacks!=None:
                            output_txt_player = p_name+": "+str(char_attacks)+" toons et "+str(ship_attacks)+" vaisseaux"
                        elif char_attacks==None and ship_attacks!=None:
                            output_txt_player = p_name+": "+str(ship_attacks)+" vaisseaux"
                        else: #char_attacks!=None and ship_attacks==None:
                            output_txt_player = p_name+": "+str(char_attacks)+" toons"

                        if fulldef==1:
                            output_txt_player += " >> détecté full def"
                        elif fulldef==0:
                            output_txt_player += " >> peut-être full def"

                        output_txt += output_txt_player+"\n"
                else: # "list_inactive_players" in ret_data
                    list_inactive_players = ret_data["list_inactive_players"]
                    if len(list_inactive_players)== 0:
                        output_txt="Tous les joueurs de la guilde *"+guild_name+"* sont inscrits à la GT"
                        output_txt += "phase d'inscription - fin "+round_time_txt+"\n"
                    else:
                        output_txt += "phase d'inscription - fin "+round_time_txt+"\n"
                        for p in list_inactive_players:
                            if display_mentions:
                                if p in dict_players_by_IG:
                                    p_name = dict_players_by_IG[p][1]
                                else:
                                    p_name= "**" + p + "**"
                            else:
                                p_name= "**" + p + "**"
                            output_txt += p_name+"\n"

                for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                    await output_channel.send(txt)

                await ctx.message.add_reaction(emojis.check)

            elif err_code==2:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help twrappel")
                await ctx.message.add_reaction(emojis.redcross)
            else:
                await ctx.send(err_txt)
                await ctx.message.add_reaction(emojis.redcross)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    #######################################################
    # coliseum: list coliseum daily scores
    #######################################################
    @commands.check(officer_command)
    @commands.command(name='coliseum',
            brief="Affiche les scores du jour au Colisée",
            help="go.coliseum")
    @golog.with_operation_context("server.coliseum")
    async def coliseum(self, ctx):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # Launch the actual command
            err_code, ret_txt = await go.print_coliseum_guild(
                                            guild_id, 
                                            allyCode=connected_allyCode)
            if err_code == None:
                await ctx.send("ERR: "+txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            #for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
            #    await ctx.send('```'+txt+'```')

            #Create image from table
            ec, et, image = portraits.get_image_from_texttable(ret_txt)
            with BytesIO() as image_binary:
                image.save(image_binary, 'PNG')
                image_binary.seek(0)
                await ctx.send(file=File(fp=image_binary, filename='image.png'))

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    #######################################################
    # raidrappel: creates a reminder for players not enough active in raid
    # IN (optional): channel ID to post the reminder, with discord tags
    #######################################################
    @commands.check(officer_command)
    @commands.command(name='raidrappel',
            brief="Tag les joueurs qui n'ont pas assez attaqué en raid",
            help="go.raidrappel    > tag les joueurs sous 50% par défaut\n" \
                 "go.raidrappel 80 > tag les joueurs sous 80%")
    @golog.with_operation_context("server.raidrappel")
    async def raidrappel(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #Sortie sur un autre channel si donné en paramètre
            args = list(args)
            output_channel = ctx.message.channel
            use_tags = False
            ignored_allyCodes = []
            for arg in args:
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    use_tags = True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        use_tags = True
                    args.remove(arg)
                elif arg.startswith('-i'):
                    player_alias_txt = arg.split('=')[1]
                    ret_data = await manage_me(ctx, player_alias_txt, False)

                    if ret_data[0:3] == 'ERR':
                        await ctx.send(ret_data)
                        await ctx.message.add_reaction(emojis.redcross)
                        return

                    if type(ret_data)==str:
                        ignored_allyCodes = [ret_data]
                    else:
                        ignored_allyCodes = ret_data
                    args.remove(arg)

            target_progress=50
            if len(args) == 1:
                if not args[0].isnumeric():
                    await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help raidrappel")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                target_progress=int(args[0])
                if target_progress<0:
                    target_progress=0
                if target_progress>100:
                    target_progress=100
            elif len(args) > 1:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help raidrappel")
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # Launch the actual command
            (raid_id, 
            expire_time, 
            list_inactive_players, 
            guild_score, 
            potential_score,
            rpc) = await connect_rpc.get_raid_status(
                                guild_id, 
                                target_progress, 
                                True, 
                                allyCode=connected_allyCode,
                                ignored_allyCodes=ignored_allyCodes)
            if raid_id == None:
                await ctx.send("Aucun raid en cours")
                await ctx.message.add_reaction(emojis.redcross)
                return

            dict_players_by_IG = (await get_mysql.load_config_players(guild_id=guild_id))[0]
            expire_time_txt = datetime.datetime.fromtimestamp(int(expire_time/1000)).strftime("le %A %d %B à %H:%M ("+config.GUILD_TIMEZONE+")")
            score_txt = str(int(guild_score/100000)/10)

            guild_name = rpc["dict_guild"]["profile"]["name"]
            output_txt = "La guilde **"+guild_name+"** a besoin de vous pour le raid **"+raid_id+"** qui se termine "+expire_time_txt+" svp (score actuel = "+score_txt+" M"

            if potential_score == None:
                output_txt += ") : \n"
            else:
                potential_score_txt = str(int(potential_score/100000)/10)
                output_txt += ", "+potential_score_txt+" M si tout le monde atteint "+str(target_progress)+"% de son max) : \n"
            output_txt += "*Pour chaque joueur la liste affiche le score réalisé par rapport au score atteignable.*\n"

            if len(list_inactive_players) > 0 :
                for p in sorted(list_inactive_players, key=lambda x:x["name"].lower()):
                    if use_tags and p["name"] in dict_players_by_IG:
                        p_name = dict_players_by_IG[p["name"]][1]
                    else:
                        p_name= p["name"]

                    output_txt += p_name+" : "+p["status"]+"\n"
            else:
                output_txt += "Tout le monde a joué\n"

            for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                await output_channel.send(txt)

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    #######################################################
    # ticketsrappel: creates a reminder for players without required tickets
    # IN (optional): channel ID to post the reminder, with discord tags
    #######################################################
    @commands.check(officer_command)
    @commands.command(name='ticketsrappel',
            brief="Tag les joueurs qui n'ont pas fait leurs tickets",
            help="go.ticketsrappel     > tag les joueurs sous 600 par défaut\n" \
                 "go.ticketsrappel 450 > tag les joueurs sous 450 tickets")
    @golog.with_operation_context("server.ticketsrappel")
    async def ticketsrappel(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #Sortie sur un autre channel si donné en paramètre
            args = list(args)
            output_channel = ctx.message.channel
            use_tags = False
            for arg in args:
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    use_tags = True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        use_tags = True
                    args.remove(arg)

            required_tickets=600
            if len(args) == 1:
                required_tickets=int(args[0])
                if required_tickets<0:
                    required_tickets=0
                if required_tickets>600:
                    required_tickets=600
            elif len(args) != 0:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help ticketsrappel")
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # Launch the actual command
            ec, et, list_players, guild_ticket_time = await go.get_ticket_reminder(
                                                         guild_id, 
                                                         required_tickets, 
                                                         allyCode=connected_allyCode)

            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            dict_players_by_IG = (await get_mysql.load_config_players(guild_id=guild_id))[0]
            guild_ticket_time_txt = datetime.datetime.fromtimestamp(guild_ticket_time).strftime("le %d/%m/%Y à %H:%M")
            output_txt = "Pensez à faire vos tickets avant "+guild_ticket_time_txt+" svp\n"

            if len(list_players) > 0 :
                for p in sorted(list_players, key=lambda x:x["name"].lower()):
                    if use_tags and p["name"] in dict_players_by_IG:
                        p_name = dict_players_by_IG[p["name"]][1]
                    else:
                        p_name= p["name"]

                    output_txt += p_name+" : "+str(p["tickets"])+"/"+str(required_tickets)+"\n"
            else:
                output_txt += "Tout le monde a fait ses tickets\n"

            for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                await output_channel.send(txt)

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ####################################################
    # Command tbs
    ####################################################
    @commands.check(officer_command)
    @commands.command(name='tbs',
            brief="Statut de la BT",
            help="Statut de la BT avec les estimations en fonctions des zone:étoiles demandés\n" \
                 "go.tbs DS:1/LS:3/MS:2 -e -p (combats estimés, pelotons prévus)\n" \
                 "go.tbs -ignore=me/chaton75 (joueurs inactifs à ignorer)\n" \
                 "go.tbs DS:1/LS:3/MS:2 -e -p=DS:6/MS:4/LS:0 (combats estimés, 6 pelotons en DS, 4 en MS)\n" \
                 "go.tbs -simu=ROTE DS:1/LS:3/MS:2 -e=DS:55%/MS:70%/LS:60% -p=DS:6/MS:4/LS:0 (simulation de TB de type ROTE)")
    @golog.with_operation_context("server.tbs")
    async def tbs(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            # Manage unique command parameters
            options = list(args)
            simulated_tb = None
            output_channel = ctx.message.channel
            ignored_allyCodes = []
            for arg in args:
                if arg.startswith("-s"):
                    if "=" in arg:
                        simulated_tb = arg.split('=')[1]
                    options.remove(arg)
                elif arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    display_mentions=True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        display_mentions=False
                    options.remove(arg)
                elif arg.startswith('-i'):
                    player_alias_txt = arg.split('=')[1]
                    ret_data = await manage_me(ctx, player_alias_txt, False)

                    if ret_data[0:3] == 'ERR':
                        await ctx.send(ret_data)
                        await ctx.message.add_reaction(emojis.redcross)
                        return

                    if type(ret_data)==str:
                        ignored_allyCodes = [ret_data]
                    else:
                        ignored_allyCodes = ret_data
                    options.remove(arg)

            #Then split remaining arguments by "+" as phase separator
            remaining_options = " ".join(options)
            all_phase_option_txt = remaining_options.split("+")
            list_phase_options = []
            for phase_option_txt in all_phase_option_txt:
                my_option_txt = phase_option_txt.strip()
                while '\n' in my_option_txt:
                    my_option_txt.replace('\n', ' ')
                while '  ' in my_option_txt:
                    my_option_txt.replace('  ', ' ')
                phase_args = my_option_txt.split(' ')

                estimate_fights = False
                estimate_platoons = False
                estimate_targets = None
                platoon_targets = None
                phase_options = list(phase_args)
                for arg in phase_args:
                    if arg.startswith("-e"):
                        estimate_fights = True
                        if "=" in arg:
                            estimate_targets = arg.split('=')[1]
                        phase_options.remove(arg)
                    elif arg.startswith("-p"):
                        estimate_platoons = True
                        if "=" in arg:
                            platoon_targets = arg.split('=')[1]
                        phase_options.remove(arg)

                if len(phase_options) == 0:
                    star_targets = ""
                elif len(phase_options) == 1:
                    star_targets = phase_options[0]
                else:
                    await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help tbs")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                d_phase_options={"estimate_fights": estimate_fights,
                                 "estimate_platoons": estimate_platoons,
                                 "estimate_targets": estimate_targets,
                                 "platoon_targets": platoon_targets,
                                 "star_targets": star_targets}

                list_phase_options.append(d_phase_options)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]
            fight_estimation_type = bot_infos["tbFightEstimationType"]

            # Loop by phase
            prev_round = None
            i_loop = 0
            for phase_options in list_phase_options:
                i_loop += 1
                golog.log("DBG", phase_options)
                if prev_round == None:
                    golog.log("DBG", prev_round)
                else:
                    golog.log("DBG", prev_round["phase"])

                star_targets = phase_options["star_targets"]
                estimate_fights = phase_options["estimate_fights"]
                estimate_platoons = phase_options["estimate_platoons"]
                estimate_targets = phase_options["estimate_targets"]
                platoon_targets = phase_options["platoon_targets"]

                # Main call
                err_code, ret_txt, ret_data = await go.print_tb_status(
                                                guild_id, star_targets, 0,
                                                simulated_tb=simulated_tb,
                                                estimate_fights=estimate_fights,
                                                estimate_platoons=estimate_platoons,
                                                targets_fights=estimate_targets,
                                                targets_platoons=platoon_targets,
                                                fight_estimation_type=fight_estimation_type,
                                                prev_round = prev_round,
                                                allyCode=connected_allyCode,
                                                ignored_allyCodes=ignored_allyCodes)

                if err_code == 0:
                    images = ret_data["images"]
                    prev_round = ret_data["prev_round"]

                    #add loop info in case of several phases
                    if len(list_phase_options) > 1:
                        ret_txt = "Résultat de la phase "+str(i_loop)+" sur "+str(len(list_phase_options)) + " demandées...\n"+ret_txt

                    for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
                        await output_channel.send(txt)

                    if images != None:
                        for image in images:
                            with BytesIO() as image_binary:
                                image.save(image_binary, 'PNG')
                                image_binary.seek(0)
                                await output_channel.send(content = "",
                                    file=File(fp=image_binary, filename='image.png'))

                else:
                    await ctx.send(ret_txt)
                    await ctx.message.add_reaction(emojis.redcross)
                    break

                #Simulation only useful when prev_round is not set
                simulated_tb = None

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            await ctx.send("ERR: erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)
            golog.log("ERR", traceback.format_exc())

    ####################################################
    # Command spe
    ####################################################
    @commands.check(officer_command)
    @commands.command(name='spe',
            brief="Statut des missions spéciales en BT",
            help="Statut des missions spéciales en BT avec les résultats par joueur\n" \
                 "go.spe ROTE2-LS")
    @golog.with_operation_context("server.spe")
    async def spe(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            # Manage command options
            options = list(args)
            output_channel = ctx.message.channel
            display_mentions=False
            for arg in args:
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    display_mentions=True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        display_mentions=False
                    options.remove(arg)

            if len(options) != 1:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help spe")
                await ctx.message.add_reaction(emojis.redcross)
                return

            mission_shortname = options[0]
            golog.log("INFO", "START "+str((mission_shortname, display_mentions, output_channel.name)))

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # launch actual command
            ec, ret_txt, image = await go.print_tb_special_results(guild_id, mission_shortname, allyCode=connected_allyCode)
            if ec != 0:
                await ctx.send("ERR: "+ret_txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            if image==None:
                await ctx.send(ret_txt)
            else:
                msg_content = ""
                if display_mentions:
                    #Look for Discord Pseudo if in guild
                    db_data = await get_mysql.load_config_players(guild_id=guild_id)
                    dict_players_by_IG = db_data[0]

                    mission_name = ""
                    player_list = []
                    for line in ret_txt.split("\n"):
                        golog.log("DBG", line)
                        if line.startswith("Mission"):
                            #check if a previous mission was detected
                            if len(player_list) > 0:
                                msg_content += "\n"+mission_name + " : "+" ".join(player_list)
                                golog.log("DBG", msg_content)
                            mission_name = line
                            player_list = []

                        elif line.endswith("> pas joué"):
                            p = line.split(">")[0].strip()
                            if p in dict_players_by_IG:
                                p_name = dict_players_by_IG[p][1]
                            else:
                                p_name= "**" + p + "**"
                            player_list.append(p_name)

                    #end of all lines, display mission if detected
                    if len(player_list) > 0:
                        msg_content += "\n"+mission_name + " : "+" ".join(player_list)
                        golog.log("DBG", msg_content)

                with BytesIO() as image_binary:
                    image.save(image_binary, 'PNG')
                    image_binary.seek(0)
                    await output_channel.send(content = msg_content,
                        file=File(fp=image_binary, filename='image.png'))

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            await ctx.send("ERR: erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)
            golog.log("ERR", traceback.format_exc())

    ####################################################
    # Command tbstats
    ####################################################
    @commands.check(officer_command)
    @commands.command(name='tbstats',
            brief="Stats des combats en BT",
            help="Stats des combats en BT avec les résultats par joueur\n" \
                 "go.tbstats          > pour toute la BT, tous les joueurs\n" \
                 "go.tbstats chaton73 > pour toute la BT du joueur chaton75\n" \
                 "go.tbstats 2 5      > pour le 2e et le 5e jour, tous les joueurs\n" \
                 "go.tbstats 2 5 toto > pour le 2e et le 5e jour du joueur toto")
    @golog.with_operation_context("server.tbstats")
    async def tbstats(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            list_allyCodes = []
            rounds = []
            for arg in args:
                if arg.isnumeric():
                    rounds.append(arg)
                else:
                    allyCode = await manage_me(ctx, arg, False)
                    if allyCode[0:3] == 'ERR':
                        await ctx.send(allyCode)
                    else:
                        list_allyCodes.append(allyCode)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            connected_allyCode = bot_infos["allyCode"]

            # launch actual command
            ec, ret_txt, image = await go.print_tb_strike_stats(guild_id, list_allyCodes, rounds, allyCode=connected_allyCode)
            if ec != 0:
                await ctx.send("ERR: "+ret_txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            #for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
            #    await ctx.send("```"+txt+"```")
            #await ctx.message.add_reaction(emojis.check)

            if image==None:
                await ctx.send(ret_txt)
            else:
                export_path="/tmp/tbstats_"+guild_id+".csv"
                export_file = open(export_path, "w")
                export_file.write(ret_txt)
                export_file.close()

                with BytesIO() as image_binary:
                    image.save(image_binary, 'PNG')
                    image_binary.seek(0)
                    await ctx.send(content = "",
                        #file=File(fp=image_binary, filename='image.png'))
                        files=[File(fp=image_binary, filename='image.png'),
                               File(export_path)])

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ####################################################
    # Command tbo
    ####################################################
    @commands.check(officer_command)
    @commands.command(name='tbo',
            brief="Objectif de phase de la BT",
            help="Objectif de la phase de BT en fonctions des zone:étoiles demandés\n" \
                 "go.tbo DS:1 LS:3 MS:2")
    @golog.with_operation_context("server.tbo")
    async def tbo(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            # Manage command parameters
            if len(args) == 0:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help tbo")
                await ctx.message.add_reaction(emojis.redcross)
                return
            else:
                tb_phase_target = args
                for arg in args:
                    if " " in arg:
                        await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help tbo")
                        await ctx.message.add_reaction(emojis.redcross)
                        return

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: "+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]

            # Main call
            err_code, ret_txt = await go.set_tb_targets(guild_id, tb_phase_target)
            if err_code == 0:
                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_txt)
                await ctx.message.add_reaction(emojis.redcross)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: spgt
    # Parameters: zone shortname or "all" / alias of a character
    # Purpose: stats of a character/ship for the TW opponents
    # Display: one line per opponent player
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='spgt',
                 brief="Stats de Perso de l'adversaire en GT",
                 help="Stats de Perso de l'adversaire en GT\n\n"\
                      "Potentiellement trié par vitesse (-v), les dégâts (-d), la santé (-s), le pouvoir (-p)\n"\
                      "Exemple: go.spg all JMK\n"\
                      "Exemple: go.spg F1 -v Executor")
    @golog.with_operation_context("server.spgt")
    async def spgt(self, ctx, tw_zone, *characters):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        if not tw_zone in ['all']+list(data.dict_tw.keys()):
            await ctx.send("ERR: zone GT inconnue")
            await ctx.message.add_reaction(emojis.redcross)
            return

        list_options = []
        list_characters = []
        for item in characters:
            if item[0] == "-":
                list_options.append(item)
            else:
                list_characters.append(item)
        
        if len(list_characters) > 0:
            if len(list_options) <= 1:
                #get bot config from DB
                ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
                if ec!=0:
                    await ctx.send("ERR: "+et)
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                guild_id = bot_infos["guild_id"]

                # Launch the actual command
                ret_cmd = await go.print_character_stats( list_characters,
                    list_options, "", True, guild_id, tw_zone)
            else:
                ret_cmd = 'ERR: merci de préciser au maximum une option de tri'
        else:
            ret_cmd = 'ERR: merci de préciser perso'
            
        if ret_cmd[0:3] == 'ERR':
            await ctx.send(ret_cmd)
            await ctx.message.add_reaction(emojis.redcross)
        else:
            #texte classique
            for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                await ctx.send("```"+txt+"```")

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: bot.gettwlogs
    # Parameters: none
    # Purpose: Tag all players in the guild which own the selected character
    # Display: One line with all discord tags
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='bot.gettwlogs',
                 brief="Télécharge le fichier JSON complet des logs de la dernière GT",
                 help="Télécharge le fichier JSON complet des logs de la dernière GT")
    @golog.with_operation_context("server.botgettwlogs")
    async def botgettwlogs(self, ctx):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        guild_name = bot_infos["guild_name"]

        if guild_id == None:
            await ctx.send('ERR: Guilde non déclarée dans le bot')
            return

        #Look for latest TW event file for this guild
        search_dir = "EVENTS/"
        files = os.listdir(search_dir)
        files = [os.path.join(search_dir, f) for f in files] # add path to each file
        files = list(filter(os.path.isfile, files))
        files = list(filter(lambda f: guild_id+"_TERRITORY_WAR_EVENT" in f, files))
        files = list(filter(lambda f: "_events" in f, files))
        files.sort(key=lambda x: os.path.getmtime(x))
        latest_log = files[-1]

        #create zip archive
        archive_path="/tmp/TWlogs_"+guild_name+".zip"
        with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zipped:
            zipped.write(latest_log)
        file = discord.File(archive_path)
        await ctx.send(file=file, content="Dernier fichier trouvé : "+latest_log)

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: gettbdata
    # Parameters: none
    # Purpose: send files for current or latest TB
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='gettbdata',
                 brief="Télécharge les données brutes de la dernière BT",
                 help="Télécharge les données brutes de la dernière BT")
    @golog.with_operation_context("server.gettbdata")
    async def gettbdata(self, ctx):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send('ERR: '+et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            guild_name = bot_infos["guild_name"]
            connected_allyCode = bot_infos["allyCode"]

            if guild_id == None:
                await ctx.send('ERR: Guilde non déclarée dans le bot')
                await ctx.message.add_reaction(emojis.redcross)
                return

            #Check if TB is ongoing
            err_code, err_txt, ret_data = await connect_rpc.get_guild_rpc_data(
                    guild_id,
                    ["TB"],
                    1,
                    allyCode = connected_allyCode)

            if err_code != 0:
                await ctx.send(err_txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            [dict_guild, dict_TBmapstats, dict_events] = ret_data

            tb_ongoing = False
            if "territoryBattleStatus" in dict_guild:
                for tbs in dict_guild["territoryBattleStatus"]:
                    #Just before the TB start, the TB status is already existing
                    # yet without mapstat info
                    # in that case, consider the TB not started and get data
                    # from previous TB
                    if tbs['selected'] and tbs['currentStat']!=[{'mapStatId': 'summary'}]:
                        tb_ongoing = True

            #Prepare tmp directory to have the files and the archive
            tmpDir_name = '/tmp/'+connected_allyCode+'_TBdata'
            if not os.path.exists(tmpDir_name): # if the directory does not exist
                os.makedirs(tmpDir_name) # make the directory
            else: # the directory exists
                #removes all files in a folder
                for the_file in os.listdir(tmpDir_name):
                    file_path = os.path.join(tmpDir_name, the_file)
                    if os.path.isfile(file_path):
                        os.unlink(file_path) # unlink (delete) the file

            #guild file is always the recent one
            fname_guild = tmpDir_name+'/guild.json'
            f = open(fname_guild, 'w')
            f.write(json_dumps(dict_guild, indent=4))
            golog.log("DBG", fname_guild+ " written on disk")
            f.close()

            if not tb_ongoing:
                #Get previous TB data
                #Look for latest TB event file for this guild
                search_dir = "EVENTS/"
                files = os.listdir(search_dir)
                files = [os.path.join(search_dir, f) for f in files] # add path to each file
                files = list(filter(os.path.isfile, files))
                files = list(filter(lambda f: guild_id+"_TB_EVENT" in f, files))

                TBmapstats_files = list(filter(lambda f: "_mapstats" in f, files))
                TBmapstats_files.sort(key=lambda x: os.path.getmtime(x))
                fname_TBmapstats = TBmapstats_files[-1]
                golog.log("DBG", fname_TBmapstats+ " selected")

                events_files = list(filter(lambda f: "_events" in f, files))
                events_files.sort(key=lambda x: os.path.getmtime(x))
                fname_events = events_files[-1]
                golog.log("DBG", fname_events+ " selected")

                content_txt = "Données de la dernière BT connue"

            else: # TB ongoing
                ##Create files from TB data
                #TBmapstats
                fname_TBmapstats = tmpDir_name+'/TBmapstats.json'
                f = open(fname_TBmapstats, 'w')
                f.write(json_dumps(dict_TBmapstats, indent=4))
                golog.log("DBG", fname_TBmapstats+ " written on disk")
                f.close()

                #events
                fname_events = tmpDir_name+'/events.json'
                f = open(fname_events, 'w')
                f.write(json_dumps(dict_events, indent=4))
                golog.log("DBG", fname_events+ " written on disk")
                f.close()

                content_txt = "Données de la BT en cours"
                

            #create zip archive
            archive_path=tmpDir_name+"/TBlogs_"+guild_name+".zip"
            with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zipped:
                zipped.write(fname_guild)
                zipped.write(fname_TBmapstats)
                zipped.write(fname_events)
            file = discord.File(archive_path)
            await ctx.send(file=file, content=content_txt)

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)


    ##############################################################
    # Command: gettwbest
    # Parameters: none
    # Purpose: Display best teams from last TW
    # Display: image and description of teams
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='gettwbest',
                      brief="Affiche les meilleures défenses de la BT",
                      help="Affiche les meilleures défenses de la GT\n"
                           "Option -export : génère un rapport en anglais à partager avec la guilde adverse.")
    @golog.with_operation_context("server.gettwbest")
    async def gettwbest(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        export_mode = len(args) == 1 and args[0].lower() == "-export"
        if args and not export_mode:
            await ctx.send("ERR: option invalide. Syntaxe: go.gettwbest [-export]")
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        guild_name = bot_infos["guild_name"]
        connected_allyCode = bot_infos["allyCode"]

        if guild_id == None:
            await ctx.send('ERR: Guilde non déclarée dans le bot')
            return

        # Launch actual command
        ret = await connect_rpc.get_tw_status(guild_id, 0, allyCode=connected_allyCode)

        await send_tw_best_report(ctx.channel, ret, export_mode=export_mode,
                                  home_guild_name=guild_name)

        await ctx.message.add_reaction(emojis.check)

#################################################
# IN: ret = result from connect_rpc.get_tw_status
async def send_tw_best_report(channel, ret, export_mode=False, home_guild_name=None):
    """Send the gettwbest report, optionally formatted in English for sharing with the opponent."""
    if export_mode:
        rpc_guild = (ret.get("rpc") or {}).get("guild") or {}
        home_guild_name = (rpc_guild.get("profile") or {}).get("name") or home_guild_name or "Our guild"
        away_guild_name = ret.get("opp_guildName") or "Opponent guild"
        guilds = [
            ("homeGuild", home_guild_name),
            ("awayGuild", away_guild_name),
        ]
        unit_types = [("ships", "fleet"), ("chars", "ground")]
        beaten_labels = {
            "beaten": ("defeated", "defeated teams"),
            "remaining": ("still standing", "surviving teams"),
        }
    else:
        guilds = [
            ("homeGuild", "notre défense"),
            ("awayGuild", "la défense adverse"),
        ]
        unit_types = [("ships", "vaisseaux"), ("chars", "terrestre")]
        beaten_labels = {
            "beaten": ("vaincue", "teams vaincues"),
            "remaining": ("invaincue", "teams invaincues"),
        }

    for guild_key, guild_label in guilds:
        list_team_home = ret[guild_key]["list_defenses"]
        best_teams = go.filter_tw_best_teams(list_team_home)
        for unit_type_key, unit_type_label in unit_types:
            for beaten_key in ["beaten", "remaining"]:
                cur_teams = best_teams[unit_type_key][beaten_key]
                if cur_teams is None:
                    continue

                team_count = len(cur_teams["images"])
                fights = cur_teams["fights"]

                if export_mode:
                    defense_label = guild_label + "'s " + unit_type_label + " defenses"
                    state_label, empty_label = beaten_labels[beaten_key]
                    if team_count == 0:
                        if beaten_key == "beaten":
                            txt = "No notable " + guild_label + " " + unit_type_label + " defenses were defeated."
                        else:
                            txt = "No notable " + guild_label + " " + unit_type_label + " defenses remained undefeated."
                    else:
                        plural_suffix = "" if team_count == 1 else "s"
                        verb_word = "was" if team_count == 1 else "were"
                        txt = (
                            "**" + guild_label + "'s best " + unit_type_label + " defense"+plural_suffix+"** " +verb_word+" " 
                            + state_label + " after " + str(fights)
                            + (" battle." if fights == 1 else " battles.")
                        )
                else:
                    beaten_txt = beaten_labels[beaten_key][0]
                    if team_count == 0:
                        txt = "Rien de particulier à signaler pour "+guild_label+" "+unit_type_label+" pour les teams "+beaten_txt+"s"
                    elif team_count == 1:
                        txt = "Meilleure team de **"+guild_label+" "+unit_type_label+"**, "+beaten_txt+" après "+str(fights)+" combats"
                    else:
                        txt = "Meilleures teams de **"+guild_label+" "+unit_type_label+"**, "+beaten_txt+"s après "+str(fights)+" combats"

                full_img = None
                for img in cur_teams["images"]:
                    full_img = portraits.add_vertical(full_img, img)

                if full_img is None:
                    await channel.send(content=txt)
                else:
                    with BytesIO() as image_binary:
                        full_img.save(image_binary, 'PNG')
                        image_binary.seek(0)
                        await channel.send(content=txt, file=File(fp=image_binary, filename='image.png'))


##############################################################
# Class: OfficerCog
# Description: contains all officer commands
##############################################################
class OfficerCog(commands.Cog, name="Commandes pour les officiers"):
    def __init__(self, bot):
        self.bot = bot

    ##############################################################
    # Command: tagcount
    # Parameters: channel
    # Purpose: count player tags in a specific channel (for instance in player-warning channel)
    # Display: list of player tags with counter
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='tagcount', brief="Compte les tags de joueurs dans un channel",
                                       help ="Compte les tags de joueurs dans un channel\n" \
                                             "Exemple: go.tagcount #avertos\n" \
                                             "Exemple: go.tagcount #avertos -pédagogique")
    @golog.with_operation_context("officer.tagcount")
    async def tagcount(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        args = list(args)
        if len(args) == 0 or len(args)>2:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help tagcount")
            await ctx.message.add_reaction(emojis.redcross)
            return

        channel_param = args[0]
        if not channel_param.startswith('<#') and not channel_param.startswith('https://discord.com/channels/'):
            await ctx.send("ERR: commande mal formulée. Le paramètre doit être un channel discord")
            await ctx.message.add_reaction(emojis.redcross)
            return

        channel, err_msg = await get_channel_from_channelname(ctx, channel_param)
        if channel == None:
            await ctx.send('**ERR**: '+err_msg)
            await ctx.send("ERR: commande mal formulée. Le paramètre doit être un channel discord")
            await ctx.message.add_reaction(emojis.redcross)
            return

        if len(args)==2:
            filter_txt = args[1]
            if not filter_txt[0]=="-":
                await ctx.send("ERR: commande mal formulée. Le paramètre doit être un channel discord")
                await ctx.message.add_reaction(emojis.redcross)
                return
            filter_txt = filter_txt[1:]
        else:
            filter_txt = ""

        dict_tag_count = {}
        async for message in channel.history(limit=500):
            message_txt = message.content

            #use message filter
            if filter_txt!="" and filter_txt in message_txt:
                continue

            while "<@" in message_txt:
                start_tag_pos = message_txt.index("<@")
                message_txt = message_txt[start_tag_pos:]
                end_tag_pos = message_txt.index(">")
                user_tag = message_txt[0:end_tag_pos+1]
                if not user_tag in dict_tag_count:
                    dict_tag_count[user_tag] = 0
                dict_tag_count[user_tag] += 1

                if end_tag_pos+1 == len(message_txt):
                    message_txt = ""
                else:
                    message_txt = message_txt[end_tag_pos+1:]

        output_txt = ""
        sorted_count = sorted(dict_tag_count.items(), key=lambda x:-x[1])
        for (user_tag, count) in sorted_count:
            output_txt += user_tag+": "+str(count)+"\n"

        if output_txt == "":
            output_txt = "Aucun tag dans ce channel"

        for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
             await ctx.send(txt)

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: lgs
    # Parameters: None
    # Purpose: Update cache files from google sheet, and JSON files from API
    # Display: None
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='lgs', brief="Lit les dernières infos du google sheet",
                      help="Lit les dernières infos du google sheet")
    @golog.with_operation_context("officer.lgs")
    async def lgs(self, ctx):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]

        #Launch the actual command
        err_code, err_txt = await read_gsheets(guild_id)
        data.reset_data()

        if err_code == 1:
            await ctx.send(err_txt)
            await ctx.message.add_reaction(emojis.redcross)
        else:
            await ctx.message.add_reaction(emojis.check)


    ##############################################################
    # Command: tpg
    # Parameters: alias of the character to find
    # Purpose: Tag all players in the guild which own the selected character
    # Display: One line with all discord tags
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='tpg',
                 brief="Tag les possesseurs d'un Perso dans la Guilde",
                 help="Tag les possesseurs d'un Perso dans la Guilde\n\n"\
                      "(ajouter '-TW' pour prendre en compte les persos posés en défense de GT)\n"\
                      "(OU ajouter '-TB' pour prendre en compte les persos posés en pelotons de BT)\n"\
                      "Exemple : go.tpg me SEE ---> ceux qui ont SEE\n"\
                      "Exemple : go.tpg me SEE:G13 ---> ceux qui ont SEE au moins G13\n"\
                      "Exemple : go.tpg me Mara:o ---> ceux qui ont Mara omicron\n"\
                      "Exemple : go.tpg me Sana:z ---> ceux qui ont Sana zeta\n"\
                      "Exemple : go.tpg me Zorii:zU2 ---> ceux qui ont Zorii avec zeta sur Unique 2\n"\
                      "Exemple : go.tpg me Zorii:zU1:zU2 ---> ceux qui ont Zorii avec les 2 zetas\n"\
                      "Exemple : go.tpg me Mara +SK ---> ceux qui ont Mara et SK\n"\
                      "Exemple : go.tpg me Mara -SK ---> ceux qui ont Mara et qui n'ont pas SK\n"\
                      "Exemple : go.tpg me -Leia:ulti ---> ceux qui ont Leia mais pas Leia avec ulti\n"\
                      "Exemple : go.tpg me LV !Jabba -TW ---> ceux qui ont LV et qui n'ont pas attaqué Jabba en GT\n"\
                      "Exemple : go.tpg me JMK / Jabba ceux qui ont JMK, puis ceux qui ont Jabba (commande lancée 2 fois)")
    @golog.with_operation_context("officer.tpg")
    async def tpg(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Check arguments
            args = list(args)
            tw_mode = False
            tb_mode = False
            guild_id = None

            output_channel = ctx.message.channel
            with_mentions = False
            for arg in args:
                if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                    if not await officer_command(ctx):
                        await ctx.send("ERR: l'envoi des résultats dans un autre channel est réservé aux officiers")
                        await ctx.message.add_reaction(emojis.redcross)
                        return

                    output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                    with_mentions = True
                    if output_channel == None:
                        await ctx.send('**ERR**: '+err_msg)
                        output_channel = ctx.message.channel
                        with_mentions = False
                    args.remove(arg)

            connected_allyCode = None
            if "-TW" in [a.upper() for a in args]:
                #Ensure command is launched from a server, not a DM
                if ctx.guild == None:
                    await ctx.send("ERR: commande non autorisée depuis un DM avec l'option -TW")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                tw_mode = True
                args = [a for a in args if a.upper()!="-TW"]

                #get bot config from DB
                ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
                if ec!=0:
                    await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                guild_id = bot_infos["guild_id"]
                connected_allyCode = bot_infos["allyCode"]

            if "-TB" in [a.upper() for a in args]:
                if tw_mode:
                    await ctx.send("ERR: impossible d'utiliser les options -TW et -TB en même temps")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                #Ensure command is launched from a server, not a DM
                if ctx.guild == None:
                    await ctx.send("ERR: commande non autorisée depuis un DM avec l'option -TB")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                tb_mode = True
                args = [a for a in args if a.upper()!="-TB"]

                #get bot config from DB
                ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
                if ec!=0:
                    await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                guild_id = bot_infos["guild_id"]
                connected_allyCode = bot_infos["allyCode"]

            if len(args) >= 2:
                allyCode = args[0]

                # Arg management
                # Either we get several checks for general usage or TW defense, separated by a "/"
                # Or we have a unique check during TW, with atack checking
                all_args = " ".join(args[1:])
                if "/" in all_args and "!" in all_args:
                    await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help tpg")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                exclude_attacked_leaders = []
                if "!" in all_args:
                    if not tw_mode:
                        await ctx.send("ERR: impossible d'utiliser l'option ! sans option -TW")
                        await ctx.message.add_reaction(emojis.redcross)
                        return

                    for arg in args[1:]:
                        if arg[0] == "!":
                            exclude_attacked_leaders.append(arg[1:])

                    for leader in exclude_attacked_leaders:
                        args.remove("!"+leader)

                character_list = [x.split(' ') for x in [y.strip() for y in " ".join(args[1:]).split('/')] if x!='']
            else:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help tpg")
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = await manage_me(ctx, allyCode, False)
                    
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                err, errtxt, list_list_ids = \
                    await go.tag_players_with_character(allyCode, character_list,
                                                        guild_id, tw_mode, tb_mode,
                                                        with_mentions, 
                                                        exclude_attacked_leaders=exclude_attacked_leaders,
                                                        connected_allyCode=connected_allyCode)

                if err != 0:
                    await ctx.send(errtxt)
                    await ctx.message.add_reaction(emojis.redcross)
                else:
                    for list_ids in list_list_ids:
                        intro_txt = list_ids[0]
                        if len(list_ids) > 1:
                            await output_channel.send(intro_txt +" :\n" +' / '.join(list_ids[1:])+"\n--> "+str(len(list_ids)-1)+" joueur(s)")
                        else:
                            await output_channel.send(intro_txt +" : aucun joueur")

                    await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: registercheck
    # Parameters: code allié (string) ou "me"
    # Purpose: liste of all guild members and associated discord account
    ##############################################################
    @commands.check(officer_command)
    @commands.command(name='registercheck',
                 brief="Liste les joueurs et leur compte discord",
                 help="Liste les joueurs et leur compte discord\n\n"\
                      "Exemple: go.registercheck me\n"\
                      "Exemple: go.registercheck 123456789")
    @golog.with_operation_context("officer.registercheck")
    async def registercheck(self, ctx, allyCode):
        await bot_commands.registercheck(ctx, allyCode)

##############################################################
# Member slash commands (duplicate of MemberCog
##############################################################
@bot.tree.command()
async def gdp(interaction: discord.Interaction,
              allycode: str) -> None:
    await bot_commands.gdp(interaction, allycode)

@bot.tree.command(name="farm-equipement")
async def farmeqpt(interaction: discord.Interaction,
                   allycode: str,
                   list_alias_txt: str) -> None:
    list_alias = list_alias_txt.split(" ")
    await bot_commands.farmeqpt(interaction, allycode, list_alias)

##############################################################
# Class: MemberCog
# Description: contains all member commands
##############################################################
class MemberCog(commands.Cog, name="Commandes pour les membres"):
    def __init__(self, bot):
        self.bot = bot

    @commands.check(member_command)
    @commands.command(name='gtcontrej',
                      brief="Vérifie la possibilité d'un contre en GT",
                      help="Vérifie la possibilité d'un contre en GT\n\n"\
                           "Exemple: go.gtcontrej 123456789 ITvsGEOS\n"\
                           "Exemple: go.gtcontrej 123456789 SEEvsJMK")
    @golog.with_operation_context("member.gtcontrej")
    async def gtcontrej(self, ctx, allyCode, counter_type):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = await manage_me(ctx, allyCode, False)
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: vous devez avoir un warbot pour utiliser cette commande")
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]

            ec, txt = await go.check_tw_counter(allyCode, guild_id, counter_type)
            if ec != 0:
                await ctx.send(txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            await ctx.send(txt)
            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:gtcontrej", "Command exception: go.gtcontrej", repr(e), severity="warning")
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    @commands.check(member_command)
    @commands.command(name='register',
                      brief="Lie un code allié à un compte discord",
                      help="Lie un code allié à un compte discord\n\n"\
                           "Exemple: go.register 123456789\n"\
                           "Exemple: go.register 123456789 @chatondu75\n"\
                           "Exemple: go.register 123456789 confirm")
    @golog.with_operation_context("member.register")
    async def register(self, ctx, *args):
        await bot_commands.register_player(ctx, args)

    @commands.check(member_command)
    @commands.command(name='unregister',
                      brief="Délie un code allié de tout compte discord",
                      help="Délie un code allié de tout compte discord\n\n"\
                           "Exemple: go.unregister 123456789")
    @golog.with_operation_context("member.unregister")
    async def unregister(self, ctx, *args):
        await bot_commands.unregister(ctx, args)

    ##############################################################
    # display kit
    # IN: character alias
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='kit',
                      brief="Affiche le kit d'un perso",
                      help="Affiche le kit d'un perso\n\n"\
                           "Exemple: go.kit kitfisto")
    @golog.with_operation_context("member.kit")
    async def kit(self, ctx, alias):
        await ctx.message.add_reaction(emojis.thumb)

        ec, et = await go.print_unit_kit(alias)

        if ec != 0:
            await ctx.send(et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        for txt in goutils.split_txt(et, MAX_MSG_SIZE):
             await ctx.send(txt)

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: qui
    # Parameters: code allié (string) ou "me" ou pseudo ou @mention
    # Purpose: Donner les infos de base d'unee personne
    # Display: Nom IG, Nom discord, Code allié, statut dans la DB
    #          pareil pour sa guild
    #          et des liens (swgoh.gg)
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='qui',
                      brief="Identifie un joueur et sa guilde",
                      help="Identifie un joueur et sa guilde\n\n"\
                           "Exemple: go.qui 192126111\n"\
                           "Exemple: go.qui dark Patoche\n"\
                           "Exemple: go.qui @chaton372\n"\
                           "Exemple: go.qui -TW")
    @golog.with_operation_context("member.qui")
    async def qui(self, ctx, *alias):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            full_alias = " ".join(alias)
            allyCode = await manage_me(ctx, full_alias, True)
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            # Get player info
            e, t, dict_player = await go.load_player(allyCode, 0, False)
            if e!=0:
                await ctx.send("ERR: "+t)
                await ctx.message.add_reaction(emojis.redcross)
                return

            #Look in DB
            query = "SELECT name, guildName, lastUpdated, "\
                    "char_gp, ship_gp, grand_arena_rank, guildId "\
                    "FROM players WHERE allyCode = " + allyCode
            result = await connect_mysql.get_line_async(query)
            if result != None:
                player_name = result[0]
                guildName = result[1]
                lastUpdated = result[2]
                lastUpdated_txt = lastUpdated.strftime("%d/%m/%Y %H:%M:%S")
                gp = int((result[3]+result[4])/100000)/10
                arena_rank = result[5]
                guildId = result[6]
            else:
                player_name = dict_player["name"]
                guildName = dict_player["guildName"]
                lastUpdated_txt = "joueur inconnu"
                gp = "???"
                arena_rank = "???"
                guildId = dict_player["guildId"]

            if guildName == "None":
                guildName = "*pas de guilde*"

            #Look for Discord Pseudo if in guild
            db_data = await get_mysql.load_config_players(guild_id=guildId)
            dict_players_by_IG = db_data[0]

            if player_name in dict_players_by_IG:
                discord_mention = dict_players_by_IG[player_name][1]
                ret_re = re.search("<@(\\d*)>.*", discord_mention)
                discord_id = ret_re.group(1)

                discord_display_names = []
                for guild in bot.guilds:
                    try:
                        discord_user = await guild.fetch_member(discord_id)
                        display_name = discord_user.display_name
                        discord_display_names.append([guild.name, display_name])
                    except:
                        continue

            else:
                discord_display_names = []

            swgohgg_url = "https://swgoh.gg/p/" + allyCode
            try:
                r = requests.get(swgohgg_url, timeout=10)
                if r.status_code == 404:
                    swgohgg_url = "introuvable"
            except requests.exceptions.ReadTimeout as e:
                swgohgg_url = "*site indisponible pour le moment*"
            except urllib.error.HTTPError as e:
                swgohgg_url = "introuvable"

            txt = "Qui est **"+full_alias+"** ?\n"
            txt+= "- code allié : "+str(allyCode)+"\n"
            txt+= "- pseudo IG : "+player_name+"\n"
            txt+= "- guilde : "+guildName+"\n"
            txt+= "- PG : "+str(gp)+"M\n"
            txt+= "- GAC : "+arena_rank+"\n"

            if len(discord_display_names)>0:
                for discord_name in discord_display_names:
                    if ctx.guild == None:
                        # in a DM
                        txt+= "- pseudo Discord chez "+discord_name[0]+" : "+discord_name[1]+"\n"
                    elif discord_name[0] == ctx.guild.name:
                        # in the right guild
                        txt+= "- pseudo Discord chez **"+discord_name[0]+"** : "+discord_name[1]+"\n"
                    else:
                        # in a guild, but nott the right one
                        txt+= "- pseudo Discord chez "+discord_name[0]+" : "+discord_name[1]+"\n"
            else:
                txt+= "- pseudo Discord : ???\n"

            txt+= "- dernier refresh du bot : "+lastUpdated_txt+"\n"
            txt+= "- lien SWGOH.GG : <"+swgohgg_url + ">"

            await ctx.send(txt)

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: vtg
    # Parameters: code allié (string) ou "me", une liste de teams séparées par des espaces ou "all"
    # Purpose: Vérification des Teams de la Guilde avec tri par progrès
    # Display: Un tableau avec un joueur par ligne et des peros + stats en colonne
    #          ou plusieurs tableaux à la suite si plusieurs teams
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='vtg',
                      brief="Vérifie la dispo d'une team dans la guilde",
                      help="Vérifie la dispo d'une team dans la guilde\n\n"\
                           "(ajouter '-TW' pour prendre en compte les persos posés en défense de GT)\n"\
                           "Exemple: go.vtg 192126111 all\n"\
                           "Exemple: go.vtg 192126111 NS\n"\
                           "Exemple: go.vtg 192126111 PADME NS DR\n"\
                           "Exemple: go.vtg me NS")
    @golog.with_operation_context("member.vtg")
    async def vtg(self, ctx, allyCode, *teams):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = await manage_me(ctx, allyCode, True)
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            gfile_name = bot_infos["gfile_name"]
            if gfile_name == None:
                await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
                await ctx.message.add_reaction(emojis.redcross)
                return

            teams = list(teams)
            if "-TW" in [a.upper() for a in teams]:
                #Ensure command is launched from a server, not a DM
                if ctx.guild == None:
                    await ctx.send("ERR: commande non autorisée depuis un DM avec l'option -TW")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                #Ensure command is launched from a server which is linked to a warbot
                if guild_id == None:
                    await ctx.send("ERR: vous devez avoir un warbot pour utiliser l'option -TW")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                tw_mode = True
                teams = [a for a in teams if a.upper()!="-TW"]
            else:
                tw_mode = False

            if len(teams) == 0:
                teams = ["all"]

            err, ret_cmd = await go.print_vtg( teams, allyCode, guild_id, gfile_name, tw_mode)
            if err == 0:
                for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                    await ctx.send(txt)

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_cmd)
                await ctx.message.add_reaction(emojis.redcross)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:vtg", "Command exception: go.vtg", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: vtj
    # Parameters: code allié (string), une liste de teams séparées par des espaces ou "all"
    # Purpose: Vérification des Teams d'un joueur avec tri par progrès
    # Display: Une ligne par joueur avec des peros + stats en colonne
    #          ou plusieurs ligne à la suite si plusieurs teams
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='vtj',
                 brief="Vérifie la dispo d'une ou plusieurs teams chez un joueur",
                 help="Vérifie la dispo d'une ou plusieurs teams chez un joueur\n\n"\
                      "(ajouter '-TW' pour prendre en compte les persos posés en défense de GT)\n"\
                      "Exemple: go.vtj 192126111 all\n"\
                      "Exemple: go.vtj 192126111 NS\n"\
                      "Exemple: go.vtj 192126111 PADME NS DR\n"\
                      "Exemple: go.vtj me NS")
    @golog.with_operation_context("member.vtj")
    async def vtj(self, ctx, allyCode, *teams):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Ensure command is launched from a server, not a DM
            if ctx.guild == None:
                await ctx.send('ERR: commande non autorisée depuis un DM')
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = await manage_me(ctx, allyCode, False)
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)

            #get bot config from DB
            ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
            if ec!=0:
                await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
                await ctx.message.add_reaction(emojis.redcross)
                return

            guild_id = bot_infos["guild_id"]
            gfile_name = bot_infos["gfile_name"]
            if gfile_name == None:
                await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
                await ctx.message.add_reaction(emojis.redcross)
                return

            teams = list(teams)
            if "-TW" in [a.upper() for a in teams]:
                #Ensure command is launched from a server, not a DM
                if ctx.guild == None:
                    await ctx.send("ERR: commande non autorisée depuis un DM avec l'option -TW")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                #Ensure command is launched from a server which is linked to a warbot
                if guild_id == None:
                    await ctx.send("ERR: vous devez avoir un warbot pour utiliser l'option -TW")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                tw_mode = True
                teams = [a for a in teams if a.upper()!="-TW"]
            else:
                tw_mode = False

            if len(teams) == 0:
                teams = ["all"]

            err, txt, images = await go.print_vtj(teams, allyCode, guild_id, gfile_name, tw_mode)
            if err != 0:
                await ctx.send(txt)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                for sub_txt in goutils.split_txt(txt, MAX_MSG_SIZE):
                    await ctx.send(sub_txt)
                if images != None:
                    image = images[0]
                    with BytesIO() as image_binary:
                        image.save(image_binary, 'PNG')
                        image_binary.seek(0)
                        await ctx.send(content = "",
                            file=File(fp=image_binary, filename='image.png'))

                #Icône de confirmation de fin de commande dans le message d'origine
                    await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:vtj", "Command exception: go.vtj", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    @commands.check(member_command)
    @commands.command(name='fegv',
                 brief="Donne les Farming d'Eclats pour le Guide de Voyage",
                 help="Donne les Farmings d'Eclats pour le Guide de Voyage, ou pour tous les persos quiexistent avec l'option -all\n\n"\
                      "Exemple: go.fegv me\n"\
                      "         go.fegv me -all")
    @golog.with_operation_context("member.fegv")
    async def fegv(self, ctx, allyCode, *args):
        await ctx.message.add_reaction(emojis.thumb)

        #Check arguments
        args = list(args)

        show_all=False
        if "-all" in args:
            show_all=True
            args.remove("-all")

        allyCode = await manage_me(ctx, allyCode, False)

        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
        else:
            err_code, ret_cmd = await go.print_fegv( allyCode, show_all=show_all)
            if err_code == 0:
                for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                    await ctx.send("`"+txt+"`")

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_cmd)

    ##############################################################
    @commands.check(member_command)
    @commands.command(name='ftj',
                 brief="Donne le progrès de farming d'une team chez un joueur",
                 help="Donne le progrès de farming d'une team chez un joueur\n\n"\
                      "Exemple: go.ftj me ROTE")
    @golog.with_operation_context("member.ftj")
    async def ftj(self, ctx, allyCode, team):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send('ERR: commande non autorisée depuis un DM')
            await ctx.message.add_reaction(emojis.redcross)
            return

        allyCode = await manage_me(ctx, allyCode, False)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        gfile_name = bot_infos["gfile_name"]
        if gfile_name == None:
            await ctx.send("ERR: vous devez avoir un fichier de configuration pour utiliser cette commande")
            await ctx.message.add_reaction(emojis.redcross)
            return

        # Actual command
        err_code, ret_cmd = await go.print_ftj( allyCode, team, guild_id, gfile_name)
        if err_code == 0:
            for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                await ctx.send("`"+txt+"`")

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(ret_cmd)

    ##############################################################
    # Command: gvj
    # Parameters: code allié (string), une liste de persos séparées par des espaces ou "all"
    # Purpose: Progrès dans le guide de voyage pour un perso
    # Display: Une ligne par requis du guide de voyage
    #          un score global à la fin
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='gvj',
                 brief="Progrès Guide de Voyage pour un Joueur",
                 help="Donne le progrès dans le guide de voyage pour un perso chez un joueur\n\n"\
                      "Exemple: go.gvj 192126111 all\n"\
                      "Exemple: go.gvj me SEE\n"\
                      "Exemple: go.gvj me thrawn JKL")
    @golog.with_operation_context("member.gvj")
    async def gvj(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            if type(allyCode)==list:
                await ctx.send("ERR: cette commande ne prend qu'un seul joueur en paramètre")
                await ctx.message.add_reaction(emojis.redcross)
                return

            if len(characters) == 0:
                characters = ["all"]
                
            err_code, ret_cmd = await go.print_gvj( characters, allyCode, 1)
            if err_code == 0:
                for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                    await ctx.send("`"+txt+"`")

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_cmd)
                await ctx.message.add_reaction(emojis.redcross)

        except discord.errors.NotFound as e:
            # original message deleted, no need to try answering or reacting
            pass
        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:gvj", "Command exception: go.gvj", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: raf
    # Parameters: code allié (string), une liste de persos séparées par des espaces ou "all"
    # Purpose: Reste à Farm dans le guide de voyage pour un perso
    # Display: Une ligne par requis du guide de voyage
    #          un score global à la fin
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='raf',
                 brief="Reste-A-Farm pour un joueur",
                 help="Donne le reste-à-farm (éclats de personnage, et kyrotech) dans le guide de voyage pour un perso chez un joueur\n\n"\
                      "Exemple: go.raf 192126111 all\n"\
                      "Exemple: go.raf me SEE\n"\
                      "Exemple: go.raf me thrawn JKL")
    @golog.with_operation_context("member.raf")
    async def raf(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            if type(allyCode)==list:
                await ctx.send("ERR: cette commande ne prend qu'un seul joueur en paramètre")
                await ctx.message.add_reaction(emojis.redcross)
                return

            if len(characters) == 0:
                characters = ["all"]
                
            err_code, ret_cmd = await go.print_gvj( characters, allyCode, 2)
            if err_code == 0:
                for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                    await ctx.send("`"+txt+"`")

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_cmd)
                await ctx.message.add_reaction(emojis.redcross)

        except discord.errors.NotFound as e:
            # original message deleted, no need to try answering or reacting
            pass
        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:raf", "Command exception: go.raf", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: gvg
    # Parameters: code allié (string),
    #               une liste de persos séparées par des espaces ou "all"
    # Purpose: Progrès dans le guide de voyage pour un perso
    # Display: Une ligne par perso - joueur, avec son score
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='gvg',
                 brief="Progrès Guide de Voyage pour la Guilde",
                 help="Donne le progrès dans le guide de voyage pour un perso dans la guilde\n\n"\
                      "Exemple: go.gvg 192126111 all\n"\
                      "Exemple: go.gvg me SEE\n"\
                      "Exemple: go.gvg me thrawn JKL\n"\
                      "La commande n'affiche que les 40 premiers.")
    @golog.with_operation_context("member.gvg")
    async def gvg(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, True)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            if type(allyCode)==list:
                await ctx.send("ERR: cette commande ne prend qu'un seul joueur en paramètre")
                await ctx.message.add_reaction(emojis.redcross)
                return

            if len(characters) == 0:
                characters = ["all"]

            err_code, ret_cmd = await go.print_gvg( characters, allyCode)
            if err_code == 0:
                for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                    await ctx.send("`"+txt+"`")

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_cmd)
                await ctx.message.add_reaction(emojis.redcross)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:gvg", "Command exception: go.gvg", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: gvs
    # Parameters: code allié (string), perso ou ship
    # Purpose: Progrès dans le guide de voyage pour un perso dans le shard
    # Display: Une ligne par joueur, avec son score
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='gvs',
                 brief="Progrès Guide de Voyage pour un Shard",
                 help="Donne le progrès dans le guide de voyage pour un perso dans le shard\n\n"\
                      "Exemple: go.gvs me Profundity\n"\
                      "Exemple: go.gvg 123456789 Jabba")
    @golog.with_operation_context("member.gvs")
    async def gvs(self, ctx, allyCode, *characters):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode = await manage_me(ctx, allyCode, False)

        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
        else:
            if len(characters) != 1:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help gvs")
                await ctx.message.add_reaction(emojis.redcross)
                return

            err_code, ret_cmd = await go.print_gvs( characters, allyCode)
            if err_code == 0:
                for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                    await ctx.send("`"+txt+"`")

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)
            else:
                await ctx.send(ret_cmd)
                await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: spj
    # Parameters: code allié (string) ou "me" / nom approximatif d'un perso
    # Purpose: stats vitesse et pouvoir d'un perso
    # Display: la vitess et le pouvoir
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='spj',
                 brief="Stats de Perso d'un Joueur",
                 help="Stats de Perso d'un Joueur\n\n"\
                      "Potentiellement trié par étoiles, gear ou une stat (ex: vitesse)\n"\
                      "Exemple: go.spj 123456789 JKR\n"\
                      "Exemple: go.spj me JKR -étoiles\n"\
                      "Exemple: go.spj me -v \"Dark Maul\" Bastila\n"\
                      "Exemple: go.spj me -p all")
    @golog.with_operation_context("member.spj")
    async def spj(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                list_options = []
                list_characters = []
                for item in characters:
                    if item[0] == "-":
                        list_options.append(item)
                    else:
                        list_characters.append(item)
                
                if len(list_characters)  == 0:
                    list_characters=['all']

                if len(list_options) <= 1:
                    ret_cmd = await go.print_character_stats( list_characters,
                        list_options, allyCode, False, None, None)
                else:
                    ret_cmd = 'ERR: merci de préciser au maximum une option de tri'
                    
                if ret_cmd[0:3] == 'ERR':
                    await ctx.send(ret_cmd)
                    await ctx.message.add_reaction(emojis.redcross)
                else:
                    #texte classique
                    for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                        await ctx.send("```"+txt+"```")

                #Icône de confirmation de fin de commande dans le message d'origine
                await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:spj", "Command exception: go.spj", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)
    
    ##############################################################
    # Command: spg
    # Parameters: code allié (string) ou "me" / nom approximatif d'un perso
    # Purpose: stats vitesse et pouvoir d'un perso sur toute la guilde
    # Display: la vitess et le pouvoir
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='spg',
                 brief="Stats de Perso d'une Guilde",
                 help="Stats de Perso d'une Guilde\n\n"\
                         "Potentiellement trié par étoiles, gear ou une stat (ex: vitesse)\n"\
                      "Exemple: go.spg 123456789 JKR\n"\
                      "Exemple: go.spg me JKR -étoiles\n"\
                      "Exemple: go.spg me -v \"Dark Maul\"")
    @golog.with_operation_context("member.spg")
    async def spg(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, True)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                list_options = []
                list_characters = []
                for item in characters:
                    if item[0] == "-":
                        list_options.append(item)
                    else:
                        list_characters.append(item)
                
                if len(list_characters) > 0:
                    if len(list_options) <= 1:
                        ret_cmd = await go.print_character_stats( list_characters,
                            list_options, allyCode, True, None, None)
                    else:
                        ret_cmd = 'ERR: merci de préciser au maximum une option de tri'
                else:
                    ret_cmd = 'ERR: merci de préciser perso'
                    
                if ret_cmd[0:3] == 'ERR':
                    await ctx.send(ret_cmd)
                    await ctx.message.add_reaction(emojis.redcross)
                else:
                    #texte classique
                    for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                        await ctx.send("```"+txt+"```")

                    #Icône de confirmation de fin de commande dans le message d'origine
                    await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:spg", "Command exception: go.spg", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: gdp
    # Parameters: code allié (string) ou "me"
    # Purpose: graph de distribution des PG des membres de la guilde
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='gdp',
                 brief="Graphique des PG d'une guilde",
                 help="Graphique des PG d'une guilde\n\n"\
                      "Exemple: go.gdp me\n"\
                      "Exemple: go.gdp 123456789\n"\
                      "Exemple: go.gdp -TW")
    @golog.with_operation_context("member.gdp")
    async def gdp(self, ctx, allyCode):
        await bot_commands.gdp(ctx, allyCode)


    ##############################################################
    # Command: farmeqpt
    # Parameters: code allié (string) ou "me"
    #             liste de persos
    # Purpose: liste des équipements à farmer
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='farmeqpt',
                 brief="Liste des équipements pour up des persos",
                 help="Liste des équipements pour up des persos G13\n\n"\
                      "Exemple: go.farmeqpt me bensolo\n"\
                      "Exemple: go.farmeqpt me bensolo:R5\n"\
                      "Exemple: go.farmeqpt me guide:BKM\n"\
                      "Exemple: go.farmeqpt me tag:gungan")
    @golog.with_operation_context("member.farmeqpt")
    async def farmeqpt(self, ctx, allyCode, *list_alias):
        await bot_commands.farmeqpt(ctx, allyCode, list_alias)

    ##############################################################
    # Command: ggac
    # Parameters: code allié (string) ou "me"
    # Purpose: graph de distribution des rangs de GAC des membres de la guilde
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='ggac',
                 brief="Graphique des rangs de GAC d'une guilde",
                 help="Graphique des rangs de GAC d'une guilde\n\n"\
                      "Exemple: go.ggac me\n"\
                      "Exemple: go.ggac 123456789\n"\
                      "Exemple: go.ggac -TW")
    @golog.with_operation_context("member.ggac")
    async def ggac(self, ctx, allyCode):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode = await manage_me(ctx, allyCode, True)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        # Display the chart
        e, err_txt, image = await go.get_gac_distribution(allyCode)
        if e != 0:
            await ctx.send(err_txt)
            await ctx.message.add_reaction(emojis.redcross)
        else:
            with BytesIO() as image_binary:
                image.save(image_binary, 'PNG')
                image_binary.seek(0)
                await ctx.send(content = "",
                       file=File(fp=image_binary, filename='image.png'))

            await ctx.message.add_reaction(emojis.hourglass)

            # Now load all players from the guild
            await go.load_guild( allyCode, True, True)

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.remove_reaction(emojis.hourglass, bot.user)
            await ctx.message.add_reaction(emojis.check)

                
    ##############################################################
    # Command: ggv
    # Parameters: code allié (string) ou "me"
    #             nom du perso
    # Purpose: graph de progrès de GV du perso
    # Display: graph
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='ggv',
                 brief="Graphique de GV d'un perso",
                 help="Graphique de GV d'un perso\n\n"\
                      "Exemple: go.ggv me SEE\n"\
                      "Exemple: go.ggv me/chaton75 SEE\n"\
                      "Exemple: go.ggv me FARM\n"\
                      "Exemple: go.ggv 123456789 JMK")
    @golog.with_operation_context("member.ggv")
    async def ggv(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            if len(characters) == 0:
                characters = ["all"]

            if type(allyCode)==str:
                allyCodes = [allyCode]
            else:
                allyCodes = allyCode

            for allyCode in allyCodes:
                #First run a GVJ to ensure at least one result
                err_code, ret_cmd = await go.print_gvj( characters, allyCode, 1)
                if err_code != 0:
                    await ctx.send(ret_cmd)
                    await ctx.message.add_reaction(emojis.redcross)
                    return
            
            #Seoncd, display the graph
            err_code, err_txt, image = await go.get_gv_graph( allyCodes, characters)
            if err_code != 0:
                await ctx.send(err_txt)
                await ctx.message.add_reaction(emojis.redcross)
                return

            #Display the output image
            with BytesIO() as image_binary:
                image.save(image_binary, 'PNG')
                image_binary.seek(0)
                await ctx.send(content = "",
                    file=File(fp=image_binary, filename='image.png'))

            await ctx.message.add_reaction(emojis.check)
            
        except discord.errors.NotFound as e:
            # original message deleted, no need to try answering or reacting
            pass
        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:ggv", "Command exception: go.ggv", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: graphj
    # IN: code allié (string) ou "me"
    # IN: nom du paramètre à afficher
    # Purpose: graph de progrès du paramètre chez le joueur
    # Display: graph
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='graphj',
                 brief="Graphique dans le temps chez un Joueur",
                 help="Graphique dans le temps chez un Joueur\n\n"\
                      "Exemple: go.graphj me modq #graph sur 12 mois\n" \
                      "Exemple: go.graphj me -Y modq #graph sur un an")
    @golog.with_operation_context("member.graphj")
    async def graphj(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            args = list(args)
            if len(args) >= 2:
                list_allyCodes = args[0]
                list_params = args[1:]

                is_year = False
                if "-Y" in list_params:
                    list_params.remove("-Y")
                    is_year = True
                elif "-y" in list_params:
                    list_params.remove("-y")
                    is_year = True
                if len(list_params)<1:
                    await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help graphj")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                parameter = list_params[0]
            else:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help graphj")
                await ctx.message.add_reaction(emojis.redcross)
                return

            list_allyCodes = list_allyCodes.split('/')
            allyCodes = []
            for allyCode in list_allyCodes:
                allyCode = await manage_me(ctx, allyCode, False)

                if allyCode[0:3] == 'ERR':
                    await ctx.send(allyCode)
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                allyCodes.append(allyCode)

            e, err_txt, image = await go.get_player_time_graph( allyCodes, False, parameter, is_year)
            if e != 0:
                await ctx.send(err_txt)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                with BytesIO() as image_binary:
                    image.save(image_binary, 'PNG')
                    image_binary.seek(0)
                    await ctx.send(content = "",
                           file=File(fp=image_binary, filename='image.png'))
                await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:graphj", "Command exception: go.graphj", repr(e), severity="warning")
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: graphg
    # IN: code allié (string) ou "me"
    # IN: nom du paramètre à afficher
    # Purpose: graph de progrès du paramètre chez la guilde du joueur
    # Display: graph
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='graphg',
                 brief="Graphique dans le temps dans une guilde",
                 help="Graphique dans le temps dans une guilde\n\n"\
                      "Exemple: go.graphg me modq #graph sur 12 mois\n" \
                      "Exemple: go.graphg me -Y modq #graph sur un an")
    @golog.with_operation_context("member.graphg")
    async def graphg(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            args = list(args)
            if len(args) >= 2:
                allyCode = args[0]
                list_params = args[1:]

                is_year = False
                if "-Y" in list_params:
                    list_params.remove("-Y")
                    is_year = True
                elif "-y" in list_params:
                    list_params.remove("-y")
                    is_year = True
                if len(list_params)<1:
                    await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help graphg")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                parameter = list_params[0]
            else:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help graphg")
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                e, err_txt, image = await go.get_player_time_graph( allyCode, True, parameter, is_year)
                if e != 0:
                    await ctx.send(err_txt)
                    await ctx.message.add_reaction(emojis.redcross)
                else:
                    with BytesIO() as image_binary:
                        image.save(image_binary, 'PNG')
                        image_binary.seek(0)
                        await ctx.send(content = "",
                               file=File(fp=image_binary, filename='image.png'))
                    await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:graphg", "Command exception: go.graphg", repr(e), severity="warning")
            await ctx.send("Erreur inconnue")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: statqj
    # Parameters: code allié (string) ou "me"
    # Purpose: affiche le statQ d'un joueur
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='statqj',
                 brief="Affiche le StatQ d'un Joueur",
                 help="Affiche le StatQ d'un Joueur\n\n"\
                      "Exemple: go.statqj me\n"
                      "         go.statqj 123456789 gg\n"
                      "         go.statqj 123456789 tag:jedi\n"
                      "         go.statqj 123456789 -statscore\n"
                      "         go.statqj 123456789 -unitscore")
    @golog.with_operation_context("member.statqj")
    async def statqj(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            options = list(args)
            all_characters=False
            sort_option = "name"
            for arg in args:
                if arg=='-all':
                    all_characters=True
                    options.remove(arg)
                elif arg=='-statscore' or arg=='-score':
                    sort_option = "statscore"
                    options.remove(arg)
                elif arg=='-charscore' or arg=='-unitscore':
                    sort_option = "unitscore"
                    options.remove(arg)
                elif arg=='-zerocount':
                    sort_option = "zerocount"
                    options.remove(arg)
                elif arg=='-nom' or arg=='-name' or arg=='-perso':
                    sort_option = "name"
                    options.remove(arg)
                elif arg.startswith('-'):
                    await ctx.send("ERR: option '"+arg+"' inconnue. Veuillez consulter l'aide avec go.help statqj")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

            if len(options) == 1:
                allyCode = options[0]
                list_characters = ["all"]
            elif len(options) >= 2 and all_characters==False:
                allyCode = options[0]
                list_characters = options[1:]
            else:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help statqj")
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                e, t, dict_player = await go.load_player( allyCode, 1, False)
                if e!=0:
                    await ctx.send(t)
                    await ctx.message.add_reaction(emojis.redcross)
                    return
                
                # Get char IDs from list of alias
                if not "all" in [x.lower() for x in list_characters]:
                    list_unit_id, d_id_name, err_alias_txt = await goutils.get_characters_from_alias(list_characters)
                else:
                    err_alias_txt = ""
                    list_unit_id = None

                # Get statq data
                ec, et, statq_val, list_statq = await statq.get_player_statq(allyCode)
                if ec!=0:
                    await ctx.send(et)
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                #get real unit names
                dict_units = data.get("unitsList_dict.json")
                dict_stat_names = {
                        "sd": "degSpe",
                        "cd": "degCrit",
                        "pd": "degPhys",
                        "protec": "protec",
                        "health": "santé",
                        "speed": "vitesse",
                        "tenacity": "ténacité",
                        "cc": "critChance",
                        "armor": "armure",
                        "potency": "pouvoir"}

                #Keep all characters if no character in the list
                # or keep only the characters in the list
                filtered_list = [x for x in list_statq if (list_unit_id==None or x[0] in list_unit_id)]
                list_with_char_names = [
                        [dict_units[x[0]]["name"]]
                        +[dict_stat_names[x[1]]]
                        +list(x[2:]) 
                        for x in filtered_list]
                if sort_option == "name":
                    list_statq_with_names = sorted(list_with_char_names)
                elif sort_option == "statscore":
                    #sort each line of the table, independently of the unit
                    list_statq_with_names = sorted(list_with_char_names, key=lambda x:(-x[4], x[0]))
                elif sort_option == "zerocount":
                    #find the total of zero stat by unit, then sort units by this count
                    d_unit_zerocount = {}
                    for u_stat in list_with_char_names:
                        u_name = u_stat[0]
                        if not u_name in d_unit_zerocount:
                            d_unit_zerocount[u_name] = 0
                        if u_stat[4] == 0:
                            d_unit_zerocount[u_name] += 1
                    list_statq_with_names = sorted(list_with_char_names, key=lambda x:(d_unit_zerocount[x[0]], x[0]))
                else: #unitscore
                    #find the total score by unit, then sort units by their total score
                    d_unit_score = {}
                    for u_stat in list_with_char_names:
                        u_name = u_stat[0]
                        if not u_name in d_unit_score:
                            d_unit_score[u_name] = 0
                        d_unit_score[u_name] += u_stat[4]
                    list_statq_with_names = sorted(list_with_char_names, key=lambda x:(-d_unit_score[x[0]], x[0]))

                output_table = [['Perso', "Stat", "Valeur (mod)", "Objectif (progrès)", "Score"]] + list_statq_with_names
                t = Texttable()
                t.add_rows(output_table)
                t.set_deco(Texttable.BORDER|Texttable.HEADER|Texttable.VLINES)

                playerName = dict_player["name"]
                if "guildName" in dict_player:
                    guildName = dict_player["guildName"]
                    if guildName == None:
                        guildName = "*pas de guilde*"
                else:
                    guildName = "*pas de guilde*"

                first_msg=True
                for txt in goutils.split_txt(t.draw(), MAX_MSG_SIZE):
                    if first_msg:
                        if err_alias_txt != "":
                            err_alias_txt = 'WAR: impossible de reconnaître ce(s) nom(s) >> '+err_alias_txt+"\n"
                        await ctx.send("statQ de "+playerName+" ("+guildName+")\n"+err_alias_txt)
                        first_msg=False

                    await ctx.send('```' + txt + '```')

                #Create image from table
                ec, et, image = portraits.get_image_from_texttable(t.draw())
                with BytesIO() as image_binary:
                    image.save(image_binary, 'PNG')
                    image_binary.seek(0)
                    await ctx.send(file=File(fp=image_binary, filename='image.png'))

                if list_unit_id==None:
                    await ctx.send("StatQ = "+str(round(statq_val, 2)))

                await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:statqj", "Command exception: go.statqj", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: statqg
    # Parameters: code allié (string) ou "me"
    # Purpose: affiche le statq de la guilde
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='statqg',
                 brief="Affiche le StatQ de la guilde",
                 help="Affiche le StatQ de la guilde\n\n"\
                      "Exemple: go.statqg me")
    @golog.with_operation_context("member.statqg")
    async def statqg(self, ctx, allyCode):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode = await manage_me(ctx, allyCode, True)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, t, dict_player = await go.load_player( allyCode, 1, False)
        if e!=0:
            await ctx.send(t)
            await ctx.message.add_reaction(emojis.redcross)
            return

        query = "SELECT name, statq FROM players WHERE guildName=(SELECT guildName from players WHERE allyCode="+allyCode+") ORDER BY statq DESC, name"
        golog.log("DBG", query)
        output = connect_mysql.text_query(query)

        output_txt=''
        for row in output:
            output_txt+=str(row)+'\n'
        golog.log('INFO', output_txt)
        for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
            await ctx.send('`' + txt + '`')

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: modqg
    # Parameters: code allié (string) ou "me"
    # Purpose: affiche le modq de la guilde
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='modqg',
                 brief="Affiche le modQ de la guilde",
                 help="Affiche le modQ de la guilde\n\n"\
                      "Exemple: go.modqg me")
    @golog.with_operation_context("member.modqg")
    async def modqg(self, ctx, allyCode):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode = await manage_me(ctx, allyCode, True)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        query = "SELECT name, modq FROM players WHERE guildName=(SELECT guildName from players WHERE allyCode="+allyCode+") ORDER BY modq DESC, name"
        golog.log("DBG", query)
        output = connect_mysql.text_query(query)

        output_txt=''
        for row in output:
            output_txt+=str(row)+'\n'
        golog.log('INFO', output_txt)
        for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
            await ctx.send('`' + txt + '`')

        await ctx.message.add_reaction(emojis.check)

    ##############################################################
    # Command: ppj
    # Parameters: code allié (string) ou "me" / nom approximatif des perso
    # Purpose: afficher une image des portraits choisis
    # Display: l'image produite
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='ppj',
                 brief="Portraits de Perso d'un Joueur",
                 help="Portraits de Perso d'un Joueur\n"\
                      "Exemple: go.ppj 123456789 JKR\n"\
                      "Exemple: go.ppj me -v \"Dark Maul\" Bastila\n")
    @golog.with_operation_context("member.ppj")
    async def ppj(self, ctx, allyCode, *characters):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            allyCode = await manage_me(ctx, allyCode, False)

            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
            else:
                if len(characters) > 0:
                    e, ret_cmd, images = await go.get_character_image( [[list(characters),
                                                        allyCode, '']], False, True, '', None)
                        
                    if e == 0:
                        for image in images:
                            with BytesIO() as image_binary:
                                image.save(image_binary, 'PNG')
                                image_binary.seek(0)
                                await ctx.send(content = ret_cmd,
                                       file=File(fp=image_binary, filename='image.png'))

                        #Icône de confirmation de fin de commande dans le message d'origine
                        await ctx.message.add_reaction(emojis.check)

                    else:
                        ret_cmd += 'ERR: merci de préciser un ou plusieurs persos'
                        await ctx.send(ret_cmd)
                        await ctx.message.add_reaction(emojis.redcross)

                else:
                    ret_cmd = 'ERR: merci de préciser un ou plusieurs persos'
                    await ctx.send(ret_cmd)
                    await ctx.message.add_reaction(emojis.redcross)                

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:ppj", "Command exception: go.ppj", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)
                
    ##############################################################
    # Command: rgt
    # Parameters: code allié (string) ou "me"
    #             liste des persos du joueur
    #             séparateur "VS"
    #             code allié adversaire
    #             un perso de l'adversaire
    # Purpose: afficher une image avec les 2 équipes et un "SUCCESS"
    # Display: l'image produite
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='rgt',
                 brief="Image d'un Résultat en Guerre de Territoire",
                 help="Image d'un Résultat en Guerre de Territoire\n"\
                      "Exemple: go.rgt me GAS echo cra fives rex VS DR\n")
    @golog.with_operation_context("member.rgt")
    async def rgt(self, ctx, *options):
        await ctx.message.add_reaction(emojis.thumb)

        #Ensure command is launched from a server, not a DM
        if ctx.guild == None:
            await ctx.send("ERR: commande non autorisée depuis un DM")
            await ctx.message.add_reaction(emojis.redcross)
            return

        #get bot config from DB
        ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
        if ec!=0:
            await ctx.send('ERR: '+et)
            await ctx.message.add_reaction(emojis.redcross)
            return

        guild_id = bot_infos["guild_id"]
        if guild_id == None:
            await ctx.send("ERR: vous devez avoir un warbot pour lancer cette commande")
            await ctx.message.add_reaction(emojis.redcross)
            return

        # Extract command options
        if not ("VS" in options):
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help rgt")
            await ctx.message.add_reaction(emojis.redcross)
            return

        pos_vs = options.index("VS")
        if pos_vs < 2:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help rgt")
            await ctx.message.add_reaction(emojis.redcross)
            return

        allyCode_attack = options[0]
        list_char_attack = options[1:pos_vs]

        allyCode_attack = await manage_me(ctx, allyCode_attack, False)
        if allyCode_attack[0:3] == 'ERR':
            await ctx.send(allyCode_attack)
            await ctx.message.add_reaction(emojis.redcross)
            return

        if len(options) != (pos_vs+2):
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help rgt")
            await ctx.message.add_reaction(emojis.redcross)
            return

        #only a character is given
        character_defense = options[pos_vs+1]

        # Computes images
        e, ret_cmd, images = await go.get_tw_battle_image( list_char_attack, allyCode_attack, 
                                             character_defense, guild_id)
                        
        if e == 0:      
            #regroup images into bigger ones containing several teams
            list_big_images = []
            cur_big_image = None
            cur_big_image_sizes = []
            for image in images:
                w, h = image.size
                if sum(cur_big_image_sizes) == 0 or (sum(cur_big_image_sizes) + h <= 1000):
                    cur_big_image = portraits.add_vertical(cur_big_image, image)
                    cur_big_image_sizes.append(h)
                    #print("add "+str(cur_big_image_sizes))
                else:
                    list_big_images.append([cur_big_image, cur_big_image_sizes])
                    cur_big_image = image
                    cur_big_image_sizes = [h]
                    #print("new "+str(h))

            list_big_images.append([cur_big_image, cur_big_image_sizes])

            first_image = True
            cur_list_msgIDs = []
            for [image, sizes] in list_big_images:
                with BytesIO() as image_binary:
                    image.save(image_binary, 'PNG')
                    image_binary.seek(0)
                    new_msg = await ctx.send(content = ret_cmd,
                           file=File(fp=image_binary, filename='image.png'))
                    for letter_idx in range(len(sizes)-first_image):
                        emojis.letter = emojis.letters[letter_idx]
                        await new_msg.add_reaction(emojis.letter)
                    cur_list_msgIDs.append([new_msg, sizes])
                first_image = False

            # Add the message list to the global message list, waiting for reaction
            list_tw_opponent_msgIDs.append([ctx.author, cur_list_msgIDs])

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(ret_cmd)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: gsp
    # Parameters: code allié (string) ou "me"
    #             un perso
    #             une statistique
    # Purpose: afficher un raph des stats de ce persos sur les G13 connus
    #          et la position du joueur dans ce graph
    # Display: l'image du graph
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='gsp',
                 brief="Graphique d'une Statistique d'un Perso",
                 help="Graphique d'une Statistique d'un Perso\n"\
                      "Exemple: go.gsp me GAS vitesse\n" \
                      "Exemple: go.gsp me GAS:R8 vitesse (pour filtrer sur les GAS R8)\n" \
                      "Exemple: go.gsp me GAS:R5+ vitesse (pour filtrer sur les GAS R5 et plus)\n" \
                      "Exemple: go.gsp me GAS:R7- vitesse (pour filtrer sur les GAS R7 et moins)")
    @golog.with_operation_context("member.gsp")
    async def gsp(self, ctx, *options):
        await ctx.message.add_reaction(emojis.thumb)

        if len(options) != 3:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help gsp")
            await ctx.message.add_reaction(emojis.redcross)
            return

        allyCode = options[0]
        alias = options[1]
        stat = options[2]
            
        allyCode= await manage_me(ctx, allyCode, False)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, err_txt, image = await go.get_stat_graph( allyCode, alias, stat)
        if e == 0:
            with BytesIO() as image_binary:
                image.save(image_binary, 'PNG')
                image_binary.seek(0)
                await ctx.send(content = err_txt,
                       file=File(fp=image_binary, filename='image.png'))
            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(err_txt)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: erj
    # Parameters: player idenfier
    # Purpose: summary of roster evolution for a player
    # Display: list
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='erj',
                 brief="Evolution du Roster d'un Joueur",
                 help="Evolution du roster d'un joueur sur 30 jours\n"\
                      "Exemple: go.erj me")
    @golog.with_operation_context("member.erj")
    async def erj(self, ctx, allyCode):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode= await manage_me(ctx, allyCode, False)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, ret_cmd = await go.print_erx( allyCode, 30, False)
        if e == 0:
            #texte classique
            for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                await ctx.send(txt)

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(ret_cmd)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: erg
    # Parameters: player idenfier
    # Purpose: summary of roster evolution for a guild
    # Display: list
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='erg',
                 brief="Evolution du Roster d'une Guilde",
                 help="Evolution du roster d'un joueur sur 30 jours\n"\
                      "Exemple: go.erg me")
    @golog.with_operation_context("member.erg")
    async def erg(self, ctx, allyCode):
        await ctx.message.add_reaction(emojis.thumb)

        allyCode= await manage_me(ctx, allyCode, False)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, ret_cmd = await go.print_erx( allyCode, 30, True)
        if e == 0:
            #texte classique
            for txt in goutils.split_txt(ret_cmd, MAX_MSG_SIZE):
                await ctx.send(txt)

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(ret_cmd)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: loj
    # Parameters: player idenfier
    # Purpose: list of omicrons of a player
    # Display: list
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='loj',
                 brief="Liste des Omicrons d'un Joueur",
                 help="Liste des Omicrons d'un Joueur\n"\
                      "Exemple: go.loj 123456789 \n"\
                      "Exemple: go.loj 123456789 Mara\n"\
                      "Exemple: go.loj 123456789 mode:GA")
    @golog.with_operation_context("member.loj")
    async def loj(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        options = list(args)
        all_omicrons=False
        for arg in args:
            if arg=='-all':
                all_omicrons=True
                options.remove(arg)

        if len(options) == 1:
            allyCode = options[0]
            list_characters = ["all"]
        elif len(options) >= 2:
            allyCode = options[0]
            list_characters = options[1:]
        else:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help loj")
            await ctx.message.add_reaction(emojis.redcross)
            return

        allyCode= await manage_me(ctx, allyCode, False)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, err_txt, txt_lines = await go.print_lox( allyCode, list_characters, all_omicrons=all_omicrons)
        if e == 0 and len(txt_lines) >0:
            if err_txt != "":
                await ctx.send(err_txt)
            output_txt=''
            for row in txt_lines:
                output_txt+=str(row)+'\n'
            for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                await ctx.send('`' + txt + '`')
            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        elif e == 0:
            await ctx.send("Aucun omicron trouvé pour "+allyCode)
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(err_txt)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: log
    # Parameters: player idenfier
    # Purpose: list of omicrons of a guild
    # Display: list
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='log',
                 brief="Liste des Omicrons d'une Guilde",
                 help="Liste des Omicrons d'une Guilde\n"\
                      "Exemple: go.log 123456789 \n"\
                      "Exemple: go.log 123456789 Mara\n"\
                      "Exemple: go.log 123456789 mode:TW")
    @golog.with_operation_context("member.log")
    async def log(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        if len(args) == 1:
            allyCode = args[0]
            list_characters = ["all"]
        elif len(args) >= 2:
            allyCode = args[0]
            list_characters = args[1:]
        else:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help log")
            await ctx.message.add_reaction(emojis.redcross)
            return

        allyCode= await manage_me(ctx, allyCode, True)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, err_txt, txt_lines = await go.print_lox( allyCode, list_characters, compute_guild=True)
        if e == 0 and len(txt_lines) >0:
            if err_txt != "":
                await ctx.send(err_txt)
            output_txt=''
            for row in txt_lines:
                output_txt+=str(row)+'\n'
            for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                await ctx.send('`' + txt + '`')
            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        elif txt_lines!= None and len(txt_lines)==0:
            await ctx.send("Aucun omicron détecté")
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(err_txt)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: dtcg
    # Parameters: player idenfier
    # Purpose: list of datacrons of a guild
    # Display: list
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='dtcg',
                 brief="Liste des Datacrons d'une Guilde",
                 help="Liste des Datacrons d'une Guilde\n"\
                      "Exemple: go.dtcg 123456789 \n"\
                      "Exemple: go.dtcg 123456789 Boushh")
    @golog.with_operation_context("member.dtcg")
    async def dtcg(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        args = list(args)

        output_channel = ctx.message.channel
        with_mentions = False
        for arg in args:
            if arg.startswith('<#') or arg.startswith('https://discord.com/channels/'):
                if not await officer_command(ctx):
                    await ctx.send("ERR: l'envoi des résultats dans un autre channel est réservé aux officiers")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                output_channel, err_msg = await get_channel_from_channelname(ctx, arg)
                with_mentions = True
                if output_channel == None:
                    await ctx.send('**ERR**: '+err_msg)
                    output_channel = ctx.message.channel
                    with_mentions = False
                args.remove(arg)

        if len(args) == 1:
            allyCode = args[0]
            filter_txt = None
        elif len(args) == 2:
            allyCode = args[0]
            filter_txt = args[1]
        else:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help dtcg")
            await ctx.message.add_reaction(emojis.redcross)
            return

        allyCode= await manage_me(ctx, allyCode, True)
        if allyCode[0:3] == 'ERR':
            await ctx.send(allyCode)
            await ctx.message.add_reaction(emojis.redcross)
            return

        e, err_txt, output_txt = await go.print_guild_dtc(allyCode, filter_txt, with_mentions)
        if e == 0 and len(output_txt) >0:
            for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                await output_channel.send(txt)

            #Icône de confirmation de fin de commande dans le message d'origine
            await ctx.message.add_reaction(emojis.check)
        elif len(output_txt)==0:
            await ctx.send("Aucun datacron détecté")
            await ctx.message.add_reaction(emojis.check)
        else:
            await ctx.send(err_txt)
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: ntg
    # Parameters: 
    #    IN: player from the guild
    #    IN: amount of teams per TW territory
    #    IN: [optional] list of players that do not participate in the TW
    # Purpose: give a recommendation of teams per player in defense
    # Display: one recommendation per group of 1M of PG
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='ntg',
                 brief="Nombre de Teams en GT",
                 help="Nombre de Teams en GT\n\n"\
                      "Exemple : go.ntg me 27\n"\
                      "Exemple : go.ntg 123456789 23 toto123 345123678")
    @golog.with_operation_context("member.ntg")
    async def ntg(self, ctx, *args):
        await ctx.message.add_reaction(emojis.thumb)

        if len(args) < 2:
            await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help ntg")
            await ctx.message.add_reaction(emojis.redcross)
            return
        else:
            ac_guild = await manage_me(ctx, args[0], True)
            if ac_guild[0:3] == 'ERR':
                await ctx.send(ac_guild)
                await ctx.message.add_reaction(emojis.redcross)
                return

            try:
                team_count = int(args[1])
            except Exception as e:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help ntg")
                await ctx.message.add_reaction(emojis.redcross)
                return

            list_ac_nonplayers = []
            for player in args[2:]:
                ac = await manage_me(ctx, player, False)
                if ac[0:3] == 'ERR':
                    await ctx.send(ac)
                    await ctx.message.add_reaction(emojis.redcross)
                    return
                list_ac_nonplayers.append(ac)

            query = "SELECT FLOOR((char_gp+ship_gp)/1000000) AS bucket, count(*) FROM players " \
                  + "WHERE guildName = (SELECT guildName FROM players WHERE allyCode="+ac_guild+") "
            if len(list_ac_nonplayers) > 0:
                query += "AND NOT allyCode IN "+str(tuple(list_ac_nonplayers)).replace(",)", ")")+" "
            query+= "GROUP BY bucket " \
                  + "ORDER BY bucket"

            golog.log("DBG", query)
            bucket_count = await connect_mysql.get_table_async(query)

            target_count = 10 * team_count
            actual_count = 0
            multiplier = 1.0
            total_players = sum([x[1] for x in bucket_count])
            total_pg = sum([(x[0]+0.5)*x[1] for x in bucket_count])
            golog.log("DBG", "total_players="+str(total_players))
            golog.log("DBG", "total_pg="+str(total_pg))
            while actual_count < target_count:
                pg_teams = ""
                actual_count = 0
                for b_c in bucket_count:
                    teams = int(round(b_c[0] * target_count / total_pg * multiplier, 0))
                    actual_count += teams * b_c[1]

                    if b_c[1] == 1:
                        pg_teams += str(b_c[1])+" joueur"
                    else:
                        pg_teams += str(b_c[1])+" joueurs"

                    pg_teams += " de "+str(b_c[0])+" à "+str(b_c[0]+1)+" M de PG : "

                    if teams == 1:
                        pg_teams += str(teams)+" team\n"
                    else:
                        pg_teams += str(teams)+" teams\n"

                multiplier += 0.01
                golog.log("DBG", "actual_count="+str(actual_count))

            pg_teams = "**Nombre de teams recommandé à poser en défense pour la GT**\n" + pg_teams
            await ctx.send(pg_teams)
            await ctx.message.add_reaction(emojis.check)


    ##############################################################
    # Command: cpg
    # Parameters: joueur, liste de persos
    # Purpose: compte les persos listés groupés par étoiles et gear
    # Display: un tableau
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='cpg', brief="Compte les persos d'une Guilde",
                      help="Compte les persos d'une Guilde\n" \
                              "Exemple : go.cpg me > les GL par défaut\n" \
                              "Exemple : go.cpg me SEE Maul GAS > une liste spécifique\n" \
                              "Exemple : go.cpg -TW SEE Maul GAS > compare avec la guilde adverse en TW")
    @golog.with_operation_context("member.cpg")
    async def cpg(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            #Check arguments
            args = list(args)

            if len(args) == 0:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.cpg cpg")
                await ctx.message.add_reaction(emojis.redcross)
                return


            if args[0].upper() == "-TW":
                #Ensure command is launched from a server, not a DM
                if ctx.guild == None:
                    await ctx.send("ERR: commande non autorisée depuis un DM avec l'option -TW")
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                #get bot config from DB
                ec, et, bot_infos = await get_mysql.get_warbot_info(ctx.guild.id, ctx.message.channel.id)
                if ec!=0:
                    await ctx.send('ERR: '+et)
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                guild_id = bot_infos["guild_id"]

                tw_mode = True
                ec, et, opp_allyCode = await connect_rpc.get_tw_opponent_leader(guild_id)
                if ec != 0:
                    await ctx.send(et)
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                allyCode = bot_infos["allyCode"]
            else:
                tw_mode = False
                allyCode = args[0]
                allyCode = await manage_me(ctx, allyCode, False)
                guild_id = None

            if "-TW" in [a.upper() for a in args[:1]]:
                await ctx.send("ERR: l'option -TW doit être utilisée en première position. Consulter go.help cpg pour plus d'infos.")
                await ctx.message.add_reaction(emojis.redcross)
                return

            if len(args) == 1:
                #default list
                unit_list = ['executor', 'profundity', 'leviathan', 'GLrey', 'SLKR', 'JML', 'SEE', 'JMK', 'LV', 'Jabba', 'glLeia']
            else:
                unit_list = args[1:]

                    
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            # get the DB information for home guild
            if tw_mode:
                ec, et, output_dict = await go.count_players_with_character(allyCode, unit_list, None, "homeGuild")
            else:
                ec, et, output_dict = await go.count_players_with_character(allyCode, unit_list, None, None)
            if ec != 0:
                await ctx.send(et)
                await ctx.message.add_reaction(emojis.redcross)
                return

            dict_units = data.get("unitsList_dict.json")
            if not tw_mode:
                output_table = [["Perso", "Gear", "Total"]]
                for unit_id in output_dict:
                    unit_name = dict_units[unit_id]['name']
                    unit_gear=''
                    unit_total=''
                    for gear in output_dict[unit_id]:
                        total = output_dict[unit_id][gear][0]

                        if dict_units[unit_id]['combatType'] == 2:
                            #ship, we keep only rarity
                            gear = gear[:2]

                        unit_gear += gear+"\n"
                        unit_total += str(total)+"\n"
                    output_table.append([unit_name, unit_gear.rstrip(), unit_total.rstrip()])

                t = Texttable()
                t.add_rows(output_table)

                for txt in goutils.split_txt(t.draw(), MAX_MSG_SIZE):
                    await ctx.send('`' + txt + '`')
            else:
                #display first the home stats
                output_table = [["Perso", "Gear", "Inscrits\n(posé en def)", "Adversaire\n(vu en def)"]]
                for unit_id in output_dict:
                    unit_name = dict_units[unit_id]['name']
                    unit_gear=''
                    unit_total=''
                    unit_def=''
                    for gear in output_dict[unit_id]:
                        total = output_dict[unit_id][gear][0]
                        def_count = output_dict[unit_id][gear][1]

                        if dict_units[unit_id]['combatType'] == 2:
                            gear = gear[:2]

                        unit_gear += gear+"\n"
                        unit_total += str(total)+" ("+str(def_count)+")\n"
                    output_table.append([unit_name, unit_gear.rstrip(), unit_total.rstrip(), '?'])

                t = Texttable()
                t.add_rows(output_table)

                list_msg = []
                for txt in goutils.split_txt(t.draw(), MAX_MSG_SIZE):
                    new_msg = await ctx.send('`' + txt + '`')
                    list_msg.append(new_msg)

                #Icône d'attente
                await ctx.message.add_reaction(emojis.hourglass)

                # Now load all players from the guild
                await go.load_guild(opp_allyCode, True, True)

                ec, et, opp_dict = await go.count_players_with_character(opp_allyCode, unit_list, guild_id, "awayGuild")
                for unit_id in opp_dict:
                    if not unit_id in output_dict:
                        output_dict[unit_id] = {}
                    for gear in opp_dict[unit_id]:
                        if not gear in output_dict[unit_id]:
                            output_dict[unit_id][gear] = ['', '']
                        opp_total = opp_dict[unit_id][gear][0]
                        opp_def = opp_dict[unit_id][gear][1]
                        output_dict[unit_id][gear].append(opp_total)
                        output_dict[unit_id][gear].append(opp_def)

                #Remove previous table
                for msg in list_msg:
                    await msg.delete()

                #display the home + away stats
                output_table = [["Perso", "Gear", "Inscrits\n(posé en def)", "Adversaire\n(vu en def)"]]
                for unit_id in output_dict:
                    unit_name = dict_units[unit_id]['name']
                    unit_gear=''
                    unit_total=''
                    unit_def=''
                    opp_total=''
                    for gear in output_dict[unit_id]:
                        # gear 
                        if dict_units[unit_id]['combatType'] == 1:
                            unit_gear += gear+"\n"
                        else:
                            unit_gear += gear[:2]+"\n"
 
                        #Home count
                        total = output_dict[unit_id][gear][0]
                        def_count = output_dict[unit_id][gear][1]
                        if total != '' and total > 0:
                            unit_total += str(total)+" ("+str(def_count)+")\n"
                        else:
                            unit_total += "\n"

                        # Opponent count
                        if len(output_dict[unit_id][gear])==3:
                            total = output_dict[unit_id][gear][2]
                            def_count = 0
                        elif len(output_dict[unit_id][gear])==4:
                            total = output_dict[unit_id][gear][2]
                            def_count = output_dict[unit_id][gear][3]
                        else:
                            total = 0

                        if total > 0:
                            opp_total += str(total)+" ("+str(def_count)+")\n"
                        else:
                            opp_total += "\n"

                    output_table.append([unit_name, unit_gear.rstrip(), unit_total.rstrip(), opp_total.rstrip()])

                t = Texttable()
                t.add_rows(output_table)

                for txt in goutils.split_txt(t.draw(), MAX_MSG_SIZE):
                    await ctx.send('`' + txt + '`')

                await ctx.message.remove_reaction(emojis.hourglass, bot.user)

            await ctx.message.add_reaction(emojis.check)
        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:cpg", "Command exception: go.cpg", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)

    ##############################################################
    # Command: shard
    # Parameters: player, sub-commands
    # Purpose: manage members of player's shard
    # Display: depending of the sub-command
    ##############################################################
    @commands.check(member_command)
    @commands.command(name='shard', brief="Gère les shards du joueur",
                 help="Gère les shards du joueur\n"\
                      "Exemple : go.shard me char 123456789 > ajoute le joueur 123456789 à la liste des joueurs  de l'arène de persos\n"\
                      "Exemple : go.shard me ship 123456789 > ajoute le joueur 123456789 à la liste des joueurs  de l'arène de vaisseaux\n"\
                      "Exemple : go.shard me ship -123456789 > retire le joueur 123456789 de la liste des joueurs  de l'arène de vaisseaux\n"\
                      "Exemple : go.shard me char > affiche la liste des joueurs connus de l'arène de persos")
    @golog.with_operation_context("member.shard")
    async def shard(self, ctx, *args):
        try:
            await ctx.message.add_reaction(emojis.thumb)

            if len(args) != 3 and len(args) != 2:
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help shard")
                await ctx.message.add_reaction(emojis.redcross)
                return

            allyCode = args[0]
            allyCode = await manage_me(ctx, allyCode, False)
                    
            if allyCode[0:3] == 'ERR':
                await ctx.send(allyCode)
                await ctx.message.add_reaction(emojis.redcross)
                return

            shard_type = args[1]
            if shard_type != "char" and shard_type != "ship":
                await ctx.send("ERR: commande mal formulée. Veuillez consulter l'aide avec go.help shard")
                await ctx.message.add_reaction(emojis.redcross)
                return

            # get the DB information
            player_shard, n, gn = await shard_mysql.get_shard_from_player(allyCode, shard_type)

            if len(args) == 2:
                #list the content of the shard
                output = await shard_mysql.get_shard_list(player_shard, shard_type, True)
                output_txt = ""
                for row in output:
                    output_txt+=str(row)+'\n'
                for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                    await ctx.send('`' + txt + '`')
            else:
                # add or remove player from shard
                shardmate_ac = args[2]
                remove_player = False
                force_merge = False

                if shardmate_ac[0] == "-":
                    remove_player = True
                    shardmate_ac = shardmate_ac[1:]
                elif shardmate_ac[0] == "+":
                    force_merge = True
                    shardmate_ac = shardmate_ac[1:]

                shardmate_ac = await manage_me(ctx, shardmate_ac, False)

                if shardmate_ac[0:3] == 'ERR':
                    await ctx.send(shardmate_ac)
                    await ctx.message.add_reaction(emojis.redcross)
                    return

                if remove_player:
                    await ctx.send("Suppression du shard pas encore implémentée, demander à l'admin")
                    await ctx.message.add_reaction(emojis.redcross)
                    return
                else:
                    #First ensure that the player exists in DB
                    e, t, player_now = await go.load_player(shardmate_ac, -1, False)
                    if e!=0:
                        await ctx.send(t)
                        await ctx.message.add_reaction(emojis.redcross)
                        return

                    ec, et, ret = await shard_mysql.add_player_to_shard(shardmate_ac, player_shard, shard_type, force_merge)
                    if ec == 1:
                        await ctx.send("Voulez-vous vraiment fusionner ces 2 shards "+shard_type+ " ?")
                        target_list = await shard_mysql.get_shard_list(ret[0], shard_type, True)
                        for row in target_list:
                            output_txt+=str(row)+'\n'
                        player_list = await shard_mysql.get_shard_list(ret[1], shard_type, True)
                        output_txt += "et\n"
                        for row in player_list:
                            output_txt+=str(row)+'\n'
                        output_txt += ">> pour cela lancez la commande go.shard "+allyCode+" "+shard_type+ " +"+shardmate_ac

                        for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
                            await ctx.send('`' + txt + '`')
                    else:
                        output_txt = et
                        await ctx.send(et)

            await ctx.message.add_reaction(emojis.check)

        except Exception as e:
            golog.log("ERR", traceback.format_exc())
            if not bot_test_mode:
                await monitoring_alerts.notify("command:shard", "Command exception: go.shard", repr(e), severity="warning")
            await ctx.message.add_reaction(emojis.redcross)


##############################################################
# Daily scheduled guild events
##############################################################
## Scheduled guild events

async def run_scheduled_platoons(guild_id, output_channel):
    ec, et, bot_infos = await get_mysql.get_warbot_info_from_guild(guild_id)
    if ec != 0:
        await output_channel.send("ERR: " + et)
        return
    ec, ret_txt = await check_and_deploy_platoons(
        guild_id, bot_infos["tbChanRead_id"], bot_infos["echostation_id"],
        None, None, True, filter_zones=[],
        connected_allyCode=bot_infos["allyCode"]
    )
    if ec in (2, 3, 4):
        return
    if ec != 0:
        await output_channel.send("ERR: " + ret_txt)
        return
    for txt in goutils.split_txt(ret_txt, MAX_MSG_SIZE):
        await output_channel.send(txt)


async def run_scheduled_deployments(guild_id, output_channel, tag_officers=True):
    ec, et, bot_infos = await get_mysql.get_warbot_info_from_guild(guild_id)
    if ec != 0:
        await output_channel.send("ERR: " + et)
        return
    err_code, ret_txt, ret_data = await connect_rpc.tag_tb_undeployed_players(
        guild_id, 0, ignored_allyCodes=[], allyCode=bot_infos["allyCode"]
    )
    if err_code != 0:
        if err_code in (2, 3):
            return
        await output_channel.send(ret_txt)
        return
    lines = ret_data["lines_player"]
    if not lines:
        return
    end_time = ret_data["round_endTime"]
    dict_players_by_IG = (await get_mysql.load_config_players(guild_id=guild_id))[0]
    expire_time_txt = datetime.datetime.fromtimestamp(
        int(end_time / 1000), guild_timezone
    ).strftime("le %A %d %B à %H:%M (" + config.GUILD_TIMEZONE + ")")
    output_txt = (
        "Joueurs n'ayant pas tout déployé en BT - fin du round "
        + expire_time_txt + " : \n"
    )
    if lines:
        for player_name, player_status in sorted(lines, key=lambda x: x[0].lower()):
            if player_name in dict_players_by_IG:
                player_data = dict_players_by_IG[player_name]
                if not tag_officers and player_data[2]:
                    player_name_txt = "**" + player_name + "**"
                else:
                    player_name_txt = player_data[1]
            else:
                player_name_txt = "**" + player_name + "**"
            output_txt += player_name_txt + ": " + player_status + "\n"
        output_txt += "\n__Total__ : " + ret_data["total"]
    else:
        output_txt += "Aucun"
    for txt in goutils.split_txt(output_txt, MAX_MSG_SIZE):
        await output_channel.send(txt)


class ScheduledGuildEventsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.daily_schedule_loop.start()

    def cog_unload(self):
        self.daily_schedule_loop.cancel()

    @commands.check(officer_command)
    @commands.command(
        name="schedule",
        brief="Gère les actions quotidiennes programmées",
        help=(
            "go.schedule add platoons 08:00 #salon\n"
            "go.schedule add deployments 15:30 #salon [-off]\n"
            "go.schedule list\n"
            "go.schedule delete <id>"
        )
    )
    @golog.with_operation_context("officer.schedule")
    async def schedule(self, ctx, action=None, *args):
        if ctx.guild is None:
            await ctx.send("ERR: commande non autorisée depuis un DM")
            return
        ec, et, bot_infos = await get_mysql.get_warbot_info(
            ctx.guild.id, ctx.message.channel.id
        )
        if ec != 0:
            await ctx.send("ERR: " + et)
            return
        guild_id = bot_infos["guild_id"]
        action = (action or "list").lower()

        if action == "add":
            if len(args) < 2:
                await ctx.send("Syntaxe: go.schedule add <platoons|deployments> HH:MM [#salon]")
                return
            event_type, daytime = args[0].lower(), args[1]
            tag_officers = "-off" not in args[3:] if len(args) > 3 else True
            if event_type not in ("platoons", "deployments"):
                await ctx.send("ERR: type attendu: platoons ou deployments")
                return
            if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", daytime):
                await ctx.send("ERR: heure invalide. Format attendu: HH:MM")
                return

            output_channel = ctx.message.channel
            if len(args) >= 3:
                channel_arg = args[2]
                if channel_arg.startswith("<#") or channel_arg.startswith("https://discord.com/channels/"):
                    output_channel, err_msg = await get_channel_from_channelname(ctx, channel_arg)
                    if output_channel is None:
                        await ctx.send("ERR: " + err_msg)
                        return
                else:
                    try:
                        channel_id = int(channel_arg)
                        output_channel = self.bot.get_channel(channel_id)
                        if output_channel is None:
                            output_channel = await self.bot.fetch_channel(channel_id)
                    except (ValueError, discorderrors.NotFound, discorderrors.Forbidden):
                        await ctx.send("ERR: salon Discord introuvable ou inaccessible")
                        return
            if not hasattr(output_channel, "guild") or output_channel.guild.id != ctx.guild.id:
                await ctx.send("ERR: le salon doit appartenir à ce serveur Discord")
                return

            await connect_mysql.simple_execute_async(
                "INSERT INTO guild_scheduled_events "
                "(event_type, daytime, guild_id, channel_id, tag_officers) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE channel_id=VALUES(channel_id), "
                "tag_officers=VALUES(tag_officers)",
                (event_type, daytime, guild_id, int(output_channel.id), tag_officers)
            )
            await ctx.send(
                "Programmation enregistrée: **" + event_type + "** à **"
                + daytime + "** chaque jour dans " + output_channel.mention + "."
            )
            return

        if action == "list":
            rows = await connect_mysql.get_table_async(
                "SELECT id, event_type, DATE_FORMAT(daytime, '%H:%i'), channel_id, last_run_date, tag_officers "
                "FROM guild_scheduled_events WHERE guild_id=%s ORDER BY daytime, event_type",
                (guild_id,)
            )
            if not rows:
                await ctx.send("Aucune programmation enregistrée pour cette guilde.")
                return
            output = ["**Programmations quotidiennes**"]
            for row_id, event_type, daytime, channel_id, last_run_date, tag_officers in rows:
                channel = self.bot.get_channel(int(channel_id))
                channel_txt = channel.mention if channel else "<#" + str(channel_id) + ">"
                output.append(
                    f"#{row_id} — {event_type} à {daytime} — {channel_txt}"
                    + (f" (dernier lancement: {last_run_date})" if last_run_date else "")
                    + (" — tag officiers: désactivé" if event_type == "deployments" and not tag_officers else "")
                )
            await ctx.send("\n".join(output))
            return

        if action == "delete":
            if len(args) != 1 or not args[0].isdigit():
                await ctx.send("Syntaxe: go.schedule delete <id>")
                return
            await connect_mysql.simple_execute_async(
                "DELETE FROM guild_scheduled_events WHERE id=%s AND guild_id=%s",
                (int(args[0]), guild_id)
            )
            await ctx.send("Programmation supprimée si elle appartenait à cette guilde.")
            return
        await ctx.send("Actions disponibles: add, list, delete. Voir go.help schedule.")

    @tasks.loop(seconds=60)
    async def daily_schedule_loop(self):
        if bot_test_mode:
            return
        now = datetime.datetime.now(guild_timezone)
        daytime, run_date = now.strftime("%H:%M"), now.strftime("%Y-%m-%d")
        rows = await connect_mysql.get_table_async(
            "SELECT id, event_type, guild_id, channel_id, tag_officers FROM guild_scheduled_events "
            "WHERE DATE_FORMAT(daytime, '%H:%i')=%s "
            "AND (last_run_date IS NULL OR last_run_date < %s)",
            (daytime, run_date)
        )
        if not rows:
            return
        for schedule_id, event_type, guild_id, channel_id, tag_officers in rows:
            claimed_rows = await connect_mysql.simple_execute_async(
                "UPDATE guild_scheduled_events SET last_run_date=%s, last_run_at=NOW() "
                "WHERE id=%s AND (last_run_date IS NULL OR last_run_date < %s)",
                (run_date, schedule_id, run_date)
            )
            if claimed_rows != 1:
                continue
            channel = self.bot.get_channel(int(channel_id))
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(int(channel_id))
                except (discorderrors.NotFound, discorderrors.Forbidden):
                    golog.log("ERR", f"Scheduled event {schedule_id}: channel {channel_id} unavailable")
                    continue
            try:
                with golog.operation_context(f"scheduled_{event_type}"):
                    golog.log("INFO", f"Running scheduled event id={schedule_id} type={event_type} guild={guild_id}", identifier=guild_id)
                    if event_type == "platoons":
                        await run_scheduled_platoons(guild_id, channel)
                    elif event_type == "deployments":
                        await run_scheduled_deployments(guild_id, channel, tag_officers=bool(tag_officers))
                    else:
                        golog.log("ERR", f"Unknown scheduled event type: {event_type}")
            except Exception:
                golog.log("ERR", f"Scheduled event {schedule_id} failed: {traceback.format_exc()}")

    @daily_schedule_loop.before_loop
    async def before_daily_schedule_loop(self):
        await self.bot.wait_until_ready()


##############################################################
# MAIN EXECUTION
##############################################################
## Startup and shutdown

async def main():
    global bot_test_mode
    global bot_background_tasks
    global bot_on_message
    global bot_admin_only_mode
    global bot

    admin_ownership_mode = False
    ownership_heartbeat_task = None
    service_heartbeat_task = None
    alert_recovery_task = None

    #Init bot
    golog.log("INFO", "Starting...")
    # Use command-line parameters
    if len(sys.argv) > 1:
        golog.log("INFO", "TEST MODE - options="+str(sys.argv[1:]))
        bot_test_mode = True
        if "test-admin" in sys.argv[1:]:
            admin_ownership_mode = True
            bot_admin_only_mode = True
            golog.log("INFO", "TEST MODE - exclusive admin command ownership enabled")
            golog.log("INFO", "TEST MODE - non-admin commands and messages will be ignored")
        if "noloop" in sys.argv[1:]:
            golog.log("INFO", "Disable loops")
            bot_background_tasks = False
        if "nomsg" in sys.argv[1:]:
            golog.log("INFO", "Disable on_message")
            bot_on_message = False
        if "lock" in sys.argv[1:]:
            golog.log("INFO", "lock bot commands for users")
            lock_bot()

    # Start monitoring before database and Discord initialization so startup hangs are visible.
    service_monitor.update(started_at=time.time(), heartbeat=time.time(), pid=os.getpid(), discord_connected=False)
    service_heartbeat_task = asyncio.create_task(service_monitor.heartbeat_loop())
    alert_recovery_task = asyncio.create_task(monitoring_alerts.recovery_loop())

    #Clean tmp files
    list_cache_files = os.listdir("CACHE")
    for cache_file in list_cache_files:
        if cache_file.endswith(".tmp"):
            os.remove("CACHE/"+cache_file)

    # Initialize MySQL async connection pool
    golog.log("INFO", "Initializing MySQL async pool...")
    await connect_mysql.init_async_pool()
    performance_monitor.start_monitoring()

    # Ensure the shared lease table exists in both production and test mode.
    await bot_command_ownership.initialize()

    #Initialize HTTP session
    golog.log("INFO", "Initializing HTTP connection...")
    bot.http_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10)
    )

    #Ajout des commandes groupées par catégorie
    golog.log("INFO", "Create Cogs...")
    await bot.add_cog(AdminCog(bot))
    await bot.add_cog(ServerCog(bot))
    await bot.add_cog(OfficerCog(bot))
    await bot.add_cog(MemberCog(bot))
    await bot.add_cog(ModsCog(bot))
    await bot.add_cog(TbCog(bot))
    await bot.add_cog(TwCog(bot))
    await bot.add_cog(BronziumCog(bot))
    await bot.add_cog(AuthCog(bot))
    if bot_background_tasks and not bot_test_mode:
        await bot.add_cog(ScheduledGuildEventsCog(bot))

    if bot_background_tasks:
        golog.log("INFO", "Start loops...")
        await bot.add_cog(Loop60secsCog(bot))
        await bot.add_cog(Loop60minutes(bot))
    else:
        golog.log("WAR", "Don't start loops...")

    #General settings
    locale.setlocale(locale.LC_ALL, 'fr_FR.UTF-8')

    try:
        if admin_ownership_mode:
            admin_ids = config.GO_ADMIN_IDS.split()
            await bot_command_ownership.acquire(admin_ids)
            ownership_heartbeat_task = asyncio.create_task(
                bot_command_ownership.heartbeat_loop()
            )

        #Lancement du bot
        golog.log("INFO", "Run bot...")
        await bot.start(TOKEN, reconnect=True)

    finally:
        if alert_recovery_task is not None:
            alert_recovery_task.cancel()
            try:
                await alert_recovery_task
            except asyncio.CancelledError:
                pass

        if service_heartbeat_task is not None:
            service_heartbeat_task.cancel()
            try:
                await service_heartbeat_task
            except asyncio.CancelledError:
                pass

        if ownership_heartbeat_task is not None:
            ownership_heartbeat_task.cancel()
            try:
                await ownership_heartbeat_task
            except asyncio.CancelledError:
                pass

        if admin_ownership_mode:
            await bot_command_ownership.release()

        golog.log("INFO", "Closing HTTP session...")
        if bot.http_session is not None:
            await bot.http_session.close()

        golog.log("INFO", "Closing MySQL async pool...")
        await connect_mysql.close_async_pool()

if __name__ == "__main__":
    asyncio.run(main())


