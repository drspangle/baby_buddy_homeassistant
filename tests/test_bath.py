"""Exercise bath discovery, sensor states and actions against an HTTP API."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus

from aiohttp import web
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.babybuddy.const import CONFIG_FLOW_VERSION, DOMAIN
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    CONF_API_KEY,
    CONF_HOST,
    CONF_PATH,
    CONF_PORT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

CHILD = "sensor.test_child_baby"
LAST_BATH = "sensor.test_child_last_bath"
OTHER_BATH = "sensor.other_child_last_bath"
SERVER_TIME = datetime(2024, 5, 1, 19, tzinfo=UTC)
EXPLICIT_TIME = datetime.fromisoformat("2024-05-02T19:30:00-04:00")


@dataclass
class BathAPI:
    """Synthetic Baby Buddy API with controllable failures."""

    supported: bool = True
    bath_status: HTTPStatus = HTTPStatus.OK
    children_status: HTTPStatus = HTTPStatus.OK
    mutation_status: HTTPStatus = HTTPStatus.OK
    records: list[dict] = field(default_factory=list)
    submitted: list[dict] = field(default_factory=list)
    deleted: list[int] = field(default_factory=list)


@pytest.fixture
async def bath_entry(hass: HomeAssistant, aiohttp_server):
    """Load the integration against a fresh API for each test."""

    async def setup(api: BathAPI):
        async def root(request):
            endpoints = {
                name: str(request.url.with_path(f"/api/{name}/"))
                for name in ("children", "timers")
            }
            if api.supported:
                endpoints["baths"] = str(request.url.with_path("/api/baths/"))
            return web.json_response(endpoints)

        async def children(request):
            if api.children_status != HTTPStatus.OK:
                return web.Response(status=api.children_status)
            results = [
                {
                    "id": index,
                    "first_name": name,
                    "last_name": "Child",
                    "birth_date": "2024-01-01",
                    "picture": None,
                    "slug": f"{name.lower()}-child",
                }
                for index, name in enumerate(["Test", "Other"], start=1)
            ]
            return web.json_response({"count": len(results), "results": results})

        async def timers(_request):
            return web.json_response({"count": 0, "results": []})

        async def baths(request):
            if api.bath_status != HTTPStatus.OK:
                return web.Response(status=api.bath_status)
            assert request.query["limit"] == "1"
            child = int(request.query["child"])
            results = [bath for bath in api.records if bath["child"] == child]
            return web.json_response({"results": results[-1:]})

        async def post(request):
            if api.mutation_status != HTTPStatus.OK:
                return web.Response(status=api.mutation_status)
            data = await request.json()
            api.submitted.append(data)
            record = {
                "id": len(api.submitted),
                "time": SERVER_TIME.isoformat(),
                "notes": None,
                "tags": [],
                **data,
            }
            api.records.append(record)
            return web.json_response(record, status=HTTPStatus.CREATED)

        async def delete(request):
            if api.mutation_status != HTTPStatus.OK:
                return web.Response(status=api.mutation_status)
            bath_id = int(request.match_info["bath_id"])
            api.deleted.append(bath_id)
            api.records = [bath for bath in api.records if bath["id"] != bath_id]
            return web.Response(status=HTTPStatus.NO_CONTENT)

        app = web.Application()
        app.router.add_get("/api/", root)
        app.router.add_get("/api/children/", children)
        app.router.add_get("/api/timers/", timers)
        app.router.add_get("/api/baths/", baths)
        app.router.add_post("/api/baths/", post)
        app.router.add_delete("/api/baths/{bath_id}/", delete)
        server = await aiohttp_server(app)
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=CONFIG_FLOW_VERSION,
            data={
                CONF_HOST: f"http://{server.host}",
                CONF_PORT: server.port,
                CONF_PATH: "",
                CONF_API_KEY: "synthetictoken",
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry.runtime_data.coordinator

    return setup


@pytest.mark.parametrize(
    ("data", "expected_time"),
    [
        ({}, SERVER_TIME),
        (
            {
                "time": EXPLICIT_TIME.isoformat(),
                "notes": "Bubbles",
                "tags": ["Routine"],
            },
            EXPLICIT_TIME,
        ),
    ],
)
async def test_add_bath_refreshes_only_the_child(
    hass: HomeAssistant, bath_entry, data, expected_time
) -> None:
    """Exercise server defaults, explicit offsets, and JSON attributes."""
    api = BathAPI()
    await bath_entry(api)
    assert hass.states.get(LAST_BATH).state == STATE_UNKNOWN

    await hass.services.async_call(
        DOMAIN, "add_bath", data.copy(), target={"entity_id": CHILD}, blocking=True
    )
    await hass.async_block_till_done()

    assert api.submitted == [{"child": 1, **data}]
    state = hass.states.get(LAST_BATH)
    assert dt_util.parse_datetime(state.state) == expected_time
    assert state.attributes[ATTR_DEVICE_CLASS] == "timestamp"
    assert state.attributes["id"] == 1
    assert state.attributes["notes"] == data.get("notes")
    assert state.attributes["tags"] == data.get("tags", [])
    assert hass.states.get(OTHER_BATH).state == STATE_UNKNOWN


async def test_delete_bath_refreshes_and_rejects_empty_sensor(
    hass: HomeAssistant, bath_entry
) -> None:
    """Deleting the only bath returns the sensor to unknown."""
    api = BathAPI(records=[{"child": 1, "id": 17, "time": SERVER_TIME.isoformat()}])
    await bath_entry(api)

    await hass.services.async_call(
        DOMAIN, "delete_last_entry", {"entity_id": LAST_BATH}, blocking=True
    )
    await hass.async_block_till_done()

    assert hass.states.get(LAST_BATH).state == STATE_UNKNOWN
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "delete_last_entry", {"entity_id": LAST_BATH}, blocking=True
        )
    assert api.deleted == [17]


async def test_older_server_does_not_create_bath_sensors(
    hass: HomeAssistant, bath_entry
) -> None:
    """Skip the absent endpoint and report unsupported on an add action."""
    api = BathAPI(supported=False)
    await bath_entry(api)

    assert hass.states.get(CHILD) is not None
    assert hass.states.get(LAST_BATH) is None
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN, "add_bath", {"child": CHILD}, blocking=True
        )
    assert error.value.translation_key == "bath_unsupported"
    assert not api.submitted


async def test_unavailable_bath_endpoint_recovers(
    hass: HomeAssistant, bath_entry
) -> None:
    """An advertised endpoint can fail temporarily and recover to an empty list."""
    api = BathAPI(bath_status=HTTPStatus.SERVICE_UNAVAILABLE)
    coordinator = await bath_entry(api)

    assert hass.states.get(LAST_BATH).state == STATE_UNAVAILABLE
    api.bath_status = HTTPStatus.OK
    await coordinator.async_refresh()
    assert hass.states.get(LAST_BATH).state == STATE_UNKNOWN

    api.children_status = HTTPStatus.SERVICE_UNAVAILABLE
    await coordinator.async_refresh()
    assert hass.states.get(LAST_BATH).state == STATE_UNAVAILABLE


async def test_add_reports_mutation_failure_and_future_time(
    hass: HomeAssistant, bath_entry
) -> None:
    """Reject future dates locally and surface write failures to automations."""
    api = BathAPI(mutation_status=HTTPStatus.SERVICE_UNAVAILABLE)
    await bath_entry(api)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "add_bath",
            {"child": CHILD, "time": (dt_util.now() + timedelta(days=1)).isoformat()},
            blocking=True,
        )
    assert error.value.translation_key == "bath_time_future"
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            DOMAIN, "add_bath", {"child": CHILD}, blocking=True
        )
    assert error.value.translation_key == "bath_create_failed"
    assert hass.states.get(LAST_BATH).state == STATE_UNKNOWN
    assert not api.submitted
