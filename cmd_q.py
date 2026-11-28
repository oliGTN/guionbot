# -*- coding: utf-8 -*-
# Source --> https://realpython.com/how-to-make-a-discord-bot-python/
# CERTIFICATE_VERIFY_FAILED --> https://github.com/Rapptz/discord.py/issues/4159

######################
# Queue and lock commands
######################

import asyncio
import config
from discord.ext import commands
from discord import app_commands, Interaction
import golog
import time
import performance_monitor
import emojis

from discord_interactions import (
    command_ack,
    command_error,
    command_ok,
    send_message,
)

bot_test_mode = False
bot_background_tasks = True
bot_on_message = True
bot_locked = False
command_queue = []

MAX_QUEUE_SIZE = 5
async def add_command_to_queue(ctx_interaction):
    global command_queue

    #Initial waiting message
    resp_msg = await command_ack(ctx_interaction)

    # Check if not is locked
    if type(ctx_interaction) == commands.Context:
        user_id = ctx_interaction.author.id
    else: # Interaction
        user_id = ctx_interaction.user.id
    is_owner = (str(user_id) in config.GO_ADMIN_IDS.split(' '))

    if bot_locked and not is_owner:
        golog.log("WAR", "bot is locked")
        await command_error(ctx_interaction, resp_msg, err_txt=emojis.prohibited+" Impossible de lancer la commande car le bot est verrouillé pour maintenance. Veuillez ré-essayer dans quelques minutes.")
        return 1, resp_msg

    # Add command to queue
    command_queue.append(ctx_interaction)
    performance_monitor.set_gauge('command_queue_size', len(command_queue))
    queue_started = time.perf_counter()

    #Loop to wait that the queue is ready
    pos_cmd = command_queue.index(ctx_interaction)
    while(pos_cmd >= MAX_QUEUE_SIZE):
        await command_ok(ctx_interaction, resp_msg, content="Tu es en position "+str(pos_cmd-MAX_QUEUE_SIZE+1)+" de la file d'attente (nouvel essai dans 5 secondes)...", intermediate=True)
        await asyncio.sleep(5)
        pos_cmd = command_queue.index(ctx_interaction)

    performance_monitor.record_duration('command_queue_wait', time.perf_counter() - queue_started)
    performance_monitor.set_gauge('command_queue_size', len(command_queue))
    return 0, resp_msg

def remove_command_from_queue(ctx_interaction):
    global command_queue
    while ctx_interaction in command_queue:
        command_queue.remove(ctx_interaction)
    performance_monitor.set_gauge('command_queue_size', len(command_queue))

def display_command_queue():
    output_txt = ""
    for ctx_interaction in command_queue:
        if type(ctx_interaction) == commands.Context:
            user_id = ctx_interaction.author.id
            channel_id = ctx_interaction.channel.id
            date = ctx_interaction.message.created_at
            cmd = ctx_interaction.message.content
        else: # Interaction
            user_id = ctx_interaction.user.id
            channel_id = ctx_interaction.channel_id
            date = ctx_interaction.created_at
            cmd = ctx_interaction.command.qualified_name

        output_txt += "user_id=<@"+str(user_id)+"> dans <#"+str(channel_id)+">, date="+str(date)+", cmd="+str(cmd)+"\n"

    return len(command_queue), output_txt

def lock_bot():
    global bot_locked
    bot_locked = True

def unlock_bot():
    global bot_locked
    bot_locked = False

def islocked_bot():
    return bot_locked


