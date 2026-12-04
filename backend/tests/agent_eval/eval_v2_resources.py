"""Optional process measurements during evaluation.

Measurements cover only explicitly selected local PIDs, not the machine or
remote provider. Missing or reused processes stay unknown.
"""
from __future__ import annotations

import threading
import time


class ProcessSampler:
    def __init__(self,pids,interval=1.0,process_factory=None):
        self.pids=tuple(dict.fromkeys(pids))
        self.interval=interval
        if process_factory is None:
            try:
                import psutil
                process_factory=psutil.Process
            except ImportError:
                process_factory=None
        self.factory=process_factory
        self.stop_event=threading.Event()
        self.records={}
        self.thread=None
        self.started=None

    def sample(self):
        for pid, record in self.records.items():
            process=record["process"]
            if process is None or record["lost"]:
                continue
            try:
                if process.create_time()!=record["create_time"]:
                    record["lost"]=True
                    continue
                times=process.cpu_times()
                record["last_cpu_seconds"]=times.user+times.system
                rss=process.memory_info().rss
                record["peak_rss_bytes"]=max(record["peak_rss_bytes"] or 0,rss)
                record["samples"]+=1
            except Exception:
                record["lost"]=True

    def __enter__(self):
        self.started=time.monotonic()
        for pid in self.pids:
            record={"process":None,"create_time":None,"lost":False,
                    "initial_cpu_seconds":None,"last_cpu_seconds":None,
                    "peak_rss_bytes":None,"samples":0}
            try:
                process=self.factory(pid) if self.factory else None
                if process is not None:
                    record["process"]=process
                    record["create_time"]=process.create_time()
            except Exception:
                record["lost"]=True
            self.records[pid]=record
        self.sample()
        for record in self.records.values():
            record["initial_cpu_seconds"]=record["last_cpu_seconds"]
        def collect():
            while not self.stop_event.wait(self.interval):
                self.sample()
        if self.pids:
            self.thread=threading.Thread(target=collect,daemon=True)
            self.thread.start()
        return self

    def __exit__(self,*_):
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self.sample()

    def report(self):
        elapsed=time.monotonic()-self.started
        items=[]
        for pid, record in self.records.items():
            first,last=record["initial_cpu_seconds"],record["last_cpu_seconds"]
            cpu=last-first if first is not None and last is not None and last>=first else None
            items.append({"pid":pid,"create_time":record["create_time"],"samples":record["samples"],
                          "process_lost":record["lost"],"peak_sampled_rss_bytes":record["peak_rss_bytes"],
                          "cpu_seconds_observed":round(cpu,3) if cpu is not None else None,
                          "average_cpu_cores":round(cpu/elapsed,3) if cpu is not None and elapsed>0 and not record["lost"] else None})
        return {"scope":"explicit local processes only","sample_interval_seconds":self.interval,
                "wall_seconds":round(elapsed,3),"processes":items}
