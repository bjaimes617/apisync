import datetime as dt
import logging
import signal

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import config
from .runner import run_database, run_endpoint
from .utils import parse_interval

log = logging.getLogger("apisync.scheduler")
RELOAD_ID = "__reload__"


def _job(system, endpoint):
    try:
        run_endpoint(config.load(), system, endpoint)
    except Exception as e:
        log.error("[%s.%s] ERROR: %s", system, endpoint, e, exc_info=log.isEnabledFor(logging.DEBUG))


def _db_job(system):
    try:
        run_database(config.load(), system)
    except Exception as e:
        log.error("[%s] ERROR: %s", system, e, exc_info=log.isEnabledFor(logging.DEBUG))


def _schedule_all(sched, cfg, initial=False):
    settings = cfg.get("settings") or {}
    tz = settings.get("timezone")
    run_on_start = initial and settings.get("run_on_start", True)
    n = 0
    for sname, s in (cfg.get("systems") or {}).items():
        if s.get("enabled", True) is False:
            continue
        if s.get("type") == "database" or s.get("source_database"):
            sync_cfg = s.get("sync") or {}
            try:
                if sync_cfg.get("cron"):
                    trig = CronTrigger.from_crontab(sync_cfg["cron"], timezone=tz)
                    desc = f"cron '{sync_cfg['cron']}'"
                    first = None
                elif sync_cfg.get("interval"):
                    trig = IntervalTrigger(seconds=parse_interval(sync_cfg["interval"]), timezone=tz)
                    desc = f"cada {sync_cfg['interval']}"
                    first = dt.datetime.now().astimezone() if run_on_start else None
                else:
                    log.warning("[%s] BD origen sin interval ni cron: no se programa", sname)
                    continue
                kw = {"next_run_time": first} if first else {}
                sched.add_job(_db_job, trig, args=[sname], id=f"{sname}:__db__", name=f"{sname} (database)",
                              max_instances=1, coalesce=True, misfire_grace_time=300, replace_existing=True, **kw)
                log.info("Programada BD %s %s", sname, desc)
                n += 1
            except Exception as ex:
                log.error("[%s] no se pudo programar BD: %s", sname, ex)
            continue
        for ename, e in (s.get("endpoints") or {}).items():
            if e.get("enabled", True) is False:
                continue
            try:
                if e.get("cron"):
                    trig = CronTrigger.from_crontab(e["cron"], timezone=tz)
                    desc = f"cron '{e['cron']}'"
                    first = None
                elif e.get("interval"):
                    trig = IntervalTrigger(seconds=parse_interval(e["interval"]), timezone=tz)
                    desc = f"cada {e['interval']}"
                    first = dt.datetime.now().astimezone() if run_on_start else None
                else:
                    log.warning("[%s.%s] sin interval ni cron: no se programa", sname, ename)
                    continue
                kw = {"next_run_time": first} if first else {}
                sched.add_job(_job, trig, args=[sname, ename], id=f"{sname}:{ename}", name=f"{sname}.{ename}",
                              max_instances=1, coalesce=True, misfire_grace_time=300, replace_existing=True, **kw)
                log.info("Programado %s.%s %s", sname, ename, desc)
                n += 1
            except Exception as ex:
                log.error("[%s.%s] no se pudo programar: %s", sname, ename, ex)
    log.info("%s tareas programadas", n)


def run():
    cfg = config.load()
    settings = cfg.get("settings") or {}
    sched = BlockingScheduler(executors={"default": {"type": "threadpool",
                                                     "max_workers": int(settings.get("workers", 8))}},
                              timezone=settings.get("timezone"))
    path = config.config_path()
    state = {"mtime": path.stat().st_mtime if path.exists() else 0}

    def reload_if_changed():
        m = path.stat().st_mtime if path.exists() else 0
        if m != state["mtime"]:
            state["mtime"] = m
            log.info("Configuración modificada, recargando tareas...")
            for j in sched.get_jobs():
                if j.id != RELOAD_ID:
                    j.remove()
            _schedule_all(sched, config.load())

    _schedule_all(sched, cfg, initial=True)
    sched.add_job(reload_if_changed, IntervalTrigger(seconds=int(settings.get("reload_seconds", 30))), id=RELOAD_ID)

    def stop(*_):
        log.info("Deteniendo planificador...")
        sched.shutdown(wait=False)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("APISync daemon iniciado (config: %s)", path)
    sched.start()
