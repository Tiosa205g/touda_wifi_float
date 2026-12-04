import logging
from logging.handlers import RotatingFileHandler
import sys
import os


def is_source() -> bool:
    """检测是否为源码运行（而非 Nuitka 打包 exe）"""
    return sys.argv[0].endswith('.py')


# 兼容旧名称
_is_source = is_source


def get_main_program_directory():
    """获取主程序入口文件所在的目录"""
    if is_source():
        # Python 环境
        main_path = sys.argv[0]
        if not os.path.isabs(main_path):
            main_path = os.path.abspath(main_path)
    else:
        # 打包后的环境
        main_path = sys.executable

    return os.path.dirname(main_path)


# Configure logging on import
def setup_logging(log_level=logging.INFO):
    root = logging.getLogger()
    if root.handlers:
        return root

    root.setLevel(log_level)

    last_fname = os.path.join(get_main_program_directory(), 'last.log')

    # Formatter: [YYYY-MM-DD HH:MM:SS][LEVEL] message
    fmt = logging.Formatter('[%(asctime)s][%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

    # 轮转日志（单文件 2MB，最多保留 3 份历史，避免长挂撑爆磁盘并保留上次崩溃现场）
    fh2 = RotatingFileHandler(
        last_fname, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8'
    )
    fh2.setLevel(log_level)
    fh2.setFormatter(fmt)
    root.addHandler(fh2)

    # Console handler
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(log_level)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    # Unhandled exception hook
    def handle_exception(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            # let default handler print the KeyboardInterrupt
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logging.critical('Uncaught exception', exc_info=(exc_type, exc_value, exc_traceback))

    sys.excepthook = handle_exception

    return root


# Initialize logging immediately on import
logger = setup_logging()

