import aiohttp
##########################################################
# This code takes as input the HTML from <div class="mods-list">
# extracted from mod optimizer (chrome, dev tab) in a file
# input 1: txt file with html content (one line)
# input 2: PLAYERS/bot_xxx.json ou PLAYERS/<playerId>.json
# input 3: authentication token (1234abcd5678efef or user@gmail.com)
##########################################################
import string
import sys
import re
import inspect
import json
from html.parser import HTMLParser
import copy #deepcopy
import requests
import time
import asyncio
import performance_monitor
from google.protobuf.json_format import MessageToDict
from asyncio import sleep as asyncio_sleep

import go
import goutils
import golog
import connect_mysql
import connect_rpc
import connect_crinolo
import data as godata
import emojis
from discord_interactions import (
    confirmationPrompt,
    start_cancelable_progress,
    update_cancelable_progress,
    stop_cancelable_progress,
)

#############
# MAIN
#############
dict_slot_by_shape = {"square": 2,
                      "arrow": 3,
                      "diamond": 4,
                      "triangle": 5,
                      "circle": 6,
                      "cross":7}
dict_shape_by_slot = {2: "square",
                      3: "arrow",
                      4: "diamond",
                      5: "triangle",
                      6: "circle",
                      7: "cross"}
dict_stat_by_set = {'1': "health",
                    '2': "offense",
                    '3': "defense",
                    '4': "speed",
                    '5': "critchance",
                    '6': "critdamage",
                    '7': "potency",
                    '8': "tenacity"}
dict_upgrade_level_cost = {1: {3: 6900, 6: 18400, 9: 37900, 12: 86200, 15: 248300},
                           3: {         6: 11500, 9: 31000, 12: 79300, 15: 241400},
                           6: {                   9: 19500, 12: 67800, 15: 229900},
                           9: {                             12: 48300, 15: 210400},
                          12: {                                        15: 162100}}

def transform_mod_list_to_dict(dict_player):
    #Get game mod data
    mod_list = godata.get("modList_dict.json")

    for unit_id in dict_player["rosterUnit"]:
        if not "equippedStatMod" in dict_player["rosterUnit"][unit_id]:
            #no mod for this unit
            continue

        unit_mods = dict_player["rosterUnit"][unit_id]["equippedStatMod"]
        dict_player["rosterUnit"][unit_id]["equippedStatMod"] = {}
        for mod in unit_mods:
            mod_id = mod["id"]
            mod_defId = mod["definitionId"]
            mod_slot = mod_list[mod_defId]["slot"]
            dict_player["rosterUnit"][unit_id]["equippedStatMod"][mod_slot] = mod_id

####################################
# IN: dict_player (from go.load_player)
# IN (optional): initialdata (from connect_rpc.get_player_initialdata)
# OUT: dict_player_mods = {mod_id: {"id":
#                                   "definitionId":
#                                   "unit_id": #None if mod is not allocated
#                                   "slot":
#                                   "rarity":
#                                   ... and other mod attributes
def get_dict_player_mods(dict_player, initialdata=None):
    #Get game mod data
    mod_list = godata.get("modList_dict.json")

    dict_player_mods = {}

    for unit_id in dict_player["rosterUnit"]:
        if not "equippedStatMod" in dict_player["rosterUnit"][unit_id]:
            #no mod for this unit
            continue

        unit_mods = dict_player["rosterUnit"][unit_id]["equippedStatMod"]
        for mod in unit_mods:
            mod_id = mod["id"]
            mod_level = mod["level"]
            mod_defId = mod["definitionId"]
            mod_slot = mod_list[mod_defId]["slot"]
            mod_rarity = mod_list[mod_defId]["rarity"]
            dict_player_mods[mod_id] = mod
            dict_player_mods[mod_id]["unit_id"] = unit_id
            dict_player_mods[mod_id]["slot"] = mod_slot
            dict_player_mods[mod_id]["rarity"] = mod_rarity

    if initialdata!=None:
        # Add the unequipped mods to the dictionary
        if not "unequippedMod" in initialdata["inventory"]:
            initialdata["inventory"]["unequippedMod"]=[]
        for mod in initialdata["inventory"]["unequippedMod"]:
            mod_id = mod["id"]
            mod_defId = mod["definitionId"]
            mod_slot = mod_list[mod_defId]["slot"]
            mod_rarity = mod_list[mod_defId]["rarity"]
            dict_player_mods[mod_id] = mod
            dict_player_mods[mod_id]["unit_id"] = None
            dict_player_mods[mod_id]["slot"] = mod_slot
            dict_player_mods[mod_id]["rarity"] = mod_rarity

    return dict_player_mods

def _prepare_mod_allocation_data_from_protobuf(player_proto, initialdata_proto):
    """Build only the mutable mod-allocation structures needed by the legacy algorithm.

    The full player and inventory payloads stay protobuf messages. We normalize
    only roster identity/mod-slot data and the mod metadata used by allocation.
    """
    mod_list = godata.get("modList_dict.json")
    dict_player = {
        "allyCode": str(player_proto.allyCode),
        "name": player_proto.name,
        "rosterUnit": {},
    }
    dict_player_mods = {}

    for unit in player_proto.rosterUnit:
        unit_def_id = unit.definitionId.split(":")[0]
        equipped_mods = []
        for mod in unit.equippedStatMod:
            mod_def_id = mod.definitionId
            mod_data = mod_list[mod_def_id]
            mod_id = mod.id
            equipped_mods.append({
                "id": mod_id,
                "definitionId": mod_def_id,
            })
            dict_player_mods[mod_id] = {
                "id": mod_id,
                "definitionId": mod_def_id,
                "level": mod.level,
                "unit_id": unit_def_id,
                "slot": mod_data["slot"],
                "rarity": mod_data["rarity"],
                "secondary_count": len(mod.secondaryStat),
            }

        dict_player["rosterUnit"][unit_def_id] = {
            "id": unit.id,
            "currentLevel": unit.currentLevel,
            "currentTier": unit.currentTier,
            "equippedStatMod": equipped_mods,
        }

    inventory = initialdata_proto.inventory if initialdata_proto.HasField("inventory") else None
    if inventory is not None:
        for mod in inventory.unequippedMod:
            mod_def_id = mod.definitionId
            mod_data = mod_list[mod_def_id]
            dict_player_mods[mod.id] = {
                "id": mod.id,
                "definitionId": mod_def_id,
                "level": mod.level,
                "unit_id": None,
                "slot": mod_data["slot"],
                "rarity": mod_data["rarity"],
                "secondary_count": len(mod.secondaryStat),
            }

        player_credits = 0
        for item in inventory.currencyItem:
            if item.HasField("currency") and item.currency == 1:  # GRIND
                player_credits = int(item.quantity)
        initial_inventory = len(inventory.unequippedMod)
    else:
        player_credits = 0
        initial_inventory = 0

    # Era units are represented separately in PlayerProfileResponse, not on Unit.
    # Restore the legacy eraLevel marker so pose-inventaire continues to skip them.
    era_levels = {
        status.unitBaseId: status.eraLevel
        for status in player_proto.eraUnitStatus
        if status.HasField("unitBaseId") and status.HasField("eraLevel")
    }
    for unit_def_id, unit_data in dict_player["rosterUnit"].items():
        if unit_def_id in era_levels:
            unit_data["eraLevel"] = era_levels[unit_def_id]

    transform_mod_list_to_dict(dict_player)
    return dict_player, dict_player_mods, player_credits, initial_inventory


# STEP3
# Prepare list of modification commands
# Manage the global list of mods to ensure not be blocked
#  by max size inventory
# One command per unit, listing all the mods to add and all the mods to remove
# IN: mod_allocations = ['unit_id': 'MAGMATROOPER', 
#                        'mods': [{'id': 'hjsfkjfsdksf34', "slot": 5}, ...] ]
##########################
def _mod_transfer_sccs(execution_plan):
    """Return SCCs in the planned unit-to-unit mod-transfer graph.

    The graph explains where mods must move between units. Strongly connected
    components identify transfer cycles: in a future implementation these may
    need temporary inventory parking to break the cycle safely. Keep this
    analysis even while RPC execution is sequential, so the plan remains
    observable and cycle-handling work can be resumed without rebuilding it.
    """
    graph = {}
    for node in execution_plan:
        target = node["unit_def_id"]
        graph.setdefault(target, set())
        for source in node.get("source_mods", {}):
            graph.setdefault(source, set()).add(target)

    index = 0
    stack = []
    on_stack = set()
    indices = {}
    lowlinks = {}
    components = []

    def strongconnect(vertex):
        nonlocal index
        indices[vertex] = index
        lowlinks[vertex] = index
        index += 1
        stack.append(vertex)
        on_stack.add(vertex)
        for neighbour in graph.get(vertex, ()):
            if neighbour not in indices:
                strongconnect(neighbour)
                lowlinks[vertex] = min(lowlinks[vertex], lowlinks[neighbour])
            elif neighbour in on_stack:
                lowlinks[vertex] = min(lowlinks[vertex], indices[neighbour])
        if lowlinks[vertex] == indices[vertex]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == vertex:
                    break
            components.append(component)

    for vertex in graph:
        if vertex not in indices:
            strongconnect(vertex)
    cycles = [
        component for component in components
        if len(component) > 1 or
        (component and component[0] in graph.get(component[0], set()))
    ]
    return graph, cycles


def _analyse_mod_execution_waves(
        execution_plan, max_concurrency=2, initial_inventory=0,
        inventory_limit=500):
    """Analyse candidate parallel waves without executing any RPC.

    Requests are ordered when they touch the same source/target unit or mod.
    Candidate waves also account for temporary inventory peaks and the
    inventory_limit. This is planning/diagnostic data only: graph independence
    does not prove that SWGOH accepts concurrent updateMods requests.
    """
    predecessors = [set() for _ in execution_plan]
    touched_units = []
    touched_mods = []
    for node in execution_plan:
        touched_units.append(
            set([node["unit_def_id"]]) | set(node.get("source_units", []))
        )
        touched_mods.append(
            set(node["mods_to_add"]) | set(node["mods_to_remove"])
        )

    for later in range(len(execution_plan)):
        for earlier in range(later):
            if (touched_units[earlier] & touched_units[later] or
                    touched_mods[earlier] & touched_mods[later]):
                predecessors[later].add(earlier)

    remaining = set(range(len(execution_plan)))
    completed = set()
    waves = []
    current_inventory = initial_inventory
    while remaining:
        ready = sorted(
            idx for idx in remaining
            if predecessors[idx].issubset(completed)
        )
        if not ready:
            raise RuntimeError("Unexpected cycle in ordered mod execution dependencies")
        wave = []
        wave_units = set()
        wave_mods = set()
        wave_inventory_extra = 0
        wave_inventory_delta = 0
        for idx in ready:
            if len(wave) >= max_concurrency:
                break
            if touched_units[idx] & wave_units or touched_mods[idx] & wave_mods:
                continue
            node = execution_plan[idx]
            inventory_before = node.get("inventory_before", 0)
            inventory_peak = node.get("inventory_peak", inventory_before)
            inventory_after = node.get("inventory_after", inventory_before)
            extra = max(0, inventory_peak - inventory_before)
            if current_inventory + wave_inventory_extra + extra > inventory_limit:
                continue
            wave.append(idx)
            wave_units.update(touched_units[idx])
            wave_mods.update(touched_mods[idx])
            wave_inventory_extra += extra
            wave_inventory_delta += inventory_after - inventory_before

        if not wave:
            wave = [ready[0]]
            node = execution_plan[ready[0]]
            wave_inventory_delta = (
                node.get("inventory_after", 0) -
                node.get("inventory_before", 0)
            )
        waves.append(wave)
        current_inventory += wave_inventory_delta
        completed.update(wave)
        remaining.difference_update(wave)
    return waves


async def apply_mod_allocations(mod_allocations, allyCode, is_simu, 
                                interaction=None, 
                                dict_player=None,
                                initialdata=None,
                                initial_message=None,
                                progress=None,
                                update_acknowledgement=True,
                                measure_config_application=False):

    golog.log("INFO", "START allyCode="+allyCode)

    if interaction is None:
        print("Récupération des infos du joueur...")

    # Fetch typed protobuf payloads for this command. Explicitly supplied legacy
    # dictionaries remain supported for existing internal callers.
    preparation_start = time.perf_counter()
    if dict_player is None:
        stage_start = time.perf_counter()
        e, t, dict_player = await connect_rpc.get_extplayer_data(
            allyCode, category="MOD_MANAGEMENT", output_format="protobuf"
        )
        golog.log(
            "INFO",
            "stage=mods_prepare_extplayer seconds=%.3f success=%s format=protobuf"
            % (time.perf_counter() - stage_start, e == 0)
        )
        if e != 0:
            return 1, "ERR: " + t, {}

    if initialdata is None:
        stage_start = time.perf_counter()
        ec, et, initialdata = await connect_rpc.get_player_initialdata(
            allyCode, category="MOD_MANAGEMENT", output_format="protobuf"
        )
        golog.log(
            "INFO",
            "stage=mods_prepare_initialdata seconds=%.3f success=%s format=protobuf"
            % (time.perf_counter() - stage_start, ec == 0)
        )
        if ec != 0:
            return ec, et, {}

    player_is_proto = isinstance(dict_player, connect_rpc.Rpc.PlayerProfileResponse)
    initialdata_is_proto = isinstance(initialdata, connect_rpc.Rpc.InitialDataResponse)

    # Every real application first runs the exact same allocation algorithm against
    # fresh mutable dictionaries built from the unchanged protobuf snapshots. This
    # catches inventory-capacity and credit failures before the first game mutation.
    if not is_simu and player_is_proto and initialdata_is_proto:
        preflight_started = time.perf_counter()
        preflight_code, preflight_txt, preflight_data = await apply_mod_allocations(
            copy.deepcopy(mod_allocations), allyCode, True,
            interaction=interaction,
            dict_player=dict_player,
            initialdata=initialdata,
            measure_config_application=False,
        )
        preflight_seconds = time.perf_counter() - preflight_started
        performance_monitor.record_duration(
            "mods.applique-conf.preflight", preflight_seconds,
            error=preflight_code != 0,
        )
        if preflight_code != 0:
            detail = preflight_data.get("cost", preflight_txt) if isinstance(preflight_data, dict) else preflight_txt
            golog.log(
                "WAR",
                "MOD_PREFLIGHT_FAILED allyCode=%s code=%s details=%s"
                % (allyCode, preflight_code, detail)
            )
            # Do not publish from this inner preflight. The command handler owns
            # the interaction response and will display the returned error once.
            # Editing here as well caused a duplicate: "Simulation échouée" followed
            # by the handler's "Pré-vérification échouée" message.
            return 1, "Simulation échouée : " + str(detail), preflight_data or {}

        golog.log(
            "INFO",
            "MOD_PREFLIGHT_OK allyCode=%s seconds=%.3f"
            % (allyCode, preflight_seconds)
        )
        # The preflight is a simulation: keep its completion on the original
        # slash-command response. The persistent channel message is reserved
        # for the real application that follows.
        if interaction is not None:
            try:
                await interaction.edit_original_response(
                    content=(
                        "✅ Simulation terminée : pré-vérification réussie "
                        + "(%.1f s). Application réelle en cours dans le message ci-dessous."
                        % preflight_seconds
                    )
                )
            except Exception as e:
                golog.log(
                    "WAR",
                    "Unable to publish mod preflight result interaction=%s: %s"
                    % (getattr(interaction, "id", None), repr(e))
                )

    if player_is_proto and initialdata_is_proto:
        stage_start = time.perf_counter()
        dict_player, dict_player_mods, player_credits, initial_inventory = (
            _prepare_mod_allocation_data_from_protobuf(dict_player, initialdata)
        )
        golog.log(
            "INFO",
            "stage=mods_prepare_protobuf_normalize seconds=%.3f units=%d mods=%d"
            % (
                time.perf_counter() - stage_start,
                len(dict_player["rosterUnit"]),
                len(dict_player_mods),
            )
        )
    else:
        # Compatibility path for callers that explicitly supply legacy dicts.
        player_credits = 0
        for currencyItem in initialdata["inventory"]["currencyItem"]:
            if "currency" in currencyItem and currencyItem["currency"] == "GRIND":
                player_credits = int(currencyItem["quantity"])

        stage_start = time.perf_counter()
        dict_player = goutils.roster_from_list_to_dict(dict_player)
        golog.log(
            "INFO",
            "stage=mods_prepare_roster_index seconds=%.3f units=%d"
            % (time.perf_counter() - stage_start, len(dict_player["rosterUnit"]))
        )

        stage_start = time.perf_counter()
        dict_player_mods = get_dict_player_mods(dict_player, initialdata)
        transform_mod_list_to_dict(dict_player)
        initial_inventory = len(initialdata["inventory"]["unequippedMod"])
        golog.log(
            "INFO",
            "stage=mods_prepare_legacy_dict seconds=%.3f mods=%d"
            % (time.perf_counter() - stage_start, len(dict_player_mods))
        )

    golog.log(
        "INFO",
        "stage=mods_prepare_complete seconds=%.3f"
        % (time.perf_counter() - preparation_start)
    )
    application_started = time.perf_counter()

    # Get the free space in mod inventory
    mod_inventory_spares = 500 - initial_inventory

    max_inventory = initial_inventory
    golog.log("INFO", "Initial inventory: "+str(initial_inventory))
    unit_count = 0
    mod_add_count = 0
    unequip_cost = 0
    unequip_cost_by_rarity = {1: 550,
                              2: 1050,
                              3: 1900,
                              4: 3000,
                              5: 4750,
                              6: 8000}
    missing_mods = {} #key=Unit_defId / value=list of missing mods
    forbidden_mods = {} #key=Unit_defId / value=list of gold mods to gear<12 chars

    prev_display_time = 0
    original_unit_count = len(mod_allocations)
    cancel_event = None
    cancel_view = None
    cancel_message = None
    if interaction is not None and (not is_simu or progress is not None):
        if progress is None:
            acknowledgement = (
                "✅ Récupération de la liste des mods : OK. "
                "Suivi des déplacements dans le message ci-dessous."
            )
            # For slash commands, keep the simulation result in the original
            # interaction response. Put the application acknowledgement in the
            # new channel message, then immediately turn that message into the
            # live progress display.
            cancel_event, cancel_view, cancel_message = await start_cancelable_progress(
                interaction,
                acknowledgement,
                initial_message=initial_message,
                acknowledgement=acknowledgement,
                update_interaction_response=False)
            await update_cancelable_progress(
                cancel_message,
                emojis.hourglass + " Préparation des déplacements...",
                cancel_view)
        else:
            cancel_event, cancel_view, cancel_message = progress
            await update_cancelable_progress(
                cancel_message,
                emojis.hourglass + " Préparation des déplacements...",
                cancel_view)

    # Stage 1: build a complete, deterministic execution plan before issuing any
    # game mutation. Planning keeps the legacy greedy ordering and resource
    # accounting; execution remains sequential in this stage.
    execution_plan = []
    rpc_session = aiohttp.ClientSession(trace_configs=[connect_rpc._rpc_trace_config]) if not is_simu else None
    try:
        while(len(mod_allocations)>0):
            if cancel_event is not None and cancel_event.is_set():
                await stop_cancelable_progress(
                    cancel_view, cancel_message,
                    final_content="⚠️ Opération annulée par l'utilisateur",
                    delete_message=False
                )
                return 2, "Opération interrompue par l'utilisateur", {
                    "cost": str(mod_add_count) + " mods déplacés, sur " + str(unit_count) + " persos",
                    "missing": missing_mods,
                    "forbidden": forbidden_mods,
                }
            #find best allocation (the one with most mods currently not allocated)
            min_delta_inventory = 7 # worst case is 6 added to the inventory
            best_a = None
            count_no_move = 0
            for a in mod_allocations:
                target_char_defId = a["unit_id"]
                target_char_id = dict_player["rosterUnit"][target_char_defId]["id"]
                target_char_gear = dict_player["rosterUnit"][target_char_defId]["currentTier"]
    
                a_delta_inventory = 0
                a_no_move = 0
                for allocated_mod in a["mods"]:
                    allocated_mod_id = allocated_mod["id"]
                    mod_slot = allocated_mod["slot"]
    
                    if not allocated_mod_id in dict_player_mods:
                        # This means that the conf is using a mod that the player does not have anymore
                        # Add it to the list of warnings, and ignore it in the allocation
                        if not target_char_defId in missing_mods:
                            missing_mods[target_char_defId] = []
                        missing_mods[target_char_defId] = list(set(missing_mods[target_char_defId]+[allocated_mod_id]))
                        continue
    
                    allocated_mod_rarity = dict_player_mods[allocated_mod_id]["rarity"]
    
                    if allocated_mod_rarity>5 and target_char_gear<12:
                        # not possible to allocate a gold mod on a char with gear<12
                        # Add it to the list of warnings, and ignore it in the allocation
                        if not target_char_defId in forbidden_mods:
                            forbidden_mods[target_char_defId] = []
                        forbidden_mods[target_char_defId] = list(set(forbidden_mods[target_char_defId]+[allocated_mod_id]))
                        continue
    
                    if dict_player_mods[allocated_mod_id]["unit_id"] == target_char_defId:
                        # The mod is already on the character
                        a_no_move += 1
                        continue
                    elif dict_player_mods[allocated_mod_id]["unit_id"] == None:
                        # The mod comes from the inventory, this is good
                        a_delta_inventory -= 1
    
                    if "equippedStatMod" in dict_player["rosterUnit"][target_char_defId] \
                       and mod_slot in dict_player["rosterUnit"][target_char_defId]["equippedStatMod"]:
                        
                        # there is a mod that is replaced. This mod goes back to the inventory,
                        # this is not good
                        a_delta_inventory += 1
    
                if a_no_move == len(a["mods"]):
                    count_no_move += 1
                elif a_delta_inventory < min_delta_inventory:
                    min_delta_inventory = a_delta_inventory
                    best_a = a
    
            if best_a ==None:
                a = mod_allocations[0]
            else:
                a = best_a
            golog.log("DBG", "len(mod_allocations): "+str(len(mod_allocations)))
            golog.log("DBG", "best_a: "+str(best_a))
    
            #do the job with the allocation a
            new_unit_count = unit_count
            new_mod_add_count = mod_add_count
            new_unequip_cost = unequip_cost
    
            # An allocation is something like
            # "on the unit PRINCESSLEIA, we need to use mods ID1, ID2, ID3"
            target_char_defId = a["unit_id"]
            target_char_id = dict_player["rosterUnit"][target_char_defId]["id"]
            target_char_level = dict_player["rosterUnit"][target_char_defId]["currentLevel"]
            target_char_gear = dict_player["rosterUnit"][target_char_defId]["currentTier"]
    
            # Keep the existing five-second update threshold, but display the unit
            # currently being processed rather than the previous completed one.
            if (time.time() - prev_display_time) > 5:
                new_msg_content = (
                    emojis.hourglass + " Perso "
                    + str(original_unit_count - len(mod_allocations) + 1) + "/"
                    + str(original_unit_count) + ": " + target_char_defId
                )
                # The Annuler button is the only control shown with progress.
                try:
                    if cancel_message is not None:
                        cancel_message = await update_cancelable_progress(cancel_message, new_msg_content, cancel_view)
                    elif interaction is not None:
                        await interaction.edit_original_response(content=new_msg_content)
                    else:
                        print(new_msg_content)
                except Exception as e:
                    golog.log(
                        "WAR",
                        "Unable to update discord msg: "
                        + type(e).__name__ + ": " + repr(e)
                        + " | content=" + new_msg_content
                    )
                prev_display_time = time.time()
    
            if target_char_level < 50:
                cost_txt = str(mod_add_count)+" mods déplacés, sur "+str(unit_count)+" persos ("+str(int(unequip_cost/100000)/10)+"M crédits)"
                if cancel_view is not None or cancel_message is not None:
                    await stop_cancelable_progress(cancel_view, cancel_message)
                return 1, target_char_defId+" n'est pas au niveau 50 > pas possible de lui mettre des mods", {"cost": cost_txt, "missing": missing_mods, "forbidden": forbidden_mods}
    
            inventory_before_node = sum(1 for mod in dict_player_mods.values() if mod["unit_id"] is None)
            mods_to_add = [] # list of mod IDs to be added to this unit
            mods_to_remove = [] # list of mod IDs to be removed from this unit
            source_units = set()
            source_mods = {}
            for allocated_mod in a["mods"]:
                allocated_mod_id = allocated_mod["id"]
                mod_slot = allocated_mod["slot"]
    
                ####################
                # add the new mode to mods_to_add, then add the existing to mods_to_remove
    
                # First check if the target unit does not already have it
                # No need to move a mod if already in place
    
                # Look for the unit that has this mod
                # If the mod is not equipped, unit=None
    
                if allocated_mod_id in dict_player_mods:
                    current_mod_unit = dict_player_mods[allocated_mod_id]["unit_id"]
                else:
                    # This means that the conf is using a mod that the player does not have anymore
                    # Already added to the list of warnings, still need to ignore it in the allocation
                    continue
    
                allocated_mod_rarity = dict_player_mods[allocated_mod_id]["rarity"]
                if allocated_mod_rarity>5 and target_char_gear<12:
                    # not possible to allocate a gold mod on a char with gear<12
                    # Already added to the list of warnings, still need to ignore it in the allocation
                    continue
    
                #print(target_char_defId)
                #print(allocated_mod_id)
                #print(current_mod_unit)
                if current_mod_unit != target_char_defId:
                    # The mod is not already equipped
    
                    # If the unit has no mod at all, create its mod dictionary (empty)
                    if not "equippedStatMod" in dict_player["rosterUnit"][target_char_defId]:
                        dict_player["rosterUnit"][target_char_defId]["equippedStatMod"] = {}
    
                    #Look for potential mod to be removed before adding the new one
                    if mod_slot in dict_player["rosterUnit"][target_char_defId]["equippedStatMod"]:
                        previous_mod_id = dict_player["rosterUnit"][target_char_defId]["equippedStatMod"][mod_slot]
                        previous_mod_rarity = dict_player_mods[previous_mod_id]["rarity"]
    
                        mods_to_remove.append(previous_mod_id)
                        dict_player_mods[previous_mod_id]["unit_id"] = None
                        del dict_player["rosterUnit"][target_char_defId]["equippedStatMod"][mod_slot]
                        dict_player_mods[previous_mod_id]["unit_id"] = None
    
                        # add the cost of removing the mod in place on the unit
                        #print("unequip from "+target_char_defId+": "+str(previous_mod_rarity))
                        new_unequip_cost += unequip_cost_by_rarity[previous_mod_rarity]
    
                    #the allocated (new) mod has to be equipped on the target character
                    # and removed from previous unit
                    mods_to_add.append(allocated_mod_id)
                    prev_unit = dict_player_mods[allocated_mod_id]["unit_id"]
                    if prev_unit is not None:
                        source_units.add(prev_unit)
                        source_mods.setdefault(prev_unit, []).append(allocated_mod_id)
                    if prev_unit != None:
                        # if the mod was equipped, remove it from the previous unit's dictionary
                        del dict_player["rosterUnit"][prev_unit]["equippedStatMod"][mod_slot]
    
                        # and add the cost of moving
                        #print("unequip from "+prev_unit+": "+str(allocated_mod_rarity))
                        new_unequip_cost += unequip_cost_by_rarity[allocated_mod_rarity]
    
                    dict_player_mods[allocated_mod_id]["unit_id"] = target_char_defId
                    dict_player["rosterUnit"][target_char_defId]["equippedStatMod"][mod_slot] = allocated_mod_id
    
            if len(mods_to_add) > 0:
                #write update request
                mods_txt = ""
                for id in mods_to_add:
                    mods_txt += " +"+id
                    new_mod_add_count += 1
                for id in mods_to_remove:
                    mods_txt += " -"+id
                golog.log("DBG", "updateMods "+allyCode+" "+target_char_id+mods_txt+" #"+target_char_defId)
                new_unit_count += 1
    
    
    
    
                # Track peak transient inventory in simulation and real application
                # modes, so an inventory-full RPC error reports the required slots.
                inventory_after_node = sum(1 for mod in dict_player_mods.values() if mod["unit_id"] is None)
                tmp_inventory = [id for id in dict_player_mods if dict_player_mods[id]["unit_id"]==None] + mods_to_add
                golog.log("INFO", "Transitory inventory ("+allyCode+") during "+target_char_defId+": "+str(len(tmp_inventory)))
                if len(tmp_inventory) > max_inventory:
                    max_inventory = len(tmp_inventory)
    
                # Snapshot the request independently from the mutable planning state.
                # Source units are captured before later allocations mutate that state.
                execution_plan.append({
                    "sequence": len(execution_plan),
                    "unit_def_id": target_char_defId,
                    "unit_id": target_char_id,
                    "mods_to_add": list(mods_to_add),
                    "mods_to_remove": list(mods_to_remove),
                    "source_units": sorted(source_units),
                    "source_mods": {unit: list(mod_ids) for unit, mod_ids in source_mods.items()},
                    "inventory_before": inventory_before_node,
                    "inventory_after": inventory_after_node,
                    "inventory_peak": len(tmp_inventory),
                    "inventory_after_planning": len(tmp_inventory),
                    "unequip_cost": new_unequip_cost - unequip_cost,
                })
            elif len(mods_to_remove) > 0:
                if not is_simu:
                    cost_txt = str(mod_add_count)+" mods déplacés, sur "+str(unit_count)+" persos ("+str(int(unequip_cost/100000)/10)+"M crédits)"
                    ret_data = {"cost": cost_txt, "missing": missing_mods, "forbidden": forbidden_mods}
                else:
                    ret_data = {"missing": missing_mods, "forbidden": forbidden_mods}
                ret_data["needed_inventory"] = max(0, max_inventory - initial_inventory)
                ret_data["inventory_shortfall"] = max(0, max_inventory - 500)
                if cancel_view is not None or cancel_message is not None:
                    await stop_cancelable_progress(cancel_view, cancel_message)
                return 1, "ERR: des mods à retirer pour "+target_char_defId+" "+str(mods_to_remove)+" mais aucun à ajouter", ret_data
    
            unit_count = new_unit_count
            mod_add_count = new_mod_add_count
            unequip_cost = new_unequip_cost
    
            #remove done allocation "a" from the list
            mod_allocations.remove(a)
    
            #breathe
            await asyncio_sleep(0)
    

        golog.log(
            "INFO",
            "MOD_APPLY_PLAN_COMPLETE allyCode=%s nodes=%s units=%s mods=%s"
            % (allyCode, len(execution_plan), unit_count, mod_add_count)
        )
    
        # Build the transfer graph and candidate conflict-free waves.
        # Why this graph exists:
        # - expose which units exchange mods and detect transfer cycles (SCCs);
        # - identify possible temporary parking operations for future cycle
        #   resolution;
        # - estimate candidate parallel waves while preserving mod/unit
        #   dependencies and the 500-mod inventory ceiling.
        #
        # IMPORTANT: these waves are currently diagnostic only. Parallel RPC
        # execution was tested on 2027-01-01 and failed against the SWGOH
        # service: two independent-looking updateMods calls were sent together;
        # one succeeded, while the other returned
        # OutOfDateDomainObjectException ("Domain object out of date"). This
        # indicates that unit/mod independence is not enough: concurrent calls
        # can conflict on shared player-domain version state. Do NOT re-enable
        # parallel RPC execution until the server's version/refresh semantics
        # have been understood and a controlled test demonstrates safety.
        transfer_graph, transfer_sccs = _mod_transfer_sccs(execution_plan)
        parking_proposals = []
        for component in transfer_sccs:
            members = set(component)
            by_source = {}
            for node in execution_plan:
                if node["unit_def_id"] not in members:
                    continue
                for source_unit, mod_ids in node.get("source_mods", {}).items():
                    if source_unit in members:
                        by_source.setdefault(source_unit, set()).update(mod_ids)
            for source_unit, mod_ids in sorted(by_source.items()):
                parking_proposals.append({
                    "unit_def_id": source_unit,
                    "unit_id": dict_player["rosterUnit"][source_unit]["id"],
                    "mods_to_remove": sorted(mod_ids),
                    "scc": sorted(members),
                })

        proposed_waves = _analyse_mod_execution_waves(
            execution_plan, max_concurrency=2,
            initial_inventory=initial_inventory, inventory_limit=500
        )
        golog.log(
            "INFO",
            "MOD_GRAPH allyCode=%s mode=%s units=%s edges=%s cycles=%s "
            "parking=%s waves=%s max_parallel=%s"
            % (
                allyCode,
                "simulation" if is_simu else "application",
                len(transfer_graph),
                sum(len(targets) for targets in transfer_graph.values()),
                len(transfer_sccs),
                len(parking_proposals),
                len(proposed_waves),
                max([len(wave) for wave in proposed_waves] or [0]),
            )
        )

        # Keep the graph/wave analysis for diagnostics, but execute RPCs
        # strictly sequentially. The 2027-01-01 parallelism test showed that
        # SWGOH can reject overlapping-in-time updateMods calls with
        # OutOfDateDomainObjectException, even when their unit/mod sets do not
        # overlap. See the warning above before attempting parallelism again.
        if not is_simu:
            completed_units = 0
            completed_mods = 0
            completed_unequip_cost = 0

            async def _run_mod_update(node):
                rpc_started = time.perf_counter()
                try:
                    ec, et = await connect_rpc.update_unit_mods(
                        node["unit_id"], node["mods_to_add"],
                        node["mods_to_remove"], allyCode, session=rpc_session
                    )
                except Exception as exc:
                    ec, et = 1, type(exc).__name__ + ": " + str(exc)
                rpc_seconds = time.perf_counter() - rpc_started
                golog.log(
                    "INFO",
                    "MOD_UPDATE_RETURN unit=%s sequence=%s code=%s seconds=%.3f"
                    % (node["unit_def_id"], node["sequence"], ec, rpc_seconds)
                )
                performance_monitor.record_duration(
                    "mods.update_unit_mods", rpc_seconds, error=ec != 0
                )
                return node, ec, et

            for wave_indices in ([idx] for idx in range(len(execution_plan))):
                if cancel_event is not None and cancel_event.is_set():
                    await stop_cancelable_progress(
                        cancel_view, cancel_message,
                        final_content="⚠️ Opération annulée par l'utilisateur",
                        delete_message=False
                    )
                    return 2, "Opération interrompue par l'utilisateur", {
                        "cost": str(completed_mods) + " mods déplacés, sur " + str(completed_units) + " persos (" + str(int(completed_unequip_cost / 100000) / 10) + "M crédits)",
                        "missing": missing_mods,
                        "forbidden": forbidden_mods,
                        "needed_inventory": max(0, max_inventory - initial_inventory),
                        "inventory_shortfall": max(0, max_inventory - 500),
                    }

                wave_nodes = [execution_plan[idx] for idx in wave_indices]
                results = [await _run_mod_update(node) for node in wave_nodes]

                wave_error = None
                for node, ec, et in results:
                    if ec == 0:
                        completed_units += 1
                        completed_mods += len(node["mods_to_add"])
                        completed_unequip_cost += node["unequip_cost"]
                    elif wave_error is None:
                        wave_error = (node, ec, et)

                if wave_error is not None:
                    node, ec, et = wave_error
                    cost_txt = (
                        str(completed_mods) + " mods déplacés, sur "
                        + str(completed_units) + " persos ("
                        + str(int(completed_unequip_cost / 100000) / 10) + "M crédits)"
                    )
                    if et == "STAT_MOD_ERROR_MOD_STORAGE_FULL_KEY":
                        err_txt = "inventaire plein"
                    else:
                        err_txt = str([
                            node["unit_def_id"], node["mods_to_add"], node["mods_to_remove"]
                        ]) + ": " + et
                    if cancel_view is not None:
                        await stop_cancelable_progress(cancel_view, cancel_message)
                    return ec, err_txt, {
                        "cost": cost_txt,
                        "missing": missing_mods,
                        "forbidden": forbidden_mods,
                        "needed_inventory": max(0, max_inventory - initial_inventory),
                        "inventory_shortfall": max(0, max_inventory - 500),
                    }

                if interaction is not None and (time.time() - prev_display_time) > 5:
                    last_node = wave_nodes[-1]
                    new_msg_content = (
                        emojis.hourglass + " Application "
                        + str(completed_units) + "/" + str(len(execution_plan))
                        + ": " + last_node["unit_def_id"]
                    )
                    try:
                        if cancel_message is not None:
                            cancel_message = await update_cancelable_progress(
                                cancel_message, new_msg_content, cancel_view
                            )
                        else:
                            await interaction.edit_original_response(content=new_msg_content)
                    except Exception as e:
                        golog.log("WAR", "Unable to update mod application progress: " + repr(e))
                    prev_display_time = time.time()
    
    finally:
        if rpc_session is not None:
            await rpc_session.close()

    golog.log(
        "INFO",
        "MOD_APPLY_LOOP_COMPLETE allyCode=%s nodes=%s units=%s mods=%s"
        % (allyCode, len(execution_plan), unit_count, mod_add_count)
    )

    # The command handler will publish the final result on this message.
    # Stop the cancel listener now; the handler will remove its button when it
    # edits the message with the final result.
    if cancel_view is not None:
        cancel_view.stop()

    ret_code = 0
    ret_txt = ""
    if is_simu:
        golog.log("INFO", "Max inventory: "+str(max_inventory))
        needed_inventory = max_inventory-initial_inventory

        cost_txt = str(mod_add_count)+" mods à déplacer, sur "+str(unit_count)+" persos. "
        cost_txt+= str(needed_inventory)+" places nécessaires dans l'inventaire ("+str(500-initial_inventory)+" disponibles) "
        cost_txt+= "et "+str(int(unequip_cost/100000)/10)+"M crédits ("+str(int(player_credits/100000)/10)+"M disponibles)."
        if max_inventory>500 or unequip_cost>player_credits:
            cost_txt += " ATTENTION : ça ne passe pas !"
            ret_code = 2
            ret_txt = "Simulation échouée"
    else:
        cost_txt = str(mod_add_count)+" mods déplacés, sur "+str(unit_count)+" persos ("+str(int(unequip_cost/100000)/10)+"M crédits)"
    
    if measure_config_application and interaction is not None:
        performance_monitor.record_mod_application(
            time.perf_counter() - application_started, unit_count, simulation=is_simu
        )

    return ret_code, ret_txt, {
        "cost": cost_txt,
        "missing": missing_mods,
        "forbidden": forbidden_mods,
        "needed_inventory": max(0, max_inventory - initial_inventory),
        "inventory_shortfall": max(0, max_inventory - 500),
        "inventory_full": max_inventory > 500,
    }

async def create_mod_config(conf_name, txt_allyCode, list_character_alias):
    # Get player data
    e, t, dict_player = await go.load_player(txt_allyCode, 1, False)
    if e != 0:
        return 1, "ERR: "+t

    return await create_mod_config_from_dict_player(conf_name, dict_player, list_character_alias)

async def create_mod_config_from_dict_player(conf_name, dict_player, list_character_alias):
    txt_allyCode = str(dict_player["allyCode"])

    dict_unitsList = godata.get("unitsList_dict.json")

    #Get game mod data
    mod_list = godata.get("modList_dict.json")

    #Manage request for all characters
    if 'all' in [x.lower() for x in list_character_alias]:
        list_unit_ids=list(dict_player["rosterUnit"].keys())
        list_unit_names = []
    else:
        #specific list of characters for one player
        list_unit_ids, dict_id_name, txt = await goutils.get_characters_from_alias(list_character_alias)
        if txt != '':
            return 1, 'ERR: impossible de reconnaître ce(s) nom(s) >> '+txt

        list_unit_names = [dict_unitsList[id]["name"] for id in list_unit_ids]

    # Check if the config already exists
    query = "SELECT id\n"
    query+= "FROM mod_config_list\n"
    query+= "WHERE name = '"+conf_name+"' AND allyCode = "+txt_allyCode
    golog.log("DBG", query)
    config_id = await connect_mysql.get_value_async(query)

    if config_id == None:
        # New config, create it
        query = "INSERT IGNORE INTO mod_config_list(name, allyCode) \n"
        query+= "VALUES('"+conf_name+"', "+txt_allyCode+")"
        golog.log("DBG", query)
        await connect_mysql.simple_execute_async(query)

        #Get its ID
        query = "SELECT id\n"
        query+= "FROM mod_config_list\n"
        query+= "WHERE name = '"+conf_name+"' AND allyCode = "+txt_allyCode
        golog.log("DBG", query)
        config_id = await connect_mysql.get_value_async(query)

    else:
        # Existing config,
        # Delete previous definition of this configuration
        query = "DELETE FROM mod_config_content\n"
        query+= "WHERE config_id = "+str(config_id)
        golog.log("DBG", query)
        await connect_mysql.simple_execute_async(query)

    # Build all rows first, then insert them in one DB operation.
    # This avoids one connection/commit per equipped mod.
    config_mod_count = 0
    config_unit_count = 0
    config_rows = []
    for unit_id in list_unit_ids:
        if unit_id not in dict_player["rosterUnit"]:
            return 1, "ERR: perso "+unit_id+" introuvable pour le joueur "+txt_allyCode

        unit = dict_player["rosterUnit"][unit_id]
        if not "equippedStatMod" in unit:
            continue

        config_unit_count += 1
        for mod in unit["equippedStatMod"]:
            mod_id = mod["id"]
            mod_defId = mod["definitionId"]
            mod_slot = mod_list[mod_defId]["slot"]
            mod_rarity = mod_list[mod_defId]["rarity"]
            config_rows.append((config_id, unit_id, mod_id, mod_slot, mod_rarity))

    config_mod_count = len(config_rows)
    if config_rows:
        query = (
            "INSERT INTO mod_config_content(config_id, unit_id, mod_id, slot, rarity) "
            "VALUES(%s, %s, %s, %s, %s)"
        )
        golog.log(
            "INFO",
            "Saving mod configuration: units=%d mods=%d"
            % (config_unit_count, config_mod_count)
        )
        await connect_mysql.executemany_async(query, config_rows)

    return_txt = "Conf "+conf_name+" créée pour "+txt_allyCode+" avec "+str(config_unit_count)+" persos et "+str(config_mod_count)+" mods"
    if list_unit_names != []:
        return_txt += "\n"+str(list_unit_names)
    else:
        return_txt += "\n(tous les persos)"

    return 0, return_txt

async def get_mod_config(conf_name, txt_allyCode):
    # Check if the config exists
    query = "SELECT id\n"
    query+= "FROM mod_config_list\n"
    query+= "WHERE name = '"+conf_name+"' AND allyCode = "+txt_allyCode
    golog.log("DBG", query)
    config_id = await connect_mysql.get_value_async(query)

    if config_id == None:
        return 1, "ERR: config "+conf_name+" introuvable pour le joueur "+txt_allyCode, None

    #Get the config content
    query = "SELECT unit_id, mod_id, slot, rarity FROM mod_config_content\n"
    query+= "WHERE config_id="+str(config_id)+"\n"
    query+= "ORDER BY unit_id"
    golog.log("DBG", query)
    db_data = await connect_mysql.get_table_async(query)

    if db_data == None:
        return 1, "ERR: aucun perso trouvé pour la config "+conf_name+" du joueur "+txt_allyCode, None

    mod_allocations = []
    cur_unit_allocation = {"unit_id": None}
    for line in db_data:
        unit_id = line[0]
        mod_id = line[1]
        mod_slot = line[2]
        mod_rarity = line[3]

        if cur_unit_allocation["unit_id"] != unit_id:
            #change of unit in the list
            if cur_unit_allocation["unit_id"] != None:
                mod_allocations.append(cur_unit_allocation)

            #create the unit allocation
            cur_unit_allocation = {"unit_id": unit_id, "mods": []}

        cur_unit_allocation["mods"].append({"id": mod_id, "slot": mod_slot, "rarity": mod_rarity})

    #after last line, need to append the latest unit allocation
    mod_allocations.append(cur_unit_allocation)

    return 0, "", mod_allocations

async def apply_codex_allocations(
        codex_content, 
        txt_allyCode, 
        is_simu, 
        interaction=None, 
        initialdata=None):

    codex_plan = json.loads(codex_content)

    #basic check of JSON format
    if not "plan" in codex_plan:
        return 1, "Le fichier n'est pas au bon format, il faut un fichier issu de *SWGOH Codex*", {}

    # mod_allocation element - dict
    # {'unit_id': "PRINCESSLEIA",
    #  'mods': [{'id': '9Ax0P8ybxxxxx', 'slot': 4, 'rarity': 5},
    #           {'id': '8Phsg65trTGxxxx', ...}
    #          ]
    # }
    mod_allocations = []
    for plan_item in codex_plan["plan"]:
        unit_id = plan_item["base"]
        mod_allocation = {"unit_id": unit_id, "mods": []}

        for mod_shape in plan_item["mods"]:
            mod_id = plan_item["mods"][mod_shape]
            if not mod_shape in dict_slot_by_shape:
                return 1, "Le mod "+mod_id+" est de forme inconnue : "+str(mod_shape)

            mod_slot = dict_slot_by_shape[mod_shape]
            mod_allocation["mods"].append({"id": mod_id,
                                           "slot": mod_slot})
        mod_allocations.append(mod_allocation)

    #Apply modifications
    return await apply_mod_allocations(mod_allocations, txt_allyCode, is_simu, 
                                       interaction=interaction, initialdata=initialdata)

async def apply_modoptimizer_allocations(modopti_content, txt_allyCode, is_simu,
                                         interaction=None, initialdata=None,
                                         update_acknowledgement=True,
                                         dict_player=None):
    try:
        modopti_progress = json.loads(modopti_content)
    except json.JSONDecodeError as e:
        golog.log(
            "WAR",
            "Invalid Mod Optimizer JSON: "
            + str(e)
            + " (content length=" + str(len(modopti_content)) + ")"
        )
        return 1, (
            "Le fichier est incomplet ou contient un JSON invalide "
            + "(ligne " + str(e.lineno) + ", colonne " + str(e.colno) + "). "
            + "Veuillez le corriger puis réessayer."
        ), {}

    #basic check of JSON format
    if not "profiles" in modopti_progress:
        if type(modopti_progress)==list \
            and len(modopti_progress)>=1 \
            and "selectedCharacters" in modopti_progress[0]:

            return 1, "Le fichier n'est pas au bon format, il ressemble à un template alors qu'il faut un fichier issu de *Save My Progress*", {}
        else:
            return 1, "Le fichier n'est pas au bon format, il faut un fichier issu de *Save My Progress*", {}

    # a json may contain several profiles
    # look for thevright on
    my_profile = None
    for p in modopti_progress["profiles"]:
        if p["allyCode"] == txt_allyCode:
            my_profile = p
            break

    if my_profile == None:
        return 1, "Le fichier n'a pas de profil pour "+txt_allyCode, {}

    if not "modAssignments" in my_profile or len(my_profile["modAssignments"])==0:
        return 1, "Le fichier ne définit aucun déplacement des mods", {}

    player_mods = {}
    for mod in my_profile["mods"]:
        player_mods[mod["mod_uid"]] = mod

    # mod_allocation element - dict
    # {'unit_id': "PRINCESSLEIA",
    #  'mods': [{'id': '9Ax0P8ybxxxxx', 'slot': 4, 'rarity': 5},
    #           {'id': '8Phsg65trTGxxxx', ...}
    #          ]
    # }
    mod_allocations = []
    for mod_assignment in my_profile["modAssignments"]:
        if mod_assignment == None:
            continue
        unit_id = mod_assignment["id"]
        mod_allocation = {"unit_id": unit_id, "mods": []}

        for mod_id in mod_assignment["assignedMods"]:
            if not mod_id in player_mods:
                return 1, "Le mod "+mod_id+" demandé pour "+unit_id+" est introuvable parmi les mods du profile dans le fichier"

            mod_shape = player_mods[mod_id]["slot"]
            if not mod_shape in dict_slot_by_shape:
                return 1, "Le mod "+mod_id+" est de forme inconnue : "+str(mod_shape)

            mod_slot = dict_slot_by_shape[player_mods[mod_id]["slot"]]
            mod_rarity = player_mods[mod_id]["pips"]
            mod_allocation["mods"].append({"id": mod_id,
                                           "slot": mod_slot,
                                           "rarity": mod_rarity})
        mod_allocations.append(mod_allocation)

    #Apply modifications
    return await apply_mod_allocations(
        mod_allocations, txt_allyCode, is_simu,
        interaction=interaction, dict_player=dict_player,
        initialdata=initialdata,
        update_acknowledgement=update_acknowledgement)

async def apply_config_allocations(config_name, txt_allyCode, is_simu, interaction=None, progress=None):
    e, t, mod_allocations = await get_mod_config(config_name, txt_allyCode)
    if e!=0:
        return 1, t, {}

    return await apply_mod_allocations(mod_allocations, txt_allyCode, is_simu,
                                       interaction=interaction, progress=progress,
                                       measure_config_application=True)

########################################
async def get_modopti_export(txt_allyCode, prev_modopti_content=None, return_initialdata=False):

    # Fetch both player payloads in native protobuf format. The player protobuf
    # is retained for the later simulation/application; a dictionary projection
    # is used only by the existing Crinolo JSON API and Mod Optimizer exporter.
    ec, et, player_proto = await connect_rpc.get_extplayer_data(
        txt_allyCode, category="ROSTER", output_format="protobuf"
    )
    if ec != 0:
        return (ec, et, None, None, None) if return_initialdata else (ec, et, None)

    ec, et, initialdata = await connect_rpc.get_player_initialdata(
        txt_allyCode, category="MOD_MANAGEMENT", output_format="protobuf"
    )
    if ec != 0:
        golog.log("ERR", "cannot get protobuf initialdata for " + txt_allyCode)
        return (ec, et, None, None, None) if return_initialdata else (ec, et, None)

    # Crinolo and the Mod Optimizer exporter currently expose dictionary/JSON
    # interfaces. Keep the RPC transport and retained player snapshot protobuf;
    # convert only this export view.
    dict_player = MessageToDict(player_proto)

    # Use the same timestamp-based era definitions as TB deployment.
    # eraUnitStatus is deliberately not requested: an era unit is excluded
    # while its definition's active time window contains the current time.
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

    for unit in dict_player.get("rosterUnit", []):
        unit_id = unit.get("definitionId", "").split(":")[0]
        if unit_id in era_unit_base_ids:
            # The downstream optimizer exporter already skips units carrying
            # eraLevel; retain that contract without relying on eraUnitStatus.
            unit["eraLevel"] = 1

    # Match the mandatory roster fields prepared by go.load_player()
    # before calling Crinolo. Protobuf JSON conversion omits empty repeated
    # fields, while Crinolo expects these arrays to exist and iterates them.
    if "rosterUnit" not in dict_player:
        dict_player["rosterUnit"] = []

    for unit in dict_player["rosterUnit"]:
        if "equipment" not in unit:
            unit["equipment"] = []
        if "skill" not in unit:
            unit["skill"] = []
        if "equippedStatMod" not in unit:
            unit["equippedStatMod"] = []
        else:
            for mod in unit["equippedStatMod"]:
                if "secondaryStat" not in mod:
                    mod["secondaryStat"] = []

    dict_player = goutils.roster_from_dict_to_list(dict_player)

    # Preserve the previous go.load_player() behavior: Mod Optimizer needs
    # calculated final stats as well as the base/gear-only stats refreshed below.
    ec, et, dict_player = connect_crinolo.add_stats(dict_player)
    if ec != 0:
        return (ec, et, None, initialdata, player_proto) if return_initialdata else (ec, et, None)

    ec, et, dict_player = connect_crinolo.add_base_stats(dict_player)
    if ec != 0:
        return (ec, et, None, initialdata, player_proto) if return_initialdata else (ec, et, None)

    ec, et, dict_export = await get_modopti_export_from_playerdata(
        dict_player,
        initialdata=initialdata,
        prev_modopti_content=prev_modopti_content)
    if return_initialdata:
        return ec, et, dict_export, initialdata, player_proto
    return ec, et, dict_export

async def get_modopti_export_from_playerdata(
        dict_player, 
        initialdata=None,
        prev_modopti_content=None):

    dict_unitsList = godata.get("unitsList_dict.json")
    swgohgg_img_path = "https://game-assets.swgoh.gg/textures/"
    txt_allyCode = str(dict_player["allyCode"])

    modopti_export = {}
    modopti_export["profiles"] = []
    modopti_export["gameSettings"] = []
    modopti_export["lastRuns"] = []
    modopti_export["characterTemplates"] = []
    modopti_export["version"] = "1.8"
    modopti_export["allyCode"] = str(dict_player["allyCode"])

    my_profile = {}
    my_profile["allyCode"] = str(dict_player["allyCode"])
    my_profile["playerName"] = dict_player["name"]
    my_profile["characters"] = {}
    my_profile["mods"] = []
    my_profile["selectedCharacters"] = []
    my_profile["modAssignments"] = []
    my_profile["globalSettings"] = {
            "modChangeThreshold": 0,
            "lockUnselectedCharacters": False,
            "forceCompleteSets": True,
            "omicronBoostsGac": False,
            "omicronBoostsTw": False,
            "omicronBoostsTb": False,
            "omicronBoostsRaids": False,
            "omicronBoostsConquest": False}
    my_profile["previousSettings"] = {}
    my_profile["incrementalOptimizeIndex"] = None

    #Loop on all roster units. Fill profile characters and GameSettings
    for player_unit in dict_player["rosterUnit"]:
        if "crew" in player_unit["stats"]:
            #ignore ships
            continue
        if "eraLevel" in player_unit:
            #Cannot allocate mods to era unit
            continue

        unit_defId = player_unit["definitionId"].split(":")[0]
        #if unit_defId!="HERMITYODA":
        #    continue
        #print(unit_defId)
        #for s in player_unit["stats"]:
        #    print(s+":"+str(player_unit["stats"][s]))

        modopti_unit = {}
        modopti_unit["baseID"] = unit_defId
        modopti_unit["playerValues"] = {}
        modopti_unit["playerValues"]["level"] = player_unit["currentLevel"]
        modopti_unit["playerValues"]["stars"] = player_unit["currentRarity"]
        modopti_unit["playerValues"]["gearLevel"] = player_unit["currentTier"]

        modopti_unit["playerValues"]["gearPieces"] = []
        if "equipment" in player_unit:
            for eqpt in player_unit["equipment"]:
                modopti_unit["playerValues"]["gearPieces"].append(eqpt["equipmentId"])

        modopti_unit["playerValues"]["galacticPower"] = player_unit["gp"]

        ######################
        # BASE STATS
        
        # clean base stats
        remove_s = []
        for s in player_unit["stats"]["base"]:
            if player_unit["stats"]["base"][s] == None:
                remove_s.append(s)
        for s in remove_s:
            del player_unit["stats"]["base"][s]

        modopti_unit["playerValues"]["baseStats"] = {}
        if "1" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["health"] = int(player_unit["stats"]["base"]["1"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["health"] = 0

        if "28" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["protection"] = int(player_unit["stats"]["base"]["28"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["protection"] = 0

        if "5" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["speed"] = int(player_unit["stats"]["base"]["5"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["speed"] = 0

        if "17" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["potency"] = int(player_unit["stats"]["base"]["17"]*1e-6)
        else:
            modopti_unit["playerValues"]["baseStats"]["potency"] = 0

        if "18" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["tenacity"] = int(player_unit["stats"]["base"]["18"]*1e-6)
        else:
            modopti_unit["playerValues"]["baseStats"]["tenacity"] = 0

        if "16" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["critDmg"] = player_unit["stats"]["base"]["16"]*1e-6
        else:
            modopti_unit["playerValues"]["baseStats"]["critDmg"] = 0

        if "39" in player_unit["stats"]["final"]:
            modopti_unit["playerValues"]["baseStats"]["critAvoid"] = player_unit["stats"]["final"]["39"]*1e-6
        else:
            modopti_unit["playerValues"]["baseStats"]["critAvoid"] = 0

        if "37" in player_unit["stats"]["final"]:
            modopti_unit["playerValues"]["baseStats"]["accuracy"] = player_unit["stats"]["final"]["37"]*1e-6
        else:
            modopti_unit["playerValues"]["baseStats"]["accuracy"] = 0

        if "6" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["physDmg"] = int(player_unit["stats"]["base"]["6"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["physDmg"] = 0

        if "14" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["physCritRating"] = int(player_unit["stats"]["base"]["14"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["physCritRating"] = 0

        if "8" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["armor"] = int(player_unit["stats"]["base"]["8"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["armor"] = 0

        if "7" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["specDmg"] = int(player_unit["stats"]["base"]["7"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["specDmg"] = 0

        if "15" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["specCritRating"] = int(player_unit["stats"]["base"]["15"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["specCritRating"] = 0

        if "9" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["resistance"] = int(player_unit["stats"]["base"]["9"]*1e-8)
        else:
            modopti_unit["playerValues"]["baseStats"]["resistance"] = 0

        if "14" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["physCritChance"] = modopti_unit["playerValues"]["baseStats"]["physCritRating"] /24+10
        else:
            modopti_unit["playerValues"]["baseStats"]["physCritChance"] = 0

        if "15" in player_unit["stats"]["base"]:
            modopti_unit["playerValues"]["baseStats"]["specCritChance"] = modopti_unit["playerValues"]["baseStats"]["specCritRating"] /24+10
        else:
            modopti_unit["playerValues"]["baseStats"]["specCritChance"] = 0

        ######################
        # EQUIPPED STATS

        #copy base stats
        modopti_unit["playerValues"]["equippedStats"] = dict(modopti_unit["playerValues"]["baseStats"])

        #Then add gear if any
        if "1" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["health"] += int(player_unit["stats"]["gear"]["1"]*1e-8)

        if "28" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["protection"] += int(player_unit["stats"]["gear"]["28"]*1e-8)

        if "5" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["speed"] += int(player_unit["stats"]["gear"]["5"]*1e-8)

        if "17" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["potency"] += int(player_unit["stats"]["gear"]["17"]*1e-6)

        if "18" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["tenacity"] += int(player_unit["stats"]["gear"]["18"]*1e-6)

        if "16" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["critDmg"] += int(player_unit["stats"]["gear"]["16"]*1e-6)

        if "6" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["physDmg"] += int(player_unit["stats"]["gear"]["6"]*1e-8)

        if "14" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["physCritRating"] += int(player_unit["stats"]["gear"]["14"]*1e-8)

        if "8" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["armor"] += int(player_unit["stats"]["gear"]["8"]*1e-8)

        if "7" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["specDmg"] += int(player_unit["stats"]["gear"]["7"]*1e-8)

        if "15" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["specCritRating"] += int(player_unit["stats"]["gear"]["15"]*1e-8)

        if "9" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["resistance"] += int(player_unit["stats"]["gear"]["9"]*1e-8)

        if "14" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["physCritChance"] = modopti_unit["playerValues"]["equippedStats"]["physCritRating"] /24+10

        if "15" in player_unit["stats"]["gear"]:
            modopti_unit["playerValues"]["equippedStats"]["specCritChance"] = modopti_unit["playerValues"]["equippedStats"]["specCritRating"] /24+10

        #Relic
        if "relic" in player_unit:
            modopti_unit["playerValues"]["relicTier"] = player_unit["relic"]["currentTier"]
            if modopti_unit["playerValues"]["relicTier"]==1:
                modopti_unit["playerValues"]["relicTier"]=2

        modopti_unit["optimizerSettings"] = {"targets": [],
                                             "minimumModDots": 1,
                                             "sliceMods": False,
                                             "isLocked": False}
                                    
        # Add the unit to modopti_export
        my_profile["characters"][unit_defId] = modopti_unit

        ##################################
        # Loop through equipped mods

        if "equippedStatMod" in player_unit:
            for mod in player_unit["equippedStatMod"]:
                modopti_mod = mod_to_modopti(mod, unit_defId)
                my_profile["mods"].append(modopti_mod)

        ##################################
        # GameSettings

        my_unit_setting = {}
        my_unit_setting["baseID"] = unit_defId
        my_unit_setting["name"] = dict_unitsList[unit_defId]["name"]
        #my_unit_setting["avatarUrl"] = dict_images[unit_defId]
        my_unit_setting["avatarUrl"] = swgohgg_img_path+dict_unitsList[unit_defId]["thumbnailName"]+".png"
        my_unit_setting["description"] = ""
        
        forceAlignment = dict_unitsList[unit_defId]["forceAlignment"]
        if forceAlignment==1:
            my_unit_setting["alignment"] = "neutral"
        elif forceAlignment==2:
            my_unit_setting["alignment"] = "light"
        else:
            my_unit_setting["alignment"] = "dark"
        my_unit_setting["tags"] = dict_unitsList[unit_defId]["categoryId"]

        modopti_export["gameSettings"].append(my_unit_setting)

    # Loop on unequipped mods. RPC initialdata remains protobuf; convert each
    # individual mod only for the existing Mod Optimizer export serializer.
    if initialdata is not None:
        if isinstance(initialdata, connect_rpc.Rpc.InitialDataResponse):
            inventory = initialdata.inventory if initialdata.HasField("inventory") else None
            unequipped_mods = inventory.unequippedMod if inventory is not None else []
        else:
            inventory = initialdata.get("inventory", {})
            unequipped_mods = inventory.get("unequippedMod", [])
        for mod in unequipped_mods:
            if not isinstance(mod, dict):
                mod = MessageToDict(mod)
            modopti_mod = mod_to_modopti(mod, None)
            my_profile["mods"].append(modopti_mod)

    #Manage information from previous run
    if not prev_modopti_content is None:
        if "profiles" in prev_modopti_content:
            for p in prev_modopti_content["profiles"]:
                if "allyCode" in p:
                    if p["allyCode"] == txt_allyCode:
                        if "selectedCharacters" in p:
                             my_profile["selectedCharacters"] = p["selectedCharacters"]
                        if "globalSettings" in p:
                             my_profile["globalSettings"] = p["globalSettings"]

        if "lastRuns" in prev_modopti_content:
            modopti_export["lastRuns"] = prev_modopti_content["lastRuns"]

    #copy the profile into the export, then return
    modopti_export["profiles"].append(my_profile)

    return 0, "", modopti_export
    
def add_stats_to_modopti_mod(type_name, value_name, roll_name, mod_stat_info, modopti_mod):
    #print(mod_stat)
    mod_stat = mod_stat_info["stat"]
    if mod_stat["unitStatId"]==1:
        modopti_mod[type_name] = "Health"
        stat_value = int(int(mod_stat["unscaledDecimalValue"])*1e-8)
    elif mod_stat["unitStatId"]==5:
        modopti_mod[type_name] = "Speed"
        stat_value = int(int(mod_stat["unscaledDecimalValue"])*1e-8)
    elif mod_stat["unitStatId"]==16:
        modopti_mod[type_name] = "Critical Damage %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==17:
        modopti_mod[type_name] = "Potency %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==18:
        modopti_mod[type_name] = "Tenacity %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==28:
        modopti_mod[type_name] = "Protection"
        stat_value = int(int(mod_stat["unscaledDecimalValue"])*1e-8)
    elif mod_stat["unitStatId"]==41:
        modopti_mod[type_name] = "Offense"
        stat_value = int(int(mod_stat["unscaledDecimalValue"])*1e-8)
    elif mod_stat["unitStatId"]==42:
        modopti_mod[type_name] = "Defense"
        stat_value = int(int(mod_stat["unscaledDecimalValue"])*1e-8)
    elif mod_stat["unitStatId"]==48:
        modopti_mod[type_name] = "Offense %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==49:
        modopti_mod[type_name] = "Defense %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==52:
        modopti_mod[type_name] = "Accuracy %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==53:
        modopti_mod[type_name] = "Critical Chance %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==54:
        modopti_mod[type_name] = "Critical Avoidance %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==55:
        modopti_mod[type_name] = "Health %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    elif mod_stat["unitStatId"]==56:
        modopti_mod[type_name] = "Protection %"
        stat_value = round(int(mod_stat["unscaledDecimalValue"])*1e-6, 3)
    else:
        print("Unknown mod stat: "+str(mod_stat["unitStatId"]))
        sys.exit(1)
    
    stat_value_txt = str(stat_value)
    if "." in stat_value_txt:
        stat_value_txt = stat_value_txt.strip("0")
        if stat_value_txt[-1]==".":
            stat_value_txt = stat_value_txt[:-1]
    modopti_mod[value_name] = "+"+stat_value_txt

    if "statRolls" in mod_stat_info:
        modopti_mod[roll_name] = mod_stat_info["statRolls"]

    return modopti_mod

def mod_to_modopti(mod, unit_defId):
    mod_list = godata.get("modList_dict.json")

    mod_defId = mod["definitionId"]

    modopti_mod = {}

    #print(mod["id"])
    modopti_mod = add_stats_to_modopti_mod("primaryBonusType",
                                           "primaryBonusValue",
                                           None,
                                           mod["primaryStat"],
                                           modopti_mod)

    if not "secondaryStat" in mod:
        #Create empty table, to ensure creating empty values for secondary stats
        mod["secondaryStat"] = []

    #Loop through secondary values
    pos_sec_stat = 1
    for sec_stat in mod["secondaryStat"]:
        modopti_mod = add_stats_to_modopti_mod("secondaryType_"+str(pos_sec_stat),
                                               "secondaryValue_"+str(pos_sec_stat),
                                               "secondaryRoll_"+str(pos_sec_stat),
                                               sec_stat,
                                               modopti_mod)

        pos_sec_stat += 1

    #Create empty secondary values (otherwise Mod Optimizer crashes)
    for empty_pos in range(pos_sec_stat,5):
        modopti_mod["secondaryType_"+str(empty_pos)] = ""
        modopti_mod["secondaryValue_"+str(empty_pos)] = ""
        modopti_mod["secondaryRoll_"+str(empty_pos)] = ""

    modopti_mod["mod_uid"] = mod["id"]
    modopti_mod["slot"] = dict_shape_by_slot[mod_list[mod_defId]["slot"]]
    modopti_mod["set"] = dict_stat_by_set[mod_list[mod_defId]["setId"]]
    modopti_mod["level"] = mod["level"]
    modopti_mod["pips"] = mod_list[mod_defId]["rarity"]
    modopti_mod["characterID"] = unit_defId
    modopti_mod["tier"] = mod["tier"]

    return modopti_mod

async def get_mod_stats(txt_allyCode):
    #Get game mod data
    mod_list = godata.get("modList_dict.json")

    # Get player data
    e, t, dict_player = await go.load_player(txt_allyCode, -1, False)
    if e != 0:
        return 1, "ERR: "+t

    set_count = {}
    for unit_id in dict_player["rosterUnit"]:
        unit = dict_player["rosterUnit"][unit_id]
        for mod in unit["equippedStatMod"]:
            mod_defId=mod["definitionId"]
            mod_setId=mod_list[mod_defId]["setId"]
            mod_set=dict_stat_by_set[mod_setId]
            if not mod_set in set_count:
                set_count[mod_set]=0

            set_count[mod_set]+=1

    # normalize to 100%
    total_mods=sum(set_count.values())
    for k in set_count:
        set_count[k]=set_count[k]/total_mods

    return set_count

################################
# upgrade all mods within mod_allocations to level 15
async def upgrade_allocated_mods_to_15(mod_allocations, dict_player_mods, allyCode, is_simu):
    # list all mods below level 15
    list_mods = []
    upgrade_cost = 0
    for a in mod_allocations:
        for allocated_mod in a["mods"]:
            allocated_mod_id = allocated_mod["id"]
            mod_level = dict_player_mods[allocated_mod_id]["level"]
            if mod_level<15:
                list_mods.append(allocated_mod_id)
                mod_upgrade_cost = dict_upgrade_level_cost[mod_level][15]
                upgrade_cost += mod_upgrade_cost

    if not is_simu:
        # launch the request
        err_code, err_txt = await connect_rpc.upgrade_level_mods(list_mods, 15, allyCode)
    else:
        err_code = 0
        err_txt = ""

    return err_code, err_txt, upgrade_cost

############################################################
# upgrade all equipped mods to specified level
# option for mods having speed as a secondary
# dict_player_mods should only contain only equipped mods
async def upgrade_roster_mods(
        dict_player_mods, target_level, allyCode, is_simu=False,
        only_speed_sec=False, interaction=None, initial_message=None):
    # list all mods below target level
    list_mods = []
    upgrade_cost = 0
    for mod_id in dict_player_mods:
        mod = dict_player_mods[mod_id]
        mod_level = mod["level"]
        if mod_level<target_level:
            if only_speed_sec:
                if not "secondaryStat" in mod:
                    # no secondary = no speed secondary
                    # exit loop and go to next mod
                    continue

                has_speed_sec = False
                for secStat in mod["secondaryStat"]:
                    if secStat["stat"]["unitStatId"] == 5:
                        has_speed_sec = True
                if not has_speed_sec:
                    # no speed secondary
                    # exit loop and go to next mod
                    continue

            list_mods.append(mod_id)
            mod_upgrade_cost = dict_upgrade_level_cost[mod_level][target_level]
            upgrade_cost += mod_upgrade_cost

    if len(list_mods)==0:
        return 1, "Aucun mod à passer au niveau "+str(target_level)

    err_code=0
    cancel_event = None
    cancel_view = None
    cancel_message = None
    if not is_simu:
        if interaction is not None:
            cancel_event, cancel_view, cancel_message = await start_cancelable_progress(
                interaction,
                emojis.hourglass + " Préparation de l'amélioration des mods...",
                initial_message=initial_message
            )

        # Split the batch so cancellation can be checked between RPC requests.
        # This avoids one uninterruptible request for the entire inventory.
        batch_size = 100 if interaction is not None else len(list_mods)
        prev_display_time = 0
        for offset in range(0, len(list_mods), batch_size):
            if cancel_event is not None and cancel_event.is_set():
                await stop_cancelable_progress(
                    cancel_view, cancel_message,
                    final_content="⚠️ Opération annulée par l'utilisateur",
                    delete_message=False
                )
                return 2, "Opération interrompue par l'utilisateur"

            batch = list_mods[offset:offset + batch_size]
            if cancel_message is not None and (time.time() - prev_display_time) > 5:
                progress_content = (
                    emojis.hourglass + " Mods "
                    + str(offset + 1) + "/" + str(len(list_mods))
                )
                try:
                    cancel_message = await update_cancelable_progress(
                        cancel_message, progress_content, cancel_view
                    )
                except Exception as e:
                    golog.log("WAR", "Unable to update mod level-up progress: " + repr(e))
                prev_display_time = time.time()

            err_code, err_txt = await connect_rpc.upgrade_level_mods(
                batch, target_level, allyCode
            )
            if err_code != 0:
                if cancel_view is not None:
                    await stop_cancelable_progress(cancel_view, cancel_message)
                return err_code, err_txt

        if cancel_view is not None or cancel_message is not None:
            await stop_cancelable_progress(
                cancel_view, cancel_message, final_content="⌛ Finalisation du résultat..."
            )

    if err_code == 0:
        mod_count = len(list_mods)
        if is_simu:
            cost_txt = "[SIMULATION] "+str(mod_count)+" mods à passer au niveau "+str(target_level)+" ("+str(int(upgrade_cost/100000)/10)+"M crédits nécessaires)"
        else:
            cost_txt = str(mod_count)+" mods passés au niveau "+str(target_level)+" ("+str(int(upgrade_cost/100000)/10)+"M crédits)"

        return 0, cost_txt
    else:
        return err_code, err_txt

async def allocate_mods_to_empty_slots(player_proto, initialdata_proto):
    """Allocate unequipped protobuf mods without fetching or JSON-normalizing full player data."""
    mod_list = godata.get("modList_dict.json")
    dict_units = godata.get("unitsList_dict.json")

    if not isinstance(player_proto, connect_rpc.Rpc.PlayerProfileResponse):
        return 1, "ERR: données joueur protobuf attendues", {}
    if not isinstance(initialdata_proto, connect_rpc.Rpc.InitialDataResponse):
        return 1, "ERR: données initiales protobuf attendues", {}

    dict_player, dict_player_mods, _, _ = _prepare_mod_allocation_data_from_protobuf(
        player_proto, initialdata_proto
    )

    # Keep the existing ranking rule (number of revealed secondaries, then speed),
    # extracting only the speed statistic from each protobuf mod.
    speed_by_mod_id = {}
    for unit in player_proto.rosterUnit:
        for mod in unit.equippedStatMod:
            speed = 0
            if mod.HasField("primaryStat") and mod.primaryStat.HasField("stat"):
                if mod.primaryStat.stat.unitStatId == 5:
                    speed = int(mod.primaryStat.stat.statValueDecimal) / 10000
            for stat in mod.secondaryStat:
                if stat.HasField("stat") and stat.stat.unitStatId == 5:
                    speed = int(stat.stat.statValueDecimal) / 10000
            speed_by_mod_id[mod.id] = speed

    if initialdata_proto.HasField("inventory"):
        for mod in initialdata_proto.inventory.unequippedMod:
            speed = 0
            if mod.HasField("primaryStat") and mod.primaryStat.HasField("stat"):
                if mod.primaryStat.stat.unitStatId == 5:
                    speed = int(mod.primaryStat.stat.statValueDecimal) / 10000
            for stat in mod.secondaryStat:
                if stat.HasField("stat") and stat.stat.unitStatId == 5:
                    speed = int(stat.stat.statValueDecimal) / 10000
            speed_by_mod_id[mod.id] = speed

    unallocated_mods = {2: [], 3: [], 4: [], 5: [], 6: [], 7: []}
    for mod_id, mod in dict_player_mods.items():
        if mod["unit_id"] is None:
            mod["mod_speed"] = speed_by_mod_id.get(mod_id, 0)
            unallocated_mods[mod["slot"]].append(mod)

    #Sort mods by amount of revealed secondary stat, then speed
    #Best mod is at the start of the list
    for mod_slot in unallocated_mods:
        list_mods = unallocated_mods[mod_slot]
        list_mods.sort(key=lambda x: (-x.get("secondary_count", 0), -x["mod_speed"]))
        unallocated_mods[mod_slot] = list_mods

    # ['unit_id': 'MAGMATROOPER', 
    #  'mods': [{'id': 'hjsfkjfsdksf34', "slot": 5}, ...] ]
    mod_allocations = []
    for unit_id in dict_player['rosterUnit']:
        combatType = dict_units[unit_id]["combatType"]
        if combatType != 1:
            #Cannot allocate mods to ships
            continue

        unit = dict_player['rosterUnit'][unit_id]
        unit_gear = unit["currentTier"]
        unit_level = unit["currentLevel"]
        if unit_level < 50:
            #Cannot alllocate mods to unit if level<50
            continue
        if "eraLevel" in unit:
            #Cannot allocate mods to era unit
            continue

        #Find empty mod slots for this unit
        empty_slots = [2, 3, 4, 5, 6, 7]
        for equipped_mod in dict_player_mods.values():
            if equipped_mod["unit_id"] == unit_id:
                mod_slot = equipped_mod["slot"]
                if mod_slot in empty_slots:
                    empty_slots.remove(mod_slot)

        #Now that we have the empty slots, allocate them
        list_mods = []
        for empty_slot in empty_slots:
            if len(unallocated_mods[empty_slot]) > 0:
                best_mod_pos = 0
                best_mod = None
                mod_found = False
                while not mod_found:
                    best_mod = unallocated_mods[empty_slot][best_mod_pos]
                    if best_mod["rarity"]>5 and unit_gear<12:
                        # not possible to allocate a gold mod on a char with gear<12
                        if best_mod_pos+1 == len(unallocated_mods[empty_slot]):
                            # no more mods, cancel
                            break

                        # Try the next one
                        best_mod_pos+=1
                        continue

                    #Mod is suitable
                    mod_found = True

                if mod_found:
                    list_mods.append({"id": best_mod["id"], "slot": empty_slot})
                    del unallocated_mods[empty_slot][best_mod_pos]

        if len(list_mods)>0:
            mod_allocations.append({"unit_id": unit_id, "mods": list_mods})

    return 0, "", {"mod_allocations": mod_allocations}

async def sell_mods(
        list_mods, 
        txt_allyCode, 
        max_mods=0, 
        only_unequipped=False, 
        interaction=None):

    """Unequip selected mods where necessary, then sell them."""
    if not list_mods:
        return 1, "Aucun mod à vendre"

    ec, et, dict_player = await go.load_player(txt_allyCode, 1, False)
    if ec != 0:
        return 1, et

    # find all equipped mods
    equipped_mods = {} #key=mod_id, value=[unit_defId, unit_id]
    for unit_defId in dict_player["rosterUnit"]:
        unit = dict_player["rosterUnit"][unit_defId]
        for mod in unit.get("equippedStatMod", []):
            equipped_mods[mod["id"]] = [unit_defId, unit["id"]]

    golog.log("DBG", "equipped_mods="+str(equipped_mods))


    # build list of mods to sell, and list to unequip of allowed
    unequip_dict = {} #key=unit_id, value=[id, id...]
    final_list_mods = []
    for mod_id in list_mods:
        golog.log("DBG", mod_id)

        if only_unequipped and mod_id in equipped_mods:
            #mod is equipped, do not sell it
            golog.log("DBG", mod_id+" is equipped, do not sell it")
            continue

        final_list_mods.append(mod_id)

        if mod_id in equipped_mods:
            [unit_defId, unit_id] = equipped_mods[mod_id]
            golog.log("DBG", mod_id+" is equipped, prepare to uequip from "+unit_defId)
            if not unit_defId in unequip_dict:
                unequip_dict[unit_defId] = {"id":unit_id, "list_mods":[]}
            unequip_dict[unit_defId]["list_mods"].append(mod_id)

        # Check max ammount
        if max_mods>0 and len(final_list_mods) >= max_mods:
            break


    golog.log("INFO", "final_list_mods="+str(final_list_mods))
    golog.log("INFO", "unequip_dict="+str(unequip_dict))

    #Ask user confirmation if the functions is called from discord command
    if not interaction is None:
        prompt_txt = "Vous allez vendre "+str(len(final_list_mods))+" mods"
        if len(unequip_dict) > 0:
            prompt_txt += ", dont certains sur les personnages suivants : "+str(list(unequip_dict.keys()))
        prompt_txt += "\nEtes-vous sûr ?"
        golog.log("DBG", prompt_txt)
        user_choice = await confirmationPrompt(
                interaction, 
                prompt_txt[:2000])
        if user_choice == False:
            return 2, ""

    # Equipped mods must be unequipped before they can be sold.
    #unequip all mods after user confirmation
    for unit_defId in unequip_dict:
        unit_id = unequip_dict[unit_defId]["id"]
        unit_unequip_mods = unequip_dict[unit_defId]["list_mods"]
        ec, et = await connect_rpc.update_unit_mods(
            unit_id, [], unit_unequip_mods, txt_allyCode
        )
        if ec != 0:
            return 1, et

    # Only sell after every required unequip operation has succeeded.
    return await connect_rpc.sell_mods(final_list_mods, txt_allyCode)

################
# IN: dict_player_mods = {mod_id: {"id":
#                                  "definitionId":
#                                  "unit_id": #None if mod is not allocated
#                                  "slot":
#                                  "rarity":
#                                  ... and other mod attributes
# IN: target_rarity_tier = "5C" or "5A" or "6E"...
async def upgrade_tier_mods(
    dict_player_mods, 
    target_rarity_tier, 
    allyCode, 
    list_unit_id=None,
    is_simu=False, 
    initialdata=None,
    only_speed_sec=False,
    interaction=None):

    calling_func = inspect.stack()[1][3]
    golog.log(
            "INFO", 
            "START ("+str(len(dict_player_mods)) \
            +", "+str(target_rarity_tier) \
            +", "+str(allyCode) \
            +", "+str(list_unit_id is None) \
            +", "+str(is_simu)+")" \
            +", "+str(only_speed_sec)+")" \
            +" from "+str(calling_func))

    if is_simu and initialdata is None:
        return 1, "Cannot request a simulation without initialdata", None

    mod_list = godata.get("modList_dict.json")

    if not target_rarity_tier in ["5D", "5C", "5B", "5A", "6E", "6D", "6C", "6B", "6A"]:
        return 1, "Le tier souhaité n'est pas valable", None

    target_rarity = int(target_rarity_tier[0])
    target_tier = "EDCBA".index(target_rarity_tier[1])+1

    # list all mods below target_rarity_tier
    list_mods = []
    upgrade_cost = {}
    for mod_id in dict_player_mods:
        mod = dict_player_mods[mod_id]
        mod_defId=mod["definitionId"]
        mod_unit = mod["unit_id"]
        mod_tier = mod["tier"]
        mod_def = mod_list[mod_defId]
        mod_rarity = mod_def["rarity"]

        #Check if the unit is part of specified units
        if not list_unit_id is None and mod_unit is None:
            golog.log("DBG", "mod "+mod_id+" ignored as unallocated and list_unit_id is defined")
            continue
        if not list_unit_id is None and not mod_unit in list_unit_id:
            golog.log("DBG", "mod "+mod_id+" ignored as "+mod_unit+" not part of "+str(list_unit_id))
            continue

        if mod_rarity>target_rarity:
            continue

        if mod_rarity<target_rarity or mod_tier<target_tier:
            if mod_rarity<5:
                #no upgrade of 4 pip mods and lower
                golog.log("DBG", "mod "+mod_id+" ignored as rarity "+str(mod_rarity)+"<5")
                continue

            if only_speed_sec:
                if not "secondaryStat" in mod:
                    # no secondary = no speed secondary
                    # exit loop and go to next mod
                    golog.log("DBG", "mod "+mod_id+" ignored as no secondary stats")
                    continue

                has_speed_sec = False
                for secStat in mod["secondaryStat"]:
                    if secStat["stat"]["unitStatId"] == 5:
                        has_speed_sec = True
                if not has_speed_sec:
                    # no speed secondary
                    # exit loop and go to next mod
                    golog.log("DBG", "mod "+mod_id+" ignored as no speed in secondary stats")
                    continue

            list_mods.append(mod)

            #Compute cost for tier up
            if mod_rarity == target_rarity:
                #recipe_idx goes from 0 to 3, while mod_tier goes from 1 to 5
                # and if mod_tier=5 then no need for tierUp
                for recipe_idx in range(mod_tier-1, target_tier-1):
                    for ingredient in mod_def["tierUpRecipeTable"][recipe_idx]:
                        if not ingredient in upgrade_cost:
                            upgrade_cost[ingredient] = 0
                        upgrade_cost[ingredient] += mod_def["tierUpRecipeTable"][recipe_idx][ingredient]

            else: # rarity 5 to 6
                # need to upgrade tiers, then promote then re-upgrade

                ###########################################
                # 1/ upgrade rarity 5 to tier 5
                ###########################################

                #recipe_idx goes from 0 to 3
                # mod_tier goes from 1 to 5
                # if mod_tier=5 then no need for tierUp
                for recipe_id in range(mod_tier, 4):
                    for ingredient in mod_def["tierUpRecipeTable"][recipe_id]:
                        if not ingredient in upgrade_cost:
                            upgrade_cost[ingredient] = 0
                        upgrade_cost[ingredient] += mod_def["tierUpRecipeTable"][recipe_id][ingredient]

                ###########################################
                # 2/ promote rarity 5 to 6
                ###########################################
                for ingredient in mod_def["promotionRecipe"]:
                    if not ingredient in upgrade_cost:
                        upgrade_cost[ingredient] = 0
                    upgrade_cost[ingredient] += mod_def["promotionRecipe"][ingredient]

                ###########################################
                # 3/ upgrade rarity 6 to target tier
                ###########################################
                promoted_mod_def_id = mod_def["promotionId"]
                promoted_mod_def = mod_list[promoted_mod_def_id]

                #recipe_idx goes from 0 to 3#
                # mod_tier=1 after promotion
                # if mod_tier=target_tier=1 then no need for tierUp
                for recipe_id in range(0, target_tier-1):
                    for ingredient in promoted_mod_def["tierUpRecipeTable"][recipe_id]:
                        if not ingredient in upgrade_cost:
                            upgrade_cost[ingredient] = 0
                        upgrade_cost[ingredient] += promoted_mod_def["tierUpRecipeTable"][recipe_id][ingredient]


    if len(list_mods)==0:
        return 1, "Aucun mod à passer au tier "+target_rarity_tier, None

    err_code=0
    cancel_event = None
    cancel_view = None
    cancel_message = None
    prev_display_time = 0
    if not is_simu:
        if interaction is not None:
            unit_ids = list(dict.fromkeys(mod.get("unit_id") or "Inventaire" for mod in list_mods))
            unit_index = {unit_id: idx for idx, unit_id in enumerate(unit_ids, start=1)}

            # Display the real work immediately. A "Préparation..." message
            # becomes misleading as soon as the mod-upgrade loop starts.
            first_unit_id = list_mods[0].get("unit_id") or "Inventaire"
            initial_progress = (
                emojis.hourglass + " Perso 1/" + str(len(unit_ids))
                + ": " + str(first_unit_id)
            )
            cancel_event, cancel_view, cancel_message = await start_cancelable_progress(
                interaction,
                initial_progress)
            prev_display_time = time.time()

        # launch the request
        for mod in list_mods:
            if cancel_event is not None and cancel_event.is_set():
                await stop_cancelable_progress(
                    cancel_view, cancel_message,
                    final_content="⚠️ Opération annulée par l'utilisateur",
                    delete_message=False
                )
                return 2, "Opération interrompue par l'utilisateur", None

            if interaction is not None and (time.time() - prev_display_time) > 5:
                unit_id = mod.get("unit_id") or "Inventaire"
                progress_content = (
                    emojis.hourglass + " Perso " + str(unit_index[unit_id]) + "/"
                    + str(len(unit_ids)) + ": " + str(unit_id)
                )
                try:
                    cancel_message = await update_cancelable_progress(cancel_message, progress_content, cancel_view)
                except Exception as e:
                    golog.log("WAR", "Unable to update mod tier-up progress: " + str(e))
                prev_display_time = time.time()

            golog.log("INFO", "upgrade mod "+mod["id"])

            mod_defId=mod["definitionId"]
            mod_tier = mod["tier"]
            mod_def = mod_list[mod_defId]
            mod_rarity = mod_def["rarity"]

            if mod_rarity == target_rarity:
                for tier_up_id in range(mod_tier, target_tier):
                    if cancel_event is not None and cancel_event.is_set():
                        await stop_cancelable_progress(
                            cancel_view, cancel_message,
                            final_content="⚠️ Opération annulée par l'utilisateur",
                            delete_message=False
                        )
                        return 2, "Opération interrompue par l'utilisateur", None
                    err_code, err_txt = await connect_rpc.upgrade_tier_mod(mod["id"], allyCode)
                    if err_code != 0:
                        if cancel_view is not None:
                            await stop_cancelable_progress(cancel_view, cancel_message)
                        return err_code, err_txt, None

            else:
                # neet to upgrade tiers, then promote then re-upgrade
                # 1/ upgrade to tier 5
                for tier_up_id in range(mod_tier, 5):
                    if cancel_event is not None and cancel_event.is_set():
                        await stop_cancelable_progress(
                            cancel_view, cancel_message,
                            final_content="⚠️ Opération annulée par l'utilisateur",
                            delete_message=False
                        )
                        return 2, "Opération interrompue par l'utilisateur", None
                    err_code, err_txt = await connect_rpc.upgrade_tier_mod(mod["id"], allyCode)
                    if err_code != 0:
                        if cancel_view is not None:
                            await stop_cancelable_progress(cancel_view, cancel_message)
                        return err_code, err_txt, None

                # 2/ promote
                if cancel_event is not None and cancel_event.is_set():
                    await stop_cancelable_progress(
                        cancel_view, cancel_message,
                        final_content="⚠️ Opération annulée par l'utilisateur",
                        delete_message=False
                    )
                    return 2, "Opération interrompue par l'utilisateur", None
                err_code, err_txt = await connect_rpc.promote_mod(mod["id"], allyCode)
                if err_code != 0:
                    if cancel_view is not None:
                        await stop_cancelable_progress(cancel_view, cancel_message)
                    return err_code, err_txt, None

                # 3/ upgrade to tier 5
                for tier_up_id in range(1, target_tier):
                    if cancel_event is not None and cancel_event.is_set():
                        await stop_cancelable_progress(
                            cancel_view, cancel_message,
                            final_content="⚠️ Opération annulée par l'utilisateur",
                            delete_message=False
                        )
                        return 2, "Opération interrompue par l'utilisateur", None
                    err_code, err_txt = await connect_rpc.upgrade_tier_mod(mod["id"], allyCode)
                    if err_code != 0:
                        if cancel_view is not None:
                            await stop_cancelable_progress(cancel_view, cancel_message)
                        return err_code, err_txt, None

    if cancel_view is not None or cancel_message is not None:
        await stop_cancelable_progress(cancel_view, cancel_message, final_content="✅ Opération terminée")

    if err_code == 0:
        ret_code = 0
        ret_txt = ""

        mod_count = len(list_mods)
        if is_simu:
            #Build inventory
            dict_inventory = {}
            if not initialdata is None and \
                    "inventory" in initialdata and \
                    "material" in initialdata["inventory"]:
                for item in initialdata["inventory"]["material"]:
                    if "id" in item:
                        dict_inventory[item["id"]] = int(item["quantity"])

            if not initialdata is None and \
                    "inventory" in initialdata and \
                    "currencyItem" in initialdata["inventory"]:
                for item in initialdata["inventory"]["currencyItem"]:
                    if "currency" in item:
                        dict_inventory[item["currency"]] = int(item["quantity"])

            cost_txt = "[SIMULATION] "+str(mod_count)+" mods à passer au niveau "+str(target_rarity_tier)+":"
            simu_success = True
            for ingredient in upgrade_cost:
                #Get inventory quantity
                upgrade_quantity = upgrade_cost[ingredient]
                if ingredient in dict_inventory:
                    inventory_quantity = dict_inventory[ingredient]
                else:
                    inventory_quantity = 0

                cost_txt += "\n\t"+ingredient+": "+str(upgrade_quantity) + "("+str(inventory_quantity)+" disponibles)"
                if upgrade_quantity > inventory_quantity:
                    simu_success = False

            if not simu_success:
                cost_txt += "\n ATTENTION : ça ne passe pas !"
                ret_code = 2
                ret_txt = "Simulation échouée"

        else:
            # At this step, the upgrade was fully a success
            # display total cost
            cost_txt = str(mod_count)+" mods passés au niveau "+str(target_rarity_tier)+":"
            for ingredient in upgrade_cost:
                cost_txt += "\n\t"+ingredient+": "+str(upgrade_cost[ingredient])

        return ret_code, ret_txt, cost_txt
    else:
        return err_code, err_txt, None

