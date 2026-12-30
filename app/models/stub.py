"""Test adapter: replays fixed responses and never touches the network."""

from decimal import Decimal

from pydantic import BaseModel

from app.models.base import ERROR_CODES, ModelReply, parse_reply
from app.schemas import ControlLabel, Draft, Match


class StubAdapter:
    """Each response is an error code string, or raw output (list/dict) checked like real output.

    Responses are used in order; the last one repeats. Use "malformed" or any bad raw value
    to get bad_output. `requests` keeps the JSON of every request for tests.
    """

    name = "stub"
    supports_images = False
    DEFAULT_MODEL = "stub"
    DEFAULT_PRICE_IN = DEFAULT_PRICE_OUT = Decimal(0)

    def __init__(self, config=None, responses=(), *, cost=Decimal(0), tokens=0, supports_images=False):
        self.responses = list(responses)
        self.cost, self.tokens = Decimal(cost), tokens
        self.supports_images = supports_images
        self.requests: list[str] = []

    def _reply(self, request, tp):
        self.requests.append(request.model_dump_json())
        raw = self.responses[min(len(self.requests), len(self.responses)) - 1] if self.responses else "bad_output"
        meta = {"tokens": self.tokens, "cost": self.cost}
        if isinstance(raw, str) and raw in ERROR_CODES:
            return ModelReply(error=raw, **meta)
        return parse_reply(raw, tp, **meta)

    def match_fields(self, request):
        return self._reply(request, list[Match])

    def label_control(self, request):
        return self._reply(request, ControlLabel)

    def draft_answer(self, request):
        return self._reply(request, Draft)

    def estimate_cost(self, request: BaseModel) -> Decimal:
        return self.cost


ADAPTER = StubAdapter
