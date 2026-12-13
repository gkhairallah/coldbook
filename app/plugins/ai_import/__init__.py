"""AI import helper plugin (optional, off by default; Settings → Plugins).

For a spreadsheet the built-in guessing can't place, it asks Anthropic's API to propose the mapping. It sends a
small sample only (sheet names, column headings, up to 20 rows of up to 5 sheets, cells cut to 60 characters,
amounts and names masked unless you turn that off), with your own API key from the Keychain. The answer can only
be a mapping: it is checked like any other and shown on the mapping screen. Nothing is imported by the AI.

    service.py  the key (Keychain only), the sample and its masking, the request, the answer's checks
"""
