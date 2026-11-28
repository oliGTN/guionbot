#########################################
#SEMAPHORE functions to manage parallel access to
#- files: id = full file path
#- player data in CG's DB: id = txt_allyCode
#########################################

import inspect
import threading
import asyncio

import golog
import time
import performance_monitor

#GLOBAL variable for the bot
dict_sem={}

#IN: id = unique id of the semaphore
#IN: waiting = True if the function needs to wait for the semaphore to be released
#              False if the function return 1 if the semaphore is already locked
#OUT: 0 = semaphore unlocked, ready to use
#     1 = semaphore locked, cannot continue
async def acquire_sem(id, waiting=True):
    global dict_sem

    id=str(id)
    calling_func = inspect.stack()[2][3]
    #golog.log("DBG", "["+calling_func+"]sem to acquire: "+id)
    if not id in dict_sem:
        dict_sem[id] = threading.Semaphore()

    wait_started = time.perf_counter()
    waited = False
    while not dict_sem[id].acquire(blocking=False):
        waited = True
        if waiting:
            await asyncio.sleep(1)
        else:
            golog.log("WAR", "["+calling_func+"]sem is locked: "+id)
            return 1

    performance_monitor.record_duration("semaphore.acquire_wait", time.perf_counter() - wait_started)
    if waited:
        performance_monitor.set_gauge("semaphore_wait_events", performance_monitor.get_snapshot()["metrics"].get("semaphore.acquire_wait", {}).get("count", 0))

    return 0

async def release_sem(id):
    global dict_sem

    id=str(id)
    calling_func = inspect.stack()[2][3]
    #golog.log("DBG", "["+calling_func+"]sem to release: "+id)
    dict_sem[id].release()
    #golog.log("DBG", "["+calling_func+"]sem released: "+id)

async def list_semaphores():
    global dict_sem

    return dict_sem.keys()
