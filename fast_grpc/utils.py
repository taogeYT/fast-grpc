# -*- coding: utf-8 -*-
import importlib.util
import inspect
import logging
import os
import re
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from typing import (
    Any,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Dict,
    Optional,
    Sequence,
    get_args,
    get_origin,
    get_type_hints,
)

from google.protobuf.json_format import Parse
from google.protobuf.text_format import MessageToString

from fast_grpc.codec import (
    dict_to_message as dict_to_message,
)
from fast_grpc.codec import (
    message_to_pydantic as message_to_pydantic,
)
from fast_grpc.codec import (
    pydantic_to_message as pydantic_to_message,
)

logger = logging.getLogger("fast_grpc.utils")


def import_string(dotted_path):
    try:
        module_path, class_name = dotted_path.rsplit(".", 1)
    except ValueError as err:
        raise ImportError("%s doesn't look like a module path" % dotted_path) from err

    module = import_module(module_path)

    try:
        return getattr(module, class_name)
    except AttributeError as err:
        raise ImportError(
            'Module "%s" does not define a "%s" attribute/class'
            % (module_path, class_name)
        ) from err


def get_project_root_path(mod_name: str) -> str:
    mod = sys.modules.get(mod_name)

    if mod is not None and hasattr(mod, "__file__") and mod.__file__ is not None:
        return os.path.dirname(os.path.abspath(mod.__file__))
    return os.getcwd()


def is_camel_case(name):
    return re.match(r"^(?:[A-Z][a-z]+)*$", name) is not None


def is_snake_case(name):
    if not name:
        return False
    if name[0] == "_" or name[-1] == "_":
        return False
    if any(c.isupper() for c in name):
        return False
    if "__" in name:
        return False
    if not all(c.isalnum() or c == "_" for c in name):
        return False
    if "_" not in name:
        return False
    return True


def camel_to_snake(name):
    """
    Replace uppercase letters with _+lowercase letters, for example "FastGRPC" -> "fast_grpc"
    """
    # 在小写字母和大写字母的边界添加下划线（避免全大写被逐字母拆分）
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name)
    # 将连续的大写字母拆分成单词，但保留整体（如HTTP保持不被逐字母拆分）
    name = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    # 转为小写
    return name.lower()


def snake_to_camel(name):
    parts = name.split("_")
    camel_name = "".join(word.capitalize() for word in parts)
    return camel_name


def load_model_from_file_location(name: str, path: Path) -> Any:
    resolved = str(path.resolve())
    existing = sys.modules.get(name)
    if existing is not None and getattr(existing, "__file__", None) == resolved:
        return existing
    spec = importlib.util.spec_from_file_location(name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module '{name}' from '{path}'")
    proto_module = importlib.util.module_from_spec(spec)
    sys.modules[name] = proto_module
    try:
        spec.loader.exec_module(proto_module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return proto_module


def import_proto_file(proto_path: Path):
    # 获取 proto 文件的基础名称，去掉扩展名
    # base_name = os.path.splitext(os.path.basename(proto_file_path))[0]
    base_name = proto_path.stem

    # # 拼接生成的 Python 文件路径，假设生成的文件名为 base_name_pb2.py
    # pb2_file_path = os.path.join(
    #     os.path.dirname(proto_file_path), f"{base_name}_pb2.py"
    # )
    # pb2_grpc_file_path = os.path.join(
    #     os.path.dirname(proto_file_path), f"{base_name}_pb2_grpc.py"
    # )
    pb2_file_path = proto_path.parent / f"{base_name}_pb2.py"
    pb2_grpc_file_path = proto_path.parent / f"{base_name}_pb2_grpc.py"
    # 检查生成的 Python 文件是否存在
    if not pb2_file_path.exists():
        raise FileNotFoundError(f"生成的 pb2 文件 {pb2_file_path} 不存在。")
    if not pb2_grpc_file_path.exists():
        raise FileNotFoundError(f"生成的 pb2 文件 {pb2_grpc_file_path} 不存在。")

    # 动态加载模块
    _pb2 = load_model_from_file_location(f"{base_name}_pb2", pb2_file_path)
    _pb2_grpc = load_model_from_file_location(
        f"{base_name}_pb2_grpc", pb2_grpc_file_path
    )

    return _pb2, _pb2_grpc


def json_to_message(data, message_cls):
    return Parse(data, message_cls(), ignore_unknown_fields=True)


def message_to_str(message_or_iterator) -> str:
    if isinstance(message_or_iterator, AsyncIterator):
        return "<StreamingMessage(...)>"
    return MessageToString(message_or_iterator, as_one_line=True, force_colon=True)


def get_param_annotation_model(annotation: Any, is_streaming: bool = False) -> Any:
    if annotation is inspect.Signature.empty:
        return None
    if not is_streaming:
        return annotation
    origin_type = get_origin(annotation)
    if (
        origin_type is None
        or not isinstance(origin_type, type)
        or not issubclass(origin_type, AsyncIterable)
    ):
        return None
    args = get_args(annotation)
    return args[0] if args else None


def get_typed_annotation(annotation: Any, _globals: Dict[str, Any]) -> Any:
    if isinstance(annotation, str):
        try:
            return eval(annotation, _globals, _globals)
        except Exception:
            return annotation
    return annotation


def get_typed_signature(call: Callable[..., Any]) -> inspect.Signature:
    signature = inspect.signature(call)
    _globals = getattr(call, "__globals__", {})
    try:
        hints = get_type_hints(call, include_extras=True)
    except (NameError, TypeError, AttributeError):
        hints = None

    typed_params = [
        inspect.Parameter(
            name=param.name,
            kind=param.kind,
            default=param.default,
            annotation=(
                hints[param.name]
                if hints is not None and param.name in hints
                else get_typed_annotation(param.annotation, _globals)
            ),
        )
        for param in signature.parameters.values()
    ]
    return_annotation = (
        hints["return"]
        if hints is not None and "return" in hints
        else get_typed_annotation(signature.return_annotation, _globals)
    )
    return inspect.Signature(typed_params, return_annotation=return_annotation)


def protoc_compile(
    proto: Path,
    python_out: str | Path = ".",
    grpc_python_out: str | Path = ".",
    proto_paths: Optional[Sequence[str | Path]] = None,
    generate_mypy: bool = False,
) -> None:
    """Compile a .proto file or directory of .proto files using grpc_tools.protoc."""
    if importlib.util.find_spec("grpc_tools") is None:
        raise ImportError(
            "Compiling proto files requires grpcio-tools. "
            "Install it with: pip install 'python-fast-grpc[tools]'"
        )
    if not proto.exists():
        raise FileNotFoundError(f"Proto file or directory '{proto}' not found")

    if proto.is_file():
        proto_files = [str(proto)]
        default_include = str(proto.parent)
    else:
        proto_files = sorted(
            str(f) for f in proto.iterdir() if f.is_file() and f.name.endswith(".proto")
        )
        default_include = str(proto)

    if not proto_files:
        return

    Path(python_out).mkdir(parents=True, exist_ok=True)
    Path(grpc_python_out).mkdir(parents=True, exist_ok=True)

    raw_includes: list[str] = []
    if proto_paths is not None:
        raw_includes.extend(str(p) for p in proto_paths)
    raw_includes.append(default_include)
    if not proto.is_absolute():
        raw_includes.append(".")
    deduped_includes = list(dict.fromkeys(raw_includes))

    protoc_args = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"--python_out={python_out}",
        f"--grpc_python_out={grpc_python_out}",
    ]
    if generate_mypy:
        protoc_args.append(f"--mypy_out={python_out}")
    for inc in deduped_includes:
        protoc_args.append(f"-I{inc}")
    protoc_args.extend(proto_files)

    result = subprocess.run(protoc_args, capture_output=True, text=True)
    if result.returncode != 0:
        stderr = result.stderr.strip()
        logger.error(
            f"Command `{' '.join(protoc_args)}` [Err] returncode={result.returncode}"
            + (f" stderr={stderr}" if stderr else "")
        )
        raise RuntimeError(
            f"Protobuf compilation failed: {stderr}"
            if stderr
            else "Protobuf compilation failed"
        )
    logger.info(f"Compiled {proto} success")
