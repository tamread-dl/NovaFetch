"""Browser integration (Stage 6): capture rules, localhost API, native host.

The extension talks to a native-messaging host process, which forwards
to the running GUI over a token-authenticated 127.0.0.1 HTTP API, or
queues into SQLite when the app is closed. See extension/README.md.
"""
