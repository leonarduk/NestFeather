import io
import json
import os

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import data_files as df


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    alex = tmp_path / "accounts" / "alex"
    alex.mkdir(parents=True)
    (alex / "ISA_transactions.json").write_text(json.dumps({"owner": "alex", "transactions": [{"type": "BUY"}]}))
    (alex / "notes.txt").write_bytes(b"hello")
    (alex / "broken.json").write_text("{not json")
    (tmp_path / "timeseries").mkdir()
    (tmp_path / "timeseries" / "VOD.parquet").write_bytes(b"PAR1")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config.txt").write_text("secret")
    (tmp_path / "trade_log.csv").write_bytes(b"a,b\n1,2\n")
    monkeypatch.setattr(df.config, "data_root", tmp_path)
    monkeypatch.setattr(df.config, "app_env", "local")
    return tmp_path


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", ""),
        ("accounts/alex", "accounts/alex"),
        ("accounts\\alex\\isa.json", "accounts/alex/isa.json"),
        ("./accounts//alex/", "accounts/alex"),
    ],
)
def test_normalise_path_accepts_relative_paths(raw, expected):
    assert df.normalise_path(raw) == expected


@pytest.mark.parametrize(
    "raw", ["/etc/passwd", "C:foo", "C:\\Windows", "../x.json", "accounts/../../x.json", ".git/config"]
)
def test_normalise_path_rejects_escapes_and_hidden(raw):
    with pytest.raises(ValueError):
        df.normalise_path(raw)


def test_read_json_file_returns_parsed_content(data_root):
    result = df.read_data_file("accounts/alex/ISA_transactions.json")

    assert result["format"] == "json"
    assert result["content"]["owner"] == "alex"
    assert result["path"] == "accounts/alex/ISA_transactions.json"
    assert result["size_bytes"] == (data_root / "accounts/alex/ISA_transactions.json").stat().st_size


def test_read_text_and_csv_files(data_root):
    assert df.read_data_file("accounts/alex/notes.txt")["content"] == "hello"
    assert df.read_data_file("trade_log.csv") == {
        "path": "trade_log.csv",
        "size_bytes": 8,
        "format": "text",
        "content": "a,b\n1,2\n",
    }


def test_broken_json_is_returned_as_text_with_error(data_root):
    result = df.read_data_file("accounts/alex/broken.json")

    assert result["format"] == "text"
    assert result["content"] == "{not json"
    assert "json_error" in result


@pytest.mark.parametrize(
    "path, message",
    [
        ("accounts/alex/missing.json", "no such file"),
        ("timeseries/VOD.parquet", "only .csv, .json"),
        ("../outside.json", "hidden segments"),
        ("", "path is required"),
    ],
)
def test_read_errors_are_tool_errors(data_root, path, message):
    with pytest.raises(ToolError, match=message):
        df.read_data_file(path)


def test_missing_configured_data_root_is_an_error_not_a_fallback(data_root, monkeypatch):
    monkeypatch.setattr(df.config, "data_root", data_root / "does-not-exist")

    with pytest.raises(ToolError, match="configured data_root"):
        df.read_data_file("trade_log.csv")
    with pytest.raises(ToolError, match="configured data_root"):
        df.list_data_files()


def test_non_utf8_text_is_a_readable_error(data_root):
    (data_root / "latin1.csv").write_bytes("café".encode("latin-1"))

    with pytest.raises(ToolError, match="latin1.csv is not UTF-8 text"):
        df.read_data_file("latin1.csv")


def test_oversized_file_is_refused(data_root, monkeypatch):
    monkeypatch.setattr(df, "MAX_READ_BYTES", 4)

    with pytest.raises(ToolError, match="over the 4 byte limit"):
        df.read_data_file("accounts/alex/notes.txt")


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlink_escaping_the_root_is_refused(data_root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.json"
    outside.write_text("{}")
    (data_root / "accounts" / "alex" / "link.json").symlink_to(outside)

    with pytest.raises(ToolError, match="traversal"):
        df.read_data_file("accounts/alex/link.json")


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_listing_skips_symlinks_escaping_the_root(data_root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.json").write_text("{}")
    (data_root / "accounts" / "alex" / "link.json").symlink_to(outside / "secret.json")
    (data_root / "accounts" / "linkdir").symlink_to(outside, target_is_directory=True)

    assert "accounts/alex/link.json" not in [f["path"] for f in df.list_data_files("accounts/alex")["files"]]
    assert df.list_data_files("accounts")["directories"] == ["accounts/alex"]


def test_read_jsonl_is_text(data_root):
    (data_root / "events.jsonl").write_bytes(b'{"a": 1}\n{"a": 2}\n')

    assert df.read_data_file("events.jsonl")["format"] == "text"


def test_aws_mode_without_a_bucket_is_an_error_not_a_local_read(data_root, monkeypatch):
    monkeypatch.setattr(df.config, "app_env", "aws")
    monkeypatch.delenv("DATA_BUCKET", raising=False)

    with pytest.raises(ToolError, match="DATA_BUCKET is not set"):
        df.read_data_file("trade_log.csv")


def test_list_top_level_skips_hidden_and_unreadable(data_root):
    assert df.list_data_files() == {
        "directory": "",
        "directories": ["accounts", "timeseries"],
        "files": [{"path": "trade_log.csv", "size_bytes": 8}],
        "truncated": False,
    }


def test_list_owner_directory(data_root):
    result = df.list_data_files("accounts/alex")

    assert result["directories"] == []
    assert [f["path"] for f in result["files"]] == [
        "accounts/alex/broken.json",
        "accounts/alex/ISA_transactions.json",
        "accounts/alex/notes.txt",
    ]


def test_list_truncates(data_root, monkeypatch):
    monkeypatch.setattr(df, "MAX_LIST_ENTRIES", 2)

    result = df.list_data_files("accounts/alex")

    assert len(result["files"]) == 2
    assert result["truncated"] is True


def test_list_missing_directory(data_root):
    with pytest.raises(ToolError, match="no such directory: accounts/bob"):
        df.list_data_files("accounts/bob")


class _NoSuchKey(Exception):
    pass


class _FakeS3:
    exceptions = type("E", (), {"NoSuchKey": _NoSuchKey})

    def __init__(self, objects):
        self.objects = objects

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise _NoSuchKey(Key)
        body = self.objects[Key]
        return {"ContentLength": len(body), "Body": io.BytesIO(body)}

    def get_paginator(self, name):
        objects = self.objects

        class _Paginator:
            def paginate(self, Bucket, Prefix, Delimiter):
                dirs, contents = set(), []
                for key, body in objects.items():
                    if not key.startswith(Prefix):
                        continue
                    rest = key[len(Prefix) :]
                    if Delimiter in rest:
                        dirs.add(Prefix + rest.split(Delimiter)[0] + Delimiter)
                    else:
                        contents.append({"Key": key, "Size": len(body)})
                yield {"CommonPrefixes": [{"Prefix": d} for d in sorted(dirs)], "Contents": contents}

        return _Paginator()


@pytest.fixture
def s3(monkeypatch):
    fake = _FakeS3(
        {
            "accounts/alex/ISA_transactions.json": b'{"owner": "alex"}',
            "accounts/alex/data.parquet": b"PAR1",
            "accounts/.hidden/x.json": b"{}",
            "trade_log.csv": b"a,b\n",
        }
    )
    monkeypatch.setattr(df.config, "app_env", "aws")
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    monkeypatch.setattr(df, "_s3_client", lambda: fake)
    return fake


def test_s3_read(s3):
    result = df.read_data_file("accounts/alex/ISA_transactions.json")

    assert result["content"] == {"owner": "alex"}


def test_s3_oversized_object_is_refused_without_reading_and_body_is_closed(monkeypatch):
    class Body:
        closed = False

        def read(self):
            raise AssertionError("body must not be read")

        def close(self):
            Body.closed = True

    class Client:
        exceptions = _FakeS3.exceptions

        def get_object(self, Bucket, Key):
            return {"ContentLength": 10_000_000_000, "Body": Body()}

    monkeypatch.setattr(df.config, "app_env", "aws")
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    monkeypatch.setattr(df, "_s3_client", lambda: Client())

    with pytest.raises(ToolError, match="over the 256000 byte limit"):
        df.read_data_file("accounts/alex/huge.json")
    assert Body.closed is True


def test_s3_read_missing(s3):
    with pytest.raises(ToolError, match="no such file: accounts/alex/nope.json"):
        df.read_data_file("accounts/alex/nope.json")


def test_s3_list(s3):
    assert df.list_data_files() == {
        "directory": "",
        "directories": ["accounts"],
        "files": [{"path": "trade_log.csv", "size_bytes": 4}],
        "truncated": False,
    }
    assert df.list_data_files("accounts")["directories"] == ["accounts/alex"]
    assert df.list_data_files("accounts/alex")["files"] == [
        {"path": "accounts/alex/ISA_transactions.json", "size_bytes": 17}
    ]


def test_s3_list_truncates(s3, monkeypatch):
    monkeypatch.setattr(df, "MAX_LIST_ENTRIES", 0)

    result = df.list_data_files()

    assert result["files"] == []
    assert result["truncated"] is True


def test_s3_list_stops_paging_once_truncated_and_reports_it(monkeypatch):
    pages_served = []

    class Paginator:
        def paginate(self, Bucket, Prefix, Delimiter):
            for page in range(5):
                pages_served.append(page)
                yield {"Contents": [{"Key": f"f{page}-{i}.json", "Size": 1} for i in range(3)]}

    class Client:
        def get_paginator(self, name):
            return Paginator()

    monkeypatch.setattr(df.config, "app_env", "aws")
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    monkeypatch.setattr(df, "_s3_client", lambda: Client())
    monkeypatch.setattr(df, "MAX_LIST_ENTRIES", 4)

    result = df.list_data_files()

    assert len(result["files"]) == 4
    assert result["truncated"] is True
    assert pages_served == [0, 1]  # stopped after the page that went over the limit


def test_s3_list_across_pages_under_the_limit_is_not_truncated(monkeypatch):
    class Paginator:
        def paginate(self, Bucket, Prefix, Delimiter):
            for page in range(3):
                yield {"Contents": [{"Key": f"f{page}.json", "Size": 1}]}

    class Client:
        def get_paginator(self, name):
            return Paginator()

    monkeypatch.setattr(df.config, "app_env", "aws")
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    monkeypatch.setattr(df, "_s3_client", lambda: Client())

    result = df.list_data_files()

    assert [f["path"] for f in result["files"]] == ["f0.json", "f1.json", "f2.json"]
    assert result["truncated"] is False


def test_s3_list_missing_directory(s3):
    with pytest.raises(ToolError, match="no such directory"):
        df.list_data_files("accounts/bob")


def test_register_adds_both_tools():
    server = MCPServer("t")
    df.register_data_file_tools(server)

    async def names():
        return {t.name for t in await server.list_tools()}

    assert anyio.run(names) == {"list_data_files", "read_data_file"}
