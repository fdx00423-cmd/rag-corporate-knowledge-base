"""Scheduled resident supervisor. Restarts workers, preserves epochs and red history."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from vector_soak import write_json
from soak_driver import append, now


def run(config_path):
    root = Path(__file__).resolve().parents[1]
    children, logs = {}, {}
    configuration = json.loads(config_path.read_text(encoding='utf-8-sig'))
    directory = Path(configuration['directory'])
    state = config_path.with_suffix('.status.json')
    try:
        while True:
            if (directory/'STOP').exists():
                break
            if os.name == 'nt':
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
            baseline = directory / 'start.json'
            armed = baseline.exists() and (directory/'START').exists()
            if armed:
                for worker, script, arguments in [
                    ('collector', 'vector_soak.py', ['watch', '--resident', '--directory', str(directory)]),
                    ('driver', 'soak_driver.py', ['--config', str(config_path), '--directory', str(directory)])]:
                    if worker not in children or children[worker].poll() is not None:
                        if worker in children:
                            append(directory / 'resident-errors.jsonl', dict(captured_at=now(), worker=worker,
                                exit_code=children[worker].returncode, reason='worker_exited; historical_failure_not_reset'))
                            logs[worker].close()
                        log = (directory / (worker + '.log')).open('ab')
                        logs[worker]=log
                        children[worker] = subprocess.Popen([sys.executable, '-X', 'utf8', str(root/'scripts'/script), *arguments],
                            cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            write_json(state, dict(checked_at=now(), supervisor_pid=os.getpid(), status='running' if armed else 'armed_waiting_for_epoch',
                directory=str(directory), workers={key:dict(pid=child.pid, exit_code=child.poll()) for key,child in children.items()}))
            time.sleep(5)
    finally:
        for child in children.values():
            if child.poll() is None:
                if os.name=='nt':
                    subprocess.run(['taskkill','/PID',str(child.pid),'/T','/F'],capture_output=True)
                else:
                    child.terminate()
        for log in logs.values():
            log.close()
        if os.name == 'nt':
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    run(parser.parse_args().config)
