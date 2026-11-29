"""gRPC 服务。

和 HTTP API 共用同一套 SQLite/storage；认证走 metadata 里的
`authorization: Bearer <token>`（或 `x-nest-token`）。
"""

from __future__ import annotations

import sys
from concurrent import futures

try:  # grpcio 是可选依赖
    import grpc
except ImportError:  # pragma: no cover
    grpc = None

from . import __version__, auth, db, storage
from .config import Config

HOST = "127.0.0.1"


class GrpcError(RuntimeError):
    pass


def _token_from(context) -> str:
    metadata = dict(context.invocation_metadata() or [])
    token = metadata.get("authorization", "") or metadata.get("x-nest-token", "")
    if token.lower().startswith("bearer "):
        token = token[7:]
    return token


def servicer_class():
    """延迟导入生成代码，没装 grpcio-tools 时也能 import 本模块。"""

    from .grpc_gen import nest_pb2 as pb
    from .grpc_gen import nest_pb2_grpc as pb_grpc

    class Servicer(pb_grpc.NestServicer):
        def __init__(self, config: Config):
            self.config = config

        def _conn(self):
            return db.open_db(self.config.home)

        def _user(self, conn, context):
            user = auth.authenticate(conn, _token_from(context))
            if user is None:
                context.abort(grpc.StatusCode.UNAUTHENTICATED, "需要一个有效的 token")
            return user

        def Ping(self, request, context):  # noqa: N802
            conn = self._conn()
            try:
                return pb.PingReply(version=__version__, schema=db.current_version(conn))
            finally:
                conn.close()

        def PutFile(self, request, context):  # noqa: N802
            conn = self._conn()
            try:
                user = self._user(conn, context)
                result = storage.put_file(conn, self.config.blobs_dir, user["id"],
                                          request.path, request.data, request.note or "")
                return pb.PutFileReply(path=result["path"], sha=result["sha"],
                                       version=result["version"], size=int(result["size"]))
            except storage.StorageError as exc:
                context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
                raise
            finally:
                conn.close()

        def GetFile(self, request, context):  # noqa: N802
            conn = self._conn()
            try:
                user = self._user(conn, context)
                row = storage.get_file(conn, user["id"], request.path)
                if row is None:
                    context.abort(grpc.StatusCode.NOT_FOUND, "没有这个文件：%s" % request.path)
                _file_row, version = storage.resolve(conn, user["id"], request.path, request.version or "")
                data = storage.read_blob(self.config.blobs_dir, version["sha"])
                return pb.GetFileReply(path=request.path, data=data, sha=version["sha"],
                                       version=version["id"])
            except storage.StorageError as exc:
                context.abort(grpc.StatusCode.NOT_FOUND, str(exc))
                raise
            finally:
                conn.close()

        def ListFiles(self, request, context):  # noqa: N802
            conn = self._conn()
            try:
                user = self._user(conn, context)
                rows = storage.list_files(conn, user["id"])[: (request.limit or 100)]
                return pb.ListFilesReply(files=[
                    pb.FileInfo(path=row["path"], size=int(row["size"] or 0), version=row["version"] or "",
                                updated_at=row["updated_at"] or "") for row in rows
                ])
            finally:
                conn.close()

    return Servicer


def _make_server(config: Config, port: int, workers: int):
    if grpc is None:  # pragma: no cover
        raise GrpcError("没装 grpcio，先 `pip install grpcio`")
    from .grpc_gen import nest_pb2_grpc as pb_grpc

    config.ensure()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=workers))
    pb_grpc.add_NestServicer_to_server(servicer_class()(config), server)
    bound = server.add_insecure_port("%s:%d" % (HOST, port))
    if bound == 0:
        raise GrpcError("端口 %d 用不了" % port)
    return server, bound


def serve(config: Config, port: int = 8791, workers: int = 4):
    server, bound = _make_server(config, port, workers)
    server.start()
    print("nest gRPC 监听 %s:%d" % (HOST, bound), file=sys.stderr)
    return server


def serve_in_thread(config: Config, port: int = 0, workers: int = 2):
    server, bound = _make_server(config, port, workers)
    server.start()
    return server, bound
