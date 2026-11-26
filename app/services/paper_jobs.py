"""Live per-paper reservations shared by API processing and batch downloads."""

active_pipelines: dict[int, str] = {}
