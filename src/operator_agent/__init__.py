"""Operator agent: a persistent, multi-agent system that sells the products its owner registers.

Layout (each layer only depends on the ones above it in this list):

    domain/    pure vocabulary: enums, data shapes, keys. No input or output.
    ports/     the six interfaces to the outside world.
    adapters/  implementations of the ports (sandbox now, Sim Hours later).
    db/        PostgreSQL tables and the session factory.
    settings   typed settings read from the environment.
"""

__version__ = "0.1.0"
