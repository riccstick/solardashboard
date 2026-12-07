"""Send a Polestar climate command once, even if its acknowledgment is lost."""

from polestar_api.exceptions import ApiError
from polestar_api.grpc import unary_stream
from polestar_api.models.climatization import ClimatizationResponse, ClimatizationStartRequest
from polestar_api.models.invocation import InvocationRequest


async def start_climate_once(api, vin, *, on_dispatch=None):
    # unofficial-polestar-api 0.3.3 has no per-command retry option on Vehicle.
    # Reuse its authenticated connection and message types without retrying writes.
    connection = api._connection
    metadata = await connection.get_metadata(vin)
    request = ClimatizationStartRequest(request=InvocationRequest(vin=vin))
    payload = request.to_bytes()
    if on_dispatch is not None:
        on_dispatch()
    response = None
    async for response in unary_stream(
        connection.channel,
        f"{connection.backend.invocation_svc}/ClimatizationStart",
        payload,
        metadata=metadata,
        retries=0,
    ):
        pass
    if response is None:
        raise ApiError("ClimatizationStart returned no invocation response")
    return ClimatizationResponse.from_bytes(response)
