# -*- coding: utf-8 -*-
import types
import typing
from collections.abc import Sequence
from datetime import datetime
from enum import IntEnum
from typing import Annotated, Any, TypeVar, get_args, get_origin
from uuid import UUID

from google.protobuf import message_factory
from google.protobuf.descriptor import FieldDescriptor, OneofDescriptor
from google.protobuf.message import Message
from pydantic import BaseModel

TModel = TypeVar("TModel", bound=BaseModel)

_TIMESTAMP_FULL_NAME = "google.protobuf.Timestamp"

_INT_FIELD_TYPES = frozenset(
    {
        FieldDescriptor.TYPE_INT32,
        FieldDescriptor.TYPE_INT64,
        FieldDescriptor.TYPE_UINT32,
        FieldDescriptor.TYPE_UINT64,
        FieldDescriptor.TYPE_SINT32,
        FieldDescriptor.TYPE_SINT64,
        FieldDescriptor.TYPE_FIXED32,
        FieldDescriptor.TYPE_FIXED64,
        FieldDescriptor.TYPE_SFIXED32,
        FieldDescriptor.TYPE_SFIXED64,
    }
)

_FLOAT_FIELD_TYPES = frozenset(
    {
        FieldDescriptor.TYPE_FLOAT,
        FieldDescriptor.TYPE_DOUBLE,
    }
)


def _is_union_origin(origin: Any) -> bool:
    return origin is typing.Union or origin is types.UnionType


def _unwrap_annotated_type(ann: Any) -> Any:
    while get_origin(ann) is Annotated:
        ann = get_args(ann)[0]
    return ann


def _annotation_accepts_none(ann: Any) -> bool:
    ann = _unwrap_annotated_type(ann)
    if ann is type(None):
        return True
    origin = get_origin(ann)
    if _is_union_origin(origin):
        return any(_annotation_accepts_none(arg) for arg in get_args(ann))
    return False


def _match_model_in_candidates(
    candidates: list[type[BaseModel]], message_name: str | None
) -> type[BaseModel] | None:
    if not candidates:
        return None
    if message_name is None or len(candidates) == 1:
        return candidates[0]
    from fast_grpc.schema import generate_type_name

    for cls in candidates:
        if generate_type_name(cls) == message_name or cls.__name__ == message_name:
            return cls
    return candidates[0]


def _collect_models(ann: Any, out: list[type[BaseModel]]) -> None:
    ann = _unwrap_annotated_type(ann)
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        out.append(ann)
        return
    origin = get_origin(ann)
    if _is_union_origin(origin):
        for arg in get_args(ann):
            if arg is not type(None):
                _collect_models(arg, out)


def _collect_enums(ann: Any, out: list[type[IntEnum]]) -> None:
    ann = _unwrap_annotated_type(ann)
    if isinstance(ann, type) and issubclass(ann, IntEnum):
        out.append(ann)
        return
    origin = get_origin(ann)
    if _is_union_origin(origin):
        for arg in get_args(ann):
            if arg is not type(None):
                _collect_enums(arg, out)


def _extract_target_enum(ann: Any, enum_name: str | None) -> type[IntEnum] | None:
    if ann is None:
        return None
    candidates: list[type[IntEnum]] = []
    _collect_enums(ann, candidates)
    if not candidates:
        return None
    if enum_name is None or len(candidates) == 1:
        return candidates[0]
    for cls in candidates:
        if cls.__name__ == enum_name:
            return cls
    return candidates[0]


def _extract_target_model(ann: Any, message_name: str | None) -> type[BaseModel] | None:
    if ann is None:
        return None
    candidates: list[type[BaseModel]] = []
    _collect_models(ann, candidates)
    return _match_model_in_candidates(candidates, message_name)


def _extract_seq_element_model(
    ann: Any, message_name: str | None
) -> type[BaseModel] | None:
    if ann is None:
        return None
    ann = _unwrap_annotated_type(ann)
    origin = get_origin(ann)
    if _is_union_origin(origin):
        for arg in get_args(ann):
            if arg is not type(None):
                found = _extract_seq_element_model(arg, message_name)
                if found is not None:
                    return found
        return None
    if (
        isinstance(origin, type)
        and issubclass(origin, Sequence)
        and not issubclass(origin, (str, bytes))
    ):
        args = get_args(ann)
        if args:
            return _extract_target_model(args[0], message_name)
    return None


def _extract_map_value_model(
    ann: Any, message_name: str | None
) -> type[BaseModel] | None:
    if ann is None:
        return None
    ann = _unwrap_annotated_type(ann)
    origin = get_origin(ann)
    if _is_union_origin(origin):
        for arg in get_args(ann):
            if arg is not type(None):
                found = _extract_map_value_model(arg, message_name)
                if found is not None:
                    return found
        return None
    if isinstance(origin, type) and issubclass(origin, dict):
        args = get_args(ann)
        if len(args) == 2:
            return _extract_target_model(args[1], message_name)
    return None


def _is_repeated_field(field: FieldDescriptor) -> bool:
    is_rep = getattr(field, "is_repeated", None)
    if is_rep is not None:
        return bool(is_rep)
    return bool(
        getattr(field, "label", None) == getattr(FieldDescriptor, "LABEL_REPEATED", 3)
    )


def _is_map_field(field: FieldDescriptor) -> bool:
    return bool(
        _is_repeated_field(field)
        and field.type == FieldDescriptor.TYPE_MESSAGE
        and field.message_type is not None
        and field.message_type.GetOptions().map_entry
    )


def _is_real_oneof(oneof: OneofDescriptor) -> bool:
    if len(oneof.fields) == 1:
        only_field = oneof.fields[0]
        if (
            getattr(only_field, "proto3_optional", False)
            or oneof.name == f"_{only_field.name}"
        ):
            return False
    return True


def _get_source_value(
    source: BaseModel | dict[str, Any], name: str
) -> tuple[bool, Any]:
    if isinstance(source, dict):
        if name in source:
            return True, source[name]
        return False, None
    model_fields = type(source).model_fields
    if name in model_fields or name in (
        getattr(source, "__pydantic_extra__", None) or {}
    ):
        return True, getattr(source, name)
    return False, None


def _convert_scalar(val: Any, field: FieldDescriptor) -> Any:
    ftype = field.type
    if ftype == FieldDescriptor.TYPE_BYTES:
        if isinstance(val, (bytes, bytearray, memoryview)):
            return bytes(val)
        return val
    if ftype == FieldDescriptor.TYPE_STRING:
        if isinstance(val, datetime):
            return val.isoformat()
        if isinstance(val, UUID):
            return str(val)
        return val if isinstance(val, str) else str(val)
    if ftype == FieldDescriptor.TYPE_ENUM:
        return int(val)
    if ftype == FieldDescriptor.TYPE_BOOL:
        return bool(val)
    if ftype in _INT_FIELD_TYPES:
        return int(val)
    if ftype in _FLOAT_FIELD_TYPES:
        return float(val)
    return val


def _match_oneof_branch(val: Any, oneof_desc: OneofDescriptor) -> FieldDescriptor:
    fields = oneof_desc.fields

    if isinstance(val, BaseModel):
        from fast_grpc.schema import generate_type_name

        type_name = generate_type_name(type(val))
        for f in fields:
            if (
                f.type == FieldDescriptor.TYPE_MESSAGE
                and f.message_type is not None
                and (
                    f.message_type.name == type_name
                    or f.message_type.name == type(val).__name__
                )
            ):
                return f

    elif isinstance(val, Message):
        full_name = val.DESCRIPTOR.full_name
        for f in fields:
            if (
                f.type == FieldDescriptor.TYPE_MESSAGE
                and f.message_type is not None
                and f.message_type.full_name == full_name
            ):
                return f

    elif isinstance(val, bool):
        # Must precede int because bool subclasses int in Python.
        for f in fields:
            if f.type == FieldDescriptor.TYPE_BOOL:
                return f

    elif isinstance(val, IntEnum):
        # Must precede int because IntEnum subclasses int in Python.
        enum_name = type(val).__name__
        enum_fields = [f for f in fields if f.type == FieldDescriptor.TYPE_ENUM]
        for f in enum_fields:
            if f.enum_type is not None and f.enum_type.name == enum_name:
                return f
        if len(enum_fields) == 1:
            return enum_fields[0]

    elif isinstance(val, datetime):
        for f in fields:
            if (
                f.type == FieldDescriptor.TYPE_MESSAGE
                and f.message_type is not None
                and f.message_type.full_name == _TIMESTAMP_FULL_NAME
            ):
                return f
        for f in fields:
            if f.type == FieldDescriptor.TYPE_STRING:
                return f

    elif isinstance(val, UUID):
        for f in fields:
            if f.type == FieldDescriptor.TYPE_STRING:
                return f

    elif isinstance(val, (bytes, bytearray, memoryview)):
        for f in fields:
            if f.type == FieldDescriptor.TYPE_BYTES:
                return f

    elif isinstance(val, str):
        for f in fields:
            if f.type == FieldDescriptor.TYPE_STRING:
                return f

    elif isinstance(val, int):
        for f in fields:
            if f.type in _INT_FIELD_TYPES:
                return f

    elif isinstance(val, float):
        for f in fields:
            if f.type in _FLOAT_FIELD_TYPES:
                return f

    elif isinstance(val, dict):
        msg_fields = [f for f in fields if f.type == FieldDescriptor.TYPE_MESSAGE]
        if len(msg_fields) == 1:
            return msg_fields[0]

    raise TypeError(
        f"Value {val!r} of type {type(val).__name__} does not match any branch in oneof '{oneof_desc.name}'"
    )


def _populate_submessage(
    target_field: Message, field_desc: FieldDescriptor, val: Any
) -> None:
    if (
        field_desc.message_type is not None
        and field_desc.message_type.full_name == _TIMESTAMP_FULL_NAME
    ):
        if isinstance(val, datetime):
            getattr(target_field, "FromDatetime")(val)
            return
        if isinstance(val, str):
            getattr(target_field, "FromDatetime")(datetime.fromisoformat(val))
            return

    if isinstance(val, Message):
        target_field.CopyFrom(val)
        return

    sub_cls = message_factory.GetMessageClass(field_desc.message_type)
    sub_msg = sub_cls()
    _populate_message(val, sub_msg)
    target_field.CopyFrom(sub_msg)


def _populate_single_field(msg: Message, field: FieldDescriptor, val: Any) -> None:
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        _populate_submessage(getattr(msg, field.name), field, val)
    else:
        setattr(msg, field.name, _convert_scalar(val, field))


def _populate_map_field(
    msg: Message, field: FieldDescriptor, mapping: dict[Any, Any]
) -> None:
    key_field = field.message_type.fields_by_name["key"]
    val_field = field.message_type.fields_by_name["value"]
    map_container = getattr(msg, field.name)
    for raw_k, raw_v in mapping.items():
        ck = _convert_scalar(raw_k, key_field)
        if val_field.type == FieldDescriptor.TYPE_MESSAGE:
            _populate_submessage(map_container[ck], val_field, raw_v)
        else:
            map_container[ck] = _convert_scalar(raw_v, val_field)


def _populate_repeated_field(
    msg: Message, field: FieldDescriptor, items: Sequence[Any]
) -> None:
    container = getattr(msg, field.name)
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        is_ts = (
            field.message_type is not None
            and field.message_type.full_name == _TIMESTAMP_FULL_NAME
        )
        for item in items:
            elem = container.add()
            if is_ts and isinstance(item, datetime):
                elem.FromDatetime(item)
            elif is_ts and isinstance(item, str):
                elem.FromDatetime(datetime.fromisoformat(item))
            elif isinstance(item, Message):
                elem.CopyFrom(item)
            else:
                _populate_message(item, elem)
    else:
        container.extend(_convert_scalar(item, field) for item in items)


def _populate_message(source: BaseModel | dict[str, Any], msg: Message) -> Message:
    descriptor = msg.DESCRIPTOR
    real_oneofs = [o for o in descriptor.oneofs if _is_real_oneof(o)]
    oneof_field_names = {f.name for o in real_oneofs for f in o.fields}

    for oneof_desc in real_oneofs:
        found, val = _get_source_value(source, oneof_desc.name)
        if found:
            if val is not None:
                branch = _match_oneof_branch(val, oneof_desc)
                _populate_single_field(msg, branch, val)
        else:
            for bf in oneof_desc.fields:
                b_found, b_val = _get_source_value(source, bf.name)
                if b_found and b_val is not None:
                    _populate_single_field(msg, bf, b_val)

    for field in descriptor.fields:
        if field.name in oneof_field_names:
            continue
        found, val = _get_source_value(source, field.name)
        if not found or val is None:
            continue
        if _is_map_field(field):
            _populate_map_field(msg, field, val)
        elif _is_repeated_field(field):
            _populate_repeated_field(msg, field, val)
        else:
            _populate_single_field(msg, field, val)
    return msg


def _decode_singular_field(
    message: Message, field: FieldDescriptor, target_ann: Any
) -> Any:
    raw = getattr(message, field.name)
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        if (
            field.message_type is not None
            and field.message_type.full_name == _TIMESTAMP_FULL_NAME
        ):
            return raw.ToDatetime()
        target_model = _extract_target_model(
            target_ann,
            field.message_type.name if field.message_type is not None else None,
        )
        return _decode_message_to_dict(raw, target_model)
    if field.type == FieldDescriptor.TYPE_ENUM:
        target_enum = _extract_target_enum(
            target_ann,
            field.enum_type.name if field.enum_type is not None else None,
        )
        if target_enum is not None:
            return target_enum(raw)
    return raw


def _decode_message_to_dict(
    message: Message, pydantic_model: type[BaseModel] | None
) -> dict[str, Any]:
    descriptor = message.DESCRIPTOR
    model_fields = pydantic_model.model_fields if pydantic_model is not None else {}
    real_oneofs = [o for o in descriptor.oneofs if _is_real_oneof(o)]
    oneof_field_names = {f.name for o in real_oneofs for f in o.fields}
    data: dict[str, Any] = {}

    for oneof_desc in real_oneofs:
        active = message.WhichOneof(oneof_desc.name)
        if oneof_desc.name in model_fields:
            ann = model_fields[oneof_desc.name].annotation
            if active is None:
                if _annotation_accepts_none(ann):
                    data[oneof_desc.name] = None
            else:
                bf = next(f for f in oneof_desc.fields if f.name == active)
                data[oneof_desc.name] = _decode_singular_field(message, bf, ann)
        else:
            for bf in oneof_desc.fields:
                if pydantic_model is not None and bf.name not in model_fields:
                    continue
                ann = (
                    model_fields[bf.name].annotation
                    if bf.name in model_fields
                    else None
                )
                if bf.name == active:
                    data[bf.name] = _decode_singular_field(message, bf, ann)
                elif ann is None or _annotation_accepts_none(ann):
                    data[bf.name] = None

    for field in descriptor.fields:
        if field.name in oneof_field_names:
            continue
        if pydantic_model is not None and field.name not in model_fields:
            continue
        ann = (
            model_fields[field.name].annotation if field.name in model_fields else None
        )

        if _is_map_field(field):
            val_field = field.message_type.fields_by_name["value"]
            raw_map = getattr(message, field.name)
            if val_field.type == FieldDescriptor.TYPE_MESSAGE:
                if val_field.message_type.full_name == _TIMESTAMP_FULL_NAME:
                    data[field.name] = {k: v.ToDatetime() for k, v in raw_map.items()}
                else:
                    target_val_model = _extract_map_value_model(
                        ann, val_field.message_type.name
                    )
                    data[field.name] = {
                        k: _decode_message_to_dict(v, target_val_model)
                        for k, v in raw_map.items()
                    }
            else:
                data[field.name] = dict(raw_map)

        elif _is_repeated_field(field):
            raw_list = getattr(message, field.name)
            if field.type == FieldDescriptor.TYPE_MESSAGE:
                if field.message_type.full_name == _TIMESTAMP_FULL_NAME:
                    data[field.name] = [item.ToDatetime() for item in raw_list]
                else:
                    target_elem_model = _extract_seq_element_model(
                        ann, field.message_type.name
                    )
                    data[field.name] = [
                        _decode_message_to_dict(item, target_elem_model)
                        for item in raw_list
                    ]
            else:
                data[field.name] = list(raw_list)

        elif field.has_presence:
            if not message.HasField(field.name):
                if ann is not None and _annotation_accepts_none(ann):
                    data[field.name] = None
                elif (
                    field.type == FieldDescriptor.TYPE_MESSAGE
                    and field.name in model_fields
                    and model_fields[field.name].is_required()
                ):
                    data[field.name] = _decode_singular_field(message, field, ann)
            else:
                data[field.name] = _decode_singular_field(message, field, ann)
        else:
            data[field.name] = getattr(message, field.name)

    return data


def pydantic_to_message(schema: BaseModel, message_cls: type[Message]) -> Message:
    """Convert a Pydantic model instance into a Protobuf Message using FieldDescriptors."""
    return _populate_message(schema, message_cls())


def dict_to_message(data: dict[str, Any], message_cls: type[Message]) -> Message:
    """Convert a Python dict into a Protobuf Message using FieldDescriptors."""
    return _populate_message(data, message_cls())


def message_to_pydantic(message: Message, pydantic_model: type[TModel]) -> TModel:
    """Convert a Protobuf Message into a Pydantic model preserving optional presence and oneofs."""
    data = _decode_message_to_dict(message, pydantic_model)
    return pydantic_model.model_validate(data)
