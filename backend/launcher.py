import argparse
import os
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
import uvicorn
from backend.settings import Settings, ROOT
from backend.worker import InstanceLock
from backend.processes import ProcessJob, stop_process

PORT = 8787


def preflight(port,dist):
    if not (dist/'index.html').is_file():
        raise RuntimeError('网页尚未构建：进入 frontend 执行 pnpm install 和 pnpm build')
    try:
        with socket.socket() as sock:
            if os.name == 'nt':
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            sock.bind(('127.0.0.1',port))
    except OSError as exc:
        raise RuntimeError(f'端口 {port} 已被占用；如果工作台已启动，请直接打开 http://127.0.0.1:{port}') from exc


def main():
    parser=argparse.ArgumentParser(description='启动本机选品工作台')
    parser.add_argument('--no-browser',action='store_true')
    parser.add_argument('--api',action='store_true',help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.api:
        uvicorn.run('backend.app:create_app',factory=True,host='127.0.0.1',port=PORT,log_level='warning')
        return
    settings=Settings.load()
    with InstanceLock(settings.web_root/'launcher.lock'):
        preflight(PORT,ROOT/'frontend/dist')
        env=dict(os.environ,PYTHONUTF8='1',PYTHONIOENCODING='utf-8')
        settings.web_root.mkdir(parents=True,exist_ok=True)
        jobs=ProcessJob()
        processes=[]
        try:
            for module,args2 in [('backend.launcher',['--api']),('backend.worker',[])]:
                proc=subprocess.Popen([sys.executable,'-m',module,*args2],cwd=ROOT,env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                processes.append(proc)
                jobs.add(proc)
            for _ in range(40):
                if any(p.poll() is not None for p in processes):
                    raise RuntimeError('服务启动失败，请查看启动日志')
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/health',timeout=1) as response:
                        if response.status==200:
                            break
                except OSError:
                    time.sleep(.25)
            else:
                raise RuntimeError('服务未能及时启动')
            print(f'选品工作台已启动：http://127.0.0.1:{PORT}',flush=True)
            print('保持此窗口运行；按 Ctrl+C 退出。退出会中断尚未完成的任务。',flush=True)
            if not args.no_browser:
                webbrowser.open(f'http://127.0.0.1:{PORT}')
            while all(p.poll() is None for p in processes):
                time.sleep(1)
            raise RuntimeError('服务进程意外退出，请检查后重新启动')
        finally:
            for proc in reversed(processes):
                stop_process(proc)
            jobs.close()


if __name__=='__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('已停止本地服务。')
    except RuntimeError as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(1)
