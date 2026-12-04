"""What the platform does, one module or package per domain, free of Typer and of `commands/`.

The CLI (`commands/`) is one front end on top: it parses arguments, asks for confirmations and
renders what these return. Probes and `apply`'s steps report their progress as they go, through `report`.
"""
