#!/usr/bin/env python3
"""analyze_log.py - Part C: turn a raw Wokwi Serial log into job timings.

Usage:
  python3 analyze_log.py normal.log                       # summary per task
  python3 analyze_log.py normal.log --csv normal_jobs.csv # plus per-job table
  python3 analyze_log.py normal.log --window 900 1060     # trace (ms after T0)
  python3 analyze_log.py normal.log stress.log            # compare runs
  python3 analyze_log.py normal.log stress.log --md       # results table for the report
  python3 analyze_log.py normal.log stress.log --plot response.png
  python3 analyze_log.py selftest.log                     # accuracy self-test report
  python3 analyze_log.py fifo.log urgent.log              # Part 3 message logs

Definitions (from the brief):
  start delay   = start - release
  response time = finish - release
  MET if finish <= release + deadline. A job unfinished at its deadline is a
  MISS. A job whose deadline falls after END, without a finish, is
  UNDETERMINED (the run was too short to judge it), so it's reported separately.
  A task registered with deadline 0 has no deadline of its own (e.g. the Link):
  its jobs are timed but never counted as misses.

Response-time analysis inputs (optional CFG lines, written by timing_log.h):
  CFG,TRIGGERS_<task>,<src1>+<src2>  a message-driven task runs once per job of
                                     each source (e.g. LINK and GATE per STATUS
                                     and TRAIN message)
  CFG,MINGAP_<task>,<ms>             minimum gap between a sporadic task's events
  CFG,BLOCKED_<task>,<ms>            time each job spends blocked by design (the
                                     Link's transmission), left out of measured C
  Without them, an event-driven task is assumed to recur once per deadline.

Two log formats are read:
  1. The team sketch (part2/sketch.ino): a '# NORMAL, STATUS_C=5 ms, run=3000 ms,
     FIFO, lost=0' header, then 'time_us,event,task,job' lines with REL, START,
     FIN and DROP. URGENT/ROUTINE lines follow a message (job = message ID), and
     LINK START/FIN bracket its transmission. Times are already relative to the
     test start. The task table comes from REPO_TASKS below (the README's table),
     with StatusReporter's C taken from the header.
  2. timing_log.h (T, M, TASK, CFG and END lines), described below.

Part 3 (message) lines, written by timing_log.h's logMsg*():
  M,<t_us>,GEN|SEL|DONE,<U|R>,<msg_id>
  GEN  = sender event timestamp (the message's event time)
  SEL  = link selected the message and started transmitting it
  DONE = receiver completed the required action
  end-to-end response = DONE - GEN. An urgent message misses if it has no DONE
  by GEN + URGENT_D_MS.
"""
import argparse
import copy
import csv
import math
import re
import sys
from collections import defaultdict

# Task table for logs from part2/sketch.ino, which do not describe their tasks.
# Same values as the README task table. Deadline 0 = no deadline of its own:
# TrainSensor, Link and GateCtrl are judged through the URGENT end-to-end time.
REPO_TASKS = {
    "GATE":   dict(prio=5, period_ms=0,   deadline_ms=0,   exec_ms=2.0),
    "TRAIN":  dict(prio=4, period_ms=0,   deadline_ms=0,   exec_ms=1.0),
    "LINK":   dict(prio=3, period_ms=0,   deadline_ms=0,   exec_ms=0.5),
    "STATUS": dict(prio=2, period_ms=100, deadline_ms=100, exec_ms=5.0),
    "DIAG":   dict(prio=1, period_ms=200, deadline_ms=200, exec_ms=40.0),
}
REPO_CFG = {"CLOCK": "esp_timer_get_time_us", "T0_US": "0", "TX_MS": "10", "URGENT_D_MS": "50",
            "TRIGGERS_GATE": "STATUS+TRAIN", "TRIGGERS_LINK": "STATUS+TRAIN",
            "MINGAP_TRAIN": "1000"}
REPO_SETTLE_MS = 450   # the sketch prints its log 450 ms after the last release
REPO_LINE = re.compile(r"^(-?\d+),(REL|START|FIN|DROP),([A-Z_]+),(\d+)$")
REPO_MSG = {"URGENT": "U", "ROUTINE": "R"}
REPO_MSG_EV = {"REL": "GEN", "FIN": "DONE", "DROP": "DROP"}


def parse_repo_header(line, cfg):
    """'# NORMAL, STATUS_C=5 ms, run=3000 ms, FIFO, lost=0' -> cfg entries."""
    for tok in line.lstrip("#").split(","):
        tok = tok.strip()
        if "=" in tok:
            k, v = tok.split("=", 1)
            cfg[f"HDR_{k.strip().upper()}"] = v.split()[0]
        elif tok.upper() in ("NORMAL", "STRESS"):
            cfg["WORKLOAD"] = tok.lower()
        elif tok:
            cfg["POLICY"] = tok.upper().replace("-", "_")


def parse(path):
    cfg, tasks, events, msgs, selftest = {}, {}, [], [], []
    end_us = dropped = None
    repo = False
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            m = REPO_LINE.match(line)
            if m:
                repo = True
                t, ev, task, job = int(m[1]), m[2], m[3], int(m[4])
                if task in REPO_MSG:
                    msgs.append((t, REPO_MSG_EV[ev], REPO_MSG[task], job))
                    continue
                if task == "LINK" and ev == "START":
                    msgs.append((t, "SEL", None, job))   # LINK job = message ID
                events.append((t, "STA" if ev == "START" else ev, task, job))
                continue
            if line.startswith("#"):
                parse_repo_header(line, cfg)
                continue
            m = re.match(r"Tick rate:\s*(\d+)\s*Hz", line)
            if m:
                cfg["TICK_HZ"] = m[1]
                continue
            p = [x.strip() for x in line.split(",")]
            tag = p[0]
            try:
                if tag == "CFG" and len(p) >= 3:
                    cfg[p[1]] = p[2]
                elif tag == "TASK" and len(p) >= 6:
                    tasks[p[1]] = dict(prio=int(p[2]), period_ms=int(p[3]),
                                       deadline_ms=int(p[4]), exec_ms=float(p[5]))
                elif tag == "T" and len(p) >= 5:
                    events.append((int(p[1]), p[2], p[3], int(p[4])))
                elif tag == "M" and len(p) >= 5:
                    msgs.append((int(p[1]), p[2], p[3], int(p[4])))
                elif tag == "SELFTEST" and len(p) >= 2:
                    selftest.append(p[1:])
                elif tag == "END" and len(p) >= 3:
                    end_us, dropped = int(p[1]), int(p[2])
            except ValueError:
                pass  # boot messages or a garbled line: ignore it
    if repo:
        cls = {mid: c for _, _, c, mid in msgs if c}
        msgs = [(t, ev, c or cls.get(mid, "?"), mid) for t, ev, c, mid in msgs]
    if repo and not tasks:
        tasks = copy.deepcopy(REPO_TASKS)
        if "HDR_STATUS_C" in cfg:
            tasks["STATUS"]["exec_ms"] = float(cfg["HDR_STATUS_C"])
        cfg = {**REPO_CFG, **cfg}
        if "HDR_RUN" in cfg:
            cfg["RUN_MS"] = cfg["HDR_RUN"]
            end_us = (int(cfg["HDR_RUN"]) + REPO_SETTLE_MS) * 1000
        if "HDR_LOST" in cfg:
            dropped = int(cfg["HDR_LOST"])
    events.sort(key=lambda e: e[0])
    msgs.sort(key=lambda e: e[0])
    return cfg, tasks, events, msgs, selftest, end_us, dropped


def analyse(path):
    cfg, tasks, events, msgs, selftest, end_us, dropped = parse(path)
    if not (events or msgs or selftest):
        sys.exit(f"{path}: no T, M or SELFTEST lines found")
    last = max([e[0] for e in events] + [m[0] for m in msgs] + [0])
    if end_us is None and (events or msgs):
        print(f"WARNING {path}: no END line, using the last event as the end of the run")
        end_us = last

    jobs = defaultdict(dict)
    for t, ev, task, job in events:
        if ev in jobs[(task, job)]:
            print(f"WARNING duplicate {ev} for {task}#{job}")
        jobs[(task, job)][ev] = t

    rows = []
    for (task, job), d in sorted(jobs.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if task not in tasks:
            print(f"WARNING unknown task {task}")
            continue
        rel, sta, fin = d.get("REL"), d.get("STA"), d.get("FIN")
        if rel is None:
            if tasks[task]["period_ms"] or tasks[task]["deadline_ms"]:
                print(f"WARNING {task}#{job} has no REL")
            continue   # message-driven jobs are timed through their message
        dl = rel + tasks[task]["deadline_ms"] * 1000
        if tasks[task]["deadline_ms"] == 0:
            status = "NO_DEADLINE"
        elif fin is not None:
            status = "MET" if fin <= dl else "MISS"
        elif end_us >= dl:
            status = "MISS_UNFINISHED"
        else:
            status = "UNDETERMINED"
        rows.append(dict(task=task, job=job, release_us=rel, start_us=sta, finish_us=fin,
                         deadline_us=dl,
                         start_delay_ms=None if sta is None else (sta - rel) / 1000,
                         response_ms=None if fin is None else (fin - rel) / 1000,
                         status=status))
    return dict(path=path, cfg=cfg, tasks=tasks, events=events, msgs=msgs, selftest=selftest,
                end_us=end_us, dropped=dropped, rows=rows)


# ---- response-time analysis (theoretical bound to compare with observed) -----
def measured_exec(r):
    """Per task, the smallest observed (finish - start) in ms, minus any designed
    blocking (CFG BLOCKED_<task>). The smallest one is a job that ran without
    being preempted, so it estimates the real C including logging and loop
    overhead."""
    c = defaultdict(list)
    for row in r["rows"]:
        if row["start_us"] is not None and row["finish_us"] is not None:
            c[row["task"]].append((row["finish_us"] - row["start_us"]) / 1000)
    return {t: max(0.0, min(v) - float(r["cfg"].get(f"BLOCKED_{t}", 0))) for t, v in c.items()}


RTA_LIMIT_MS = 10000  # give up on a task without a deadline once R passes this


def rates(tasks, cfg):
    """Per task, the list of minimum inter-arrival times (ms) of whatever releases
    it: its own period, CFG MINGAP_<task>, or one entry per source in
    CFG TRIGGERS_<task> (a message-driven task runs once per source job).
    Fallback for an event-driven task: once per deadline (pessimistic)."""
    def own(name):
        t = tasks[name]
        if t["period_ms"]:
            return t["period_ms"]
        if f"MINGAP_{name}" in cfg:
            return float(cfg[f"MINGAP_{name}"])
        return t["deadline_ms"] or None
    out = {}
    for name in tasks:
        srcs = cfg.get(f"TRIGGERS_{name}")
        if srcs:
            out[name] = [own(s) for s in srcs.split("+") if s in tasks]
        else:
            out[name] = [own(name)]
        if None in out[name] or not out[name]:
            raise SystemExit(f"RTA: no period, MINGAP, TRIGGERS or deadline for {name}")
    return out


def rta(tasks, cfg, exec_override=None):
    """Classic fixed-priority response-time analysis:
        R = C_i + sum over higher-priority j, over each release source of j,
                  of ceil(R / T_src) * C_j
    Assumptions (state them in the report): one core, no blocking from shared
    resources, zero context-switch/logging overhead, all tasks released together
    (critical instant). C is CPU time only: a task blocked in a delay (the Link's
    10 ms transmission) adds no interference.
    Returns {task: bound_ms, or None if R exceeds the deadline (unschedulable)}."""
    out = {}
    C = {n: (exec_override or {}).get(n, t["exec_ms"]) for n, t in tasks.items()}
    T = rates(tasks, cfg)
    for name, s in tasks.items():
        limit = s["deadline_ms"] or RTA_LIMIT_MS
        hp = [(p, C[n]) for n, t in tasks.items() if n != name and t["prio"] > s["prio"]
              for p in T[n]]
        r = C[name] + sum(c for _, c in hp)
        for _ in range(1000):
            nxt = C[name] + sum(math.ceil(r / p - 1e-9) * c for p, c in hp)
            if abs(nxt - r) < 1e-9 or nxt > limit:
                r = nxt
                break
            r = nxt
        out[name] = r if r <= limit else None
    return out


def task_stats(r):
    by_task = defaultdict(list)
    for row in r["rows"]:
        by_task[row["task"]].append(row)
    stats = {}
    for task in r["tasks"]:
        rs = by_task.get(task, [])
        judged = [x for x in rs if x["status"] not in ("UNDETERMINED", "NO_DEADLINE")]
        done = [x for x in rs if x["response_ms"] is not None]
        sd = [x["start_delay_ms"] for x in rs if x["start_delay_ms"] is not None]
        resp = [x["response_ms"] for x in done]
        stats[task] = dict(
            judged=len(judged), done=len(done), undet=sum(x["status"] == "UNDETERMINED" for x in rs),
            max_sd=max(sd) if sd else None,
            mean_resp=sum(resp) / len(resp) if resp else None,
            max_resp=max(resp) if resp else None,
            miss=sum(x["status"].startswith("MISS") for x in rs))
    return stats


def summary(r):
    print(f"\n=== {r['path']} ===")
    cfg = r["cfg"]
    hz = cfg.get("TICK_HZ")
    if hz:
        print(f"Tick rate {hz} Hz -> 1 tick = {1000 / int(hz):g} ms "
              f"(ms = ticks x 1000 / {hz}); timestamps use the {cfg.get('CLOCK', '?')} clock")
    for k in ("WORKLOAD", "POLICY", "RUN_MS", "ITERS_PER_MS"):
        if k in cfg:
            print(f"{k} = {cfg[k]}")
    if r["dropped"]:
        print(f"WARNING: {r['dropped']} log records dropped (queue full). Results incomplete.")
    if r["selftest"]:
        selftest_report(r)
    if r["rows"]:
        job_summary(r)
    if r["msgs"]:
        msg_summary(r)


def job_summary(r):
    bound = rta(r["tasks"], r["cfg"])
    cm = measured_exec(r)
    bound_m = rta(r["tasks"], r["cfg"], cm)
    stats = task_stats(r)
    util = sum(s["exec_ms"] / p for n, s in r["tasks"].items() for p in rates(r["tasks"], r["cfg"])[n])
    print(f"CPU utilisation (event-driven tasks at their maximum rate): {util:.3f}")
    hdr = f"{'task':8} {'prio':>4} {'T(ms)':>6} {'D(ms)':>6} {'judged':>6} {'done':>5} " \
          f"{'maxStartDelay':>13} {'meanResp':>9} {'maxResp':>8} {'RTAnom':>8} {'Cmeas':>7} {'RTAmeas':>8} {'miss':>5} {'undet':>5}"
    print(hdr)
    print("-" * len(hdr))
    f = lambda v: "-" if v is None else f"{v:.3f}"
    for task, spec in sorted(r["tasks"].items(), key=lambda kv: -kv[1]["prio"]):
        s = stats[task]
        b, bm = bound[task], bound_m[task]
        print(f"{task:8} {spec['prio']:>4} {spec['period_ms'] or 'event':>6} {spec['deadline_ms'] or '-':>6} "
              f"{s['judged']:>6} {s['done']:>5} {f(s['max_sd']):>13} "
              f"{f(s['mean_resp']):>9} {f(s['max_resp']):>8} {'>D' if b is None else f(b):>8} "
              f"{f(cm.get(task)):>7} {'>D' if bm is None else f(bm):>8} "
              f"{s['miss']:>5} {s['undet']:>5}")
    print("judged  = jobs with a known deadline outcome (tasks without a deadline show 0)")
    print("RTAnom  = response-time analysis bound with the task table's nominal C (ms)")
    print("Cmeas   = smallest observed finish-start (a non-preempted job's real C, ms)")
    print("RTAmeas = the same analysis using Cmeas. '>D' = analysis says it may miss.")
    for row in r["rows"]:
        if row["status"].startswith("MISS"):
            resp = "unfinished at deadline" if row["response_ms"] is None else f"response {row['response_ms']:.3f} ms"
            print(f"  MISS {row['task']}#{row['job']}: {resp}")
    preemptions(r)


def selftest_report(r):
    """Accuracy checks printed by sketch.ino with SELF_TEST 1."""
    print("Self-test (accuracy of the measurement setup):")
    hz = int(r["cfg"].get("TICK_HZ", 1000))
    for p in r["selftest"]:
        try:
            if p[0] == "BURN_MS":
                want, got = int(p[1]) * 1000, int(p[3])
                print(f"  burnMs({p[1]:>2}) took {got / 1000:8.3f} ms  error {100 * (got - want) / want:+.2f} %")
            elif p[0] == "VTASKDELAY_100MS":
                got = int(p[2])
                print(f"  vTaskDelay(100 ms) blocked {got / 1000:8.3f} ms  error {100 * (got - 100000) / 100000:+.2f} %")
            elif p[0] == "TICKS_IN_1S":
                got = int(p[1])
                print(f"  ticks in 1 s of the us clock: {got} (expected {hz}, "
                      f"so 1 tick = {1000 / got:.4f} ms measured vs {1000 / hz:g} ms nominal)")
        except (ValueError, IndexError):
            pass


def preemptions(r):
    """Evidence of preemption: a higher-priority job STARTS while a lower-priority
    job is between its STA and FIN (started, not finished, so still ready)."""
    prio = {t: s["prio"] for t, s in r["tasks"].items()}
    starts = [(t, task, job) for t, ev, task, job in r["events"] if ev == "STA"]
    found = []
    for row in r["rows"]:
        if row["start_us"] is None or row["finish_us"] is None:
            continue
        for t, task, job in starts:
            if row["start_us"] < t < row["finish_us"] and prio.get(task, 0) > prio[row["task"]]:
                found.append((t, task, job, row["task"], row["job"]))
    print(f"Preemptions observed: {len(found)}")
    for t, hi, hj, lo, lj in found[:5]:
        print(f"  t={(t - t0(r)) / 1000:.3f} ms: {hi}#{hj} started while {lo}#{lj} unfinished")


def t0(r):
    if "T0_US" in r["cfg"]:
        return int(r["cfg"]["T0_US"])
    firsts = [x[0] for x in (r["events"][:1] + r["msgs"][:1])]
    return min(firsts) if firsts else 0


def window(r, a_ms, b_ms):
    base = t0(r)
    print(f"\nTrace {a_ms}-{b_ms} ms after T0 (T0 = {base} us):")
    for t, ev, task, job in sorted(r["events"] + r["msgs"]):
        rel = (t - base) / 1000
        if a_ms <= rel <= b_ms:
            print(f"  {rel:10.3f} ms  {ev:4}  {task}#{job}")


# ---- Part 3: messages ---------------------------------------------------------
def msg_rows(r):
    base = t0(r)
    d_ms = int(r["cfg"].get("URGENT_D_MS", 0)) or None
    m = defaultdict(dict)
    cls = {}
    for t, ev, c, mid in r["msgs"]:
        m[mid][ev] = t
        if c:
            cls[mid] = c
    rows = []
    for mid, d in m.items():
        gen, sel, done = d.get("GEN"), d.get("SEL"), d.get("DONE")
        if gen is None:
            print(f"WARNING message {mid} has no GEN")
            continue
        status = ""
        if mid not in cls:
            continue   # selected by the link but never generated in this log
        if cls[mid] == "U" and d_ms:
            dl = gen + d_ms * 1000
            if done is not None:
                status = "MET" if done <= dl else "MISS"
            else:
                status = "MISS_UNFINISHED" if r["end_us"] >= dl else "UNDETERMINED"
        rows.append(dict(id=mid, cls=cls[mid], gen_ms=(gen - base) / 1000,
                         sel_ms=None if sel is None else (sel - base) / 1000,
                         done_ms=None if done is None else (done - base) / 1000,
                         wait_ms=None if sel is None else (sel - gen) / 1000,
                         e2e_ms=None if done is None else (done - gen) / 1000,
                         status=status, _sel=sel, _gen=gen))
    return rows


def msg_summary(r):
    cfg = r["cfg"]
    rows = msg_rows(r)
    print(f"Messages: policy {cfg.get('POLICY', '?')}, transmission {cfg.get('TX_MS', '?')} ms, "
          f"urgent deadline {cfg.get('URGENT_D_MS', '?')} ms")
    order = sorted([x for x in rows if x["done_ms"] is not None], key=lambda x: x["done_ms"])
    print("Delivery order: " + " -> ".join(f"{x['cls']}{x['id']}" for x in order))
    f = lambda v: "-" if v is None else f"{v:.3f}"
    print(f"  {'msg':>6} {'gen(ms)':>9} {'sel(ms)':>9} {'done(ms)':>9} {'wait':>8} {'e2e':>8} status")
    for x in sorted(rows, key=lambda x: x["gen_ms"]):
        print(f"  {x['cls'] + str(x['id']):>6} {f(x['gen_ms']):>9} {f(x['sel_ms']):>9} {f(x['done_ms']):>9} "
              f"{f(x['wait_ms']):>8} {f(x['e2e_ms']):>8} {x['status']}")
    for c, name in (("U", "urgent"), ("R", "routine")):
        e = [x["e2e_ms"] for x in rows if x["cls"] == c and x["e2e_ms"] is not None]
        if e:
            print(f"  {name}: {len(e)} delivered, mean e2e {sum(e) / len(e):.3f} ms, max {max(e):.3f} ms")
    drops = sorted({mid for _, ev, _, mid in r["msgs"] if ev == "DROP"})
    if drops:
        print(f"  dropped (queue full): {', '.join(str(i) for i in drops)}")
    miss = [x for x in rows if x["status"].startswith("MISS")]
    print(f"  urgent deadline misses: {len(miss)}" + (" (" + ", ".join(f"U{x['id']}" for x in miss) + ")" if miss else ""))
    # Brief, Part 3.3: show a point where an urgent and a routine message both wait.
    for x in sorted([y for y in rows if y["_sel"] is not None], key=lambda y: y["_sel"]):
        waiting = [y for y in rows if y["_gen"] <= x["_sel"] and (y["_sel"] is None or y["_sel"] >= x["_sel"])]
        if {"U", "R"} <= {y["cls"] for y in waiting}:
            names = ", ".join(f"{y['cls']}{y['id']}" for y in sorted(waiting, key=lambda y: y["_gen"]))
            print(f"  contention at {x['sel_ms']:.3f} ms: waiting {names} -> link chose {x['cls']}{x['id']}")


def msg_compare(results):
    runs = [r for r in results if r["msgs"]]
    if len(runs) < 2 or len({r["cfg"].get("POLICY") for r in runs}) < 2:
        return   # only runs of different policies share message IDs and timing
    print("\n=== Message comparison (matched by ID, e2e ms) ===")
    tabs = [{x["id"]: x for x in msg_rows(r)} for r in runs]
    names = [r["cfg"].get("POLICY", r["path"]) for r in runs]
    print(f"  {'msg':>6} " + " ".join(f"{n:>14}" for n in names))
    for mid in sorted(set().union(*tabs), key=lambda i: min(t[i]["gen_ms"] for t in tabs if i in t)):
        c = next(t[mid]["cls"] for t in tabs if mid in t)
        cells = []
        for t in tabs:
            x = t.get(mid)
            cells.append("-" if not x or x["e2e_ms"] is None else f"{x['e2e_ms']:.3f}{'*' if x['status'].startswith('MISS') else ''}")
        print(f"  {c + str(mid):>6} " + " ".join(f"{v:>14}" for v in cells))
    print("  * = urgent deadline miss")


# ---- report helpers ------------------------------------------------------------
def md_table(results):
    """Markdown results table in the layout used by partC_report_draft.md."""
    runs = [r for r in results if r["rows"]]
    if not runs:
        return
    names = [r["cfg"].get("WORKLOAD", r["path"]).capitalize() for r in runs]
    head = "| Task | Prio | T (ms) | D (ms) | RTA bound, measured C (ms) | " + " | ".join(
        f"{n}: jobs | {n}: max resp (ms) | {n}: misses" for n in names) + " |"
    print("\n" + head)
    print("|" + "---|" * (head.count("|") - 1))
    stats = [task_stats(r) for r in runs]
    bounds = [rta(r["tasks"], r["cfg"], measured_exec(r)) for r in runs]
    for task, spec in sorted(runs[0]["tasks"].items(), key=lambda kv: -kv[1]["prio"]):
        b = " / ".join("> D" if bd.get(task) is None else f"{bd[task]:.2f}" for bd in bounds)
        cells = []
        for s in stats:
            st = s.get(task, {})
            mr = st.get("max_resp")
            cells += [str(st.get("judged", "-")), "-" if mr is None else f"{mr:.3f}", str(st.get("miss", "-"))]
        print(f"| {task} | {spec['prio']} | {spec['period_ms'] or 'event'} | {spec['deadline_ms'] or '-'} | {b} | "
              + " | ".join(cells) + " |")
    if all(r["msgs"] for r in runs):
        cells = []
        for r in runs:
            u = [x for x in msg_rows(r) if x["cls"] == "U"]
            e = [x["e2e_ms"] for x in u if x["e2e_ms"] is not None]
            cells += [str(len(u)), f"{max(e):.3f}" if e else "-",
                      str(sum(x["status"].startswith("MISS") for x in u))]
        print(f"| Urgent alert, end-to-end | - | event | {runs[0]['cfg'].get('URGENT_D_MS', '-')} | - | "
              + " | ".join(cells) + " |")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--csv", help="write per-job table (first log only)")
    ap.add_argument("--window", nargs=2, type=float, metavar=("START_MS", "END_MS"))
    ap.add_argument("--plot", help="save a response-time chart (PNG), needs matplotlib")
    ap.add_argument("--md", action="store_true", help="print the results table as Markdown")
    a = ap.parse_args()
    results = [analyse(p) for p in a.logs]
    for r in results:
        summary(r)
        if a.window:
            window(r, *a.window)
    msg_compare(results)
    if a.md:
        md_table(results)
    if a.csv:
        if not results[0]["rows"]:
            print("No job rows to write to CSV")
        else:
            with open(a.csv, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(results[0]["rows"][0].keys()))
                w.writeheader()
                w.writerows(results[0]["rows"])
            print(f"\nWrote {a.csv}")
    if a.plot:
        plot([r for r in results if r["rows"]], a.plot)


def plot(results, out):
    """One panel per task: response time of each job vs its release time,
    one series per log (e.g. normal vs stress), with the deadline as a dashed line."""
    if not results:
        print("No job data to plot")
        return
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    tasks = sorted(results[0]["tasks"].items(), key=lambda kv: -kv[1]["prio"])
    fig, axes = plt.subplots(len(tasks), 1, figsize=(8, 2.4 * len(tasks)), squeeze=False)
    for ax, (task, spec) in zip(axes[:, 0], tasks):
        for r in results:
            base = t0(r)
            pts = [((x["release_us"] - base) / 1000, x["response_ms"])
                   for x in r["rows"] if x["task"] == task and x["response_ms"] is not None]
            label = r["cfg"].get("WORKLOAD", r["path"])
            if pts:
                ax.plot(*zip(*pts), marker="o", ms=3, lw=1, label=label)
        if spec["deadline_ms"]:
            ax.axhline(spec["deadline_ms"], ls="--", color="red", lw=1, label="deadline")
        ax.set_title(f"{task} (priority {spec['prio']})", fontsize=10, loc="left")
        ax.set_ylabel("response (ms)")
        ax.legend(fontsize=8, loc="upper right")
    axes[-1, 0].set_xlabel("release time (ms after T0)")
    fig.tight_layout()
    fig.savefig(out, dpi=150)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
