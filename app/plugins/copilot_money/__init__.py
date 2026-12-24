"""Copilot Money plugin (optional, off by default; Settings → Plugins).

Reads account balances from the Copilot Money Mac app's local data cache, read-only. This is
unofficial: Copilot doesn't document or support that cache, an app update can break it, and
reading it may not be allowed by Copilot's terms of service. Not affiliated with Copilot Money.

    reader.py   LevelDB / Snappy / protobuf reader for the cache (standard library only)
    launch.py   opens the Copilot app in the background before a sync, when it is closed
    service.py  mapping, de-duplication against crypto tracked directly, sync, account view
    api.py      /api/copilot… endpoints (they answer "plugin off" until it is turned on)
"""
