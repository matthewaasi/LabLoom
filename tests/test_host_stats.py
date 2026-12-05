"""Unraid host samples must remain independent and expire promptly."""
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from metrics import collect_metrics
from server import clean, snapshot


class HostStatsTests(unittest.TestCase):
    def test_host_defaults_and_partial_sources(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LABLOOM_HOST_STATS': directory}):
            root = Path(directory)
            record = clean({'kind': 'unraid'})
            self.assertEqual(record['url'], '')
            self.assertEqual(snapshot(record)['status'], 'error')

            (root / 'system').write_text('200 100 8388608 6291456\n')
            metrics, _, _ = collect_metrics(record)
            self.assertEqual(metrics['CPU usage'], '50.0%')
            self.assertEqual(metrics['RAM used'], '2.0 GiB · 25.0%')
            self.assertIsNone(metrics['Intel iGPU Video'])

            (root / 'gpu').write_text('video=0 render=12.25 copy=100 enhance=invalid\n')
            metrics, _, _ = collect_metrics(record)
            self.assertEqual(metrics['Intel iGPU Video'], '0.0%')
            self.assertEqual(metrics['Intel iGPU Render/3D'], '12.2%')

            old = time.time() - 60
            os.utime(root / 'gpu', (old, old))
            metrics, _, _ = collect_metrics(record)
            self.assertIsNone(metrics['Intel iGPU Video'])
            self.assertEqual(metrics['CPU usage'], '50.0%')

    @unittest.skipUnless(shutil.which('bash'), 'the host collector script needs bash')
    def test_host_collector_samples_kernel_files_and_gpu_engines(self):
        import subprocess

        script = Path(__file__).resolve().parents[1] / 'scripts' / 'unraid-host-stats.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / 'proc'
            proc.mkdir()
            (proc / 'stat').write_text('cpu  100 0 100 500 0 0 0 0 0 0\n')
            (proc / 'meminfo').write_text('MemTotal: 8388608 kB\nMemAvailable: 6291456 kB\n')
            (root / 'flock').write_text('#!/bin/sh\nexit 0\n')
            (root / 'intel_gpu_top').write_text("""#!/bin/bash
cat <<'EOF'
[
  {
    "engines": {
      "Video/0": {
        "busy": 4.0,
        "unit": "%"
      },
      "Video/1": {
        "busy": 30.5,
        "unit": "%"
      },
      "Render/3D": {
        "busy": 0.0,
        "unit": "%"
      }
    },
    "clients": {
      "1": {
        "name": "private client"
      }
    }
  }
]
EOF
sleep 8
""")
            for name in ('flock', 'intel_gpu_top'):
                (root / name).chmod(0o755)
            output = root / 'stats'
            env = os.environ | {'PATH': str(root) + ':' + os.environ['PATH'],
                                'LABLOOM_HOST_OUTPUT': str(output), 'LABLOOM_PROC_ROOT': str(proc)}
            with subprocess.Popen(['bash', str(script)], env=env) as process:
                try:
                    deadline = time.monotonic() + 7
                    while not (output / 'gpu').is_file() and time.monotonic() < deadline:
                        time.sleep(.05)
                    sample = dict(item.split('=') for item in (output / 'gpu').read_text().split())
                    self.assertEqual(sample, {'video': '30.5', 'render': '0.0'})
                    (proc / 'stat').write_text('cpu  200 0 100 600 0 0 0 0 0 0\n')
                    while not (output / 'system').is_file() and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertEqual((output / 'system').read_text().split(), ['200', '100', '8388608', '6291456'])
                finally:
                    process.terminate()
                    process.wait(timeout=5)
