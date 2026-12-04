from types import SimpleNamespace

from .eval_v2_resources import ProcessSampler


def test_samples_selected_process_and_detects_pid_reuse():
    class Process:
        def __init__(self):
            self.created=10
            self.cpu=1
            self.memory=100
        def create_time(self):
            return self.created
        def cpu_times(self):
            return SimpleNamespace(user=self.cpu,system=0)
        def memory_info(self):
            return SimpleNamespace(rss=self.memory)
    process=Process()
    with ProcessSampler([123],interval=100,process_factory=lambda pid:process) as sampler:
        process.cpu=3
        process.memory=200
        sampler.sample()
        process.created=20
        sampler.sample()
    row=sampler.report()["processes"][0]
    assert row["process_lost"] is True
    assert row["cpu_seconds_observed"]==2
    assert row["peak_sampled_rss_bytes"]==200
    assert row["samples"]==2


def test_missing_process_is_not_reported_as_zero_usage():
    def missing(pid):
        raise OSError("process unavailable")
    with ProcessSampler([123],process_factory=missing) as sampler:
        pass
    row=sampler.report()["processes"][0]
    assert row["cpu_seconds_observed"] is None
    assert row["peak_sampled_rss_bytes"] is None
    assert row["process_lost"] is True
