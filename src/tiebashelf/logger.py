# logger.py
import logging
import sys


def setup_logger(name: str = "tieba_spider", level=logging.INFO, stream=None) -> logging.Logger:
    """配置统一的日志器（纯标准库，不依赖 Qt）。

    默认输出到 stderr，保证 stdout 可以只放命令结果或 JSON 数据。
    """
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger  # 避免重复添加 handler

    logger.setLevel(level)

    # 创建控制台处理器
    if stream is None:
        stream = sys.stderr if sys.stderr is not None else sys.stdout
    console_handler = logging.StreamHandler(stream)
    console_handler.setLevel(level)

    # 设置日志格式
    formatter = logging.Formatter(
        fmt='%(asctime)s | %(levelname)-8s | %(filename)s | %(funcName)s:%(lineno)d - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    console_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.propagate = False  # 防止日志传播到 root logger

    return logger


# 全局日志实例（供其他模块导入）
logger: logging.Logger = setup_logger()
