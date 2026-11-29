"""Records only, no I/O, one module per context. A type used by a single command lives in that command
instead. Records the package declares itself are strict (`base.Record`); records parsed from an API
(`base.ApiRecord`) take the API's field names and ignore whatever else it sends.
"""
