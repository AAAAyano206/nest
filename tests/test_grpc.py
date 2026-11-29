"""gRPC 面：Ping / Put / Get / List。"""

import pytest

grpc = pytest.importorskip("grpc")

from nest import grpcd  # noqa: E402
from nest.grpc_gen import nest_pb2 as pb  # noqa: E402
from nest.grpc_gen import nest_pb2_grpc as pb_grpc  # noqa: E402


@pytest.fixture()
def channel(config, account):
    server, port = grpcd.serve_in_thread(config, port=0)
    channel = grpc.insecure_channel("127.0.0.1:%d" % port)
    grpc.channel_ready_future(channel).result(timeout=5)
    metadata = (("authorization", "Bearer " + account["token"]),)
    try:
        yield channel, metadata
    finally:
        channel.close()
        server.stop(0)


def test_ping_needs_no_token(config):
    server, port = grpcd.serve_in_thread(config, port=0)
    channel = grpc.insecure_channel("127.0.0.1:%d" % port)
    try:
        reply = pb_grpc.NestStub(channel).Ping(pb.PingRequest(), timeout=5)
        assert reply.version and reply.schema >= 5
    finally:
        channel.close()
        server.stop(0)


def test_put_get_list_roundtrip(channel):
    channel_, metadata = channel
    stub = pb_grpc.NestStub(channel_)
    payload = "gRPC 写进来的内容".encode("utf-8")
    put = stub.PutFile(pb.PutFileRequest(path="grpc/hello.md", data=payload, note="hi"), metadata=metadata, timeout=5)
    assert put.size == len(payload)
    got = stub.GetFile(pb.GetFileRequest(path="grpc/hello.md"), metadata=metadata, timeout=5)
    assert got.data == payload
    assert got.version == put.version
    listed = stub.ListFiles(pb.ListFilesRequest(), metadata=metadata, timeout=5)
    assert any(item.path == "grpc/hello.md" for item in listed.files)


def test_put_without_token_is_rejected(channel):
    channel_, _ = channel
    stub = pb_grpc.NestStub(channel_)
    with pytest.raises(grpc.RpcError) as info:
        stub.PutFile(pb.PutFileRequest(path="x", data=b"y"), timeout=5)
    assert info.value.code() == grpc.StatusCode.UNAUTHENTICATED
