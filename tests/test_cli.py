import pytest

from fast_grpc.cli import load_app_target, main


def test_cli_proto_export_and_compile_end_to_end(tmp_path, monkeypatch, capsys):
    mod_file = tmp_path / "sample_cli_app.py"
    mod_file.write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC, ProtoField\n"
        "class Req(BaseModel):\n"
        "    name: Annotated[str, ProtoField(1)]\n"
        "class Resp(BaseModel):\n"
        "    msg: Annotated[str, ProtoField(1)]\n"
        "app = FastGRPC(name='CliSvc', proto='cli_svc.proto')\n"
        "@app.unary_unary()\n"
        "async def greet(req: Req) -> Resp:\n"
        "    return Resp(msg=req.name)\n"
    )
    monkeypatch.chdir(tmp_path)
    out_dir = tmp_path / "gen"

    rc = main(["proto", "export", "sample_cli_app:app", "-o", str(out_dir), "--strict-numbers"])
    assert rc == 0
    assert (out_dir / "cli_svc.proto").exists()
    assert "cli_svc.proto" in capsys.readouterr().out

    rc = main(["proto", "compile", "sample_cli_app:app", "-o", str(out_dir), "--strict-numbers"])
    assert rc == 0
    out = capsys.readouterr().out
    assert (out_dir / "cli_svc_pb2.py").exists()
    assert (out_dir / "cli_svc_pb2_grpc.py").exists()
    assert "cli_svc_pb2.py" in out

    # Also test nested attribute target (and --mypy if protoc-gen-mypy is installed)
    nested_file = tmp_path / "sample_cli_nested.py"
    nested_file.write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC, ProtoField\n"
        "class Req(BaseModel):\n"
        "    name: Annotated[str, ProtoField(1)]\n"
        "class Resp(BaseModel):\n"
        "    msg: Annotated[str, ProtoField(1)]\n"
        "class Holder:\n"
        "    nested = FastGRPC(name='NestedCliSvc', proto='nested_cli.proto')\n"
        "@Holder.nested.unary_unary()\n"
        "async def greet(req: Req) -> Resp:\n"
        "    return Resp(msg=req.name)\n"
    )
    loaded = load_app_target("sample_cli_nested:Holder.nested")
    assert loaded.service.name == "NestedCliSvc"

    from unittest.mock import patch

    mypy_dir = tmp_path / "gen_mypy"
    with patch("fast_grpc.app.protoc_compile") as mock_pc:
        rc = main(["proto", "compile", "sample_cli_nested:Holder.nested", "-o", str(mypy_dir), "--mypy"])
    assert rc == 0
    assert mock_pc.call_args.kwargs["generate_mypy"] is True


def test_cli_error_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["proto", "export", "not_a_valid_target"]) == 1
    assert "module:attr" in capsys.readouterr().err

    unnumbered_file = tmp_path / "unnumbered_cli_app.py"
    unnumbered_file.write_text(
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC\n"
        "class R(BaseModel):\n"
        "    x: str\n"
        "app = FastGRPC(name='S', proto='s.proto')\n"
        "@app.unary_unary()\n"
        "async def f(r: R) -> R:\n"
        "    return r\n"
    )
    assert main(["proto", "export", "unnumbered_cli_app:app", "-o", str(tmp_path), "--strict-numbers"]) == 1
    assert "strict_field_numbers" in capsys.readouterr().err

    not_app_file = tmp_path / "not_app_mod.py"
    not_app_file.write_text("obj = 123\n")
    with pytest.raises(ValueError, match="FastGRPC"):
        load_app_target("not_app_mod:obj")


def test_cli_client_generate_from_app_dir_and_single_file(tmp_path, monkeypatch, capsys):
    from fast_grpc.client import BaseAsyncClient, BaseSyncClient

    mod_file = tmp_path / "cli_client_app.py"
    mod_file.write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC, ProtoField\n"
        "class Req(BaseModel):\n"
        "    name: Annotated[str, ProtoField(1)]\n"
        "class Resp(BaseModel):\n"
        "    msg: Annotated[str, ProtoField(1)]\n"
        "app = FastGRPC(name='CliSvc', proto='cli_svc.proto')\n"
        "@app.unary_unary()\n"
        "async def greet(req: Req) -> Resp:\n"
        "    return Resp(msg=req.name)\n"
    )
    unnumbered_file = tmp_path / "cli_unnumbered_app.py"
    unnumbered_file.write_text(
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC\n"
        "class Req(BaseModel):\n"
        "    name: str\n"
        "app = FastGRPC(name='UnnumSvc', proto='unnum.proto')\n"
        "@app.unary_unary()\n"
        "async def greet(req: Req) -> Req:\n"
        "    return req\n"
    )
    monkeypatch.chdir(tmp_path)

    out_dir = tmp_path / "out_dir"
    rc = main(["client", "generate", "cli_client_app:app", "-o", str(out_dir)])
    assert rc == 0
    async_file = out_dir / "cli_svc_client.py"
    assert async_file.exists()
    assert "cli_svc_client.py" in capsys.readouterr().out
    async_code = async_file.read_text()
    assert "BaseAsyncClient" in async_code
    async_ns: dict[str, object] = {}
    exec(compile(async_code, str(async_file), "exec"), async_ns)
    assert isinstance(async_ns["CliSvcClient"](), BaseAsyncClient)

    custom_file = tmp_path / "nested" / "custom.py"
    rc = main(["client", "generate", "cli_client_app:app", "-o", str(custom_file), "--sync"])
    assert rc == 0
    assert custom_file.exists()
    assert "custom.py" in capsys.readouterr().out
    sync_code = custom_file.read_text()
    assert "BaseSyncClient" in sync_code
    sync_ns: dict[str, object] = {}
    exec(compile(sync_code, str(custom_file), "exec"), sync_ns)
    assert isinstance(sync_ns["CliSvcClient"](), BaseSyncClient)

    # --strict-numbers enforcement
    rc = main(["client", "generate", "cli_unnumbered_app:app", "-o", str(out_dir), "--strict-numbers"])
    assert rc == 1
    assert "strict_field_numbers" in capsys.readouterr().err


def test_cli_client_generate_multi_proto_file_guard_and_proto_imports(tmp_path, monkeypatch, capsys):
    import importlib.util
    import shutil

    multi_file = tmp_path / "multi_cli_app.py"
    multi_file.write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC, ProtoField, Service\n"
        "class Msg(BaseModel):\n"
        "    val: Annotated[str, ProtoField(1)]\n"
        "svc_a = Service('SvcA', proto='a.proto')\n"
        "@svc_a.unary_unary()\n"
        "async def op_a(r: Msg) -> Msg:\n"
        "    return r\n"
        "svc_b = Service('SvcB', proto='b.proto')\n"
        "@svc_b.unary_unary()\n"
        "async def op_b(r: Msg) -> Msg:\n"
        "    return r\n"
        "app = FastGRPC(name='Unused', proto='unused.proto')\n"
        "app.add_service(svc_a)\n"
        "app.add_service(svc_b)\n"
    )
    monkeypatch.chdir(tmp_path)

    rc = main(["client", "generate", "multi_cli_app:app", "-o", str(tmp_path / "single.py")])
    assert rc == 1
    assert "multiple proto" in capsys.readouterr().err.lower()

    multi_out = tmp_path / "multi_out"
    rc = main(["client", "generate", "multi_cli_app:app", "-o", str(multi_out)])
    assert rc == 0
    assert (multi_out / "a_client.py").exists()
    assert (multi_out / "b_client.py").exists()
    capsys.readouterr()

    # --proto with -I transitive imports, then delete source .proto files before importing generated SDK
    common_dir = tmp_path / "common_dir"
    common_dir.mkdir()
    (common_dir / "common.proto").write_text(
        'syntax = "proto3";\n'
        "package common;\n"
        "message SharedItem { string id = 1; }\n"
    )
    main_proto = tmp_path / "src_protos" / "main.proto"
    main_proto.parent.mkdir()
    main_proto.write_text(
        'syntax = "proto3";\n'
        "package mainpkg;\n"
        'import "common.proto";\n'
        "message MainReq { common.SharedItem item = 1; }\n"
        "message MainResp { common.SharedItem item = 1; }\n"
        "service MainSvc {\n"
        "    rpc Echo(MainReq) returns (MainResp);\n"
        "}\n"
    )
    sdk_file = tmp_path / "out" / "main_client.py"
    rc = main(
        [
            "client",
            "generate",
            "--proto",
            str(main_proto),
            "-I",
            str(common_dir),
            "-o",
            str(sdk_file),
        ]
    )
    assert rc == 0
    assert sdk_file.exists()
    capsys.readouterr()

    # Delete all .proto files and verify generated client still loads cleanly
    shutil.rmtree(common_dir)
    shutil.rmtree(main_proto.parent)

    spec = importlib.util.spec_from_file_location("standalone_main_client", sdk_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    req = mod.MainReq(item=mod.common_SharedItem(id="abc"))
    assert req.item.id == "abc"
    assert mod._MSG_MainReq.DESCRIPTOR.full_name == "mainpkg.MainReq"

    # Both target and --proto -> error
    assert main(["client", "generate", "multi_cli_app:app", "--proto", "x.proto"]) == 1
    assert capsys.readouterr().err

    # Neither target nor --proto -> error
    assert main(["client", "generate"]) == 1
    assert capsys.readouterr().err
