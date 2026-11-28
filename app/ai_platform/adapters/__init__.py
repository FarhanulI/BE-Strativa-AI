"""Provider adapters of the AI Platform (INV-1).

The only place under ``app/`` that may import ``litellm``. Nothing here is exported from
``app.ai_platform`` (AC-4) and nothing outside this package imports it yet (AC-9); the composition
root that wires an adapter belongs to a later task.
"""
