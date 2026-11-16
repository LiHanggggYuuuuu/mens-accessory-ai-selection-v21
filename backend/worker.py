import os
import subprocess
import sys
import time
from backend.settings import Settings, ROOT
from backend.repository import Repository
from backend.processes import ProcessJob, stop_process


class InstanceLock:
    def __init__(self,path):
        self.path,self.file = path,None

    def __enter__(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.file = self.path.open('a+b')
        self.file.seek(0)
        if self.path.stat().st_size == 0:
            self.file.write(b'0')
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.file,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise RuntimeError('已有执行程序在使用此数据目录') from exc
        return self

    def __exit__(self,*args):
        self.file.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(self.file.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            fcntl.flock(self.file,fcntl.LOCK_UN)
        self.file.close()


def supervise(proc,seconds,heartbeat):
    deadline = time.monotonic()+seconds
    try:
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                stop_process(proc)
                return False
            heartbeat()
            time.sleep(min(0.5,max(0.01,deadline-time.monotonic())))
        return True
    finally:
        stop_process(proc)


def run_once(settings,repo):
    task = repo.claim()
    if task is None:
        return False
    tid = task['id']
    env = dict(os.environ,PYTHONUTF8='1',PYTHONIOENCODING='utf-8',
               SELECTION_SOURCE_ROOT=str(settings.source_root),SELECTION_WEB_ROOT=str(settings.web_root))
    job,proc = None,None
    try:
        job = ProcessJob()
        proc = subprocess.Popen([sys.executable,'-m','backend.runner',tid],cwd=ROOT,env=env,
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        job.add(proc)
        complete = supervise(proc,task['params'].get('timeout_minutes',30)*60,lambda:repo.heartbeat(tid))
        if not complete:
            repo.finish(tid,'INTERRUPTED','已达到运行时间上限，部分结果已保留')
        elif repo.get(tid)['status'] == 'RUNNING':
            repo.finish(tid,'FAILED','执行进程退出，未生成完整结果；请查看阶段记录')
    except BaseException:
        if proc:
            stop_process(proc)
        repo.finish(tid,'INTERRUPTED','执行程序中断，已保存部分结果')
        raise
    finally:
        if job:
            job.close()
    return True


def main():
    settings = Settings.load()
    with InstanceLock(settings.web_root/'worker.lock'):
        repo = Repository(settings.db)
        repo.recover()
        while True:
            if not run_once(settings,repo):
                time.sleep(1)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
