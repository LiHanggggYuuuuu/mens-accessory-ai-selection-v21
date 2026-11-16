import sys
from backend.repository import Repository
from backend.settings import Settings
from backend.services.selection_service import run_selection


def main():
    settings = Settings.load()
    repo = Repository(settings.db)
    tid = sys.argv[1]
    task = repo.get(tid)
    if not task or task['status'] != 'RUNNING':
        return 1
    try:
        repo.event(tid,'开始执行；结果与历史输入分开保存')
        status = run_selection(settings,task,repo)
        repo.finish(tid,status,'部分输入或外部服务未完成，请查看执行记录' if status in ('PARTIAL','FAILED') else None)
    except Exception as exc:
        # Never return raw exceptions from external libraries: they may contain credentials.
        repo.event(tid,f'执行异常：{type(exc).__name__}；请检查输入数据或来源配置')
        repo.finish(tid,'FAILED','执行未完成，请查看阶段记录；历史数据未被修改')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
