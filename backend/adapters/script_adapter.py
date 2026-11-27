import importlib
from typing import Any, Callable


def _load_script_attr(module_path: str, attr_name: str, role: str) -> Callable[..., Any]:
    if not module_path or module_path.startswith(".") or ".." in module_path:
        raise ValueError("Invalid module path")
    try:
        module = importlib.import_module(module_path)
        if not hasattr(module, attr_name):
            raise ValueError(f"Module {module_path} missing {attr_name}()")
        return getattr(module, attr_name)
    except Exception as e:
        raise RuntimeError(f"Failed to load {role} from {module_path}: {e}")


def load_script_parser(module_path: str) -> Callable[..., Any]:
    return _load_script_attr(module_path, "create_parser", "script parser")


def load_script_quota_collector(module_path: str) -> Callable[..., Any]:
    return _load_script_attr(module_path, "collect", "script quota collector")


def load_script_quota_normalizer(module_path: str) -> Callable[..., Any]:
    return _load_script_attr(module_path, "normalize", "script quota normalizer")
