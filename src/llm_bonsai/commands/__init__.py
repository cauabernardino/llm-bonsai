"""The `llm-bonsai` CLI: one module per command or command group, on top of `core`.

Commands own what is specific to a terminal: options, confirmations, tables, exit codes.
The root app that registers them is `llm_bonsai.cli`.
"""
