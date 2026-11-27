def create_parser(**kwargs):
    from parsers.opencode import OpenCodeParser
    from config import Config, load_config
    env_cfg = load_config()
    timeout = kwargs.get('subprocess_timeout')
    if timeout is None or timeout == Config.subprocess_timeout:
        timeout = env_cfg.subprocess_timeout
    opencode_bin = kwargs.get('opencode_bin')
    if opencode_bin is None or opencode_bin == Config.opencode_bin:
        opencode_bin = env_cfg.opencode_bin
    return OpenCodeParser(timeout=timeout, opencode_bin=opencode_bin)
