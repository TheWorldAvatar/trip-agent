from contextlib import contextmanager
from copy import copy


@contextmanager
def refresh_client(gateway, timeout=60):
    """Use a private socket pool to the same JVM for refresh calls only."""
    from py4j.java_gateway import GatewayClient, JavaClass
    params = copy(gateway.gateway_parameters)
    params.read_timeout = timeout
    client = GatewayClient(gateway_parameters=params, gateway_property=gateway.gateway_property)
    client.converters = None  # Only String repository IDs are passed.
    try:
        yield lambda name: JavaClass(name, client)
    finally:
        client.close()
