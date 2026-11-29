# Changelog

## v0.1.0 — 2026-11-29

第一个版本。

- 多用户与 scrypt 口令、Bearer 会话（只存 token 哈希）
- 内容寻址存储（sha256 去重）+ 文件版本历史
- HTTP/JSON API v1：health / auth / me / files / stats
- `nest` CLI：init、serve、user、token、login、upload、ls、get、versions、rm、stats、gc、passwd
- schema 迁移框架（meta.schema_version）
- Dockerfile + docker-compose
- 单测覆盖认证、存储、API、HTTP 客户端与 CLI
