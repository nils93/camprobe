"""Single- and multi-camera benchmark orchestration."""

from camprobe.benchmarking.multi import MultiCameraResult, run_multi_camera
from camprobe.benchmarking.single import run_benchmark

__all__ = ["MultiCameraResult", "run_benchmark", "run_multi_camera"]
