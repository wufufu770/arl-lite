"""arl_lite.core.process

可取消的 stdlib 子进程执行(PR#10 / ARL-02):
- run_process:异步变体,任务取消时 terminate→kill 子进程,不留孤儿扫描器
- run_process_sync:给线程池里的 adapter 用,每 100ms 查一次 should_stop,
  停止即 InterruptedError;超时抛 TimeoutExpired(与 subprocess.run 同口径)

纪律:finally 里的 terminate/kill 是兜底,正常路径靠 communicate 返回。
"""
import asyncio
import subprocess
import time


async def run_process(args, timeout):
    process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        return subprocess.CompletedProcess(args, process.returncode,
                                           stdout.decode(errors="replace"), stderr.decode(errors="replace"))
    finally:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.communicate(), 1)
            except (ProcessLookupError, asyncio.TimeoutError):
                if process.returncode is None:
                    process.kill()
                    await process.communicate()


def run_process_sync(args, timeout, should_stop=lambda: False):
    """For thread-offloaded adapters: drain pipes and check stop every 100ms."""
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        started = time.monotonic()
        try:
            while True:
                if should_stop():
                    raise InterruptedError("scanner stopped")
                if time.monotonic() - started >= timeout:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=0.1)
                    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
