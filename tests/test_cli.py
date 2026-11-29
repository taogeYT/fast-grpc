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
